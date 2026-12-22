"""The values of the statuses (activities, their sessions) and one plan in force

``activity.status`` and the ``state`` of a session (``plan_item``) take only their known
values (CHECK); a journey's ``state`` is its routing status, unchanged. At most one
``schedule_version`` is ``active`` (unique partial index). The production data of 22/12 held
no other value and a single active version.

An activity without its duration may also be partly done or missed (``duration_known``): a
coach's race waiting for its duration is reported as it is (``report_activity``).

Downgrade: the constraints and the index are dropped; an activity partly done or missed
without its duration goes back to ``to_confirm`` (0041 allowed no such status).

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-22 12:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | Sequence[str] | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_check_constraint(
        "status",
        "activity",
        "status IN ('active', 'to_confirm', 'done', 'partial', 'missed', 'cancelled')",
    )
    op.create_check_constraint(
        "session_state",
        "plan_item",
        "kind = 'travel' OR state IN ('planned', 'done', 'partial', 'missed', 'cancelled')",
    )
    op.drop_constraint("duration_known", "activity", type_="check")
    op.create_check_constraint(
        "duration_known",
        "activity",
        "duration_minutes IS NOT NULL "
        "OR status IN ('to_confirm', 'done', 'partial', 'missed', 'cancelled')",
    )
    op.create_index(
        "ix_schedule_version_active",
        "schedule_version",
        ["state"],
        unique=True,
        postgresql_where="state = 'active'",
    )


def downgrade() -> None:
    op.drop_index("ix_schedule_version_active", table_name="schedule_version")
    op.drop_constraint("session_state", "plan_item", type_="check")
    op.drop_constraint("status", "activity", type_="check")
    op.execute(
        "UPDATE activity SET status = 'to_confirm' "
        "WHERE duration_minutes IS NULL AND status IN ('partial', 'missed')"
    )
    op.drop_constraint("duration_known", "activity", type_="check")
    op.create_check_constraint(
        "duration_known",
        "activity",
        "duration_minutes IS NOT NULL OR status IN ('to_confirm', 'done', 'cancelled')",
    )
