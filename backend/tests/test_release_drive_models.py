"""Phase 5 of the agent team: a release agent, Google Docs drafts and per-role model routing.

Grok, GitHub and Google are mocked by the `world` fixture from test_agent; the database is real PostgreSQL.
"""

import json
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import update

from backend.config import get_settings
from backend.connectors.core import records
from backend.connectors.drive import GoogleDriveConnector
from backend.db.models import ConnectorAccount
from backend.db.session import get_session_factory
from backend.schemas.agent import AgentModelsConfig, GrokConfig
from backend.services.agent_roles import model_route
from backend.tests.test_agent import THOUGHTS, World, complete, world
from backend.tests.test_connectors import config, connector_environment

__all__ = ["config", "connector_environment", "world"]
pytestmark = pytest.mark.anyio
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"


def evidence(messages: list[dict[str, object]]) -> list[str]:
    return [
        material["id"]
        for entry in messages
        if entry.get("type") == "function_call_output"
        for material in json.loads(str(entry["output"])).get("materials", [])
    ]


def offered(world: World, call: int) -> set[str]:
    return {str(tool["name"]) for tool in records(world.model_calls[call]["tools"])}


async def test_release_agent_drafts_an_unpublished_release_the_owner_approves(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    github = str(world.accounts["github"])
    body = {"account_id": github, "resource_id": "123", "tag_name": "v1.4.0", "previous_tag": "v1.3.0"}
    assert (await client.post("/api/work-items/releases", json=body)).status_code == 503  # Writes are off.
    monkeypatch.setenv("CONNECTORS__GITHUB_WRITE_ENABLED", "true")
    get_settings.cache_clear()
    created: list[dict[str, object]] = []
    tokens: list[dict[str, object]] = []
    provider = world.respond

    async def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "api.github.com":
            if path.endswith("/access_tokens"):
                tokens.append(json.loads(request.content))
            if path == "/repos/acme/atlas/releases/tags/v1.4.0":
                return httpx.Response(404, json={"message": "Not Found"})
            if path == "/repos/acme/atlas/releases/tags/v1.0.0":
                return httpx.Response(200, json={"id": 5, "tag_name": "v1.0.0"})
            if path == "/repos/acme/atlas/releases" and request.method == "POST":
                created.append(json.loads(request.content))
                return httpx.Response(201, json={"id": 77})
        return await provider(request)

    world.respond = respond  # type: ignore[method-assign]
    notes = "## Fixes\n- Fix payment retry tests (" + "c" * 7 + ")"
    world.plan = [
        ("github_status", {"account_id": github, "resource_id": "123"}),
        (
            "draft_github_release",
            lambda messages: {
                "account_id": github,
                "resource_id": "123",
                "tag_name": "v1.0.0",
                "name": "v1.0.0",
                "body": notes,
                "evidence_ids": evidence(messages),
            },
        ),
        (
            "draft_github_release",
            lambda messages: {
                "account_id": github,
                "resource_id": "123",
                "tag_name": "v1.4.0",
                "name": "v1.4.0",
                "body": notes,
                "evidence_ids": evidence(messages),
            },
        ),
        ("finish", {"answer": "Drafted v1.4.0.", "claims": []}),
    ]
    started = await client.post("/api/work-items/releases", json={**body, "note": "Mention the retry fix"})
    assert started.status_code == 202, started.text
    assert (await client.post("/api/work-items/releases", json=body)).status_code == 409  # One at a time.
    run_id = UUID(started.json()["id"])
    assert (await complete(client, run_id)).status == "completed"
    tools = offered(world, 0)
    assert {"draft_github_release", "github_status", "read_resource"} <= tools
    assert not tools & {"draft_email", "propose_patch", "propose_work_item", "draft_drive_document"}
    briefing = json.loads(str(world.model_calls[0]["input"][1]["content"]))  # type: ignore[index]
    assert briefing["release"]["previous_tag"] == "v1.3.0" and briefing["owner_note"] == "Mention the retry fix"
    refused = [entry for entry in records(world.model_calls[2]["input"]) if entry.get("type") == "function_call_output"]
    assert "already exists" in str(refused[-1]["output"])  # The agent cannot overwrite an existing release.
    assert not created  # Drafting creates nothing on GitHub.

    listed = (await client.get("/api/work-items/releases")).json()
    action = listed[0]["actions"][0]
    assert action["kind"] == "github_release" and action["payload"]["tag_name"] == "v1.4.0"
    assert action["payload"]["target"] == "main" and action["status"] == "draft"
    sent = await client.post(
        f"/api/agent/actions/{action['id']}/execute", json={"expected_hash": action["payload_hash"]}
    )
    assert sent.status_code == 200 and sent.json()["status"] == "sent", sent.text
    assert created == [
        {
            "tag_name": "v1.4.0",
            "target_commitish": "main",
            "name": "v1.4.0",
            "body": notes,
            "draft": True,
            "prerelease": False,
        }
    ]
    assert tokens[-1]["permissions"]["contents"] == "write"  # type: ignore[index]
    foreign = await client.get("/api/work-items/releases", headers={"X-FixFlow-User-Id": "user_other"})
    assert foreign.json() == []


async def test_communicator_drafts_a_google_doc_that_needs_the_drive_file_permission(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONNECTORS__DRIVE_WRITE_ENABLED", "true")
    get_settings.cache_clear()
    uploads: list[httpx.Request] = []
    provider = world.respond

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/upload/drive/v3/files":
            uploads.append(request)
            return httpx.Response(200, json={"id": "doc_123"})
        return await provider(request)

    world.respond = respond  # type: ignore[method-assign]
    drive = str(world.accounts["google_drive"])
    item = (await client.post("/api/work-items", json={"title": "Write up the payment test policy"})).json()
    world.plan = [
        ("read_resource", {"account_id": drive, "resource_id": "file:srs"}),
        (
            "draft_drive_document",
            lambda messages: {
                "account_id": drive,
                "title": "Payment test policy",
                "body": "# Policy\n\n" + THOUGHTS,
                "evidence_ids": evidence(messages),
            },
        ),
        ("finish", {"answer": "Drafted the doc.", "claims": []}),
    ]
    started = await client.post(f"/api/work-items/{item['id']}/draft", json={})
    assert started.status_code == 202, started.text
    assert (await complete(client, UUID(started.json()["runs"][0]["id"]))).status == "completed"
    assert "draft_drive_document" in offered(world, 0)
    action = next(a for a in (await client.get(f"/api/work-items/{item['id']}")).json()["actions"])
    assert action["kind"] == "drive_document" and action["payload"]["title"] == "Payment test policy"

    approve = {"expected_hash": action["payload_hash"]}
    blocked = await client.post(f"/api/agent/actions/{action['id']}/execute", json=approve)
    assert blocked.json()["status"] == "blocked" and "drive.file" in blocked.json()["error"]
    assert not uploads  # Connected before Drive documents were enabled: no write permission yet.

    async with get_session_factory().begin() as db:
        account = await db.get(ConnectorAccount, UUID(drive))
        assert account is not None
        await db.execute(
            update(ConnectorAccount)
            .where(ConnectorAccount.id == account.id)
            .values(scopes=[*account.scopes, DRIVE_FILE])
        )
    sent = await client.post(f"/api/agent/actions/{action['id']}/execute", json=approve)
    assert sent.json()["status"] == "sent" and sent.json()["provider_message_id"] == "doc_123", sent.text
    assert len(uploads) == 1 and uploads[0].url.params["uploadType"] == "multipart"
    content = uploads[0].content.decode()
    assert '"mimeType": "application/vnd.google-apps.document"' in content and "Payment test policy" in content
    assert uploads[0].headers["Content-Type"].startswith("multipart/related; boundary=fixflow-")


async def test_drive_documents_stay_off_until_enabled(client: httpx.AsyncClient, world: World) -> None:
    item = (await client.post("/api/work-items", json={"title": "Draft a status note"})).json()
    world.plan = [("finish", {"answer": "Nothing to draft.", "claims": []})]
    started = (await client.post(f"/api/work-items/{item['id']}/draft", json={})).json()
    assert (await complete(client, UUID(started["runs"][0]["id"]))).status == "completed"
    assert "draft_drive_document" not in offered(world, 0)
    connector_config = get_settings().connectors
    assert DRIVE_FILE not in GoogleDriveConnector(connector_config).authorization_scopes
    enabled = connector_config.model_copy(update={"drive_write_enabled": True})
    assert DRIVE_FILE in GoogleDriveConnector(enabled).authorization_scopes


async def test_a_role_routed_to_a_local_server_never_reaches_the_cloud_provider(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_MODELS__LOCAL_BASE_URL", "http://llm.example.test/openai/v1")
    monkeypatch.setenv("AGENT_MODELS__LOCAL_MODEL", "qwen2.5:7b")
    monkeypatch.setenv("AGENT_MODELS__LOCAL_ROLES", '["pm"]')
    get_settings.cache_clear()
    local: list[httpx.Request] = []
    provider = world.respond

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host == "llm.example.test":
            local.append(request)
            return world.groq(request)
        assert request.url.host not in {"api.x.ai", "api.groq.com"}, "a local role reached the cloud provider"
        return await provider(request)

    world.respond = respond  # type: ignore[method-assign]
    world.plan = [("finish", {"answer": "Nothing new needs action.", "claims": []})]
    response = await client.post("/api/work-items/triage", json={})
    assert (await complete(client, UUID(response.json()["id"]))).status == "completed"
    assert len(local) == 1
    assert json.loads(local[0].content)["model"] == "qwen2.5:7b"
    assert local[0].headers["Authorization"] == "Bearer local"


def test_model_routes_and_their_validation() -> None:
    base = GrokConfig(api_key=SecretStr("k"), model="qwen/qwen3.8-27b")
    models = AgentModelsConfig(
        role_models={"pm": "llama-3.1-8b-instant"},
        local_base_url="http://ollama:11434/v1/",
        local_model="qwen2.5:7b",
        local_api_key=SecretStr("token"),
        local_roles=["reviewer"],
    )
    assert model_route("pm", base, models)[0].model == "llama-3.1-8b-instant"
    assert model_route("pm", base, models)[1] is None
    routed, endpoint = model_route("reviewer", base, models)
    assert endpoint == "http://ollama:11434/v1/chat/completions" and routed.model == "qwen2.5:7b"
    assert routed.api_key is not None and routed.api_key.get_secret_value() == "token"
    assert model_route("developer", base, models) == (base, None)
    for bad in (
        {"role_models": {"ceo": "x"}},
        {"local_roles": ["pm"]},  # No local server set.
        {"local_base_url": "ftp://host", "local_model": "m"},
        {"local_base_url": "http://user:pw@host", "local_model": "m"},
        {"local_base_url": "http://host/v1?key=1", "local_model": "m"},
    ):
        with pytest.raises(ValidationError):
            AgentModelsConfig.model_validate(bad)
