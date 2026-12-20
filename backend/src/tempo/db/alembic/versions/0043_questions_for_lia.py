"""Questions handed over to Lia (issue #36)

``notification.subject``: what a question is about (its type and the element it concerns),
NULL for any other notification and for a question asked without it. ``proposal.handed_at``:
when a pending proposal of a source (``coach_plan_change``) was handed over to Lia, NULL until
then.

The pending proposals of a source are marked handed now: Home Assistant up to 0.24 already
pushed each of them to the phone, so they are not sent again (user's decision, #36). Nothing else is
written: the questions already open keep no subject.

Downgrade: both columns are dropped; the notifications and proposals stay.

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-21 20:30:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0043"
down_revision: str | Sequence[str] | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("notification", sa.Column("subject", JSONB(), nullable=True))
    op.add_column("proposal", sa.Column("handed_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE proposal SET handed_at = now() "
        "WHERE kind = 'coach_plan_change' AND status = 'pending'"
    )


def downgrade() -> None:
    op.drop_column("proposal", "handed_at")
    op.drop_column("notification", "subject")
