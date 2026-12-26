"""Step-by-step traces of agent runs, token budgets built on them, and optional OpenTelemetry export.

Each model call or tool call of an agent run becomes one `agent_steps` row: role, step kind, tool name, outcome,
latency and tokens. Rows carry no prompts, tool arguments or results, so a trace can be shown on the board and
exported to a collector without moving workspace content. With `TRACING__OTLP_ENDPOINT` set, every step is also
sent as an OTLP span; the trace id is the work item id, so one item reads as one trace across all its roles.
Export is best effort: a slow or missing collector never delays or fails an agent run.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.db.models import AgentRun, AgentStep
from backend.schemas.work import AgentStepView, WorkTraceView

logger = logging.getLogger(__name__)
MAX_PENDING_EXPORTS = 64
_exports: set[asyncio.Task[None]] = set()


# Input plus output tokens of the selected steps; steps with unknown counts add nothing.
SPENT = func.coalesce(
    func.sum(func.coalesce(AgentStep.input_tokens, 0) + func.coalesce(AgentStep.output_tokens, 0)), 0
)


def tokens(input_tokens: int | None, output_tokens: int | None) -> int:
    return (input_tokens or 0) + (output_tokens or 0)


def record(
    db: AsyncSession,
    run: AgentRun,
    *,
    kind: str,
    name: str,
    outcome: str,
    started: float,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> AgentStep:
    """Add one step row in the caller's transaction and schedule its span export."""
    ended = time.monotonic()
    step = AgentStep(
        id=uuid4(),
        owner_id=run.owner_id,
        run_id=run.id,
        work_item_id=run.work_item_id,
        role=run.role,
        kind=kind,
        name=name[:80],
        outcome=outcome[:40],
        latency_ms=max(0, round((ended - started) * 1000)),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        created_at=datetime.now(UTC),
    )
    db.add(step)
    schedule_export(step)
    return step


async def item_tokens(db: AsyncSession, owner: str, work_item_id: UUID) -> int:
    total = await db.scalar(
        select(SPENT)
        .where(AgentStep.owner_id == owner, AgentStep.work_item_id == work_item_id)
    )
    return int(total or 0)


async def board_tokens_since(db: AsyncSession, owner: str, since: datetime) -> int:
    """Tokens spent by board agents (every role but the owner's own chat) since a moment."""
    total = await db.scalar(
        select(SPENT)
        .where(AgentStep.owner_id == owner, AgentStep.role != "assistant", AgentStep.created_at >= since)
    )
    return int(total or 0)


async def budget_stop(db: AsyncSession, run: AgentRun) -> tuple[str, float] | None:
    """Before a board agent's next model call: (reason, seconds to wait) when a token budget is spent.

    A spent item budget stops the run (wait 0), which blocks the item with the reason. A spent daily owner budget
    pauses the run until the oldest counted step leaves the 24-hour window."""
    if run.role == "assistant":
        return None
    config = get_settings().work_board
    if config.item_token_budget and run.work_item_id is not None:
        spent = await item_tokens(db, run.owner_id, run.work_item_id)
        if spent >= config.item_token_budget:
            return (
                f"Token budget for this work item is used up ({spent:,} of {config.item_token_budget:,}); "
                "raise WORK_BOARD__ITEM_TOKEN_BUDGET to continue",
                0.0,
            )
    if config.owner_daily_tokens:
        since = datetime.now(UTC) - timedelta(days=1)
        if await board_tokens_since(db, run.owner_id, since) >= config.owner_daily_tokens:
            oldest = await db.scalar(
                select(func.min(AgentStep.created_at)).where(
                    AgentStep.owner_id == run.owner_id, AgentStep.role != "assistant", AgentStep.created_at >= since
                )
            )
            wait = ((oldest or datetime.now(UTC)) + timedelta(days=1) - datetime.now(UTC)).total_seconds()
            return ("Daily token budget for board agents is used up; the run resumes when it has room", max(60.0, wait))
    return None


def view(step: AgentStep) -> AgentStepView:
    return AgentStepView.model_validate(
        {
            "id": step.id,
            "run_id": step.run_id,
            "role": step.role,
            "kind": step.kind,
            "name": step.name,
            "outcome": step.outcome,
            "latency_ms": step.latency_ms,
            "input_tokens": step.input_tokens,
            "output_tokens": step.output_tokens,
            "created_at": step.created_at,
        }
    )


async def item_trace(db: AsyncSession, owner: str, work_item_id: UUID, *, limit: int = 500) -> WorkTraceView:
    rows = list(
        await db.scalars(
            select(AgentStep)
            .where(AgentStep.owner_id == owner, AgentStep.work_item_id == work_item_id)
            .order_by(AgentStep.created_at, AgentStep.id)
            .limit(limit)
        )
    )
    config = get_settings().work_board
    return WorkTraceView(
        work_item_id=work_item_id,
        steps=[view(step) for step in rows],
        total_tokens=sum(tokens(step.input_tokens, step.output_tokens) for step in rows),
        total_latency_ms=sum(step.latency_ms for step in rows),
        token_budget=config.item_token_budget or None,
        truncated=len(rows) == limit,
    )


# OpenTelemetry export


def _attribute(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    return {"key": key, "value": {"stringValue": str(value)}}


def span(step: AgentStep, service: str) -> dict[str, object]:
    """One OTLP/JSON resource span. Trace id: the work item (or the run when the step has no item)."""
    end = int((step.created_at or datetime.now(UTC)).timestamp() * 1_000_000_000)
    start = end - step.latency_ms * 1_000_000
    attributes = [
        _attribute("fixflow.run_id", step.run_id),
        _attribute("fixflow.role", step.role),
        _attribute("fixflow.step.kind", step.kind),
        _attribute("fixflow.step.outcome", step.outcome),
        _attribute("gen_ai.system", "openai_compatible"),
    ]
    if step.work_item_id is not None:
        attributes.append(_attribute("fixflow.work_item_id", step.work_item_id))
    if step.input_tokens is not None:
        attributes.append(_attribute("gen_ai.usage.input_tokens", step.input_tokens))
    if step.output_tokens is not None:
        attributes.append(_attribute("gen_ai.usage.output_tokens", step.output_tokens))
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [_attribute("service.name", service)]},
                "scopeSpans": [
                    {
                        "scope": {"name": "fixflow.agents"},
                        "spans": [
                            {
                                "traceId": (step.work_item_id or step.run_id).hex,
                                "spanId": step.id.hex[:16],
                                "name": f"{step.role} {step.kind} {step.name}",
                                "kind": 1,
                                "startTimeUnixNano": str(start),
                                "endTimeUnixNano": str(end),
                                "attributes": attributes,
                                "status": {"code": 1 if step.outcome in {"ok", "answered"} else 2},
                            }
                        ],
                    }
                ],
            }
        ]
    }


async def export(payload: dict[str, object]) -> None:
    config = get_settings().tracing
    headers = {"Content-Type": "application/json"}
    if config.otlp_header is not None:
        name, _, value = config.otlp_header.get_secret_value().partition("=")
        headers[name.strip()] = value.strip()
    try:
        async with httpx.AsyncClient(timeout=config.timeout_seconds, follow_redirects=False) as client:
            response = await client.post(config.otlp_endpoint + "/v1/traces", json=payload, headers=headers)
            if response.status_code >= 400:
                logger.warning("Trace export rejected (HTTP %s)", response.status_code)
    except httpx.HTTPError as error:
        logger.warning("Trace export failed (%s)", type(error).__name__)


def schedule_export(step: AgentStep) -> None:
    config = get_settings().tracing
    if not config.otlp_endpoint:
        return
    if len(_exports) >= MAX_PENDING_EXPORTS:
        logger.warning("Trace export queue is full; dropping a span")
        return
    try:
        task = asyncio.get_running_loop().create_task(export(span(step, config.service_name)))
    except RuntimeError:
        return
    _exports.add(task)
    task.add_done_callback(_exports.discard)
