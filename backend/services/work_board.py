"""Work board data rules: who may move an item where, board tools for role agents, and run outcome hooks.

Owners move items between states; agents only propose items (always `proposed`) and report results. Nothing in
this module reaches a provider. Agent runs are started from `backend/services/work_agents.py`.
"""

import hashlib
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.connectors.core import ConnectorError, string
from backend.db.models import AgentRun, ChangeCheck, CodeChange, ConnectorAccount, WorkItem, WorkItemEvent
from backend.db.session import get_session_factory
from backend.schemas.agent import Finish
from backend.schemas.work import (
    CLOSED_STATUSES,
    ListWorkItems,
    ProposeWorkItem,
    SourceRef,
    WorkItemCreate,
    WorkItemDetail,
    WorkItemView,
    WorkLogView,
    WorkRunView,
)
from backend.services.access import owner_id
from backend.services.workspace_tools import ACTIVE, Context

# Transitions the owner may make. Agents never change an item's status except through the run hooks below.
OWNER_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"ready", "rejected"}),
    "ready": frozenset({"rejected", "done"}),
    "in_progress": frozenset({"rejected"}),
    "in_review": frozenset({"done", "ready", "rejected"}),
    "blocked": frozenset({"ready", "rejected"}),
    "done": frozenset({"ready"}),
    "rejected": frozenset({"proposed"}),
}
# Transitions made by the server when an agent run starts, finishes or stops.
SYSTEM_TRANSITIONS: dict[str, frozenset[str]] = {
    "ready": frozenset({"in_progress"}),
    "in_progress": frozenset({"in_review", "blocked"}),
    # Only an owner-started build re-enters work from review or blocked.
    "in_review": frozenset({"in_progress"}),
    "blocked": frozenset({"in_progress"}),
}
# Roles whose runs own an item's `in_progress` state.
WORKING_ROLES = ("researcher", "developer", "tester")
OPEN_TITLE = text("status NOT IN ('done','rejected')")
PUNCTUATION = re.compile(r"[\W_]+", re.UNICODE)


def title_key(title: str) -> str:
    """Case, accent, spacing and punctuation-insensitive identity of a title, for duplicate detection."""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().casefold()
    normalized = PUNCTUATION.sub(" ", folded).strip() or title.casefold().strip()
    return hashlib.sha256(normalized.encode()).hexdigest()


def day_start() -> datetime:
    return datetime.now(UTC) - timedelta(days=1)


async def log(
    db: AsyncSession,
    item: WorkItem,
    actor: str,
    event: str,
    details: dict[str, object] | None = None,
    run_id: UUID | None = None,
) -> None:
    db.add(
        WorkItemEvent(
            id=uuid4(),
            owner_id=item.owner_id,
            work_item_id=item.id,
            actor=actor,
            event=event,
            run_id=run_id,
            details=details or {},
        )
    )


async def owned_item(db: AsyncSession, identifier: UUID, *, lock: bool = False) -> WorkItem:
    query = select(WorkItem).where(WorkItem.id == identifier, WorkItem.owner_id == owner_id(db))
    item = await db.scalar(query.with_for_update() if lock else query)
    if item is None:
        raise HTTPException(404, "Work item not found")
    return item


async def create_by_owner(db: AsyncSession, payload: WorkItemCreate) -> WorkItem:
    """Owner-created items skip triage and start `ready`."""
    owner = owner_id(db)
    key = title_key(payload.title)
    identifier = await db.scalar(
        insert(WorkItem)
        .values(
            id=uuid4(),
            owner_id=owner,
            title=payload.title,
            title_key=key,
            kind=payload.kind,
            status="ready",
            priority=payload.priority,
            summary=payload.summary,
            acceptance_criteria=payload.acceptance_criteria,
            source_refs=[],
            created_by="user",
        )
        .on_conflict_do_nothing(index_elements=["owner_id", "title_key"], index_where=OPEN_TITLE)
        .returning(WorkItem.id)
    )
    if identifier is None:
        raise HTTPException(409, "An open work item with this title already exists")
    item = await owned_item(db, identifier)
    await log(db, item, "user", "created", {"status": "ready"})
    await db.commit()
    return item


async def transition(db: AsyncSession, item: WorkItem, to: str, note: str | None = None) -> WorkItem:
    """An owner-requested status change; the caller holds the item row lock."""
    if to == item.status:
        return item
    if to not in OWNER_TRANSITIONS.get(item.status, frozenset()):
        raise HTTPException(409, f"A work item cannot move from {item.status} to {to}")
    if to == "proposed" and item.created_by != "pm":
        raise HTTPException(409, "Only agent proposals can be reopened as proposed")
    if item.status in CLOSED_STATUSES:
        # Reopening re-enters the open-title uniqueness rule.
        clash = await db.scalar(
            select(WorkItem.id).where(
                WorkItem.owner_id == item.owner_id,
                WorkItem.title_key == item.title_key,
                WorkItem.id != item.id,
                WorkItem.status.not_in(CLOSED_STATUSES),
            )
        )
        if clash is not None:
            raise HTTPException(409, "Another open work item already has this title")
    previous, item.status = item.status, to
    await log(db, item, "user", "transition", {"from": previous, "to": to, **({"note": note} if note else {})})
    await db.commit()
    await db.refresh(item)  # updated_at is set by the database
    return item


async def system_transition(
    db: AsyncSession, item: WorkItem, to: str, actor: str, details: dict[str, object], run_id: UUID | None
) -> bool:
    if to not in SYSTEM_TRANSITIONS.get(item.status, frozenset()):
        return False
    previous, item.status = item.status, to
    await log(db, item, actor, "transition", {"from": previous, "to": to, **details}, run_id)
    return True


def item_view(item: WorkItem, active_accounts: set[str]) -> WorkItemView:
    # Evidence from a connection that was since disconnected is hidden, like private run results.
    refs = [
        SourceRef.model_validate(ref)
        for ref in item.source_refs
        if not ref.get("account_id") or string(ref["account_id"]) in active_accounts
    ]
    return WorkItemView(
        id=item.id,
        title=item.title,
        kind=item.kind,
        status=item.status,
        priority=item.priority,
        summary=item.summary,
        acceptance_criteria=list(item.acceptance_criteria),
        source_refs=refs,
        created_by=item.created_by,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


async def active_account_ids(db: AsyncSession, owner: str) -> set[str]:
    return {
        str(identifier)
        for identifier in await db.scalars(
            select(ConnectorAccount.id).where(ConnectorAccount.owner_id == owner, ConnectorAccount.status.in_(ACTIVE))
        )
    }


async def list_items(db: AsyncSession, *, include_closed: bool, closed_only: bool = False) -> list[WorkItemView]:
    owner = owner_id(db)
    query = select(WorkItem).where(WorkItem.owner_id == owner)
    if closed_only:
        query = query.where(WorkItem.status.in_(CLOSED_STATUSES)).order_by(WorkItem.updated_at.desc()).limit(50)
    else:
        if not include_closed:
            query = query.where(WorkItem.status.not_in(CLOSED_STATUSES))
        query = query.order_by(WorkItem.priority, WorkItem.created_at.desc()).limit(200)
    items = list(await db.scalars(query))
    accounts = await active_account_ids(db, owner)
    return [item_view(item, accounts) for item in items]


async def detail(db: AsyncSession, item: WorkItem) -> WorkItemDetail:
    events = list(
        await db.scalars(
            select(WorkItemEvent)
            .where(WorkItemEvent.work_item_id == item.id, WorkItemEvent.owner_id == item.owner_id)
            .order_by(WorkItemEvent.created_at, WorkItemEvent.id)
        )
    )
    runs = list(
        await db.scalars(
            select(AgentRun)
            .where(AgentRun.work_item_id == item.id, AgentRun.owner_id == item.owner_id)
            .order_by(AgentRun.created_at.desc())
            .limit(10)
        )
    )
    base = item_view(item, await active_account_ids(db, item.owner_id))
    return WorkItemDetail(
        **base.model_dump(),
        events=[
            WorkLogView(
                id=event.id,
                actor=event.actor,
                event=event.event,
                run_id=event.run_id,
                details=event.details,
                created_at=event.created_at,
            )
            for event in events
        ],
        runs=[
            WorkRunView(id=run.id, role=run.role, status=run.status, error=run.error, created_at=run.created_at)
            for run in runs
        ],
    )


async def research_findings(db: AsyncSession, item: WorkItem) -> list[dict[str, object]]:
    events = await db.scalars(
        select(WorkItemEvent)
        .where(
            WorkItemEvent.work_item_id == item.id,
            WorkItemEvent.owner_id == item.owner_id,
            WorkItemEvent.event == "research",
        )
        .order_by(WorkItemEvent.created_at)
    )
    return [event.details for event in events]


# Board tools for role agents. They run inside `dispatch`, after the role allowlist check.


def source_ref(identifier: str, title: str, reference: dict[str, object]) -> dict[str, object]:
    provider, account = reference.get("provider"), reference.get("account_id")
    return SourceRef(
        evidence_id=identifier,
        title=title[:200],
        provider=string(provider) if provider else None,
        account_id=string(account) if account else None,
    ).model_dump(mode="json")


async def list_for_agent(ctx: Context, args: ListWorkItems) -> dict[str, object]:
    async with get_session_factory()() as db:
        query = select(WorkItem).where(WorkItem.owner_id == ctx.owner)
        if args.include_closed:
            recent = WorkItem.updated_at >= datetime.now(UTC) - timedelta(days=30)
            query = query.where(WorkItem.status.not_in(CLOSED_STATUSES) | recent)
        else:
            query = query.where(WorkItem.status.not_in(CLOSED_STATUSES))
        items = list(await db.scalars(query.order_by(WorkItem.priority, WorkItem.created_at.desc()).limit(30)))
    return {
        "work_items": [
            {
                "id": str(item.id),
                "title": item.title,
                "kind": item.kind,
                "status": item.status,
                "priority": item.priority,
            }
            for item in items
        ]
    }


async def propose(ctx: Context, args: ProposeWorkItem) -> dict[str, object]:
    if ctx.role != "pm":
        raise ConnectorError("unsupported", "Only the manager role can propose work items")
    known = {material.id: material for material in ctx.materials}
    if not set(args.evidence_ids) <= set(known):
        raise ConnectorError("invalid_query", "Cite only evidence IDs returned earlier in this workflow")
    config = get_settings().work_board
    refs = [
        source_ref(identifier, known[identifier].title, known[identifier].reference)
        for identifier in dict.fromkeys(args.evidence_ids)
    ]
    async with get_session_factory().begin() as db:
        # Serialize proposals per owner so budgets and duplicate checks cannot race.
        key = int.from_bytes(hashlib.sha256(("work-board:" + ctx.owner).encode()).digest()[:8], "big", signed=True)
        await db.execute(select(func.pg_advisory_xact_lock(key)))
        by_run = await db.scalar(
            select(func.count()).select_from(WorkItem).where(WorkItem.created_by_run_id == ctx.run_id)
        )
        if (by_run or 0) >= config.proposals_per_run:
            raise ConnectorError(
                "budget_exhausted", "Proposal limit for this triage reached; finish and summarize the rest"
            )
        today = await db.scalar(
            select(func.count())
            .select_from(WorkItem)
            .where(WorkItem.owner_id == ctx.owner, WorkItem.created_by == "pm", WorkItem.created_at >= day_start())
        )
        if (today or 0) >= config.proposals_per_day:
            raise ConnectorError("budget_exhausted", "Daily proposal limit reached; finish and summarize the rest")
        identifier = await db.scalar(
            insert(WorkItem)
            .values(
                id=uuid4(),
                owner_id=ctx.owner,
                title=args.title,
                title_key=title_key(args.title),
                kind=args.kind,
                status="proposed",
                priority=args.priority,
                summary=args.summary,
                acceptance_criteria=args.acceptance_criteria,
                source_refs=refs,
                created_by="pm",
                created_by_run_id=ctx.run_id,
            )
            .on_conflict_do_nothing(index_elements=["owner_id", "title_key"], index_where=OPEN_TITLE)
            .returning(WorkItem.id)
        )
        if identifier is None:
            existing = await db.scalar(
                select(WorkItem).where(
                    WorkItem.owner_id == ctx.owner,
                    WorkItem.title_key == title_key(args.title),
                    WorkItem.status.not_in(CLOSED_STATUSES),
                )
            )
            return {
                "duplicate": True,
                "work_item_id": str(existing.id) if existing else None,
                "status": existing.status if existing else None,
                "message": "An open item with this title is already on the board; do not propose it again.",
            }
        item = await db.get(WorkItem, identifier)
        if item is None:
            raise ConnectorError("unavailable", "The proposal could not be saved; try again")
        await log(db, item, "pm", "created", {"status": "proposed", "evidence": len(refs)}, ctx.run_id)
    return {"duplicate": False, "work_item_id": str(identifier), "status": "proposed"}


# Run outcome hooks, called inside the run's own transaction in `process_step`.


async def run_finished(db: AsyncSession, run: AgentRun) -> None:
    if run.role in {"reviewer", "qa"} and run.work_item_id is not None:
        await check_run_finished(db, run)
        return
    if run.role == "communicator" and run.work_item_id is not None:
        item = await db.scalar(
            select(WorkItem).where(WorkItem.id == run.work_item_id, WorkItem.owner_id == run.owner_id)
        )
        if item is not None:
            answer = Finish.model_validate(run.answer) if run.answer else None
            await log(db, item, "communicator", "drafts", {"answer": answer.answer[:2000] if answer else ""}, run.id)
        return
    if run.role not in WORKING_ROLES or run.work_item_id is None:
        return
    item = await db.scalar(
        select(WorkItem).where(WorkItem.id == run.work_item_id, WorkItem.owner_id == run.owner_id).with_for_update()
    )
    if item is None:
        return
    answer = Finish.model_validate(run.answer) if run.answer else None
    if run.role in {"developer", "tester"}:
        await code_run_finished(db, item, run, answer)
        return
    await log(
        db,
        item,
        "researcher",
        "research",
        {
            "answer": answer.answer[:2000] if answer else "",
            "claims": [
                {"text": claim.text[:500], "evidence_ids": [cite.evidence_id for cite in claim.citations]}
                for claim in (answer.claims if answer else [])
            ][:12],
            "limitations": [value[:300] for value in (answer.limitations if answer else [])][:5],
        },
        run.id,
    )
    await system_transition(db, item, "in_review", "researcher", {}, run.id)


async def check_run_finished(db: AsyncSession, run: AgentRun) -> None:
    """Reviewer and QA runs report on the item; they never change its status."""
    item = await db.scalar(select(WorkItem).where(WorkItem.id == run.work_item_id, WorkItem.owner_id == run.owner_id))
    if item is None:
        return
    check = await db.scalar(
        select(ChangeCheck).where(ChangeCheck.run_id == run.id).order_by(ChangeCheck.created_at.desc()).limit(1)
    )
    answer = Finish.model_validate(run.answer) if run.answer else None
    await log(
        db,
        item,
        run.role,
        "review" if run.role == "reviewer" else "qa",
        {
            "verdict": check.verdict if check is not None else "none",
            "summary": (check.summary if check is not None else answer.answer if answer else "")[:2000],
        },
        run.id,
    )


async def code_run_finished(db: AsyncSession, item: WorkItem, run: AgentRun, answer: Finish | None) -> None:
    """Developer done: tester takes over only if the change passed. Tester done: the owner reviews."""
    change = await db.scalar(
        select(CodeChange).where(CodeChange.work_item_id == item.id, CodeChange.owner_id == item.owner_id)
    )
    test = change.last_test if change is not None and change.last_test else {}
    passed = change is not None and change.status == "passed"
    await log(
        db,
        item,
        run.role,
        "build" if run.role == "developer" else "test",
        {
            "answer": answer.answer[:2000] if answer else "",
            "limitations": [value[:300] for value in (answer.limitations if answer else [])][:5],
            "change_status": change.status if change is not None else "none",
            "files": [string(entry.get("path")) for entry in change.files][:20] if change is not None else [],
            "test_status": test.get("status", "not_run"),
        },
        run.id,
    )
    if run.role == "tester":
        await system_transition(db, item, "in_review", "tester", {"tests_passed": passed}, run.id)
    elif not passed:
        await system_transition(
            db, item, "blocked", "system", {"reason": "The developer finished without a passing test run"}, run.id
        )


async def run_stopped(db: AsyncSession, run: AgentRun) -> None:
    if run.role in {"reviewer", "qa"} and run.work_item_id is not None:
        item = await db.scalar(
            select(WorkItem).where(WorkItem.id == run.work_item_id, WorkItem.owner_id == run.owner_id)
        )
        if item is not None:
            reason = (run.error or f"The {run.role} run stopped")[:300]
            await log(db, item, "system", "check_stopped", {"role": run.role, "reason": reason}, run.id)
        return
    if run.role not in WORKING_ROLES or run.work_item_id is None:
        return
    item = await db.scalar(
        select(WorkItem).where(WorkItem.id == run.work_item_id, WorkItem.owner_id == run.owner_id).with_for_update()
    )
    if item is not None:
        await system_transition(
            db, item, "blocked", "system", {"reason": (run.error or f"The {run.role} run stopped")[:300]}, run.id
        )


async def reconcile_stopped_runs() -> int:
    """Catch runs that stopped on a path without a hook (deadline, policy change, worker crash)."""
    moved = 0
    async with get_session_factory().begin() as db:
        rows = list(
            await db.execute(
                select(WorkItem, AgentRun)
                .join(AgentRun, AgentRun.work_item_id == WorkItem.id)
                .where(
                    WorkItem.status == "in_progress",
                    AgentRun.role.in_(WORKING_ROLES),
                    AgentRun.status.in_(("failed", "cancelled", "completed")),
                    # A developer that passed stays in progress until the scheduler starts the tester.
                    ~((AgentRun.role == "developer") & (AgentRun.status == "completed")),
                    AgentRun.created_at
                    == select(func.max(AgentRun.created_at))
                    .where(AgentRun.work_item_id == WorkItem.id)
                    .correlate(WorkItem)
                    .scalar_subquery(),
                )
                .with_for_update(of=WorkItem, skip_locked=True)
                .limit(50)
            )
        )
        for _item, run in rows:
            if run.status == "completed":
                await run_finished(db, run)
            else:
                await run_stopped(db, run)
            moved += 1
    return moved
