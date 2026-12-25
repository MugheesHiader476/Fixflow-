"""Owner-scoped agent work board: list and move items, run manager triage, start research on one item."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.session import get_session
from backend.schemas.agent import RunView
from backend.schemas.work import TriageRequest, WorkItemCreate, WorkItemDetail, WorkItemView, WorkTransition
from backend.services import agent, work_agents, work_board

router = APIRouter(prefix="/work-items")
Database = Annotated[AsyncSession, Depends(get_session)]


@router.get("", response_model=list[WorkItemView])
async def items(db: Database, include_closed: bool = False) -> list[WorkItemView]:
    return await work_board.list_items(db, include_closed=include_closed)


@router.get("/closed", response_model=list[WorkItemView])
async def closed_items(db: Database) -> list[WorkItemView]:
    return await work_board.list_items(db, include_closed=True, closed_only=True)


@router.post("", response_model=WorkItemDetail, status_code=201)
async def create(payload: WorkItemCreate, db: Database) -> WorkItemDetail:
    return await work_board.detail(db, await work_board.create_by_owner(db, payload))


@router.post("/triage", response_model=RunView, status_code=202)
async def triage(payload: TriageRequest, db: Database) -> RunView:
    return await agent.view(db, await work_agents.start_triage(db, payload.focus))


@router.get("/{identifier}", response_model=WorkItemDetail)
async def item(identifier: UUID, db: Database) -> WorkItemDetail:
    return await work_board.detail(db, await work_board.owned_item(db, identifier))


@router.post("/{identifier}/transition", response_model=WorkItemDetail)
async def transition(identifier: UUID, payload: WorkTransition, db: Database) -> WorkItemDetail:
    item = await work_board.owned_item(db, identifier, lock=True)
    return await work_board.detail(db, await work_board.transition(db, item, payload.to, payload.note))


@router.post("/{identifier}/research", response_model=WorkItemDetail, status_code=202)
async def research(identifier: UUID, db: Database) -> WorkItemDetail:
    item, _ = await work_agents.start_research(db, identifier)
    return await work_board.detail(db, item)
