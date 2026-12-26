"""Developer and tester agents: owner-set sandbox commands, code changes, sandbox jobs and pull request drafts."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def common() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    op.create_table(
        "sandbox_repos",
        *common(),
        sa.Column(
            "account_id", sa.Uuid(), sa.ForeignKey("connector_accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("resource_id", sa.String(100), nullable=False),
        sa.Column("setup_command", sa.String(500), nullable=False, server_default=""),
        sa.Column("test_command", sa.String(500), nullable=False),
        sa.UniqueConstraint("account_id", "resource_id", name="uq_sandbox_repo"),
    )
    op.create_table(
        "code_changes",
        *common(),
        sa.Column("work_item_id", sa.Uuid(), sa.ForeignKey("work_items.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "account_id", sa.Uuid(), sa.ForeignKey("connector_accounts.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("resource_id", sa.String(100), nullable=False),
        sa.Column("repository", sa.String(200), nullable=False),
        sa.Column("base_branch", sa.String(255), nullable=False),
        sa.Column("base_sha", sa.String(64), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("files", JSONB(), nullable=False, server_default="[]"),
        sa.Column("files_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
        sa.Column("last_test", JSONB(), nullable=True),
        sa.CheckConstraint("status IN ('draft','testing','passed','failed','opened')", name="ck_code_change_status"),
        sa.UniqueConstraint("work_item_id", name="uq_code_change_item"),
    )
    op.create_table(
        "sandbox_jobs",
        *common(),
        sa.Column("change_id", sa.Uuid(), sa.ForeignKey("code_changes.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("files_hash", sa.String(64), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="queued"),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("output", sa.Text(), nullable=False, server_default=""),
        sa.Column("diff", sa.Text(), nullable=False, server_default=""),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued','running','passed','failed','error','timeout')", name="ck_sandbox_job_status"
        ),
    )
    for table, columns in {
        "sandbox_repos": ["owner_id", "account_id"],
        "code_changes": ["owner_id", "account_id"],
        "sandbox_jobs": ["owner_id", "change_id"],
    }.items():
        for column in columns:
            op.create_index(f"ix_{table}_{column}", table, [column])
    op.create_index("ix_sandbox_jobs_queue", "sandbox_jobs", ["status", "created_at"])
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_run_role",
        "agent_runs",
        "role IN ('assistant','pm','researcher','communicator','developer','tester')",
    )
    op.drop_constraint("ck_agent_action_kind", "agent_actions", type_="check")
    op.create_check_constraint(
        "ck_agent_action_kind",
        "agent_actions",
        "kind IN ('email','slack_message','github_comment','github_pull_request')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM agent_actions WHERE kind = 'github_pull_request' LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while pull request drafts exist; remove them first")
    if bind.execute(sa.text("SELECT 1 FROM agent_runs WHERE role IN ('developer','tester') LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while developer or tester runs exist; remove them first")
    op.drop_constraint("ck_agent_action_kind", "agent_actions", type_="check")
    op.create_check_constraint(
        "ck_agent_action_kind", "agent_actions", "kind IN ('email','slack_message','github_comment')"
    )
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_run_role", "agent_runs", "role IN ('assistant','pm','researcher','communicator')"
    )
    op.drop_index("ix_sandbox_jobs_queue", table_name="sandbox_jobs")
    for table, columns in {
        "sandbox_jobs": ["owner_id", "change_id"],
        "code_changes": ["owner_id", "account_id"],
        "sandbox_repos": ["owner_id", "account_id"],
    }.items():
        for column in columns:
            op.drop_index(f"ix_{table}_{column}", table_name=table)
    op.drop_table("sandbox_jobs")
    op.drop_table("code_changes")
    op.drop_table("sandbox_repos")
