"""a split activity's session lasts 60 to 120 minutes by default

Decision of the user (07/12): the default sessions of a split activity, study or task (the one
pair of defaults, ``const.MIN_SESSION_MINUTES``, ``const.SESSION_MINUTES``), go from 30-90 to
60-120 minutes: "tout à 60-120 car il n'y a que les cours qui utilisent cela".

Upgrade: a split study or task activity, or the template of a study or task series (the source
of its next occurrences), still at the former defaults exactly (30 and 90) takes the new ones;
other bounds were stated and stay.

Downgrade: the same the other way, under the same conditions (60 and 120 exactly back to 30
and 90).

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-07 18:30:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | Sequence[str] | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORMER, NEW = (30, 90), (60, 120)
"""The default bounds of a session (shortest, longest), before and after."""


def _bounds(was: tuple[int, int], becomes: tuple[int, int]) -> None:
    values = {"was_low": was[0], "was_high": was[1], "low": becomes[0], "high": becomes[1]}
    op.execute(
        sa.text(
            "UPDATE activity SET session_min = :low, session_max = :high "
            "WHERE kind IN ('study', 'task') AND session_min = :was_low AND session_max = :was_high"
        ).bindparams(**values)
    )
    op.execute(
        sa.text(
            "UPDATE recurrence_series SET template = template "
            "|| jsonb_build_object('session_min', :low, 'session_max', :high) "
            "WHERE template ->> 'kind' IN ('study', 'task') "
            "AND template ->> 'session_min' = CAST(:was_low AS text) "
            "AND template ->> 'session_max' = CAST(:was_high AS text)"
        ).bindparams(**values)
    )


def upgrade() -> None:
    _bounds(FORMER, NEW)


def downgrade() -> None:
    _bounds(NEW, FORMER)
