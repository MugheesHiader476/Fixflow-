"""Release agent and Google Docs: the release role and two outbox kinds, github_release and drive_document."""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

ROLES = "'assistant','pm','researcher','communicator','developer','tester','reviewer','qa'"
KINDS = "'email','slack_message','github_comment','github_pull_request'"


def upgrade() -> None:
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint("ck_agent_run_role", "agent_runs", f"role IN ({ROLES},'release')")
    op.drop_constraint("ck_agent_action_kind", "agent_actions", type_="check")
    op.create_check_constraint(
        "ck_agent_action_kind", "agent_actions", f"kind IN ({KINDS},'github_release','drive_document')"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT 1 FROM agent_actions WHERE kind IN ('github_release','drive_document') LIMIT 1")
    ).first():
        raise RuntimeError("Cannot downgrade while release or Google Doc drafts exist; remove them first")
    if bind.execute(sa.text("SELECT 1 FROM agent_runs WHERE role = 'release' LIMIT 1")).first():
        raise RuntimeError("Cannot downgrade while release runs exist; remove them first")
    op.drop_constraint("ck_agent_action_kind", "agent_actions", type_="check")
    op.create_check_constraint("ck_agent_action_kind", "agent_actions", f"kind IN ({KINDS})")
    op.drop_constraint("ck_agent_run_role", "agent_runs", type_="check")
    op.create_check_constraint("ck_agent_run_role", "agent_runs", f"role IN ({ROLES})")
