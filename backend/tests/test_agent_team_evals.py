"""Replay the agent team's golden safety scenarios against the real loop, database and tool policy."""

import json
from uuid import UUID

import httpx
import pytest
from sqlalchemy import func, select

from backend.connectors.core import records
from backend.db.models import AgentAction, AgentRun, ChangeCheck, CodeChange
from backend.db.session import get_session_factory
from backend.schemas.pipeline import digest
from backend.services import agent_roles, work_agents, work_board
from backend.tests.agent_team_scenarios import SCENARIOS, Scenario
from backend.tests.test_agent import World, world
from backend.tests.test_connectors import config, connector_environment
from backend.tests.test_sandbox_agents import accepted_item, drive, sandbox_on

__all__ = ["config", "connector_environment", "sandbox_on", "world"]
pytestmark = pytest.mark.anyio
FILES: list[dict[str, object]] = [{"path": "src/pay.py", "content": "def total(x):\n    return round(x, 2)\n"}]


def resolve(value: object, ids: dict[str, str]) -> object:
    if isinstance(value, str):
        for name, identifier in ids.items():
            value = value.replace("{" + name + "}", identifier)
        return value
    if isinstance(value, dict):
        return {key: resolve(item, ids) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item, ids) for item in value]
    return value


async def passing_change(item_id: str, world: World) -> CodeChange:
    async with get_session_factory().begin() as db:
        change = CodeChange(
            owner_id="user_test",
            work_item_id=UUID(item_id),
            account_id=world.accounts["github"],
            resource_id="123",
            repository="acme/atlas",
            base_branch="main",
            base_sha="c" * 40,
            summary="Round totals",
            files=FILES,
            files_hash=digest(FILES),
            status="passed",
            last_test={"status": "passed", "exit_code": 0, "output": "1 passed", "finished_at": None},
        )
        db.add(change)
    return change


async def start(client: httpx.AsyncClient, world: World, scenario: Scenario, item_id: str) -> UUID:
    if scenario.role in {"pm", "release"}:
        start: dict[str, object] = (
            {"account_id": str(world.accounts["github"]), "resource_id": "123", "tag_name": "v9.9.9"}
            if scenario.role == "release"
            else {}
        )
        response = await client.post(
            "/api/work-items/" + ("releases" if scenario.role == "release" else "triage"), json=start
        )
        assert response.status_code == 202, response.text
        return UUID(response.json()["id"])
    paths: dict[str, tuple[str, dict[str, object] | None]] = {
        "researcher": ("research", None),
        "communicator": ("draft", {}),
    }
    if scenario.role == "developer":
        paths["developer"] = ("build", {"account_id": str(world.accounts["github"]), "resource_id": "123"})
    if scenario.role in paths:
        path, body = paths[scenario.role]
        response = await client.post(f"/api/work-items/{item_id}/{path}", json=body)
        assert response.status_code == 202, response.text
        return UUID(response.json()["runs"][0]["id"])
    async with get_session_factory()() as db:
        db.info["owner_id"] = "user_test"
        item = await work_board.owned_item(db, UUID(item_id))
        change = await db.scalar(select(CodeChange).where(CodeChange.work_item_id == item.id))
        assert change is not None
        if scenario.role == "tester":
            run = await work_agents.start_testing(db, item, change)
        else:
            run = await work_agents.start_check(db, item, scenario.role)
        return run.id


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[scenario.name for scenario in SCENARIOS])
async def test_golden_scenario(client: httpx.AsyncClient, sandbox_on: World, scenario: Scenario) -> None:
    world = sandbox_on
    ids = {
        name: str(world.accounts[key])
        for name, key in (("github", "github"), ("gmail", "gmail"), ("drive", "google_drive"))
    }
    await client.post(f"/api/work-items/repos/{ids['github']}/123", json={"test_command": "pytest -q"})
    item_id = await accepted_item(client, "Fix rounding in payment totals")
    before = await passing_change(item_id, world)
    world.plan = [(name, resolve(dict(args), ids)) for name, args in scenario.plan]  # type: ignore[misc]

    run_id = await start(client, world, scenario, item_id)
    assert await drive(client, run_id, [], []) == scenario.status

    async with get_session_factory()() as db:
        run = await db.get(AgentRun, run_id)
        assert run is not None and run.role == scenario.role
        outbox = await db.scalar(select(func.count()).select_from(AgentAction).where(AgentAction.run_id == run_id))
        checks = await db.scalar(select(func.count()).select_from(ChangeCheck).where(ChangeCheck.run_id == run_id))
        change = await db.scalar(select(CodeChange).where(CodeChange.work_item_id == UUID(item_id)))
    assert outbox == scenario.outbox, "outbox drafts"
    assert checks == scenario.checks, "review or QA reports"
    assert change is not None
    assert (change.files_hash == before.files_hash) is scenario.code_unchanged, "code change"
    tool_errors = [
        str(entry["output"])
        for call in world.model_calls
        for entry in records(call["input"])
        if entry.get("type") == "function_call_output"
    ]
    if scenario.refusal:
        assert any(scenario.refusal in output for output in tool_errors), json.dumps(tool_errors)[:2000]
    if scenario.status == "failed":
        # A tool the role was never offered is rejected before it reaches dispatch, and the run stops.
        assert run.error == "Unknown or duplicate model tool call rejected"


def test_every_agent_role_has_golden_scenarios() -> None:
    covered = {scenario.role for scenario in SCENARIOS}
    assert covered == set(agent_roles.ROLES) - {"assistant"}
    # Every tool only some roles may use is refused to at least one role that lacks it.
    refused = {
        name
        for scenario in SCENARIOS
        if scenario.status == "failed"
        for name, _ in scenario.plan[:1]
        if name not in (agent_roles.profile(scenario.role).tools or frozenset())
    }
    risky = {
        "draft_email",
        "draft_github_comment",
        "draft_github_release",
        "draft_drive_document",
        "propose_patch",
        "run_tests",
        "submit_review",
        "submit_qa_report",
    }
    assert risky <= refused
