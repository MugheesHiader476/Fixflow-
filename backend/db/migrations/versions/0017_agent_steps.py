"""Step-by-step traces of agent runs: one row per model or tool call, with outcome, latency and tokens."""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_steps",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="SET NULL"), nullable=True),
        sa.Column("role", sa.String(20), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("outcome", sa.String(40), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.CheckConstraint("kind IN ('model','tool')", name="ck_agent_step_kind"),
    )
    op.create_index("ix_agent_steps_owner_id", "agent_steps", ["owner_id"])
    op.create_index("ix_agent_steps_run_id", "agent_steps", ["run_id"])
    op.create_index("ix_agent_steps_item", "agent_steps", ["owner_id", "work_item_id", "created_at"])
    op.create_index("ix_agent_steps_owner_day", "agent_steps", ["owner_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_agent_steps_owner_day", table_name="agent_steps")
    op.drop_index("ix_agent_steps_item", table_name="agent_steps")
    op.drop_index("ix_agent_steps_run_id", table_name="agent_steps")
    op.drop_index("ix_agent_steps_owner_id", table_name="agent_steps")
    op.drop_table("agent_steps")
