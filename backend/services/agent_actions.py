"""Immutable outbox for email, Slack, GitHub comments, releases and pull requests, and Google Docs. Ambiguous
delivery is never retried automatically."""

from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from backend.connectors.core import ConnectorError, string
from backend.db.models import AgentAction, AgentRun, CodeChange, WorkItem
from backend.db.session import get_session_factory
from backend.schemas.agent import (
    ActionView,
    DraftDriveDocument,
    DraftEmail,
    DraftGitHubComment,
    DraftGitHubRelease,
    DraftSlackMessage,
)
from backend.schemas.pipeline import digest
from backend.security.policy import POLICY_VERSION, PolicyViolation, outbound_email, validate_disclosure, validate_text
from backend.security.rates import email_dispatch, outbound_dispatch
from backend.security.runtime import configured_secrets, request_policy
from backend.services import sandbox
from backend.services.workspace_tools import Context, authorize, connection, ensure_mutable, lock_authority


def view(action: AgentAction) -> ActionView:
    return ActionView(
        id=action.id,
        account_id=action.account_id,
        kind=action.kind,
        status=action.status,
        payload=action.payload,
        payload_hash=action.payload_hash,
        provider_message_id=action.provider_message_id,
        error=action.error,
    )


KINDS: dict[type, str] = {
    DraftEmail: "email",
    DraftSlackMessage: "slack_message",
    DraftGitHubComment: "github_comment",
    DraftGitHubRelease: "github_release",
    DraftDriveDocument: "drive_document",
}
TEXT_FIELD = {
    "email": "body",
    "slack_message": "text",
    "github_comment": "body",
    "github_pull_request": "body",
    "github_release": "body",
    "drive_document": "body",
}
TEXT_LIMIT = {"drive_document": 20000}
CODE_ROLES = frozenset({"developer", "tester"})
# Which roles may draft each non-email kind. Every draft still waits for the owner's approval.
DRAFT_ROLES = {
    "slack_message": frozenset({"communicator"}),
    "github_comment": frozenset({"communicator"}),
    "github_release": frozenset({"release"}),
    "drive_document": frozenset({"communicator", "release"}),
}
PLACE = {"email": "Gmail", "slack_message": "Slack", "drive_document": "Google Drive"}
Draft = DraftEmail | DraftSlackMessage | DraftGitHubComment | DraftGitHubRelease | DraftDriveDocument


def outbound_policy(kind: str, payload: dict[str, object]) -> None:
    """Every outbound kind passes secret/disclosure checks; email keeps its stricter header rules."""
    if kind == "email":
        outbound_email(payload, configured_secrets())
        return
    validate_disclosure(payload, configured_secrets())
    text = payload.get(TEXT_FIELD[kind])
    if not isinstance(text, str):
        raise PolicyViolation("Message content is invalid")
    validate_text(text, maximum=TEXT_LIMIT.get(kind, 8000))


async def draft(ctx: Context, args: Draft) -> dict[str, object]:
    kind = KINDS[type(args)]
    if kind == "email" and not ctx.request.email_enabled:
        raise PolicyViolation("Email actions were not authorized for this workflow")
    if kind != "email" and ctx.role not in DRAFT_ROLES[kind]:
        raise PolicyViolation("This agent role cannot draft this kind of message")
    if kind == "email":
        outbound_email(args.model_dump(mode="json"), configured_secrets())
    else:
        outbound_policy(kind, args.model_dump(mode="json"))
    await ensure_mutable(ctx, automatic=True)
    known = {item.id for item in ctx.materials}
    if known and not args.evidence_ids:
        raise ConnectorError("invalid_query", "Link the draft to the evidence IDs used to compose it")
    if not set(args.evidence_ids) <= known:
        raise ConnectorError("invalid_query", "Email draft references unknown workspace evidence")
    await authorize(ctx, native=True)
    workspace, _ = await connection(ctx, args.account_id)
    if isinstance(args, DraftSlackMessage):
        payload = await workspace.slack_payload(args)
    elif isinstance(args, DraftGitHubComment):
        payload = await workspace.github_payload(args)
    elif isinstance(args, DraftGitHubRelease):
        payload = await workspace.release_payload(args)
    elif isinstance(args, DraftDriveDocument):
        payload = await workspace.drive_payload(args)
    else:
        payload = await workspace.email_payload(args)
    fingerprint = digest(payload)
    intent = digest({key: value for key, value in payload.items() if key not in {"original_version", "evidence_ids"}})
    async with get_session_factory().begin() as db:
        await lock_authority(db, ctx, args.account_id)
        await db.execute(
            insert(AgentAction)
            .values(
                id=uuid4(),
                owner_id=ctx.owner,
                run_id=ctx.run_id,
                account_id=args.account_id,
                kind=kind,
                payload=payload,
                payload_hash=fingerprint,
                intent_hash=intent,
            )
            .on_conflict_do_nothing()
        )
        action = await db.scalar(
            select(AgentAction).where(
                AgentAction.run_id == ctx.run_id,
                AgentAction.owner_id == ctx.owner,
                AgentAction.intent_hash == intent,
            )
        )
        if action is None:
            raise HTTPException(409, "The email draft could not be persisted")
        identifier = action.id
        fingerprint = action.payload_hash
    automatic = (
        isinstance(args, DraftEmail)
        and ctx.request.action_mode == "auto"
        and args.recipient in ctx.request.allowed_recipients
    )
    if automatic:
        await execute(ctx, identifier, fingerprint, automatic=True)
    async with get_session_factory()() as db:
        action = await db.get(AgentAction, identifier)
        if action is None:
            raise HTTPException(404, "The draft no longer exists")
        if isinstance(args, DraftEmail):
            target: dict[str, object] = {"recipient": args.recipient, "subject": action.payload.get("subject")}
        elif isinstance(args, DraftSlackMessage):
            target = {"channel": action.payload.get("channel"), "thread_ts": args.thread_ts}
        elif isinstance(args, DraftGitHubComment):
            target = {"repository": action.payload.get("repository"), "issue_number": args.issue_number}
        elif isinstance(args, DraftGitHubRelease):
            target = {"repository": action.payload.get("repository"), "tag_name": args.tag_name}
        else:
            target = {"title": args.title, "where": "a new Google Doc in My Drive"}
        return {
            "action_id": str(action.id),
            "kind": kind,
            "status": action.status,
            **target,
            "provider_message_id": action.provider_message_id,
            "error": action.error,
            "authorization": "automatic recipient policy" if automatic else "review and execute this exact draft",
        }


async def execute(ctx: Context, identifier: UUID, expected_hash: str, *, automatic: bool = False) -> ActionView:
    if ctx.scope.get("policy_version") != POLICY_VERSION:
        raise HTTPException(403, "Start a new workflow with explicit email permission")
    try:
        request_policy(ctx.request.question)
    except PolicyViolation as error:
        raise HTTPException(403, str(error)) from error
    # Recheck all consulted evidence before authorizing an outbound action.
    await authorize(ctx, native=True)
    await ensure_mutable(ctx, automatic=automatic)
    async with get_session_factory().begin() as db:
        key = int.from_bytes(identifier.bytes[:8], "big", signed=True)
        if not await db.scalar(select(func.pg_try_advisory_xact_lock(key))):
            raise HTTPException(409, "Action is being processed")
        action = await db.scalar(
            select(AgentAction)
            .where(AgentAction.id == identifier, AgentAction.run_id == ctx.run_id, AgentAction.owner_id == ctx.owner)
            .with_for_update()
        )
        if action is None:
            raise HTTPException(404, "Action not found")
        if action.payload_hash != expected_hash or digest(action.payload) != expected_hash:
            raise HTTPException(409, "Draft content changed; refresh and review it again")
        if action.status == "sent":
            return view(action)
        if action.kind == "email" and not ctx.request.email_enabled:
            raise HTTPException(403, "Start a new workflow with explicit email permission")
        if action.kind == "github_pull_request":
            if automatic or ctx.role not in CODE_ROLES:
                raise HTTPException(403, "Pull requests need the owner's approval")
        elif action.kind != "email" and (automatic or ctx.role not in DRAFT_ROLES.get(action.kind, frozenset())):
            raise HTTPException(403, "This draft needs the owner's approval")
        if action.status in {"dispatching", "unknown"}:
            place = PLACE.get(action.kind, "GitHub")
            action.status, action.error = (
                "unknown",
                f"Delivery is uncertain; check {place} before preparing any new message",
            )
            return view(action)
        account_id, payload, kind = action.account_id, dict(action.payload), action.kind
        try:
            outbound_policy(kind, payload)
        except PolicyViolation as error:
            action.status, action.error = "blocked", str(error)
            return view(action).model_copy(update={"payload": {}})
        action.status, action.error = "dispatching", None
    try:
        workspace, _ = await connection(ctx, account_id)
        await authorize(ctx, native=True)

        async def before_send() -> None:
            try:
                outbound_policy(kind, payload)
            except PolicyViolation as error:
                raise ConnectorError("policy_violation", str(error)) from error
            await ensure_mutable(ctx, automatic=automatic)
            await authorize(ctx)
            await (email_dispatch(ctx.owner) if kind == "email" else outbound_dispatch(ctx.owner))

        if kind == "github_pull_request":
            files = await pull_request_files(ctx, identifier, payload)
            message_id = await workspace.open_pull_request(payload, files, before_send=before_send)
        elif kind == "slack_message":
            message_id = await workspace.post_slack(payload, before_send=before_send)
        elif kind == "github_comment":
            message_id = await workspace.comment_github(payload, before_send=before_send)
        elif kind == "github_release":
            message_id = await workspace.create_release(payload, before_send=before_send)
        elif kind == "drive_document":
            message_id = await workspace.create_drive_document(payload, before_send=before_send)
        else:
            message_id = await workspace.send_email(payload, identifier, before_send=before_send)
    except ConnectorError as error:
        async with get_session_factory().begin() as db:
            action = await db.get(AgentAction, identifier, with_for_update=True)
            if action is None:
                raise HTTPException(404, "Action no longer exists") from error
            action.status = "unknown" if error.code == "delivery_unknown" else "blocked"
            action.error = str(error)
            result = view(action)
        await authorize(ctx)
        return result
    async with get_session_factory().begin() as db:
        action = await db.get(AgentAction, identifier, with_for_update=True)
        if action is None:
            raise HTTPException(404, "Action no longer exists")
        action.status, action.provider_message_id, action.error = "sent", message_id, None
        if kind == "github_pull_request":
            await db.execute(
                update(CodeChange).where(CodeChange.id == UUID(string(payload["change_id"]))).values(status="opened")
            )
        result = view(action)
    await authorize(ctx)
    return result


async def pull_request_files(ctx: Context, identifier: UUID, payload: dict[str, object]) -> list[dict[str, object]]:
    """The exact files the owner approved: the change must still match the approved hash."""
    async with get_session_factory()() as db:
        change = await db.scalar(
            select(CodeChange).where(
                CodeChange.id == UUID(string(payload["change_id"])), CodeChange.owner_id == ctx.owner
            )
        )
    if change is None or change.files_hash != payload.get("files_hash") or change.status == "opened":
        raise ConnectorError("processing", "The change was edited or already opened; prepare the pull request again")
    del identifier
    return list(change.files)


async def prepare_pull_request(db: AsyncSession, item: WorkItem) -> AgentAction:
    """Owner-requested pull request draft for a change whose latest sandbox run passed."""
    change = await db.scalar(select(CodeChange).where(CodeChange.work_item_id == item.id).with_for_update())
    if change is None or change.status != "passed" or not change.base_sha:
        raise HTTPException(409, "The change needs a passing sandbox test run before a pull request")
    run = await db.scalar(
        select(AgentRun)
        .where(
            AgentRun.work_item_id == item.id,
            AgentRun.role.in_(CODE_ROLES),
            AgentRun.owner_id == item.owner_id,
            AgentRun.status == "completed",
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    if run is None:
        raise HTTPException(409, "No finished developer or tester run produced this change")
    slug = "-".join(word for word in "".join(c if c.isalnum() else " " for c in item.title.lower()).split()[:6])
    report = change.last_test or {}
    checks = [
        f"{'Review' if check.kind == 'review' else 'QA'}: {check.verdict.replace('_', ' ')}. {check.summary[:600]}"
        for check in await sandbox.latest_checks(db, change)
        if check.files_hash == change.files_hash
    ]
    body = (
        f"{change.summary}\n\nWork item: {item.title}\n\n"
        f"Sandbox test run: {report.get('status', 'unknown')} (exit code {report.get('exit_code')}).\n\n"
        + "".join(line + "\n\n" for line in checks)
        + "Drafted by FixFlow's agents and opened after the owner's approval."
    )
    payload: dict[str, object] = {
        "resource_id": change.resource_id,
        "repository": change.repository,
        "base_branch": change.base_branch,
        "base_sha": change.base_sha,
        "branch": f"fixflow/{item.id.hex[:8]}-{slug or 'change'}"[:120],
        "title": item.title[:200],
        "body": body[:8000],
        "change_id": str(change.id),
        "files_hash": change.files_hash,
        "files": [string(entry["path"]) for entry in change.files],
    }
    outbound_policy("github_pull_request", payload)
    fingerprint = digest(payload)
    await db.execute(
        insert(AgentAction)
        .values(
            id=uuid4(),
            owner_id=item.owner_id,
            run_id=run.id,
            account_id=change.account_id,
            kind="github_pull_request",
            payload=payload,
            payload_hash=fingerprint,
            intent_hash=digest({"pull_request": str(change.id), "files_hash": change.files_hash}),
        )
        .on_conflict_do_nothing()
    )
    action = await db.scalar(
        select(AgentAction).where(AgentAction.run_id == run.id, AgentAction.payload_hash == fingerprint)
    )
    if action is None:
        raise HTTPException(409, "A pull request draft for this change already exists")
    await db.commit()
    return action
