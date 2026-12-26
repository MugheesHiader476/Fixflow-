"""Phase 2 of the agent team: sync activity feeds triage, and a communicator drafts replies for owner approval.

Grok and native providers are mocked by the `world` fixture from test_agent; the database is real PostgreSQL.
"""

import hashlib
import json
from datetime import timedelta
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from backend.config import get_settings
from backend.connectors.core import records
from backend.connectors.vault import TokenVault
from backend.db.models import AgentRun, ConnectorAccount, WorkEvent
from backend.db.session import get_session_factory
from backend.schemas.connectors import AccessPolicy, Credentials, RawSourceEnvelope
from backend.services import work_events
from backend.services.connector_sources import register
from backend.tests.test_agent import THOUGHTS, World, complete, email_args, finish_with, world
from backend.tests.test_connectors import config, connector_environment

__all__ = ["config", "connector_environment", "world"]
pytestmark = pytest.mark.anyio


def envelope(account: ConnectorAccount, external_id: str, version: str, kind: str, title: str) -> RawSourceEnvelope:
    content = f"# {title}\n\n{THOUGHTS}"
    return RawSourceEnvelope(
        source_id=uuid4(),
        connector_account_id=account.id,
        provider=account.provider,  # type: ignore[arg-type]
        external_id=external_id,
        external_version=version,
        resource_type=kind,
        filename=title + ".md",
        mime_type="text/markdown",
        content=content,
        permissions=AccessPolicy(application_owner=account.owner_id, provider_resource=external_id),
        content_hash=hashlib.sha256(content.encode()).hexdigest(),
    )


async def writable_slack() -> UUID:
    async with get_session_factory().begin() as db:
        scopes = ["channels:history", "chat:write"]
        reference = await TokenVault(get_settings().connectors).store(
            db, "user_test", Credentials(access_token=SecretStr("private-provider-token"), scopes=scopes)
        )
        account = ConnectorAccount(
            owner_id="user_test",
            provider="slack",
            external_account_id="team",
            display_name="Slack",
            credential_reference=reference,
            scopes=scopes,
            configuration={"resource_ids": ["C123"]},
        )
        db.add(account)
        await db.flush()
        return account.id


def test_only_new_conversations_issues_and_pull_requests_are_events() -> None:
    assert work_events.classify("gmail", "email_message", True) == "new_email"
    assert work_events.classify("github", "pull_request", False) == "pr_updated"
    assert work_events.classify("gmail", "email_message", False) is None
    assert work_events.classify("github", "commit", True) is None
    assert work_events.classify("google_drive", "file", True) is None


async def test_incremental_sync_activity_is_briefed_to_the_next_triage_once(
    client: httpx.AsyncClient, world: World
) -> None:
    async with get_session_factory().begin() as db:
        gmail = await db.get(ConnectorAccount, world.accounts["gmail"])
        assert gmail is not None
        message = envelope(gmail, "m1", "1", "email_message", "Atlas release")
        await register(db, gmail, message, events=True)
        # The same version again, and an initial sync of another message, are not new activity.
        await register(db, gmail, message, events=True)
        await register(db, gmail, envelope(gmail, "m2", "1", "email_message", "Old thread"), events=False)
    pending = (await client.get("/api/work-items/events")).json()
    assert [(event["kind"], event["title"]) for event in pending] == [("new_email", "Atlas release.md")]
    assert (await client.get("/api/work-items/events", headers={"X-FixFlow-User-Id": "user_other"})).json() == []
    async with get_session_factory()() as db:
        assert await work_events.owners_due(db, timedelta(seconds=0)) == ["user_test"]

    world.plan = [("finish", {"answer": "Nothing new needs action.", "claims": []})]
    response = await client.post("/api/work-items/triage", json={})
    assert response.status_code == 202, response.text
    identifier = UUID(response.json()["id"])
    assert (await complete(client, identifier)).status == "completed"
    async with get_session_factory()() as db:
        run = await db.get(AgentRun, identifier)
        assert run is not None
        briefing = json.loads(str(run.messages[1]["content"]))
        assert briefing["new_activity"][0]["title_untrusted"] == "Atlas release.md"
        event = await db.scalar(select(WorkEvent))
        assert event is not None and event.triage_run_id == identifier and event.triaged_at is not None
    assert (await client.get("/api/work-items/events")).json() == []


async def test_communicator_drafts_email_slack_and_github_for_owner_approval(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CONNECTORS__SLACK_WRITE_ENABLED", "true")
    monkeypatch.setenv("CONNECTORS__GITHUB_WRITE_ENABLED", "true")
    get_settings.cache_clear()
    slack_id = await writable_slack()
    posted: list[dict[str, dict[str, object]]] = []
    tokens: list[dict[str, object]] = []
    provider = world.respond

    async def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.url.host == "slack.com" and path.endswith("/chat.postMessage"):
            posted.append({"slack": json.loads(request.content)})
            return httpx.Response(200, json={"ok": True, "ts": "1700000000.000200"})
        if request.url.host == "api.github.com":
            if path.endswith("/access_tokens"):
                tokens.append(json.loads(request.content))
            if path == "/repos/acme/atlas/issues/4" and request.method == "GET":
                return httpx.Response(200, json={"number": 4, "title": "Payment tests failing", "state": "open"})
            if path == "/repos/acme/atlas/issues/4/comments" and request.method == "POST":
                posted.append({"github": json.loads(request.content)})
                return httpx.Response(201, json={"id": 991})
        return await provider(request)

    world.respond = respond  # type: ignore[method-assign]
    item = (await client.post("/api/work-items", json={"title": "Reply about failing payment tests"})).json()
    evidence = lambda messages: [  # noqa: E731
        material["id"]
        for entry in messages
        if entry.get("type") == "function_call_output"
        for material in json.loads(str(entry["output"])).get("materials", [])
    ]
    world.plan = [
        ("read_resource", {"account_id": str(world.accounts["gmail"]), "resource_id": "manager_mail"}),
        ("draft_email", lambda messages: {**email_args(world), "evidence_ids": evidence(messages)}),
        (
            "draft_slack_message",
            lambda messages: {
                "account_id": str(slack_id),
                "channel_id": "C123",
                "text": "Payment tests are failing; a fix is under review.",
                "evidence_ids": evidence(messages),
            },
        ),
        (
            "draft_github_comment",
            lambda messages: {
                "account_id": str(world.accounts["github"]),
                "resource_id": "123",
                "issue_number": 4,
                "body": "Tracking this on the FixFlow board; the release needs another review.",
                "evidence_ids": evidence(messages),
            },
        ),
        ("finish", finish_with(THOUGHTS)),
    ]
    started = await client.post(f"/api/work-items/{item['id']}/draft", json={"note": "Tell the manager it's in hand"})
    assert started.status_code == 202, started.text
    assert (await client.post(f"/api/work-items/{item['id']}/draft", json={})).status_code == 409
    run_id = UUID(started.json()["runs"][0]["id"])
    assert started.json()["runs"][0]["role"] == "communicator"
    assert (await complete(client, run_id)).status == "completed"
    offered = {str(tool["name"]) for tool in records(world.model_calls[0]["tools"])}
    assert {"draft_email", "draft_slack_message", "draft_github_comment"} <= offered
    assert not offered & {"propose_work_item", "prepare_file"}
    assert not world.sent and not posted  # Drafting never sends.

    detail = (await client.get(f"/api/work-items/{item['id']}")).json()
    drafts = {action["kind"]: action for action in detail["actions"]}
    assert set(drafts) == {"email", "slack_message", "github_comment"}
    assert all(action["status"] == "draft" for action in drafts.values())
    assert drafts["slack_message"]["payload"]["channel"] == "project"
    assert drafts["github_comment"]["payload"]["issue_title"] == "Payment tests failing"
    assert detail["events"][-1]["event"] == "drafts"

    for kind in ("slack_message", "github_comment", "email"):
        action = drafts[kind]
        sent = await client.post(
            f"/api/agent/actions/{action['id']}/execute", json={"expected_hash": action["payload_hash"]}
        )
        assert sent.status_code == 200, sent.text
        assert sent.json()["status"] == "sent", sent.json()
    assert posted[0]["slack"]["channel"] == "C123" and "fix is under review" in str(posted[0]["slack"]["text"])
    assert str(posted[1]["github"]["body"]).startswith("Tracking this")
    assert tokens[-1]["permissions"] == {"metadata": "read", "issues": "write", "pull_requests": "write"}
    assert len(world.sent) == 1
    foreign = await client.post(
        f"/api/agent/actions/{drafts['slack_message']['id']}/execute",
        json={"expected_hash": drafts["slack_message"]["payload_hash"]},
        headers={"X-FixFlow-User-Id": "user_other"},
    )
    assert foreign.status_code == 404


async def test_posting_is_off_until_the_server_enables_it(client: httpx.AsyncClient, world: World) -> None:
    await writable_slack()
    item = (await client.post("/api/work-items", json={"title": "Draft a status note"})).json()
    world.plan = [("finish", {"answer": "No reply is needed yet.", "claims": []})]
    started = (await client.post(f"/api/work-items/{item['id']}/draft", json={})).json()
    assert (await complete(client, UUID(started["runs"][0]["id"]))).status == "completed"
    offered = {str(tool["name"]) for tool in records(world.model_calls[0]["tools"])}
    assert "draft_email" in offered and not offered & {"draft_slack_message", "draft_github_comment"}


async def test_board_agents_cannot_post_or_draft_outside_their_role(client: httpx.AsyncClient, world: World) -> None:
    proposed = (await client.post("/api/work-items", json={"title": "Not accepted yet"})).json()
    moved = await client.post(f"/api/work-items/{proposed['id']}/transition", json={"to": "rejected"})
    assert moved.status_code == 200
    assert (await client.post(f"/api/work-items/{proposed['id']}/draft", json={})).status_code == 409
    world.plan = [
        ("draft_slack_message", {"account_id": str(world.accounts["gmail"]), "channel_id": "C1", "text": "x"})
    ]
    response = await client.post("/api/work-items/triage", json={})
    result = await complete(client, UUID(response.json()["id"]))
    assert result.status == "failed" and not result.actions
    async with get_session_factory()() as db:
        assert await db.scalar(select(func.count()).select_from(WorkEvent)) == 0


async def test_slack_post_without_chat_write_is_blocked_not_sent(
    client: httpx.AsyncClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.tests.test_agent import slack_connection  # noqa: PLC0415

    monkeypatch.setenv("CONNECTORS__SLACK_WRITE_ENABLED", "true")
    get_settings.cache_clear()
    slack_id = await slack_connection()  # Connected before posting was enabled: no chat:write scope.
    item = (await client.post("/api/work-items", json={"title": "Post a channel update"})).json()
    world.plan = [
        ("search_provider", {"account_id": str(slack_id), "resource_id": "C123"}),
        (
            "draft_slack_message",
            lambda messages: {
                "account_id": str(slack_id),
                "channel_id": "C123",
                "text": "Update: tests are failing.",
                "evidence_ids": [
                    material["id"]
                    for entry in messages
                    if entry.get("type") == "function_call_output"
                    for material in json.loads(str(entry["output"])).get("materials", [])
                ],
            },
        ),
        ("finish", finish_with(THOUGHTS)),
    ]
    started = (await client.post(f"/api/work-items/{item['id']}/draft", json={})).json()
    assert (await complete(client, UUID(started["runs"][0]["id"]))).status == "completed"
    action = (await client.get(f"/api/work-items/{item['id']}")).json()["actions"][0]
    result = await client.post(
        f"/api/agent/actions/{action['id']}/execute", json={"expected_hash": action["payload_hash"]}
    )
    assert result.status_code == 200 and result.json()["status"] == "blocked"
    assert "chat:write" in result.json()["error"]
