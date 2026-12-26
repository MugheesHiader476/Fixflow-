"""Work events from incremental syncs, a communicator agent role, and Slack/GitHub drafts in the outbox.

Existing outbox rows are emails and keep working unchanged.
"""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "work_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("owner_id", sa.String(200), nullable=False, server_default="__legacy__"),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("connector_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("external_id", sa.String(2048), nullable=False),
        sa.Column("external_version", sa.String(300), nullable=False),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("knowledge_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("triaged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("triage_run_id", sa.Uuid(), sa.ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True),
        sa.UniqueConstraint("account_id", "external_id", "external_version", name="uq_work_event_version"),
    )
    op.create_index("ix_work_events_owner_id", "work_events", ["owner_id"])
    op.create_index("ix_work_events_account_id", "work_events", ["account_id"])
    op.create_index("ix_work_events_pending", "work_events", ["owner_id", "triaged_at"])
    op.add_column("agent_actions", sa.Column("kind", sa.String(30), nullable=False, server_default="email"))
    op.create_check_constraint(
        "ck_agent_action_kind", "agent_actions", "kind IN ('email','slack_message','github_comment')"
    )
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint(
        "ck_agent_run_role", "agent_runs", "role IN ('assistant','pm','researcher','communicator')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM agent_actions WHERE kind <> 'email' LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while Slack or GitHub drafts exist; remove them first")
    if bind.execute(sa.text("SELECT 1 FROM agent_runs WHERE role = 'communicator' LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while communicator agent runs exist; remove them first")
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint("ck_agent_run_role", "agent_runs", "role IN ('assistant','pm','researcher')")
    op.drop_constraint("ck_agent_action_kind", "agent_actions", type_="check")
    op.drop_column("agent_actions", "kind")
    op.drop_index("ix_work_events_pending", table_name="work_events")
    op.drop_index("ix_work_events_account_id", table_name="work_events")
    op.drop_index("ix_work_events_owner_id", table_name="work_events")
    op.drop_table("work_events")
