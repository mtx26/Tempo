"""A session of split work lasts at least half an hour by default (issue #47)

From 0.37.0 the default had no shortest session (stored as 1 minute): under a pressing deadline
the plan squeezed quarters of an hour between two commitments. The activities and series that
carry that default take the new one, 30 minutes (user's decision of 24/12); a shortest session
the user asked for is kept, and so is a longest session under 30 minutes.

Downgrade: back to 1 minute for those at 30: one asked for at exactly 30 is not told apart.

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-24 12:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0048"
down_revision: str | Sequence[str] | None = "0047"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SERIES = """
UPDATE recurrence_series
SET template = jsonb_set(template, '{{session_min}}', '{new}')
WHERE (template->>'session_min')::int = {old} AND (template->>'session_max')::int >= 30
"""


def upgrade() -> None:
    op.execute("UPDATE activity SET session_min = 30 WHERE session_min = 1 AND session_max >= 30")
    op.execute(SERIES.format(old=1, new=30))


def downgrade() -> None:
    op.execute("UPDATE activity SET session_min = 1 WHERE session_min = 30")
    op.execute(SERIES.format(old=30, new=1))
