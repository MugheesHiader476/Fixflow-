"""Step traces of agent runs, the token budgets built on them, and the optional OTLP export.

Grok and native providers are mocked by the `world` fixture from test_agent; the database is real PostgreSQL.
"""

import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from backend.config import get_settings
from backend.db.models import AgentRun, AgentStep
from backend.db.session import get_session_factory
from backend.services import agent_trace
from backend.services.agent import process_step
from backend.tests.test_agent import SRS, World, complete, finish_with, world
from backend.tests.test_connectors import config, connector_environment

__all__ = ["config", "connector_environment", "world"]
pytestmark = pytest.mark.anyio
FOREIGN = {"X-FixFlow-User-Id": "user_other"}


async def research(client: httpx.AsyncClient, world: World, title: str) -> tuple[str, UUID]:
    item = (await client.post("/api/work-items", json={"title": title, "kind": "question"})).json()
    world.plan = [
        ("read_resource", {"account_id": str(world.accounts["google_drive"]), "resource_id": "file:srs"}),
        ("finish", finish_with(SRS)),
    ]
    started = await client.post(f"/api/work-items/{item['id']}/research")
    assert started.status_code == 202, started.text
    return item["id"], UUID(started.json()["runs"][0]["id"])


async def test_every_model_and_tool_step_is_traced_without_content(client: httpx.AsyncClient, world: World) -> None:
    item, run_id = await research(client, world, "Trace the payments SRS")
    assert (await complete(client, run_id)).status == "completed"

    response = await client.get(f"/api/work-items/{item}/trace")
    assert response.status_code == 200, response.text
    trace = response.json()
    kinds = [(step["kind"], step["name"], step["outcome"]) for step in trace["steps"]]
    assert kinds == [
        ("model", "chat", "ok"),
        ("tool", "read_resource", "ok"),
        ("model", "chat", "ok"),
        ("tool", "finish", "answered"),
    ]
    assert {step["role"] for step in trace["steps"]} == {"researcher"}
    assert {step["run_id"] for step in trace["steps"]} == {str(run_id)}
    assert trace["total_tokens"] == 2 * (100 + 30)
    assert trace["token_budget"] == get_settings().work_board.item_token_budget
    # Names and outcomes only: no source text, prompts or tool arguments in a trace.
    assert SRS not in response.text and "file:srs" not in response.text
    assert (await client.get(f"/api/work-items/{item}/trace", headers=FOREIGN)).status_code == 404


async def test_spent_item_budget_blocks_the_item_before_another_model_call(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORK_BOARD__ITEM_TOKEN_BUDGET", "100")
    get_settings.cache_clear()
    item, run_id = await research(client, world, "Budgeted research")
    result = await complete(client, run_id)
    # The first model call spends 130 tokens of the 100-token budget, so the second model call never happens.
    assert result.status == "failed" and "Token budget" in (result.error or "")
    assert len(world.model_calls) == 1
    detail = (await client.get(f"/api/work-items/{item}")).json()
    assert detail["status"] == "blocked"


async def test_spent_daily_budget_pauses_board_runs_instead_of_failing(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORK_BOARD__OWNER_DAILY_TOKENS", "100")
    get_settings.cache_clear()
    item, run_id = await research(client, world, "Paused research")
    for _ in range(4):
        await process_step(run_id)
    async with get_session_factory()() as db:
        run = await db.get(AgentRun, run_id)
        assert run is not None and run.status == "queued" and "Daily token budget" in (run.error or "")
        assert len(world.model_calls) == 1
    detail = (await client.get(f"/api/work-items/{item}")).json()
    assert detail["status"] == "in_progress"


async def test_steps_export_as_one_otlp_trace_per_work_item(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    exported: list[dict[str, object]] = []

    async def capture(payload: dict[str, object]) -> None:
        exported.append(payload)

    monkeypatch.setenv("TRACING__OTLP_ENDPOINT", "http://collector.test:4318")
    get_settings.cache_clear()
    monkeypatch.setattr(agent_trace, "export", capture)
    item, run_id = await research(client, world, "Exported research")
    assert (await complete(client, run_id)).status == "completed"
    for task in list(agent_trace._exports):
        await task
    spans = [
        span
        for payload in exported
        for resource in payload["resourceSpans"]  # type: ignore[attr-defined]
        for scope in resource["scopeSpans"]
        for span in scope["spans"]
    ]
    assert len(spans) == 4
    assert {span["traceId"] for span in spans} == {UUID(item).hex}
    assert all(len(span["spanId"]) == 16 for span in spans)
    assert SRS not in json.dumps(exported)


async def test_export_posts_otlp_json_with_the_configured_header(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real(transport=transport, **kwargs))
    monkeypatch.setenv("TRACING__OTLP_ENDPOINT", "https://langfuse.test/api/public/otel/")
    monkeypatch.setenv("TRACING__OTLP_HEADER", "Authorization=Basic dGVzdA==")
    get_settings.cache_clear()
    await agent_trace.export({"resourceSpans": []})
    assert str(seen[0].url) == "https://langfuse.test/api/public/otel/v1/traces"
    assert seen[0].headers["authorization"] == "Basic dGVzdA=="
    assert json.loads(seen[0].content) == {"resourceSpans": []}


@pytest.mark.parametrize("value", ["ftp://collector", "https://user:pw@collector", "https://collector/?q=1"])
def test_tracing_endpoint_must_be_a_plain_http_url(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRACING__OTLP_ENDPOINT", value)
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="OTLP_ENDPOINT"):
        get_settings()
    monkeypatch.delenv("TRACING__OTLP_ENDPOINT")
    get_settings.cache_clear()


async def test_steps_are_removed_with_their_run(client: httpx.AsyncClient, world: World) -> None:
    _item, run_id = await research(client, world, "Removed research")
    assert (await complete(client, run_id)).status == "completed"
    async with get_session_factory().begin() as db:
        run = await db.get(AgentRun, run_id)
        await db.delete(run)
    async with get_session_factory()() as db:
        assert list(await db.scalars(select(AgentStep).where(AgentStep.run_id == run_id))) == []
