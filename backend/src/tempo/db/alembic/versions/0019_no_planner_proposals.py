"""no automatic pinning: the planner's pending proposals become obsolete, ``allow_today`` gone

Upgrade: the planner no longer proposes moves (``move_activity``, ``move_block``) nor unlocks
(``unlock_block``, ``unlock_activity``): those still pending become obsolete, decided at the
upgrade (the history of the decided ones is kept as it is). A pending conversational request
(``conversation_draft``, ``plan_changes``) loses ``allow_today`` from its re-plan options
(``details.plan``): today's items move without it.

Downgrade: nothing comes back. The proposals stay obsolete and the former planner does not
propose the same ones again (``proposal.dedupe_key`` is unique whatever the status);
``allow_today`` stays absent (the former code reads it as false).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-02 20:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | Sequence[str] | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE proposal SET status = 'obsolete', decided_at = now() WHERE status = 'pending' "
        "AND kind IN ('move_activity', 'move_block', 'unlock_block', 'unlock_activity')"
    )
    op.execute(
        "UPDATE proposal SET details = jsonb_set(details, '{plan}', "
        "(details->'plan') - 'allow_today') WHERE status = 'pending' "
        "AND kind IN ('conversation_draft', 'plan_changes') "
        "AND details #> '{plan,allow_today}' IS NOT NULL"
    )


def downgrade() -> None:
    """Nothing to give back (module docstring)."""
