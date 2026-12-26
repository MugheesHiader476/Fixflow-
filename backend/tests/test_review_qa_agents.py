"""Phase 4 of the agent team: a reviewer and a QA engineer check a passing change and report to the owner.

They read the change itself (never the developer's reasoning), cannot edit code, and only record reports.
"""

import json
from uuid import UUID

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from backend.connectors.core import records
from backend.db.models import AgentAction, CodeChange, WorkItem
from backend.db.session import get_session_factory
from backend.schemas.sandbox import SubmitQaReport, SubmitReview
from backend.services import work_agents
from backend.tests.test_agent import World, world
from backend.tests.test_connectors import config, connector_environment
from backend.tests.test_sandbox_agents import accepted_item, drive, sandbox_on

__all__ = ["config", "connector_environment", "sandbox_on", "world"]
pytestmark = pytest.mark.anyio


def outputs(world: World, call: int) -> list[str]:
    return [
        str(entry["output"])
        for entry in records(world.model_calls[call]["input"])
        if entry.get("type") == "function_call_output"
    ]


async def built_item(client: httpx.AsyncClient, world: World, claims: list[dict[str, object]]) -> str:
    github = str(world.accounts["github"])
    commands = {"test_command": "pytest -q", "qa_command": "npx playwright test"}
    assert (await client.post(f"/api/work-items/repos/{github}/123", json=commands)).json()["qa_command"] == (
        "npx playwright test"
    )
    identifier = await accepted_item(client, "Fix rounding in payment totals")
    async with get_session_factory().begin() as db:
        await db.execute(
            update(WorkItem)
            .where(WorkItem.id == UUID(identifier))
            .values(acceptance_criteria=["Totals round to cents"])
        )
    world.plan = [
        ("propose_patch", {"files": [{"path": "src/pay.py", "content": "round(x, 2)\n"}], "summary": "Round"}),
        ("run_tests", {}),
        ("finish", {"answer": "DEVELOPER-PRIVATE-REASONING", "claims": []}),
        ("propose_patch", {"files": [{"path": "tests/test_pay.py", "content": "assert True\n"}], "summary": "x"}),
        ("run_tests", {}),
        ("finish", {"answer": "Added a test.", "claims": []}),
    ]
    started = await client.post(
        f"/api/work-items/{identifier}/build", json={"account_id": github, "resource_id": "123"}
    )
    assert await drive(client, UUID(started.json()["runs"][0]["id"]), ["passed"], claims) == "completed"
    assert await work_agents.hand_off_builds() == 1
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    tester = UUID(next(run["id"] for run in detail["runs"] if run["role"] == "tester"))
    assert await drive(client, tester, ["passed"], claims) == "completed"
    return identifier


async def test_reviewer_then_qa_report_on_the_change_without_editing_it(
    client: httpx.AsyncClient, sandbox_on: World
) -> None:
    world = sandbox_on
    claims: list[dict[str, object]] = []
    identifier = await built_item(client, world, claims)
    assert (await client.get(f"/api/work-items/{identifier}")).json()["status"] == "in_review"

    reviewer_call = len(world.model_calls)
    world.plan = [
        *world.plan,
        ("read_change", {}),
        (
            "submit_review",
            {
                "verdict": "request_changes",
                "summary": "Rounding is right but negative totals are untested.",
                "findings": [{"path": "tests/test_pay.py", "severity": "major", "comment": "Add a negative case"}],
            },
        ),
        ("finish", {"answer": "Requested one more test.", "claims": []}),
    ]
    assert await work_agents.hand_off_checks() == 1  # Automatic after a passing tester run.
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    reviewer = UUID(next(run["id"] for run in detail["runs"] if run["role"] == "reviewer"))
    assert await drive(client, reviewer, [], claims) == "completed"
    offered = {str(tool["name"]) for tool in records(world.model_calls[reviewer_call]["tools"])}
    assert {"read_change", "submit_review", "read_resource"} <= offered
    assert not offered & {"propose_patch", "run_tests", "run_qa", "submit_qa_report", "draft_github_comment"}
    change_read = json.loads(outputs(world, reviewer_call + 1)[-1])
    assert change_read["work_item"]["acceptance_criteria"] == ["Totals round to cents"]
    assert [entry["path"] for entry in change_read["files"]] == ["src/pay.py", "tests/test_pay.py"]
    assert "round(x, 2)" in change_read["files"][0]["untrusted_content"]
    briefing = str(world.model_calls[reviewer_call]["input"])
    assert "DEVELOPER-PRIVATE-REASONING" not in briefing + json.dumps(change_read)  # No self-review context.

    qa_call = len(world.model_calls)
    world.plan = [
        *world.plan,
        ("read_change", {}),
        ("run_qa", {"reason": "Check totals in the browser"}),
        (
            "submit_qa_report",
            {
                "verdict": "fail",
                "summary": "The end-to-end suite failed on the totals page.",
                "criteria": [{"criterion": "Totals round to cents", "status": "not_met", "evidence": "e2e failed"}],
            },
        ),
        ("finish", {"answer": "One criterion is not met.", "claims": []}),
    ]
    assert await work_agents.hand_off_checks() == 1  # QA follows the reviewer.
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    qa = UUID(next(run["id"] for run in detail["runs"] if run["role"] == "qa"))
    assert await drive(client, qa, ["failed"], claims) == "completed"
    offered = {str(tool["name"]) for tool in records(world.model_calls[qa_call]["tools"])}
    assert {"read_change", "run_qa", "submit_qa_report"} <= offered and not offered & {"propose_patch", "run_tests"}
    assert claims[-1]["test_command"] == "npx playwright test"  # The owner's QA command, not the unit tests.
    assert "untrusted_output" in outputs(world, qa_call + 2)[-1]

    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    assert detail["status"] == "in_review"
    assert detail["change"]["status"] == "passed"  # A QA run never changes the test verdict.
    assert detail["change"]["last_test"]["output"] == "tests passed"
    checks = {check["kind"]: check for check in detail["change"]["checks"]}
    assert checks["review"]["verdict"] == "request_changes" and checks["review"]["findings"][0]["severity"] == "major"
    assert checks["qa"]["verdict"] == "fail" and not checks["qa"]["stale"]
    assert {"review", "qa"} <= {event["event"] for event in detail["events"]}
    assert await work_agents.hand_off_checks() == 0

    prepared = await client.post(f"/api/work-items/{identifier}/pull-request")
    body = next(a for a in prepared.json()["actions"] if a["kind"] == "github_pull_request")["payload"]["body"]
    assert "Review: request changes." in body and "QA: fail." in body

    async with get_session_factory().begin() as db:
        await db.execute(update(CodeChange).values(files_hash="e" * 64))
        await db.execute(update(AgentAction).values(status="blocked"))
    stale = (await client.get(f"/api/work-items/{identifier}")).json()["change"]["checks"]
    assert all(check["stale"] for check in stale)


async def test_owner_reruns_checks_within_limits(client: httpx.AsyncClient, sandbox_on: World) -> None:
    world = sandbox_on
    identifier = await built_item(client, world, [])
    started = await client.post(f"/api/work-items/{identifier}/checks")  # Before the automatic reviewer starts.
    assert started.status_code == 202, started.text
    assert (await client.post(f"/api/work-items/{identifier}/checks")).status_code == 409  # One at a time.
    assert (
        await client.post(
            f"/api/work-items/{identifier}/build",
            json={"account_id": str(world.accounts["github"]), "resource_id": "123"},
        )
    ).status_code == 409  # No rebuild while a check runs.
    other = await accepted_item(client, "No change yet")
    assert (await client.post(f"/api/work-items/{other}/checks")).status_code == 409
    foreign = await client.post(f"/api/work-items/{identifier}/checks", headers={"X-FixFlow-User-Id": "user_other"})
    assert foreign.status_code == 404
    async with get_session_factory()() as db:
        assert await db.scalar(select(CodeChange.status)) == "passed"


async def test_qa_without_a_qa_command_reports_criteria_as_unverified(
    client: httpx.AsyncClient, sandbox_on: World
) -> None:
    world = sandbox_on
    identifier = await built_item(client, world, [])
    github = str(world.accounts["github"])
    await client.post(f"/api/work-items/repos/{github}/123", json={"test_command": "pytest -q"})
    world.plan = [
        *world.plan,
        ("read_change", {}),
        ("submit_review", {"verdict": "approve", "summary": "Looks right."}),
        ("finish", {"answer": "Approved.", "claims": []}),
        ("run_qa", {}),
        (
            "submit_qa_report",
            {
                "verdict": "fail",
                "summary": "No QA command; could not check in a browser.",
                "criteria": [{"criterion": "Totals round to cents", "status": "unverified"}],
            },
        ),
        ("finish", {"answer": "Unverified.", "claims": []}),
    ]
    for _ in range(2):
        assert await work_agents.hand_off_checks() == 1
        detail = (await client.get(f"/api/work-items/{identifier}")).json()
        latest = detail["runs"][0]
        assert await drive(client, UUID(latest["id"]), [], []) == "completed"
    refused = outputs(world, len(world.model_calls) - 2)[-1]
    assert "has not set a QA command" in refused
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    checks = {check["kind"]: check["verdict"] for check in detail["change"]["checks"]}
    assert checks == {"review": "approve", "qa": "fail"}


def test_reports_cannot_overstate_their_verdict() -> None:
    with pytest.raises(ValidationError):
        SubmitReview.model_validate(
            {"verdict": "approve", "summary": "ok", "findings": [{"severity": "blocker", "comment": "Leaks a key"}]}
        )
    with pytest.raises(ValidationError):
        SubmitQaReport.model_validate(
            {"verdict": "pass", "summary": "ok", "criteria": [{"criterion": "Works", "status": "unverified"}]}
        )
    assert SubmitReview.model_validate(
        {"verdict": "approve", "summary": "ok", "findings": [{"severity": "minor", "comment": "Naming"}]}
    )
