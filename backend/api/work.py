"""Owner-scoped agent work board: list and move items, run manager triage, start research on one item."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import AgentRun
from backend.db.session import get_session
from backend.schemas.agent import RunView
from backend.schemas.work import (
    DraftRequest,
    TriageRequest,
    WorkEventView,
    WorkItemCreate,
    WorkItemDetail,
    WorkItemView,
    WorkTransition,
)
from backend.services import agent, work_agents, work_board, work_events
from backend.services.access import owner_id

router = APIRouter(prefix="/work-items")
Database = Annotated[AsyncSession, Depends(get_session)]


async def with_actions(db: AsyncSession, item_detail: WorkItemDetail) -> WorkItemDetail:
    """Outbox drafts from this item's communicator runs, through the same access checks as chat results."""
    runs = await db.scalars(
        select(AgentRun)
        .where(
            AgentRun.work_item_id == item_detail.id,
            AgentRun.owner_id == owner_id(db),
            AgentRun.role == "communicator",
        )
        .order_by(AgentRun.created_at.desc())
        .limit(5)
    )
    actions = [action for run in list(runs) for action in (await agent.view(db, run)).actions]
    return item_detail.model_copy(update={"actions": actions})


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


@router.post("/triage", response_model=RunView, status_code=202)
async def triage(payload: TriageRequest, db: Database) -> RunView:
    return await agent.view(db, await work_agents.start_triage(db, payload.focus))


@router.get("/{identifier}", response_model=WorkItemDetail)
async def item(identifier: UUID, db: Database) -> WorkItemDetail:
    return await with_actions(db, await work_board.detail(db, await work_board.owned_item(db, identifier)))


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
