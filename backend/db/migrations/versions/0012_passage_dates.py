"""Passages carry their source date as a typed, indexed column for date-filtered and recency-aware search.

The column is derived from provider metadata already in each passage payload. It starts empty: rows built by older
passage versions are rebuilt at startup (`refresh_stale_indexes`), which fills it. Nothing else changes.
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evidence_passages", sa.Column("document_date", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_evidence_document_date", "evidence_passages", ["document_date"])


def downgrade() -> None:
    op.drop_index("ix_evidence_document_date", table_name="evidence_passages")
    op.drop_column("evidence_passages", "document_date")
