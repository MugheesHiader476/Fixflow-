"""Live-freshness sync paths: per-item access renewal, purge on removal, cheaper incremental feeds."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy import func, select, update

from backend.connectors.config import ConnectorConfig
from backend.connectors.core import ConnectorError, strings
from backend.connectors.drive import GoogleDriveConnector
from backend.connectors.github import GitHubConnector
from backend.connectors.gmail import GmailConnector
from backend.connectors.http import ProviderHttp
from backend.connectors.slack import SlackConnector
from backend.db.models import (
    ConnectorAccount,
    ConnectorResource,
    ConnectorSyncJob,
    Document,
    IngestionArtifact,
    KnowledgeSource,
    PassageIndex,
)
from backend.db.session import get_session_factory
from backend.schemas.connectors import FetchResult, Resource, Selection, SyncPage
from backend.services.connector_sources import touch_unchanged
from backend.services.connector_sync import heartbeat, next_jobs
from backend.services.ingestion import ingest_source
from backend.tests.test_connector_adapters import account, drive_file, isolated
from backend.tests.test_connectors import config, connect_gmail, connector_environment, gmail_http, run_jobs

# Make the shared pytest fixtures available to this module.
__all__ = ["config", "connector_environment", "gmail_http", "isolated"]

pytestmark = pytest.mark.anyio


async def synced_gmail(client: httpx.AsyncClient) -> str:
    identifier = await connect_gmail(client)
    await client.post(f"/api/connectors/{identifier}/configure", json={"resource_ids": ["INBOX"]})
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    await run_jobs(identifier)
    return identifier


async def source_for(external_id: str) -> KnowledgeSource:
    async with get_session_factory()() as db:
        resource = await db.scalar(select(ConnectorResource).where(ConnectorResource.external_id == external_id))
        assert resource and resource.source_id
        source = await db.get(KnowledgeSource, resource.source_id)
        assert source
        return source


async def expire_soon(source_id: UUID) -> datetime:
    soon = datetime.now(UTC) + timedelta(seconds=60)
    async with get_session_factory().begin() as db:
        await db.execute(update(KnowledgeSource).where(KnowledgeSource.id == source_id).values(access_expires_at=soon))
    return soon


def incremental(resources: list[Resource]) -> SyncPage:
    return SyncPage(resources=resources, complete=True, checkpoint={"history_id": "14"})


def email(identifier: str) -> Resource:
    return Resource(id=identifier, name=identifier, kind="email_message", parent_id="t1")


async def test_one_failed_item_does_not_expire_the_rest(
    client: httpx.AsyncClient,
    connector_environment: None,
    gmail_http: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = await synced_gmail(client)
    healthy = await source_for("m1")
    await expire_soon(healthy.id)
    original = GmailConnector.fetch_resource

    async def fetch(self: GmailConnector, resource: Resource, selection: Selection) -> FetchResult:
        if resource.id == "m2":
            raise ConnectorError("unsupported", "Unsupported test message")
        return await original(self, resource, selection)

    async def changes(self: GmailConnector, selection: Selection, state: dict[str, object]) -> SyncPage:
        return incremental([email("m2")])

    monkeypatch.setattr(GmailConnector, "fetch_resource", fetch)
    monkeypatch.setattr(GmailConnector, "incremental_sync", changes)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    await run_jobs(identifier, "complete_with_warning")
    renewed = await source_for("m1")
    assert renewed.access_expires_at
    # Before: any failure skipped renewal for the whole connection. Now only the failed item is held back.
    assert renewed.access_expires_at > datetime.now(UTC) + timedelta(minutes=30)


async def test_failed_item_keeps_its_earlier_expiry(
    client: httpx.AsyncClient,
    connector_environment: None,
    gmail_http: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = await synced_gmail(client)
    source = await source_for("m1")
    soon = await expire_soon(source.id)

    async def fetch(self: GmailConnector, resource: Resource, selection: Selection) -> FetchResult:
        raise ConnectorError("unsupported", "Unsupported test message")

    async def changes(self: GmailConnector, selection: Selection, state: dict[str, object]) -> SyncPage:
        return incremental([email("m1")])

    monkeypatch.setattr(GmailConnector, "fetch_resource", fetch)
    monkeypatch.setattr(GmailConnector, "incremental_sync", changes)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    await run_jobs(identifier, "complete_with_warning")
    held = await source_for("m1")
    assert held.is_active and held.access_expires_at
    assert held.access_expires_at <= soon + timedelta(seconds=1)


async def test_heartbeat_renews_long_scans_once_per_interval(
    client: httpx.AsyncClient, connector_environment: None, gmail_http: list[httpx.Request]
) -> None:
    identifier = await synced_gmail(client)
    source = await source_for("m1")
    await expire_soon(source.id)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    async with get_session_factory()() as db:
        job = await db.scalar(
            select(ConnectorSyncJob).where(
                ConnectorSyncJob.account_id == UUID(identifier), ConnectorSyncJob.status == "pending"
            )
        )
        assert job
    cursor: dict[str, object] = {}
    await heartbeat(job.id, UUID(identifier), cursor, datetime.now(UTC))
    # A short run never renews early; the end of the run does.
    assert "renewed_at" not in cursor
    long_running = datetime.now(UTC) - timedelta(hours=1)
    await heartbeat(job.id, UUID(identifier), cursor, long_running)
    first = (await source_for("m1")).access_expires_at
    assert first and first > datetime.now(UTC) + timedelta(minutes=30) and "renewed_at" in cursor
    await expire_soon(source.id)
    await heartbeat(job.id, UUID(identifier), cursor, long_running)
    # Renewed a moment ago: the next step does not renew again until a quarter of the TTL passes.
    second = (await source_for("m1")).access_expires_at
    assert second and second < datetime.now(UTC) + timedelta(minutes=5)
    assert await next_jobs(4) == [job.id]


async def test_removed_item_is_purged_and_comes_back_fresh(
    client: httpx.AsyncClient,
    connector_environment: None,
    gmail_http: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identifier = await synced_gmail(client)
    source = await source_for("m1")
    await ingest_source(source.id)
    assert source.path
    stored = Path(source.path)
    async with get_session_factory()() as db:
        assert await db.get(IngestionArtifact, source.id)
        assert await db.scalar(select(func.count()).select_from(Document).where(Document.source_id == source.id))
        assert await db.get(PassageIndex, source.id)

    async def deleted(self: GmailConnector, selection: Selection, state: dict[str, object]) -> SyncPage:
        return SyncPage(deleted_ids=["m1"], complete=True, checkpoint={"history_id": "14"})

    monkeypatch.setattr(GmailConnector, "incremental_sync", deleted)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    await run_jobs(identifier)
    async with get_session_factory()() as db:
        tombstone = await db.get(KnowledgeSource, source.id)
        assert tombstone and not tombstone.is_active and tombstone.path is None
        assert "pipeline_contract_version" not in tombstone.ingestion_metadata
        assert await db.get(IngestionArtifact, source.id) is None
        assert await db.get(PassageIndex, source.id) is None
        assert not await db.scalar(select(func.count()).select_from(Document).where(Document.source_id == source.id))
    assert not stored.exists()

    async def returned(self: GmailConnector, selection: Selection, state: dict[str, object]) -> SyncPage:
        return incremental([email("m1")])

    monkeypatch.setattr(GmailConnector, "incremental_sync", returned)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    await run_jobs(identifier)
    restored = await source_for("m1")
    assert restored.is_active and restored.status == "uploaded" and restored.path
    assert Path(restored.path).exists()


async def test_unchanged_versioned_item_is_confirmed_without_a_fetch(
    client: httpx.AsyncClient, connector_environment: None, gmail_http: list[httpx.Request]
) -> None:
    identifier = await synced_gmail(client)
    source = await source_for("m1")
    await ingest_source(source.id)
    old = datetime.now(UTC) - timedelta(days=2)
    async with get_session_factory().begin() as db:
        row = await db.scalar(select(ConnectorResource).where(ConnectorResource.external_id == "m1"))
        assert row
        version = row.external_version
        db.add(
            ConnectorResource(
                account_id=UUID(identifier),
                external_id="m1:reply",
                external_parent_id="m1",
                external_version="reply-1",
                content_hash="0" * 64,
                permissions={},
                last_seen_at=old,
            )
        )
        await db.execute(
            update(ConnectorResource).where(ConnectorResource.external_id == "m1").values(last_seen_at=old)
        )
    message = Resource(id="m1", name="m1", kind="slack_message", version=version)
    async with get_session_factory().begin() as db:
        connection = await db.get(ConnectorAccount, UUID(identifier))
        assert connection
        assert not await touch_unchanged(db, connection, message.model_copy(update={"version": "changed"}))
        assert not await touch_unchanged(db, connection, message.model_copy(update={"kind": "email_message"}))
        assert await touch_unchanged(db, connection, message)
    async with get_session_factory()() as db:
        rows = list(await db.scalars(select(ConnectorResource).where(ConnectorResource.external_id.like("m1%"))))
        # The message and the reply below it both count as seen, so a reconciliation keeps them.
        assert {row.external_id for row in rows if row.last_seen_at > old + timedelta(days=1)} == {"m1", "m1:reply"}


async def test_push_during_a_running_sync_polls_again_at_once(
    client: httpx.AsyncClient, connector_environment: None, gmail_http: list[httpx.Request]
) -> None:
    identifier = await synced_gmail(client)
    await client.post(f"/api/connectors/{identifier}/sync", json={})
    async with get_session_factory().begin() as db:
        connection = await db.get(ConnectorAccount, UUID(identifier))
        assert connection
        connection.meta = {**connection.meta, "wake_requested": True}
    await run_jobs(identifier)
    async with get_session_factory()() as db:
        connection = await db.get(ConnectorAccount, UUID(identifier))
        assert connection and connection.reconcile_at
        assert "wake_requested" not in connection.meta
        assert connection.reconcile_at <= datetime.now(UTC)


def transport(handler: object) -> httpx.MockTransport:
    return httpx.MockTransport(handler)  # type: ignore[arg-type]


async def test_gmail_history_skips_changes_outside_selected_labels(isolated: ConnectorConfig) -> None:
    history = {
        "historyId": "20",
        "history": [
            {"messagesAdded": [{"message": {"id": "other", "threadId": "t", "labelIds": ["CATEGORY_PROMOTIONS"]}}]},
            {"messagesAdded": [{"message": {"id": "inbox", "threadId": "t", "labelIds": ["INBOX"]}}]},
            {
                "labelsRemoved": [
                    {"message": {"id": "left", "threadId": "t", "labelIds": ["SENT"]}, "labelIds": ["INBOX"]}
                ]
            },
            {"labelsAdded": [{"message": {"id": "unknown", "threadId": "t"}, "labelIds": ["STARRED"]}]},
            {"messagesDeleted": [{"message": {"id": "gone", "threadId": "t"}}]},
        ],
    }

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/history")
        return httpx.Response(200, json=history)

    connector = GmailConnector(isolated, account("gmail"), ProviderHttp(isolated, transport(respond)))
    page = await connector.incremental_sync(Selection(resource_ids=["INBOX"]), {"history_id": "10"})
    assert [ref.id for ref in page.resources] == ["inbox", "left", "unknown"]
    assert page.deleted_ids == ["gone"]


def folder(identifier: str, parents: list[str], *, trashed: bool = False) -> dict[str, object]:
    return {
        **drive_file(identifier, "application/vnd.google-apps.folder", identifier),
        "parents": parents,
        "trashed": trashed,
    }


async def test_drive_folder_changes_avoid_full_rescans(isolated: ConnectorConfig) -> None:
    changes: list[dict[str, object]] = []
    listed: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/changes"):
            return httpx.Response(200, json={"changes": changes, "newStartPageToken": "next"})
        if request.url.path.endswith("/files"):
            listed.append(request.url.params["q"])
            child = {**drive_file("inside"), "parents": ["moved"]}
            return httpx.Response(200, json={"files": [child, folder("deeper", ["moved"])]})
        raise AssertionError(request.url.path)

    connector = GoogleDriveConnector(isolated, account("google_drive"), ProviderHttp(isolated, transport(respond)))
    selection = Selection(resource_ids=["folder:root1"])
    state: dict[str, object] = {"page_token": "start", "folders": ["root1", "sub"], "drive_tokens": {}}

    changes[:] = [{"fileId": "sub", "file": {**folder("sub", ["root1"]), "name": "Renamed"}}]
    renamed = await connector.incremental_sync(selection, state)
    assert not renamed.reconcile and renamed.complete and not listed

    changes[:] = [{"fileId": "moved", "file": folder("moved", ["sub"])}]
    entered = await connector.incremental_sync(selection, state)
    assert not entered.reconcile and not entered.complete and entered.next_state["subtree"] == ["folder:moved"]
    scanned = await connector.incremental_sync(selection, entered.next_state)
    assert [ref.id for ref in scanned.resources] == ["file:inside"]
    assert {"moved", "deeper"} <= set(strings(scanned.checkpoint["folders"]))
    assert scanned.next_state["subtree"] == ["folder:deeper"] and not scanned.complete
    assert listed == ["trashed=false and 'moved' in parents"]

    changes[:] = [{"fileId": "sub", "file": folder("sub", ["elsewhere"])}]

    async def full_pass(selection: Selection, state: dict[str, object]) -> SyncPage:
        return SyncPage()

    connector.initial_sync = full_pass  # type: ignore[method-assign]
    left = await connector.incremental_sync(selection, state)
    # Descendants of a folder that left the selection must be removed: that still needs a full pass.
    assert left.reconcile


async def test_github_fast_forward_lists_only_changed_files(isolated: ConnectorConfig) -> None:
    requests: list[str] = []
    files: list[dict[str, object]] = [
        {"filename": "src/new.py", "status": "added", "sha": "b1"},
        {"filename": "README.md", "status": "modified", "sha": "b2"},
        {"filename": "old.py", "status": "removed", "sha": "b3"},
        {"filename": "docs/moved.md", "status": "renamed", "sha": "b4", "previous_filename": "moved.md"},
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/repositories/1":
            return httpx.Response(200, json={"id": 1, "full_name": "owner/repo", "default_branch": "main"})
        if request.url.path.endswith("/branches/main"):
            return httpx.Response(200, json={"commit": {"sha": "new-head"}})
        if "/compare/" in request.url.path:
            return httpx.Response(200, json={"status": "ahead", "files": files})
        raise AssertionError(request.url.path)

    connector = GitHubConnector(isolated, account("github"), ProviderHttp(isolated, transport(respond)))
    selection = Selection(resource_ids=["1"], categories=["code"])
    state = {"stage": 1, "heads": {"1": "old-head"}, "since": "2026-10-01T00:00:00Z"}
    page = await connector.incremental_sync(selection, state)
    assert [ref.id for ref in page.resources] == [
        "1:file:main:src/new.py",
        "1:file:main:README.md",
        "1:file:main:docs/moved.md",
    ]
    assert sorted(page.deleted_ids) == ["1:file:main:moved.md", "1:file:main:old.py"]
    assert page.completed_inventory_groups == [] and page.checkpoint["heads"] == {"1": "new-head"}
    assert not any("/git/trees/" in path for path in requests)
    assert page.resources[1].metadata["file_role"] == "readme"

    files[:] = [{"filename": f"f{index}.py", "status": "added", "sha": "b"} for index in range(300)]
    with pytest.raises(AssertionError, match="/git/trees/new-head"):
        # Over the compare API's 300-file cap, the full tree listing is used instead.
        await connector.incremental_sync(selection, state)


async def test_slack_incremental_rereads_a_bounded_recent_window(
    isolated: ConnectorConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[httpx.QueryParams] = []

    def respond(request: httpx.Request) -> httpx.Response:
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "conversations.info":
            return httpx.Response(200, json={"ok": True, "channel": {"id": "C1", "name": "docs"}})
        if method == "conversations.history":
            seen.append(request.url.params)
            return httpx.Response(200, json={"ok": True, "messages": [], "has_more": False})
        raise AssertionError(method)

    tuned = isolated.model_copy(update={"slack_recent_window_seconds": 3600, "slack_history_page_size": 200})
    connector = SlackConnector(tuned, account("slack"), ProviderHttp(tuned, transport(respond)))
    since = datetime.now(UTC).timestamp() - 7200
    page = await connector.incremental_sync(Selection(resource_ids=["C1"]), {"since": f"{since:.6f}"})
    assert float(seen[0]["oldest"]) == pytest.approx(since - 3600)
    assert seen[0]["limit"] == "200"
    # The shifted start is carried across pages of the same run, not shifted again.
    assert page.next_state["since"] == seen[0]["oldest"] or page.complete


def test_new_settings_have_safe_defaults() -> None:
    settings = ConnectorConfig()
    assert settings.slack_history_page_size == 15
    assert settings.slack_reconciliation_seconds >= settings.reconciliation_seconds
    assert settings.sync_workers == 2 and settings.polling_seconds == 120


def test_parallel_sync_steps_fit_the_database_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    from backend.config import get_settings  # noqa: PLC0415
    from backend.services.connector_sync import sync_capacity  # noqa: PLC0415

    monkeypatch.setenv("CONNECTORS__SYNC_WORKERS", "8")
    monkeypatch.setenv("DB_POOL_SIZE", "5")
    monkeypatch.setenv("DB_MAX_OVERFLOW", "5")
    monkeypatch.setenv("INGESTION_WORKERS", "2")
    get_settings.cache_clear()
    try:
        assert sync_capacity() == 3
        monkeypatch.setenv("DB_MAX_OVERFLOW", "0")
        get_settings.cache_clear()
        assert sync_capacity() == 1
    finally:
        get_settings.cache_clear()
