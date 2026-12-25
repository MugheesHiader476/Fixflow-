"""Agent work board: work items, their event log, and role/work item links on agent runs.

Existing runs become role "assistant" (the owner's chat) and keep working unchanged.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_items",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("title_key", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="proposed"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("acceptance_criteria", JSONB(), nullable=False, server_default="[]"),
        sa.Column("source_refs", JSONB(), nullable=False, server_default="[]"),
        sa.Column("created_by", sa.String(20), nullable=False),
        sa.Column(
            "created_by_run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
        ),
        sa.CheckConstraint(
            "status IN ('proposed','ready','in_progress','in_review','blocked','done','rejected')",
            name="ck_work_item_status",
        ),
        sa.CheckConstraint("kind IN ('bug','feature','question','followup')", name="ck_work_item_kind"),
        sa.CheckConstraint("created_by IN ('user','pm')", name="ck_work_item_created_by"),
        sa.CheckConstraint("priority BETWEEN 1 AND 4", name="ck_work_item_priority"),
    )
    op.create_index("ix_work_items_owner_id", "work_items", ["owner_id"])
    op.create_index("ix_work_items_owner_status", "work_items", ["owner_id", "status"])
    op.create_index(
        "uq_work_items_open_title",
        "work_items",
        ["owner_id", "title_key"],
        unique=True,
        postgresql_where=sa.text("status NOT IN ('done','rejected')"),
    )
    op.create_table(
        "work_item_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column(
            "work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("actor", sa.String(20), nullable=False),
        sa.Column("event", sa.String(30), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("details", JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_work_item_events_owner_id", "work_item_events", ["owner_id"])
    op.create_index("ix_work_item_events_work_item_id", "work_item_events", ["work_item_id"])
    op.add_column(
        "agent_runs", sa.Column("role", sa.String(20), nullable=False, server_default="assistant")
    )
    op.add_column(
        "agent_runs",
        sa.Column("work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_agent_runs_work_item_id", "agent_runs", ["work_item_id"])
    op.create_check_constraint("ck_agent_run_role", "agent_runs", "role IN ('assistant','pm','researcher')")


def downgrade() -> None:
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.drop_index("ix_agent_runs_work_item_id", table_name="agent_runs")
    op.drop_column("agent_runs", "work_item_id")
    op.drop_column("agent_runs", "role")
    op.drop_index("ix_work_item_events_work_item_id", table_name="work_item_events")
    op.drop_index("ix_work_item_events_owner_id", table_name="work_item_events")
    op.drop_table("work_item_events")
    op.drop_index("uq_work_items_open_title", table_name="work_items")
    op.drop_index("ix_work_items_owner_status", table_name="work_items")
    op.drop_index("ix_work_items_owner_id", table_name="work_items")
    op.drop_table("work_items")
