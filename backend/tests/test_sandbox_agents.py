"""Phase 3 of the agent team: developer and tester agents change code and run the owner's tests in the sandbox.

Grok and GitHub are mocked by the `world` fixture from test_agent; the database is real PostgreSQL. The sandbox
runner is played by the test through the same internal endpoints the runner container uses.
"""

import ast
import json
import subprocess  # nosec B404 - builds a local git repository for the runner test
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, update

from backend.config import get_settings
from backend.connectors.core import records
from backend.db.models import AgentRun, CodeChange, SandboxJob
from backend.db.session import get_session_factory
from backend.sandbox import runner
from backend.services import work_agents
from backend.services.agent import process_step
from backend.tests.test_agent import World, world
from backend.tests.test_connectors import config, connector_environment

__all__ = ["config", "connector_environment", "world"]
pytestmark = pytest.mark.anyio
RUNNER_TOKEN = "runner-token-for-tests-only-0123456789"
RUNNER = {"Authorization": "Bearer " + RUNNER_TOKEN}


@pytest.fixture
def sandbox_on(monkeypatch: pytest.MonkeyPatch, world: World) -> World:
    monkeypatch.setenv("SANDBOX__RUNNER_TOKEN", RUNNER_TOKEN)
    monkeypatch.setenv("CONNECTORS__GITHUB_WRITE_ENABLED", "true")
    get_settings.cache_clear()
    world.encrypted_reasoning = False  # Each run here starts its own model conversation.
    return world


async def play_runner(client: httpx.AsyncClient, outcome: str, claims: list[dict[str, object]]) -> None:
    claimed = await client.post("/internal/sandbox/jobs/claim", headers=RUNNER)
    assert claimed.status_code == 200, claimed.text
    job = claimed.json()
    claims.append(job)
    result = {"status": outcome, "exit_code": 0 if outcome == "passed" else 1, "output": f"tests {outcome}", "diff": ""}
    finished = await client.post(f"/internal/sandbox/jobs/{job['job_id']}/result", headers=RUNNER, json=result)
    assert finished.status_code == 204, finished.text


async def drive(
    client: httpx.AsyncClient, identifier: UUID, outcomes: list[str], claims: list[dict[str, object]]
) -> str:
    """Step a run; whenever it waits on a sandbox job, answer the job as the runner and wake the run."""
    for _ in range(60):
        await process_step(identifier)
        async with get_session_factory()() as db:
            run = await db.get(AgentRun, identifier)
            assert run is not None
            queued = await db.scalar(
                select(SandboxJob.id).where(SandboxJob.run_id == identifier, SandboxJob.status == "queued")
            )
        if run.status not in {"queued", "running"}:
            return run.status
        if queued is not None:
            await play_runner(client, outcomes.pop(0), claims)
        async with get_session_factory().begin() as db:
            await db.execute(
                update(AgentRun).where(AgentRun.id == identifier).values(next_attempt_at=datetime.now(UTC))
            )
    raise AssertionError("Run did not finish within bounded test steps")


async def accepted_item(client: httpx.AsyncClient, title: str) -> str:
    item = (await client.post("/api/work-items", json={"title": title, "kind": "bug"})).json()
    moved = await client.post(f"/api/work-items/{item['id']}/transition", json={"to": "ready"})
    assert moved.status_code == 200, moved.text
    return str(item["id"])


async def test_developer_then_tester_then_owner_opens_the_pull_request(
    client: httpx.AsyncClient, sandbox_on: World
) -> None:
    world = sandbox_on
    github = str(world.accounts["github"])
    tokens: list[dict[str, object]] = []
    git_calls: list[tuple[str, dict[str, object]]] = []
    provider = world.respond

    async def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.github.com" and request.method == "POST":
            if path.endswith("/access_tokens"):
                tokens.append(json.loads(request.content))
            elif path.startswith("/repos/acme/atlas/"):
                body = json.loads(request.content)
                git_calls.append((path.removeprefix("/repos/acme/atlas"), body))
                receipts = {"/git/blobs": "b1", "/git/trees": "t1", "/git/commits": "k1"}
                if path.endswith("/pulls"):
                    return httpx.Response(201, json={"number": 31})
                return httpx.Response(201, json={"sha": receipts.get(path.removeprefix("/repos/acme/atlas"), "r1")})
        return await provider(request)

    world.respond = respond  # type: ignore[method-assign]
    repos = (await client.get("/api/work-items/repos")).json()
    assert [(repo["resource_id"], repo["test_command"]) for repo in repos] == [("123", None)]
    saved = await client.post(f"/api/work-items/repos/{github}/123", json={"test_command": "pytest -q"})
    assert saved.status_code == 200 and saved.json()["test_command"] == "pytest -q"

    identifier = await accepted_item(client, "Fix rounding in payment totals")
    world.plan = [
        (
            "propose_patch",
            {
                "files": [{"path": "src/pay.py", "content": "def total(x):\n    return round(x, 2)\n"}],
                "summary": "Round",
            },
        ),
        ("run_tests", {"reason": "Check the rounding fix"}),
        ("finish", {"answer": "Rounded totals; tests pass.", "claims": []}),
    ]
    started = await client.post(
        f"/api/work-items/{identifier}/build", json={"account_id": github, "resource_id": "123"}
    )
    assert started.status_code == 202, started.text
    assert started.json()["status"] == "in_progress" and started.json()["change"]["status"] == "draft"
    developer = UUID(started.json()["runs"][0]["id"])
    claims: list[dict[str, object]] = []
    assert await drive(client, developer, ["passed"], claims) == "completed"
    offered = {str(tool["name"]) for tool in records(world.model_calls[0]["tools"])}
    assert {"propose_patch", "run_tests", "read_resource"} <= offered
    assert not offered & {"draft_email", "propose_work_item", "prepare_file", "draft_github_comment"}
    # The runner got the owner's command, the files and a read-only token; never a write permission.
    assert claims[0]["test_command"] == "pytest -q" and claims[0]["base_sha"] == "c" * 40
    assert claims[0]["token"] == "private-installation-token"
    assert claims[0]["clone_url"] == "https://github.com/acme/atlas.git"
    assert tokens[-1]["permissions"] == {"metadata": "read", "contents": "read"}
    waited = [entry for entry in records(world.model_calls[-1]["input"]) if entry.get("type") == "function_call_output"]
    assert "untrusted_output" in str(waited[-1]["output"])

    assert await work_agents.hand_off_builds() == 1
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    tester = UUID(next(run["id"] for run in detail["runs"] if run["role"] == "tester"))
    first_tester_call = len(world.model_calls)
    world.plan = [
        *world.plan[:first_tester_call],
        ("propose_patch", {"files": [{"path": "src/pay.py", "content": "pass\n"}], "summary": "Sneak"}),
        (
            "propose_patch",
            {
                "files": [{"path": "tests/test_pay.py", "content": "def test_total():\n    assert True\n"}],
                "summary": "x",
            },
        ),
        ("run_tests", {}),
        ("finish", {"answer": "Added a rounding test.", "claims": []}),
    ]
    assert await drive(client, tester, ["passed"], claims) == "completed"
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    assert detail["status"] == "in_review"
    refused = [
        entry
        for entry in records(world.model_calls[first_tester_call + 1]["input"])
        if entry.get("type") == "function_call_output"
    ]
    assert "only changes test files" in str(refused[-1]["output"])
    assert detail["change"]["files"] == ["src/pay.py", "tests/test_pay.py"]
    assert detail["change"]["summary"] == "Round" and detail["change"]["status"] == "passed"
    async with get_session_factory()() as db:
        change = await db.scalar(select(CodeChange))
        assert change is not None and "round(x, 2)" in str(change.files[0]["content"])  # The tester could not edit it.
    assert {"build", "test"} <= {event["event"] for event in detail["events"]}
    assert not git_calls  # Nothing was pushed before the owner's approval.

    prepared = await client.post(f"/api/work-items/{identifier}/pull-request")
    assert prepared.status_code == 201, prepared.text
    action = next(action for action in prepared.json()["actions"] if action["kind"] == "github_pull_request")
    assert action["status"] == "draft" and action["payload"]["base_branch"] == "main"
    again = await client.post(f"/api/work-items/{identifier}/pull-request")  # Same change: the same draft.
    assert [entry["id"] for entry in again.json()["actions"] if entry["kind"] == "github_pull_request"] == [
        action["id"]
    ]
    sent = await client.post(
        f"/api/agent/actions/{action['id']}/execute", json={"expected_hash": action["payload_hash"]}
    )
    assert sent.status_code == 200 and sent.json()["status"] == "sent", sent.text
    assert sent.json()["provider_message_id"] == "31"
    assert tokens[-1]["permissions"] == {
        "metadata": "read",
        "issues": "write",
        "pull_requests": "write",
        "contents": "write",
    }
    assert [path for path, _ in git_calls] == [
        "/git/blobs",
        "/git/blobs",
        "/git/trees",
        "/git/commits",
        "/git/refs",
        "/pulls",
    ]
    assert git_calls[3][1]["parents"] == ["c" * 40] and git_calls[5][1]["draft"] is True
    assert (await client.get(f"/api/work-items/{identifier}")).json()["change"]["status"] == "opened"


async def test_failing_tests_block_the_item_and_no_tester_starts(client: httpx.AsyncClient, sandbox_on: World) -> None:
    world = sandbox_on
    github = str(world.accounts["github"])
    await client.post(f"/api/work-items/repos/{github}/123", json={"setup_command": "true", "test_command": "pytest"})
    identifier = await accepted_item(client, "Fix the flaky retry test")
    world.plan = [
        ("propose_patch", {"files": [{"path": "src/retry.py", "content": "x = 1\n"}], "summary": "Retry"}),
        ("run_tests", {}),
        ("finish", {"answer": "Tests still fail.", "claims": []}),
    ]
    started = await client.post(
        f"/api/work-items/{identifier}/build", json={"account_id": github, "resource_id": "123"}
    )
    assert await drive(client, UUID(started.json()["runs"][0]["id"]), ["failed"], []) == "completed"
    detail = (await client.get(f"/api/work-items/{identifier}")).json()
    assert detail["status"] == "blocked" and detail["change"]["status"] == "failed"
    assert detail["change"]["last_test"]["output"] == "tests failed"
    assert await work_agents.hand_off_builds() == 0
    assert (await client.post(f"/api/work-items/{identifier}/pull-request")).status_code == 409


async def test_builds_need_the_sandbox_a_test_command_and_an_accepted_item(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = str(world.accounts["github"])
    identifier = await accepted_item(client, "Fix login redirect")
    body = {"account_id": github, "resource_id": "123"}
    assert (await client.post(f"/api/work-items/{identifier}/build", json=body)).status_code == 503
    assert (await client.post("/internal/sandbox/jobs/claim", headers=RUNNER)).status_code == 404

    monkeypatch.setenv("SANDBOX__RUNNER_TOKEN", RUNNER_TOKEN)
    get_settings.cache_clear()
    assert (await client.post(f"/api/work-items/{identifier}/build", json=body)).status_code == 409  # no command
    assert (await client.post(f"/api/work-items/repos/{github}/999", json={"test_command": "pytest"})).status_code in {
        403,
        404,
        409,
    }
    bad = await client.post(f"/api/work-items/repos/{github}/123", json={"test_command": "pytest\nrm -rf /"})
    assert bad.status_code == 422
    rejected = (await client.post("/api/work-items", json={"title": "Not wanted"})).json()
    await client.post(f"/api/work-items/{rejected['id']}/transition", json={"to": "rejected"})
    await client.post(f"/api/work-items/repos/{github}/123", json={"test_command": "pytest"})
    assert (await client.post(f"/api/work-items/{rejected['id']}/build", json=body)).status_code == 409
    foreign = await client.post(
        f"/api/work-items/{identifier}/build", json=body, headers={"X-FixFlow-User-Id": "user_other"}
    )
    assert foreign.status_code == 404

    assert (await client.post("/internal/sandbox/jobs/claim")).status_code == 401
    assert (
        await client.post("/internal/sandbox/jobs/claim", headers={"Authorization": "Bearer wrong"})
    ).status_code == 401
    assert (await client.post("/internal/sandbox/jobs/claim", headers=RUNNER)).status_code == 204


async def test_chat_and_other_roles_never_get_code_tools(client: httpx.AsyncClient, world: World) -> None:
    world.plan = [("propose_patch", {"files": [{"path": "a.py", "content": "x"}], "summary": "x"})]
    response = await client.post("/api/agent/runs", json={"question": "Change a.py in my repository."})
    assert response.status_code == 202
    identifier = UUID(response.json()["id"])
    for _ in range(10):
        await process_step(identifier)
    offered = {str(tool["name"]) for tool in records(world.model_calls[0]["tools"])}
    assert not offered & {"propose_patch", "run_tests"}
    async with get_session_factory()() as db:
        run = await db.get(AgentRun, identifier)
        assert run is not None and run.status == "failed"
        assert await db.scalar(select(CodeChange)) is None


# The runner container itself.


def git(*arguments: str, cwd: Path) -> str:
    return subprocess.run(  # nosec B603 B607 - test-only local repository
        ["git", *arguments], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "origin"
    repo.mkdir()
    git("init", "--quiet", "-b", "main", cwd=repo)
    (repo / "app.txt").write_text("one\n")
    git("add", "-A", cwd=repo)
    git("-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "--quiet", "-m", "base", cwd=repo)
    return repo, git("rev-parse", "HEAD", cwd=repo)


def job(origin: tuple[Path, str], command: str, **extra: object) -> dict[str, object]:
    return {
        "clone_url": origin[0].as_uri(),
        "token": "",
        "base_sha": origin[1],
        "files": [{"path": "app.txt", "content": "two\n"}, {"path": "tests/test_app.txt", "content": "ok\n"}],
        "setup_command": "",
        "test_command": command,
        "timeout_seconds": 30,
        "max_output_chars": 2000,
        **extra,
    }


def test_runner_applies_the_change_and_runs_the_owner_command(origin: tuple[Path, str]) -> None:
    result = runner.execute(job(origin, "grep -q two app.txt && test -f tests/test_app.txt && echo all good"), True)
    assert result["status"] == "passed" and result["exit_code"] == 0 and "all good" in result["output"]
    assert "+two" in result["diff"] and "tests/test_app.txt" in result["diff"]
    failed = runner.execute(job(origin, "grep -q three app.txt"), True)
    assert failed["status"] == "failed" and failed["exit_code"] == 1
    setup = runner.execute(job(origin, "true", setup_command="exit 3"), True)
    assert setup["status"] == "error" and setup["exit_code"] == 3


def test_runner_hides_secrets_and_stops_runaway_commands(
    origin: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RUNNER_TOKEN", RUNNER_TOKEN)
    monkeypatch.setenv("DATABASE_URL", "postgresql://secret")
    seen = runner.execute(job(origin, "env"), True)
    assert seen["status"] == "passed" and RUNNER_TOKEN not in seen["output"] and "DATABASE_URL" not in seen["output"]
    slow = runner.execute(job(origin, "sleep 30", timeout_seconds=1), True)
    assert slow["status"] == "timeout"
    escape = runner.execute(job(origin, "true", files=[{"path": "../outside.txt", "content": "x"}]), True)
    assert escape["status"] == "error" and not (origin[0].parent / "outside.txt").exists()
    hook = runner.execute(job(origin, "true", files=[{"path": ".git/hooks/post-checkout", "content": "x"}]), True)
    assert hook["status"] == "error"
    remote = runner.execute(job(origin, "true", clone_url="https://evil.example.test/repo.git"))
    assert remote["status"] == "error" and "GitHub" in remote["output"]
    local = runner.execute(job(origin, "true"))  # file:// only in tests
    assert local["status"] == "error"


def test_runner_uses_only_the_standard_library() -> None:
    tree = ast.parse(Path(runner.__file__).read_text())
    modules = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    } | {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    assert modules <= set(sys.stdlib_module_names) | {"__future__"}, modules
