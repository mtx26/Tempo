"""one kind of deadline, no priority

Upgrade: the columns ``study_task.target_kind`` (and its enum type), ``study_task.priority`` and
``activity.priority`` are dropped with their checks; the key ``priority`` leaves the series
templates and the occurrence overrides. Every deadline is kept as it is: never exceeded without
the user's approval.

Downgrade: the columns come back with their defaults (``soft``, 2) and their checks; the former
values do not come back. The JSON keys stay absent (the former code reads them with a default).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-03 18:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | Sequence[str] | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TARGET_KIND = sa.Enum("soft", "hard", name="target_kind")


def upgrade() -> None:
    op.drop_column("study_task", "target_kind")
    TARGET_KIND.drop(op.get_bind())
    for table in ("study_task", "activity"):
        op.drop_constraint(op.f(f"ck_{table}_priority_range"), table, type_="check")
        op.drop_column(table, "priority")
    op.execute("UPDATE recurrence_series SET template = template - 'priority'")
    op.execute("UPDATE recurrence_exception SET overrides = overrides - 'priority'")


def downgrade() -> None:
    TARGET_KIND.create(op.get_bind())
    op.add_column(
        "study_task",
        sa.Column("target_kind", TARGET_KIND, server_default="soft", nullable=False),
    )
    for table in ("study_task", "activity"):
        op.add_column(
            table, sa.Column("priority", sa.Integer(), server_default="2", nullable=False)
        )
        op.create_check_constraint(
            op.f(f"ck_{table}_priority_range"), table, "priority BETWEEN 1 AND 3"
        )
