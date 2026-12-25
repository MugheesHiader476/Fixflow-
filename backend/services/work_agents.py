"""Start board agents: manager triage (on demand or scheduled) and research on one owner-approved item."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from asyncpg import PostgresError
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.connectors.core import ConnectorError
from backend.db.models import AgentRun, WorkItem
from backend.db.session import get_session_factory
from backend.schemas.agent import RunRequest
from backend.services import agent, work_board
from backend.services.access import owner_id

logger = logging.getLogger(__name__)
TRIAGE_QUESTION = "Triage recent workspace activity into proposed work items for the owner's board."
ACTIVE_RUN = ("queued", "running")


async def start_triage(db: AsyncSession, focus: str | None = None) -> AgentRun:
    owner = owner_id(db)
    config = get_settings().work_board
    recent = await db.scalar(
        select(func.count())
        .select_from(AgentRun)
        .where(AgentRun.owner_id == owner, AgentRun.role == "pm", AgentRun.created_at >= work_board.day_start())
    )
    if (recent or 0) >= config.triage_runs_per_day:
        raise HTTPException(429, "Daily triage limit reached; try again later or raise the daily limit")
    running = await db.scalar(
        select(AgentRun.id).where(AgentRun.owner_id == owner, AgentRun.role == "pm", AgentRun.status.in_(ACTIVE_RUN))
    )
    if running is not None:
        raise HTTPException(409, "A triage run is already in progress")
    previous = await db.scalar(
        select(func.max(AgentRun.created_at)).where(
            AgentRun.owner_id == owner, AgentRun.role == "pm", AgentRun.status == "completed"
        )
    )
    now = datetime.now(UTC)
    since = max(previous or now - timedelta(days=7), now - timedelta(days=14))
    question = TRIAGE_QUESTION + (f" Focus: {focus}" if focus else "")
    briefing: dict[str, object] = {
        "today": now.date().isoformat(),
        "look_back_since": since.date().isoformat(),
        "proposal_limit": config.proposals_per_run,
    }
    return await agent.create(db, RunRequest(question=question), role="pm", briefing=briefing)


async def start_research(db: AsyncSession, identifier: UUID) -> tuple[WorkItem, AgentRun]:
    item = await work_board.owned_item(db, identifier, lock=True)
    if item.status != "ready":
        raise HTTPException(409, "Move the work item to ready before starting research")
    config = get_settings().work_board
    attempts = await db.scalar(
        select(func.count())
        .select_from(AgentRun)
        .where(AgentRun.work_item_id == item.id, AgentRun.owner_id == item.owner_id, AgentRun.role == "researcher")
    )
    if (attempts or 0) >= config.research_runs_per_item:
        raise HTTPException(429, "Research limit for this work item reached")
    # The status change commits together with the run admission inside `agent.create`, so a second click waits on
    # the row lock and then sees `in_progress`.
    await work_board.system_transition(db, item, "in_progress", "system", {}, None)
    briefing: dict[str, object] = {
        "work_item": {
            "id": str(item.id),
            "title": item.title,
            "kind": item.kind,
            "summary": item.summary,
            "acceptance_criteria": list(item.acceptance_criteria),
            "known_sources": [ref.get("title") for ref in item.source_refs][:8],
        }
    }
    run = await agent.create(
        db,
        RunRequest(question="Research this work item and report what the evidence shows: " + item.title),
        role="researcher",
        work_item_id=item.id,
        briefing=briefing,
    )
    item = await work_board.owned_item(db, identifier, lock=True)
    await work_board.log(db, item, "system", "assigned", {"role": "researcher"}, run.id)
    await db.commit()
    return item, run


async def scheduled_triage_owners(interval: timedelta) -> list[str]:
    """Owners who have used triage before, have no triage running and none within the interval."""
    async with get_session_factory()() as db:
        latest = func.max(AgentRun.created_at)
        rows = await db.execute(
            select(AgentRun.owner_id, latest)
            .where(AgentRun.role == "pm")
            .group_by(AgentRun.owner_id)
            .having(latest <= datetime.now(UTC) - interval)
            .limit(50)
        )
        return [row[0] for row in rows]


async def scheduler() -> None:
    while True:
        try:
            moved = await work_board.reconcile_stopped_runs()
            if moved:
                logger.info("Updated %s work items whose research run stopped", moved)
            minutes = get_settings().work_board.triage_interval_minutes
            if minutes:
                for owner in await scheduled_triage_owners(timedelta(minutes=minutes)):
                    async with get_session_factory()() as db:
                        db.info["owner_id"] = owner
                        try:
                            await start_triage(db)
                        except (HTTPException, ConnectorError) as error:
                            await db.rollback()
                            logger.info("Scheduled triage skipped (%s)", type(error).__name__)
        except asyncio.CancelledError:
            raise
        except (SQLAlchemyError, PostgresError, OSError, ValueError) as error:
            logger.error("Work board scheduler failed (%s)", type(error).__name__)
        await asyncio.sleep(60)
