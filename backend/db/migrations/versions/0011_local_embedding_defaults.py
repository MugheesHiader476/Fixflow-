"""Embedding cache defaults name the local nomic-embed-text space instead of the removed Gemini provider.

Only server defaults change. Existing rows keep their recorded model/format labels, so earlier Gemini vectors stay
identifiable and are never activated (retrieval filters on the exact current profile). `revision` keeps its
`legacy-unverified` default: a row is trusted only when the worker records the served Ollama weights digest.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("evidence_embeddings", "model", server_default="nomic-embed-text")
    op.alter_column("evidence_embeddings", "input_format_version", server_default="nomic-search-v1")


def downgrade() -> None:
    op.alter_column("evidence_embeddings", "input_format_version", server_default="search-v1")
    op.alter_column("evidence_embeddings", "model", server_default="gemini-embedding-2")
