"""Regression tests for the RAG audit defects (RAG_AUDIT.md); each failed before its fix."""

from pathlib import Path

import httpx
import pytest

from backend.processing.passages import build_passages, validate_passage
from backend.processing.pipeline.runner import run_pipeline
from backend.schemas.evidence import IndexRequest, Passage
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
