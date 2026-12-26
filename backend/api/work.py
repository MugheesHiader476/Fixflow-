"""Owner-scoped agent work board: items, triage, research, drafting, builds, sandbox repositories, pull requests."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import AgentRun, CodeChange
from backend.db.session import get_session
from backend.schemas.agent import ActionView, RunView
from backend.schemas.sandbox import BuildRequest, RepoSettings, SandboxRepoView
from backend.schemas.work import (
    DraftRequest,
    ReleaseRequest,
    TriageRequest,
    WorkEventView,
    WorkItemCreate,
    WorkItemDetail,
    WorkItemView,
    WorkTraceView,
    WorkTransition,
)
from backend.services import agent, agent_actions, agent_trace, sandbox, work_agents, work_board, work_events
from backend.services.access import owner_id

router = APIRouter(prefix="/work-items")
Database = Annotated[AsyncSession, Depends(get_session)]


async def with_actions(db: AsyncSession, item_detail: WorkItemDetail) -> WorkItemDetail:
    """Outbox drafts and the code change of this item, through the same access checks as chat results."""
    runs = await db.scalars(
        select(AgentRun)
        .where(
            AgentRun.work_item_id == item_detail.id,
            AgentRun.owner_id == owner_id(db),
            AgentRun.role.in_(("communicator", "developer", "tester", "reviewer", "qa")),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(8)
    )
    actions: list[ActionView] = [action for run in list(runs) for action in (await agent.view(db, run)).actions]
    change = await db.scalar(
        select(CodeChange).where(CodeChange.work_item_id == item_detail.id, CodeChange.owner_id == owner_id(db))
    )
    view = sandbox.change_view(change, await sandbox.latest_checks(db, change)) if change is not None else None
    return item_detail.model_copy(update={"actions": actions, "change": view})


@router.get("", response_model=list[WorkItemView])
async def items(db: Database, include_closed: bool = False) -> list[WorkItemView]:
    return await work_board.list_items(db, include_closed=include_closed)


@router.get("/closed", response_model=list[WorkItemView])
async def closed_items(db: Database) -> list[WorkItemView]:
    return await work_board.list_items(db, include_closed=True, closed_only=True)


@router.get("/events", response_model=list[WorkEventView])
async def events(db: Database) -> list[WorkEventView]:
    """New activity from connected apps that the next triage will look at."""
    return await work_events.pending(db, owner_id(db))


@router.post("", response_model=WorkItemDetail, status_code=201)
async def create(payload: WorkItemCreate, db: Database) -> WorkItemDetail:
    return await work_board.detail(db, await work_board.create_by_owner(db, payload))


@router.get("/repos", response_model=list[SandboxRepoView])
async def repos(db: Database) -> list[SandboxRepoView]:
    """Connected GitHub repositories and the owner's sandbox setup and test commands for each."""
    return await sandbox.list_repos(db)


@router.post("/repos/{account_id}/{resource_id}", response_model=SandboxRepoView)
async def save_repo(account_id: UUID, resource_id: str, payload: RepoSettings, db: Database) -> SandboxRepoView:
    return await sandbox.save_repo(db, account_id, resource_id, payload)


@router.get("/releases", response_model=list[RunView])
async def releases(db: Database) -> list[RunView]:
    """The owner's latest release-notes runs with their drafts."""
    return [await agent.view(db, run) for run in await work_agents.recent_releases(db)]


@router.post("/releases", response_model=RunView, status_code=202)
async def release(payload: ReleaseRequest, db: Database) -> RunView:
    return await agent.view(db, await work_agents.start_release(db, payload))


@router.post("/triage", response_model=RunView, status_code=202)
async def triage(payload: TriageRequest, db: Database) -> RunView:
    return await agent.view(db, await work_agents.start_triage(db, payload.focus))


@router.get("/{identifier}", response_model=WorkItemDetail)
async def item(identifier: UUID, db: Database) -> WorkItemDetail:
    return await with_actions(db, await work_board.detail(db, await work_board.owned_item(db, identifier)))


@router.get("/{identifier}/trace", response_model=WorkTraceView)
async def trace(identifier: UUID, db: Database) -> WorkTraceView:
    """Every model and tool step of every agent run on this item, oldest first: names, outcomes, time and tokens."""
    item = await work_board.owned_item(db, identifier)
    return await agent_trace.item_trace(db, owner_id(db), item.id)


@router.post("/{identifier}/transition", response_model=WorkItemDetail)
async def transition(identifier: UUID, payload: WorkTransition, db: Database) -> WorkItemDetail:
    item = await work_board.owned_item(db, identifier, lock=True)
    detail = await work_board.detail(db, await work_board.transition(db, item, payload.to, payload.note))
    return await with_actions(db, detail)


@router.post("/{identifier}/research", response_model=WorkItemDetail, status_code=202)
async def research(identifier: UUID, db: Database) -> WorkItemDetail:
    item, _ = await work_agents.start_research(db, identifier)
    return await work_board.detail(db, item)


@router.post("/{identifier}/draft", response_model=WorkItemDetail, status_code=202)
async def draft(identifier: UUID, payload: DraftRequest, db: Database) -> WorkItemDetail:
    item, _ = await work_agents.start_drafting(db, identifier, payload.note)
    return await with_actions(db, await work_board.detail(db, item))


@router.post("/{identifier}/build", response_model=WorkItemDetail, status_code=202)
async def build(identifier: UUID, payload: BuildRequest, db: Database) -> WorkItemDetail:
    item, _ = await work_agents.start_build(db, identifier, payload)
    return await with_actions(db, await work_board.detail(db, item))


@router.post("/{identifier}/pull-request", response_model=WorkItemDetail, status_code=201)
async def pull_request(identifier: UUID, db: Database) -> WorkItemDetail:
    """Draft a pull request for the item's passing change. Opening it still needs the owner's approval."""
    item = await work_board.owned_item(db, identifier, lock=True)
    await agent_actions.prepare_pull_request(db, item)
    return await with_actions(db, await work_board.detail(db, await work_board.owned_item(db, identifier)))


@router.post("/{identifier}/checks", response_model=WorkItemDetail, status_code=202)
async def checks(identifier: UUID, db: Database) -> WorkItemDetail:
    """Start a reviewer, then a QA engineer, on the item's change. They report; they never edit or approve."""
    item, _ = await work_agents.start_checks(db, identifier)
    return await with_actions(db, await work_board.detail(db, item))
