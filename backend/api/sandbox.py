"""Internal API for the sandbox runner container. It sits outside `/api`, so it skips owner sign-in, and accepts
only the runner token (`SANDBOX__RUNNER_TOKEN`). The browser gateway never forwards these paths."""

from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import ValidationError

from backend.db.session import get_session_factory
from backend.schemas.sandbox import JobResult
from backend.services import sandbox

internal_router = APIRouter(prefix="/internal/sandbox")
MAX_RESULT_BYTES = 3 * 1024 * 1024


@internal_router.post("/jobs/claim", response_model=None)
async def claim(authorization: str | None = Header(default=None)) -> Response | dict[str, object]:
    sandbox.authorize_runner(authorization)
    async with get_session_factory()() as db:
        job = await sandbox.claim(db)
    if job is None:
        return Response(status_code=204)
    # The clone token goes to the runner in plain JSON; it is read-only, one repository and expires within an hour.
    return {**job.model_dump(mode="json"), "token": job.token.get_secret_value()}


@internal_router.post("/jobs/{identifier}/result", status_code=204)
async def result(identifier: UUID, request: Request, authorization: str | None = Header(default=None)) -> Response:
    sandbox.authorize_runner(authorization)
    body = bytearray()
    async for block in request.stream():
        body.extend(block)
        if len(body) > MAX_RESULT_BYTES:
            raise HTTPException(413, "Result exceeds processing limit")
    try:
        payload = JobResult.model_validate_json(bytes(body))
    except ValidationError as error:
        raise HTTPException(422, "Result payload is invalid") from error
    async with get_session_factory()() as db:
        await sandbox.finish(db, identifier, payload)
    return Response(status_code=204)
