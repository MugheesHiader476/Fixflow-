"""Regression tests for the RAG audit defects (RAG_AUDIT.md); each failed before its fix."""

from datetime import date
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from backend.db.session import get_session_factory
from backend.processing.passages import build_passages, validate_passage
from backend.processing.pipeline.runner import run_pipeline
from backend.schemas.evidence import EvidenceRequest, IndexRequest, Passage
from backend.services import evidence as evidence_service
from backend.services.ingestion import ingest_source
from backend.tests.test_evidence import indexed

FILLER = (
    "# Team notes\n\nWhat is the plan for the team? The team records every decision in the wiki, and the decision "
    "log is reviewed on Monday. Is the decision final? The team says the decision is on track and on time."
)


@pytest.mark.anyio
async def test_distinctive_terms_outrank_stopwords_and_common_words(client: httpx.AsyncClient) -> None:
    """D1: stopwords and words every page shares used to decide the ranking."""
    for _ in range(4):
        await indexed(client, FILLER)
    await indexed(client, "# ADR-014\n\nWe chose PostgreSQL with pgvector as our vector storage.")
    result = await client.post(
        "/api/evidence/search",
        json={
            "question": "What is the decision on vector storage?",
            "project": "Atlas",
            "max_passages": 1,
            "expand_context": False,
        },
    )
    assert result.status_code == 200, result.text
    assert "pgvector" in result.json()["passages"][0]["passage"]["content"]


def passages_for(tmp_path: Path, name: str, body: str, context: dict[str, object]) -> list[Passage]:
    path = tmp_path / name
    path.write_text(body)
    document = run_pipeline(path, "audit", source_context=context).canonical
    values = build_passages(document, IndexRequest(project="Atlas"))
    for value in values:
        validate_passage(document, value)
    return values


@pytest.mark.parametrize(
    ("name", "body", "context", "expected"),
    [
        (  # Email: RFC 2822 Date header.
            "mail.eml",
            "From: a@example.test\nSubject: Status\nDate: Fri, 16 Oct 2026 17:00:00 +0500\nMessage-ID: <m1>\n\n"
            "All good.",
            {},
            ("2026-10-16T12:00:00Z", "sent"),
        ),
        (  # Slack: only the message timestamp.
            "message.md",
            "# releases 1792152000.000100\n\nShip it on Monday.",
            {"provider": "slack", "metadata": {"channel_id": "C1", "message_ts": "1792152000.000100",
                                               "thread_ts": "1792152000.000100"}},
            ("2026-10-16T12:00:00Z", "posted"),
        ),
        (  # GitHub issue: dates live in the nested provider object.
            "issue.md",
            "# Issue #7\n\nVAT applied twice.",
            {"provider": "github", "metadata": {"object": {"created_at": "2026-09-01T08:00:00Z",
                                                           "updated_at": "2026-11-03T09:30:00Z"}}},
            ("2026-11-03T09:30:00Z", "modified"),
        ),
        (  # Drive: last modification, not creation.
            "doc.md",
            "# Plan\n\nWe ship in Q4.",
            {"provider": "google_drive", "metadata": {"created_at": "2025-01-02T00:00:00Z",
                                                      "updated_at": "2026-12-01T10:00:00.000Z"}},
            ("2026-12-01T10:00:00Z", "modified"),
        ),
    ],
)
def test_source_dates_are_normalized_from_provider_metadata(
    tmp_path: Path, name: str, body: str, context: dict[str, object], expected: tuple[str, str]
) -> None:
    """D3: Slack and GitHub passages said "Date: Unknown"; emails kept raw RFC 2822 text; Drive used creation."""
    values = passages_for(tmp_path, name, body, context)
    assert values
    for value in values:
        assert (value.metadata["date"], value.metadata["date_basis"]) == expected
        assert f"Date: {expected[0][:10]}" in value.prefix


async def dated(client: httpx.AsyncClient, body: str, day: str) -> UUID:
    response = await client.post("/api/documents", data={"content": body, "value": "Release notes"})
    assert response.status_code == 202, response.text
    identifier = UUID(response.json()["id"])
    await ingest_source(identifier)
    receipt = await client.post(
        f"/api/evidence/sources/{identifier}/index",
        json={"project": "Atlas", "title": "Release notes " + day, "document_date": day},
    )
    assert receipt.status_code == 200, receipt.text
    return identifier


async def chat_search(question: str, **options: object) -> list[str]:
    request = EvidenceRequest(
        question=question, project="Atlas", max_passages=1, expand_context=False, **options
    )
    async with get_session_factory()() as db:
        db.info["owner_id"] = "user_test"
        result = await evidence_service.search(db, request, live_gate=False)
    return [hit.passage.content for hit in result.passages]


@pytest.mark.anyio
async def test_date_bounds_filter_sources_by_their_date(client: httpx.AsyncClient) -> None:
    """D4: search had no way to restrict sources by date, so "since 20 October" could only be a keyword."""
    await dated(client, "# Release\n\nThe release target is Friday.", "2026-10-01")
    await dated(client, "# Release\n\nThe release target is Monday.", "2026-11-01")
    assert await chat_search("release target", after=date(2026, 10, 20)) == ["The release target is Monday."]
    assert await chat_search("release target", before=date(2026, 10, 20)) == ["The release target is Friday."]
    assert await chat_search("release target", after=date(2026, 12, 1)) == []

