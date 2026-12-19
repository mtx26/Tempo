"""Work handed in without its estimate (Moodle deadlines as tasks, user's decision of 19/12)

A study or task activity without its duration waits for it (``to_confirm``); it may now be
done or cancelled as it is: a Moodle deadline handed in before any estimate (``completed`` of
its service, moodlebox), or a task the user finished or dropped before estimating it.

Downgrade: such an activity, done or cancelled without its duration, goes back to
``to_confirm`` (the former rule allowed no other status without a duration).

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-19 21:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0041"
down_revision: str | Sequence[str] | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("duration_known", "activity", type_="check")
    op.create_check_constraint(
        "duration_known",
        "activity",
        "duration_minutes IS NOT NULL OR status IN ('to_confirm', 'done', 'cancelled')",
    )


def downgrade() -> None:
    op.execute(
        "UPDATE activity SET status = 'to_confirm' "
        "WHERE duration_minutes IS NULL AND status IN ('done', 'cancelled')"
    )
    op.drop_constraint("duration_known", "activity", type_="check")
    op.create_check_constraint(
        "duration_known",
        "activity",
        "duration_minutes IS NOT NULL OR status = 'to_confirm'",
    )
