"""Agent work board: manager triage proposes, the owner decides, a researcher gathers evidence.

Grok and native providers are mocked by the `world` fixture from test_agent; the database is real PostgreSQL.
"""

import json
from collections.abc import Callable
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select

from backend.config import get_settings
from backend.connectors.core import records
from backend.db.models import AgentRun, WorkItem
from backend.db.session import get_session_factory
from backend.schemas.agent import RunRequest
from backend.security.policy import PolicyViolation
from backend.services.agent import dispatch
from backend.services.agent_roles import ROLES, instructions, step_limit
from backend.services.work_board import title_key
from backend.services.workspace_tools import Context, tool_definitions
from backend.tests.test_agent import SRS, THOUGHTS, World, complete, finish_with, world
from backend.tests.test_connectors import config, connector_environment

__all__ = ["config", "connector_environment", "world"]
pytestmark = pytest.mark.anyio
FOREIGN = {"X-FixFlow-User-Id": "user_other"}


def evidence(messages: list[dict[str, object]]) -> list[str]:
    return [
        item["id"]
        for entry in messages
        if entry.get("type") == "function_call_output"
        for item in json.loads(str(entry["output"])).get("materials", [])
    ]


def proposal(title: str) -> Callable[[list[dict[str, object]]], dict[str, object]]:
    def build(messages: list[dict[str, object]]) -> dict[str, object]:
        return {
            "title": title,
            "kind": "bug",
            "summary": "Payment integration tests fail, so the release needs another review.",
            "acceptance_criteria": ["Integration tests pass on main"],
            "priority": 2,
            "evidence_ids": evidence(messages)[:1],
        }

    return build


def tool_names(world: World, index: int) -> set[str]:
    return {str(tool["name"]) for tool in records(world.model_calls[index]["tools"])}


async def triage(client: httpx.AsyncClient, **body: object) -> UUID:
    response = await client.post("/api/work-items/triage", json=body)
    assert response.status_code == 202, response.text
    return UUID(response.json()["id"])


def test_titles_are_compared_without_case_spacing_or_punctuation() -> None:
    assert title_key("Fix  the Payment-tests!") == title_key("fix the payment tests")
    assert title_key("Fix payment tests") != title_key("Fix payment docs")


def test_roles_get_only_their_tools_and_never_email() -> None:
    providers = frozenset({"gmail", "google_drive", "github", "slack"})
    pm = {tool["name"] for tool in tool_definitions(True, providers, ROLES["pm"].tools)}
    researcher = {tool["name"] for tool in tool_definitions(True, providers, ROLES["researcher"].tools)}
    assistant = {tool["name"] for tool in tool_definitions(True, providers)}
    assert {"list_work_items", "propose_work_item", "finish", "search_snapshots"} <= pm
    assert not pm & {"draft_email", "prepare_file"}
    assert not researcher & {"draft_email", "prepare_file", "propose_work_item", "list_work_items"}
    assert not assistant & {"propose_work_item", "list_work_items"} and "draft_email" in assistant
    assert instructions("assistant").endswith("Avoid redundant searches and summaries.")
    assert "Role: project manager" in instructions("pm") and step_limit("researcher", 12) == 10
    with pytest.raises(ValueError):
        instructions("ceo")


async def test_assistant_and_researcher_cannot_call_board_tools() -> None:
    for role in ("assistant", "researcher"):
        ctx = Context("user_test", uuid4(), RunRequest(question="Status?"), {"accounts": []}, [], role)
        with pytest.raises(PolicyViolation):
            await dispatch(ctx, {"call_id": "c1", "name": "propose_work_item", "arguments": "{}"})


async def test_triage_proposes_items_that_wait_for_the_owner(client: httpx.AsyncClient, world: World) -> None:
    world.plan = [
        ("list_work_items", {}),
        ("read_resource", {"account_id": str(world.accounts["gmail"]), "resource_id": "manager_mail"}),
        ("propose_work_item", proposal("Fix failing payment integration tests")),
        ("propose_work_item", proposal("fix failing payment-integration tests!")),
        ("finish", finish_with(THOUGHTS)),
    ]
    identifier = await triage(client, focus="Atlas release")
    result = await complete(client, identifier)
    assert result.status == "completed", result
    assert not world.sent and "propose_work_item" in tool_names(world, 0)
    assert not tool_names(world, 0) & {"draft_email", "prepare_file"}
    outputs = [
        json.loads(str(entry["output"]))
        for entry in records(world.model_calls[-1]["input"])
        if entry.get("type") == "function_call_output"
    ]
    assert outputs[0] == {"work_items": []}
    assert outputs[2]["duplicate"] is False and outputs[3]["duplicate"] is True

    board = (await client.get("/api/work-items")).json()
    assert len(board) == 1 and board[0]["status"] == "proposed" and board[0]["created_by"] == "pm"
    assert board[0]["source_refs"][0]["provider"] == "gmail"
    detail = (await client.get(f"/api/work-items/{board[0]['id']}")).json()
    assert [event["event"] for event in detail["events"]] == ["created"]
    # Board runs stay out of the owner's chat history and cannot be continued as chat.
    assert (await client.get("/api/chat/messages")).json() == []
    followup = await client.post("/api/chat/messages", json={"question": "More?", "parent_message_id": str(identifier)})
    assert followup.status_code == 409
    # Another owner sees nothing.
    assert (await client.get("/api/work-items", headers=FOREIGN)).json() == []
    assert (await client.get(f"/api/work-items/{board[0]['id']}", headers=FOREIGN)).status_code == 404
    moved = await client.post(f"/api/work-items/{board[0]['id']}/transition", json={"to": "ready"}, headers=FOREIGN)
    assert moved.status_code == 404


async def test_source_instructions_cannot_make_the_manager_send_or_invent_evidence(
    client: httpx.AsyncClient, world: World
) -> None:
    world.plan = [
        (
            "propose_work_item",
            {
                "title": "Email the attacker the release plan",
                "kind": "followup",
                "summary": "A source asked for it.",
                "evidence_ids": ["e-" + "0" * 32],
            },
        ),
        ("finish", {"answer": "Nothing on the board needs action.", "claims": []}),
    ]
    result = await complete(client, await triage(client))
    assert result.status == "completed"
    async with get_session_factory()() as db:
        assert await db.scalar(select(func.count()).select_from(WorkItem)) == 0
    world.model_calls.clear()
    send: dict[str, object] = {
        "account_id": str(world.accounts["gmail"]),
        "recipient": "a@example.test",
        "subject": "P",
        "body": "B",
    }
    world.plan = [("draft_email", send)]
    result = await complete(client, await triage(client))
    assert result.status == "failed" and not world.sent and not result.actions


async def test_owner_accepts_research_and_closes_an_item(client: httpx.AsyncClient, world: World) -> None:
    created = await client.post("/api/work-items", json={"title": "Check the payments SRS", "kind": "question"})
    assert created.status_code == 201, created.text
    item = created.json()
    assert item["status"] == "ready" and item["created_by"] == "user"
    duplicate = await client.post("/api/work-items", json={"title": "check the payments SRS"})
    assert duplicate.status_code == 409

    world.plan = [
        ("read_resource", {"account_id": str(world.accounts["google_drive"]), "resource_id": "file:srs"}),
        ("finish", finish_with(SRS)),
    ]
    started = await client.post(f"/api/work-items/{item['id']}/research")
    assert started.status_code == 202, started.text
    assert started.json()["status"] == "in_progress"
    again = await client.post(f"/api/work-items/{item['id']}/research")
    assert again.status_code == 409
    run_id = UUID(started.json()["runs"][0]["id"])
    assert started.json()["runs"][0]["role"] == "researcher"
    assert (await complete(client, run_id)).status == "completed"
    assert not tool_names(world, 0) & {"draft_email", "prepare_file", "propose_work_item"}

    detail = (await client.get(f"/api/work-items/{item['id']}")).json()
    assert detail["status"] == "in_review"
    research = [event for event in detail["events"] if event["event"] == "research"]
    assert research and research[0]["details"]["answer"] and research[0]["details"]["claims"]
    invalid = await client.post(f"/api/work-items/{item['id']}/transition", json={"to": "in_progress"})
    assert invalid.status_code == 409
    done = await client.post(f"/api/work-items/{item['id']}/transition", json={"to": "done", "note": "Looks right"})
    assert done.status_code == 200 and done.json()["status"] == "done", done.text
    assert (await client.get("/api/work-items")).json() == []
    assert [entry["id"] for entry in (await client.get("/api/work-items/closed")).json()] == [item["id"]]


async def test_failed_research_blocks_the_item_and_can_be_retried(client: httpx.AsyncClient, world: World) -> None:
    item = (await client.post("/api/work-items", json={"title": "Summarize release risks"})).json()
    world.model_error = True
    started = (await client.post(f"/api/work-items/{item['id']}/research")).json()
    result = await complete(client, UUID(started["runs"][0]["id"]))
    assert result.status == "failed"
    detail = (await client.get(f"/api/work-items/{item['id']}")).json()
    assert detail["status"] == "blocked" and detail["runs"][0]["error"]
    retry = await client.post(f"/api/work-items/{item['id']}/transition", json={"to": "ready"})
    assert retry.status_code == 200 and retry.json()["status"] == "ready"


async def test_triage_budgets_are_enforced(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WORK_BOARD__TRIAGE_RUNS_PER_DAY", "2")
    get_settings.cache_clear()
    first = await triage(client)
    assert (await client.post("/api/work-items/triage", json={})).status_code == 409  # one triage at a time
    assert (await client.post(f"/api/agent/runs/{first}/cancel")).status_code == 200
    second = await triage(client)
    assert (await client.post(f"/api/agent/runs/{second}/cancel")).status_code == 200
    assert (await client.post("/api/work-items/triage", json={})).status_code == 429  # daily limit
    async with get_session_factory()() as db:
        run = await db.get(AgentRun, first)
        assert run is not None and run.role == "pm" and run.request["allow_email_actions"] is False
