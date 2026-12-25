"""Small durable sync steps: a page or a resource, with restart-safe cursors and leases."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from uuid import UUID

from asyncpg import PostgresError
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.connectors.core import Connector, ConnectorError, record, records, string, strings
from backend.connectors.github import GitHubConnector
from backend.connectors.registry import adapter, configured, verify_selection
from backend.db.models import ConnectorAccount, ConnectorResource, ConnectorSyncJob, KnowledgeSource
from backend.db.session import get_session_factory
from backend.schemas.connectors import FetchResult, Provider, Resource, Selection
from backend.services.connector_sources import (
    VERSION_SKIPPABLE_KINDS,
    asset_path,
    descendants,
    discard_unreferenced,
    register,
    remove,
    reusable_file,
    touch_unchanged,
)
from backend.services.connectors import ACTIVE, PENDING, audit, enqueue, failure

logger = logging.getLogger(__name__)
SKIPPABLE_RESOURCE_ERRORS = frozenset({
    "not_found",
    "inaccessible",
    "unsupported",
    "unsupported_encoding",
    "invalid_resource",
    "invalid_envelope",
    "invalid_asset",
    "too_large",
})


def failed_ids(cursor: dict[str, object]) -> list[str]:
    return [string(item["id"]) for item in records(cursor.get("failed_refs", [])) if isinstance(item.get("id"), str)]


async def renew_access(db: AsyncSession, account_id: UUID, protected: set[str]) -> None:
    """Extend access item by item: every active source of the connection except those whose
    resource (or an ancestor) failed in this run, which keep their earlier expiry."""
    statement = update(KnowledgeSource).where(
        KnowledgeSource.connector_account_id == account_id, KnowledgeSource.is_active.is_(True)
    )
    if protected:
        statement = statement.where(
            KnowledgeSource.id.not_in(
                select(ConnectorResource.source_id).where(
                    ConnectorResource.account_id == account_id,
                    ConnectorResource.external_id.in_(protected),
                    ConnectorResource.source_id.is_not(None),
                )
            )
        )
    ttl = get_settings().connectors.acl_ttl_seconds
    await db.execute(statement.values(access_expires_at=datetime.now(UTC) + timedelta(seconds=ttl)))


async def heartbeat(identifier: UUID, account_id: UUID, cursor: dict[str, object], started: datetime) -> None:
    """Keep unchanged items searchable while a long scan runs.

    Called only right after the selected roots were verified, so access is renewed on the same
    evidence that finish() uses. Short runs are left to finish(); items that already failed in
    this run are not renewed.
    """
    interval = timedelta(seconds=get_settings().connectors.acl_ttl_seconds / 4)
    renewed = cursor.get("renewed_at")
    last = datetime.fromisoformat(renewed) if isinstance(renewed, str) else started
    if last + interval > datetime.now(UTC):
        return
    async with get_session_factory().begin() as db:
        account = await db.get(ConnectorAccount, account_id, with_for_update=True)
        job = await db.get(ConnectorSyncJob, identifier)
        if account is None or job is None or account.status not in ACTIVE or job.status not in PENDING:
            return
        await renew_access(db, account_id, await descendants(db, account_id, failed_ids(cursor)))
    cursor["renewed_at"] = datetime.now(UTC).isoformat()


def drain_events(account: ConnectorAccount, cursor: dict[str, object]) -> None:
    arrivals = records(account.meta.get("pending_events", []))
    if arrivals:
        pending = records(cursor.get("pending", []))
        identifiers = {item.get("id") for item in pending}
        cursor["pending"] = [*pending, *(item for item in arrivals if item.get("id") not in identifiers)]
        account.meta = {k: v for k, v in account.meta.items() if k != "pending_events"}


async def verify_job_selection(connector: Connector, account: ConnectorAccount, cursor: dict[str, object]) -> Selection:
    requested = Selection.model_validate(cursor.get("requested_selection", cursor["selection"]))
    try:
        await verify_selection(connector, requested)
        lost: list[str] = []
        valid = requested.resource_ids
    except ConnectorError as error:
        if error.code not in {"inaccessible", "not_found"}:
            raise
        valid, lost = [], []
        for identifier in requested.resource_ids:
            single = requested.model_copy(
                update={
                    "resource_ids": [identifier],
                    "branches": {identifier: requested.branches[identifier]}
                    if identifier in requested.branches
                    else {},
                }
            )
            try:
                await verify_selection(connector, single)
                valid.append(identifier)
            except ConnectorError as root_error:
                if root_error.code not in {"inaccessible", "not_found"}:
                    raise
                lost.append(identifier)
    selection = requested.model_copy(
        update={
            "resource_ids": valid,
            "branches": {key: value for key, value in requested.branches.items() if key in valid},
        }
    )
    previous_lost = strings(cursor.get("unavailable_selections", []))
    if lost != previous_lost:
        # Start a full inventory of the remaining authorized roots. Disabled
        # sources are re-enabled only by an authoritative envelope, never by a lease.
        async with get_session_factory().begin() as db:
            live = await db.get(ConnectorAccount, account.id, with_for_update=True)
            if live and live.status in ACTIVE:
                await db.execute(
                    update(KnowledgeSource)
                    .where(KnowledgeSource.connector_account_id == account.id)
                    .values(is_active=False, access_expires_at=datetime.now(UTC))
                )
        cursor.update(state={}, pending=[], complete=False, inventory_groups=[], checkpoint={}, repair_selection=True)
    cursor["requested_selection"] = requested.model_dump(mode="json")
    cursor["selection"] = selection.model_dump(mode="json")
    cursor["unavailable_selections"] = lost
    return selection


async def process_job(identifier: UUID) -> bool:
    """An advisory transaction prevents concurrent steps even if a slow request outlives a lease."""
    async with get_session_factory().begin() as guard:
        key = int.from_bytes(identifier.bytes[:8], "big", signed=True)
        if not await guard.scalar(select(func.pg_try_advisory_xact_lock(key))):
            return False
        async with get_session_factory().begin() as db:
            job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
            if job is None or job.status not in PENDING or job.available_at > datetime.now(UTC):
                return False
            account = await db.get(ConnectorAccount, job.account_id)
            if account is None or account.status not in ACTIVE:
                job.status = "cancelled"
                return False
            job.status, job.lease_until = "running", datetime.now(UTC) + timedelta(minutes=5)
            account.sync_status = "running"
            if not job.cursor.get("verified"):
                audit(db, account.owner_id, "sync_started", account.id)
            cursor, progress = dict(job.cursor), dict(job.progress)
            mode, started = job.mode, job.created_at
        ref = None
        assets: list[Path] = []
        try:
            connector = adapter(cast(Provider, account.provider), get_settings().connectors, account)
            selection = Selection.model_validate(cursor["selection"])
            pending = records(cursor.get("pending", []))
            verified_at = cursor.get("verified_at")
            if (
                not cursor.get("verified")
                or not verified_at
                or datetime.fromisoformat(string(verified_at))
                + timedelta(seconds=get_settings().connectors.acl_ttl_seconds / 2)
                <= datetime.now(UTC)
            ):
                selection = await verify_job_selection(connector, account, cursor)
                pending = records(cursor.get("pending", []))
                if cursor.pop("repair_selection", False):
                    mode = "reconcile"
                    async with get_session_factory().begin() as db:
                        live_job = await db.get(ConnectorSyncJob, identifier)
                        if live_job and live_job.status in PENDING:
                            live_job.mode = "reconcile"
                await connector.health_check()
                if isinstance(connector, GitHubConnector) and connector.observed_installations:
                    async with get_session_factory().begin() as db:
                        live = await db.get(ConnectorAccount, account.id, with_for_update=True)
                        if live and live.status in ACTIVE:
                            live.meta = {**live.meta, "installations": connector.observed_installations}
                cursor["verified"] = True
                cursor["verified_at"] = datetime.now(UTC).isoformat()
                from backend.connectors.subscriptions import ensure_subscription  # noqa: PLC0415

                try:
                    await ensure_subscription(connector, account)
                except ConnectorError as error:
                    if error.code == "reauth_required":
                        raise
                    cursor["notification_warning"] = True
                    audit(guard, account.owner_id, "notification_setup_failed", account.id, code=error.code)
            await heartbeat(identifier, account.id, cursor, started)
            ref = Resource.model_validate(pending[0]) if pending else None
            if ref and await skip_unchanged(identifier, account.id, ref, cursor, progress, pending):
                return True
            if ref:
                async with get_session_factory()() as db:
                    cached = await reusable_file(db, account, ref)
                fetched = FetchResult(envelopes=[cached]) if cached else await connector.fetch_resource(ref, selection)
                assets.extend(
                    asset_path(envelope.binary_asset_reference)
                    for envelope in fetched.envelopes
                    if envelope.binary_asset_reference
                )
                if progress["discovered"] + len(fetched.followups) > get_settings().connectors.max_sync_resources:
                    raise ConnectorError("too_large", "Selected resources exceed the configured synchronization limit")
                progress["discovered"] += len(fetched.followups)
                async with get_session_factory().begin() as db:
                    current = await db.get(ConnectorAccount, account.id, with_for_update=True)
                    live_job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
                    if (
                        current is None
                        or live_job is None
                        or current.status not in ACTIVE
                        or live_job.status not in PENDING
                    ):
                        return False
                    for envelope in fetched.envelopes:
                        changed = await register(db, current, envelope, assets, events=mode == "incremental")
                        field = "queued" if changed else "unchanged"
                        progress[field] = progress.get(field, 0) + 1
                        audit(
                            db,
                            current.owner_id,
                            "resource_queued" if changed else "resource_unchanged",
                            account.id,
                            source_id=str(envelope.source_id),
                        )
                    progress["removed"] += await remove(db, account.id, fetched.removed_ids)
                    followups = [item.model_dump(mode="json") for item in fetched.followups]
                    cursor["pending"] = [*followups, *pending[1:]]
                    cursor["inventory_groups"] = list(
                        dict.fromkeys(
                            [*strings(cursor.get("inventory_groups", [])), *fetched.completed_inventory_groups]
                        )
                    )
                    drain_events(current, cursor)
                    cursor.pop("retries", None)
                    live_job.cursor, live_job.progress = cursor, progress
                    live_job.status, live_job.lease_until = "pending", None
                    live_job.available_at = datetime.now(UTC)
                return True
            if cursor.get("complete"):
                # Long scans may outlive a lease. Check the selected roots again
                # before renewing unchanged content or committing a high-water mark.
                await verify_job_selection(connector, account, cursor)
                if cursor.pop("repair_selection", False):
                    async with get_session_factory().begin() as db:
                        live_job = await db.get(ConnectorSyncJob, identifier)
                        if live_job and live_job.status in PENDING:
                            live_job.cursor, live_job.mode, live_job.status = cursor, "reconcile", "pending"
                    return True
                await finish(identifier, account.id, cursor, progress, mode, started)
                return True
            state = record(cursor.get("state", {}))
            page = await (
                connector.incremental_sync(selection, state)
                if mode == "incremental"
                else connector.initial_sync(selection, state)
            )
            progress["discovered"] += len(page.resources)
            if progress["discovered"] > get_settings().connectors.max_sync_resources:
                raise ConnectorError("too_large", "Selected resources exceed the configured synchronization limit")
            cursor.update(
                state=page.next_state,
                pending=[item.model_dump(mode="json") for item in page.resources],
                checkpoint=page.checkpoint,
                complete=page.complete,
                inventory_groups=list(
                    dict.fromkeys([*strings(cursor.get("inventory_groups", [])), *page.completed_inventory_groups])
                ),
            )
            async with get_session_factory().begin() as db:
                current = await db.get(ConnectorAccount, account.id, with_for_update=True)
                live_job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
                if (
                    current is None
                    or live_job is None
                    or current.status not in ACTIVE
                    or live_job.status not in PENDING
                ):
                    return False
                if page.reconcile:
                    live_job.mode = "reconcile"
                    audit(db, current.owner_id, "reconciliation_repair", account.id)
                progress["removed"] += await remove(db, account.id, page.deleted_ids)
                drain_events(current, cursor)
                live_job.cursor, live_job.progress = cursor, progress
                live_job.status, live_job.lease_until = "pending", None
                live_job.available_at = datetime.now(UTC)
            return True
        except (HTTPException, ValidationError, ValueError, KeyError, TypeError) as error:
            safe = ConnectorError("invalid_resource", "Resource could not be normalized or its format is unsupported")
            logger.warning("Connector normalization failed account=%s type=%s", account.id, type(error).__name__)
            await step_failure(identifier, account.id, safe, cursor, progress, ref)
        except ConnectorError as error:
            await step_failure(identifier, account.id, error, cursor, progress, ref)
        finally:
            await discard_unreferenced(assets)
        return False


async def skip_unchanged(
    identifier: UUID,
    account_id: UUID,
    ref: Resource,
    cursor: dict[str, object],
    progress: dict[str, int],
    pending: list[dict[str, object]],
) -> bool:
    """Advance past an item whose provider version matches what is already ingested."""
    if ref.kind not in VERSION_SKIPPABLE_KINDS or not ref.version:
        return False
    async with get_session_factory().begin() as db:
        current = await db.get(ConnectorAccount, account_id, with_for_update=True)
        live_job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
        if current is None or live_job is None or current.status not in ACTIVE or live_job.status not in PENDING:
            return False
        if not await touch_unchanged(db, current, ref):
            return False
        progress["unchanged"] = progress.get("unchanged", 0) + 1
        cursor["pending"] = pending[1:]
        drain_events(current, cursor)
        cursor.pop("retries", None)
        live_job.cursor, live_job.progress = cursor, progress
        live_job.status, live_job.lease_until = "pending", None
        live_job.available_at = datetime.now(UTC)
    return True


async def step_failure(
    identifier: UUID,
    account_id: UUID,
    error: ConnectorError,
    cursor: dict[str, object],
    progress: dict[str, int],
    ref: Resource | None,
) -> None:
    await failure(account_id, error)
    async with get_session_factory().begin() as db:
        job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
        account = await db.get(ConnectorAccount, account_id, with_for_update=True)
        if job is None or account is None or job.status not in PENDING or account.status not in ACTIVE:
            return
        retries = int(str(cursor.get("retries", 0)))
        if ref is None and error.code == "inaccessible":
            await db.execute(
                update(KnowledgeSource)
                .where(KnowledgeSource.connector_account_id == account_id)
                .values(is_active=False)
            )
            account.status, account.sync_status, job.status = "connected_with_warning", "failed", "failed"
            job.error_message, job.lease_until = str(error), None
            audit(db, account.owner_id, "selection_access_lost", account_id)
            return
        if error.code in {"rate_limited", "processing"}:
            job.status = "waiting"
            job.available_at = datetime.now(UTC) + timedelta(seconds=max(1, error.retry_after))
            audit(db, account.owner_id, "rate_limit" if error.code == "rate_limited" else "source_busy", account_id)
        elif ref and (
            # Deterministic per-resource failures are recorded and skipped; retrying cannot fix them,
            # and failing the whole job would leave every later selected resource unsynchronized.
            error.code in SKIPPABLE_RESOURCE_ERRORS
            or retries >= get_settings().connectors.max_retries
        ):
            if error.code in {"not_found", "inaccessible"}:
                progress["removed"] += await remove(db, account_id, [ref.id])
            else:
                progress["failed"] += 1
                failed = records(cursor.get("failed_refs", []))
                cursor["failed_refs"] = [*failed, ref.model_dump(mode="json")]
            cursor["pending"] = records(cursor.get("pending", []))[1:]
            cursor.pop("retries", None)
            job.status = "pending"
        elif retries < get_settings().connectors.max_retries:
            cursor["retries"] = retries + 1
            job.status = "waiting"
            job.available_at = datetime.now(UTC) + timedelta(
                seconds=max(error.retry_after, min(300, 2 ** (retries + 1)))
            )
            audit(db, account.owner_id, "sync_retry", account_id, attempt=retries + 1)
        else:
            job.status, account.sync_status = "failed", "failed"
            account.status = "connected_with_warning"
            audit(db, account.owner_id, "sync_failed", account_id, code=error.code)
        job.cursor, job.progress, job.error_message, job.lease_until = cursor, progress, str(error)[:500], None
        if job.status in PENDING:
            account.sync_status = job.status


async def finish(
    identifier: UUID,
    account_id: UUID,
    cursor: dict[str, object],
    progress: dict[str, int],
    mode: str,
    started: datetime,
) -> None:
    config = get_settings().connectors
    async with get_session_factory().begin() as db:
        account = await db.get(ConnectorAccount, account_id, with_for_update=True)
        job = await db.get(ConnectorSyncJob, identifier, with_for_update=True)
        if account is None or job is None or account.status not in ACTIVE or job.status not in PENDING:
            return
        if account.meta.get("pending_events"):
            drain_events(account, cursor)
            job.cursor, job.status, job.lease_until = cursor, "pending", None
            job.available_at = datetime.now(UTC)
            return
        # Items that failed in this run (and everything below them) were not re-checked: they are
        # neither removed as missing nor renewed. Everything else is decided item by item.
        protected = await descendants(db, account_id, failed_ids(cursor))
        if mode in {"initial", "reconcile"}:
            missing = list(
                await db.scalars(
                    select(ConnectorResource.external_id).where(
                        ConnectorResource.account_id == account_id,
                        ConnectorResource.last_seen_at < started,
                        ConnectorResource.removed_at.is_(None),
                    )
                )
            )
            progress["removed"] += await remove(db, account_id, [item for item in missing if item not in protected])
        groups = strings(cursor.get("inventory_groups", []))
        if groups:
            missing = list(
                await db.scalars(
                    select(ConnectorResource.external_id).where(
                        ConnectorResource.account_id == account_id,
                        ConnectorResource.meta["sync_group"].astext.in_(groups),
                        ConnectorResource.last_seen_at < started,
                        ConnectorResource.removed_at.is_(None),
                    )
                )
            )
            progress["removed"] += await remove(db, account_id, [item for item in missing if item not in protected])
        # Change feeds plus verified selected roots permit renewal for unchanged resources.
        # Already-removed and deselected resources stay disabled (only active rows are renewed).
        await renew_access(db, account_id, protected)
        account.sync_cursor = record(cursor.get("checkpoint", {}))
        account.last_sync_at = datetime.now(UTC)
        selection_warning = bool(cursor.get("unavailable_selections"))
        account.sync_status = job.status = (
            "complete_with_warning" if progress["failed"] or selection_warning else "complete"
        )
        account.status = (
            "connected_with_warning"
            if progress["failed"] or selection_warning or cursor.get("notification_warning")
            else "connected"
        )
        account.error_message = (
            "Some resources failed. Retry synchronization to attempt them again." if progress["failed"] else None
        )
        if not account.error_message and cursor.get("notification_warning"):
            account.error_message = (
                "Notifications are unavailable. Periodic polling continues; check provider event setup."
            )
        if selection_warning:
            account.error_message = "Some selected resources are no longer accessible. Update your resource selection."
        account.provider_health, account.authentication_status = "available", "valid"
        account.reconcile_at = datetime.now(UTC) + timedelta(seconds=config.polling_seconds)
        metadata = dict(account.meta)
        if metadata.pop("wake_requested", False):
            # A push notification arrived after this run read the change feed: poll again now.
            account.reconcile_at = datetime.now(UTC)
        metadata["failed_refs"] = cursor.get("failed_refs", [])
        if mode in {"initial", "reconcile"}:
            metadata["last_reconciliation"] = datetime.now(UTC).isoformat()
        account.meta = metadata
        job.progress, job.lease_until = progress, None
        audit(db, account.owner_id, "sync_completed", account_id, **progress)


async def schedule() -> None:
    config = get_settings().connectors
    async with get_session_factory().begin() as db:
        accounts = list(
            await db.scalars(
                select(ConnectorAccount)
                .where(ConnectorAccount.status.in_(ACTIVE), ConnectorAccount.reconcile_at <= datetime.now(UTC))
                .with_for_update(skip_locked=True)
                .limit(10)
            )
        )
        for account in accounts:
            if (
                not configured(cast(Provider, account.provider), config)
                or not Selection.model_validate(account.configuration).resource_ids
            ):
                continue
            last = account.meta.get("last_reconciliation")
            interval = (
                config.slack_reconciliation_seconds if account.provider == "slack" else config.reconciliation_seconds
            )
            full = (
                not last
                or datetime.fromisoformat(string(last)) + timedelta(seconds=interval) <= datetime.now(UTC)
                or account.meta.get("reconcile_requested")
            )
            await enqueue(db, account, "reconcile" if full else "incremental")
            account.reconcile_at = datetime.now(UTC) + timedelta(seconds=config.polling_seconds)
            account.meta = {**account.meta, "reconcile_requested": False}


async def next_jobs(limit: int) -> list[UUID]:
    """Due jobs, at most one per connection (each connection has one pending job at a time)."""
    async with get_session_factory()() as db:
        rows = list(
            await db.execute(
                select(ConnectorSyncJob.id, ConnectorSyncJob.account_id)
                .where(ConnectorSyncJob.status.in_(PENDING), ConnectorSyncJob.available_at <= datetime.now(UTC))
                .order_by(ConnectorSyncJob.available_at, ConnectorSyncJob.created_at)
                .limit(limit * 4)
            )
        )
    chosen: dict[UUID, UUID] = {}
    for identifier, account_id in rows:
        chosen.setdefault(account_id, identifier)
    return list(chosen.values())[:limit]


def sync_capacity() -> int:
    """Parallel sync steps that fit the DB pool next to ingestion, embedding and API requests."""
    settings = get_settings()
    spare = settings.db_pool_size + settings.db_max_overflow - settings.ingestion_workers - 2
    return max(1, min(settings.connectors.sync_workers, spare // 2))


async def connector_worker() -> None:
    while True:
        progressed = False
        try:
            await schedule()
            identifiers = await next_jobs(sync_capacity())
            # Different connections sync side by side; the per-job advisory lock keeps each job serial.
            results = await asyncio.gather(*(process_job(item) for item in identifiers), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    if not isinstance(
                        result, (SQLAlchemyError, PostgresError, OSError, ValueError, TimeoutError, ConnectorError)
                    ):
                        raise result
                    logger.error("Connector queue unavailable (%s)", type(result).__name__)
            progressed = any(result is True for result in results)
        except (SQLAlchemyError, PostgresError, OSError, ValueError, TimeoutError, ConnectorError) as error:
            logger.error("Connector queue unavailable (%s)", type(error).__name__)
        # A completed step continues at once; idle, failed or waiting jobs keep the one-second poll.
        await asyncio.sleep(0 if progressed else 1)
