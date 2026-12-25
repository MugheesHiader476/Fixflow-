"""New activity from incremental syncs, kept for the manager agent's next triage.

Only incremental syncs record events, so connecting an app or a full reconcile never floods the board. Titles are
provider text (email subjects, issue titles): agents see them as untrusted hints, never as instructions.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Select, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import ConnectorAccount, WorkEvent
from backend.schemas.connectors import RawSourceEnvelope
from backend.schemas.work import WorkEventView

ACTIVE = ("connected", "syncing", "connected_with_warning")
# (provider, resource type, is new) -> event kind. Anything else (files, commits, thread pages) is not an event.
NEW_KINDS: dict[tuple[str, str], str] = {
    ("gmail", "email_message"): "new_email",
    ("slack", "slack_message"): "new_message",
    ("github", "issue"): "issue_opened",
    ("github", "pull_request"): "pr_opened",
    ("github", "issue_comment"): "comment",
    ("github", "review"): "review",
    ("github", "review_comment"): "comment",
}
CHANGED_KINDS: dict[tuple[str, str], str] = {
    ("github", "issue"): "issue_updated",
    ("github", "pull_request"): "pr_updated",
}
BRIEFING_LIMIT = 20


def classify(provider: str, resource_type: str, is_new: bool) -> str | None:
    key = (provider, resource_type)
    return NEW_KINDS.get(key) if is_new else CHANGED_KINDS.get(key)


async def record(db: AsyncSession, account: ConnectorAccount, envelope: RawSourceEnvelope, is_new: bool) -> None:
    kind = classify(envelope.provider, envelope.resource_type, is_new)
    if kind is None:
        return
    await db.execute(
        insert(WorkEvent)
        .values(
            id=uuid4(),
            owner_id=account.owner_id,
            account_id=account.id,
            provider=envelope.provider,
            kind=kind,
            external_id=envelope.external_id[:2048],
            external_version=envelope.external_version[:300],
            title=envelope.filename[:255],
            source_id=envelope.source_id,
            occurred_at=envelope.updated_at_remote or envelope.created_at_remote or datetime.now(UTC),
        )
        .on_conflict_do_nothing(constraint="uq_work_event_version")
    )


def pending_query(owner: str) -> Select[tuple[WorkEvent]]:
    return (
        select(WorkEvent)
        .join(ConnectorAccount, ConnectorAccount.id == WorkEvent.account_id)
        .where(WorkEvent.owner_id == owner, WorkEvent.triaged_at.is_(None), ConnectorAccount.status.in_(ACTIVE))
    )


async def pending(db: AsyncSession, owner: str, limit: int = 50) -> list[WorkEventView]:
    events = list(await db.scalars(pending_query(owner).order_by(WorkEvent.occurred_at.desc()).limit(limit)))
    return [
        WorkEventView(
            id=event.id, provider=event.provider, kind=event.kind, title=event.title, occurred_at=event.occurred_at
        )
        for event in events
    ]


async def claim_for_triage(db: AsyncSession, owner: str) -> tuple[list[UUID], list[dict[str, object]]]:
    """The newest pending events for a triage briefing; the caller marks them once the run is admitted."""
    events = list(await db.scalars(pending_query(owner).order_by(WorkEvent.occurred_at.desc()).limit(BRIEFING_LIMIT)))
    briefing: list[dict[str, object]] = [
        {
            "kind": event.kind,
            "provider": event.provider,
            "title_untrusted": event.title,
            "occurred_at": event.occurred_at.isoformat(),
        }
        for event in events
    ]
    return [event.id for event in events], briefing


async def mark_triaged(db: AsyncSession, owner: str, identifiers: list[UUID], run_id: UUID) -> None:
    """Mark the briefed events and any older pending ones, so a burst of activity is triaged once."""
    if not identifiers:
        return
    oldest = await db.scalar(select(func.min(WorkEvent.occurred_at)).where(WorkEvent.id.in_(identifiers)))
    await db.execute(
        update(WorkEvent)
        .where(
            WorkEvent.owner_id == owner,
            WorkEvent.triaged_at.is_(None),
            WorkEvent.id.in_(identifiers) | (WorkEvent.occurred_at <= (oldest or datetime.now(UTC))),
        )
        .values(triaged_at=datetime.now(UTC), triage_run_id=run_id)
    )


async def owners_due(db: AsyncSession, delay: timedelta) -> list[str]:
    """Owners with pending events whose newest event is older than the quiet delay (bursts settle first)."""
    newest = func.max(WorkEvent.created_at)
    rows = await db.execute(
        select(WorkEvent.owner_id)
        .where(WorkEvent.triaged_at.is_(None))
        .group_by(WorkEvent.owner_id)
        .having(newest <= datetime.now(UTC) - delay)
        .limit(50)
    )
    return [row[0] for row in rows]
