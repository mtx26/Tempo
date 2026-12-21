"""The time of every residence change is no longer a setting (issue #8)

The decision of 19/12 replaced the time given for every change (``residence_switch_at``) by a
time given for one change day (``residence_switches``); since 0.23.0 nothing reads it. A row
written before (20/12) is dropped (user's decision of 21/12).

Downgrade: nothing to restore (a dropped value is not kept).

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-21 15:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0042"
down_revision: str | Sequence[str] | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM app_setting WHERE key = 'residence_switch_at'")


def downgrade() -> None:
    pass
