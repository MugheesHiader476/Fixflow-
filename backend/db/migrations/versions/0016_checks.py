"""Reviewer and QA engineer agents: change checks, QA sandbox jobs and an optional QA command per repository."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sandbox_repos", sa.Column("qa_command", sa.String(500), nullable=False, server_default=""))
    op.add_column("sandbox_jobs", sa.Column("kind", sa.String(10), nullable=False, server_default="test"))
    op.create_check_constraint("ck_sandbox_job_kind", "sandbox_jobs", "kind IN ('test','qa')")
    op.create_table(
        "change_checks",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("change_id", sa.Uuid(), sa.ForeignKey("code_changes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("verdict", sa.String(20), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("findings", JSONB(), nullable=False, server_default="[]"),
        sa.Column("files_hash", sa.String(64), nullable=False),
        sa.CheckConstraint("kind IN ('review','qa')", name="ck_change_check_kind"),
        sa.CheckConstraint("verdict IN ('approve','request_changes','pass','fail')", name="ck_change_check_verdict"),
    )
    op.create_index("ix_change_checks_owner_id", "change_checks", ["owner_id"])
    op.create_index("ix_change_checks_change_id", "change_checks", ["change_id"])
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_run_role",
        "agent_runs",
        "role IN ('assistant','pm','researcher','communicator','developer','tester','reviewer','qa')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM agent_runs WHERE role IN ('reviewer','qa') LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while reviewer or QA runs exist; remove them first")
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_run_role",
        "agent_runs",
        "role IN ('assistant','pm','researcher','communicator','developer','tester')",
    )
    op.drop_index("ix_change_checks_change_id", table_name="change_checks")
    op.drop_index("ix_change_checks_owner_id", table_name="change_checks")
    op.drop_table("change_checks")
    op.execute("DELETE FROM sandbox_jobs WHERE kind = 'qa'")
    op.drop_constraint("ck_sandbox_job_kind", "sandbox_jobs", type_="check")
    op.drop_column("sandbox_jobs", "kind")
    op.drop_column("sandbox_repos", "qa_command")
