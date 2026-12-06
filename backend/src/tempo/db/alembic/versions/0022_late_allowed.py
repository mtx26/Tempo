"""lateness tolerated per activity

Upgrade: ``activity.late_allowed`` (« retard toléré »), true by default, false for the races. A
series template without the key gives its occurrences the default of their kind.

Downgrade: the column goes, and the key ``late_allowed`` leaves the series templates and the
occurrence overrides (the former code refuses an unknown template key).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-03 22:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | Sequence[str] | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "activity",
        sa.Column("late_allowed", sa.Boolean(), server_default="true", nullable=False),
    )
    op.execute("UPDATE activity SET late_allowed = false WHERE kind = 'race'")


def downgrade() -> None:
    op.drop_column("activity", "late_allowed")
    op.execute("UPDATE recurrence_series SET template = template - 'late_allowed'")
    op.execute("UPDATE recurrence_exception SET overrides = overrides - 'late_allowed'")
