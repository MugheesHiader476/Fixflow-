"""Regression tests for the RAG audit defects (RAG_AUDIT.md); each failed before its fix."""

import httpx
import pytest

from backend.tests.test_evidence import indexed

pytestmark = pytest.mark.anyio

FILLER = (
    "# Team notes\n\nWhat is the plan for the team? The team records every decision in the wiki, and the decision "
    "log is reviewed on Monday. Is the decision final? The team says the decision is on track and on time."
)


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
