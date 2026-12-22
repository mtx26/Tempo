"""No more padlock: a time given is a strict condition (issue #43)

The user's decisions of 21/12 and 22/12: an activity is fixed or flexible, nothing else; a
time given to a flexible one holds it there by a strict wanted condition of its own (source
``time``, ``domain.ops.given_time``). Every planned session that was locked becomes such a
condition of its activity, one range per locked session (the local wall-clock instants of the
setting ``TEMPO_TIMEZONE``), and its activity is edited by the user (``user_modified``);
``plan_item.locked`` is dropped.

Downgrade: the column comes back; the planned sessions of an activity held by a time are
locked again and those conditions are removed, with the time of the series (the source
``time`` and ``time_minutes`` no longer exist there).

Revision ID: 0045
Revises: 0044
Create Date: 2026-12-22 11:30:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from tempo.config import Settings

revision: str = "0045"
down_revision: str | Sequence[str] | None = "0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

HELD = """
INSERT INTO slot (id, wanted, weight, activity_id, trips, ranges, source, note)
SELECT gen_random_uuid(), true, NULL, activity_id, false,
       jsonb_agg(jsonb_build_object(
           'from', to_char(start_at AT TIME ZONE :tz, 'YYYY-MM-DD"T"HH24:MI'),
           'to', to_char(end_at AT TIME ZONE :tz, 'YYYY-MM-DD"T"HH24:MI')
       ) ORDER BY start_at),
       'time', ''
FROM plan_item
WHERE locked AND kind = 'session' AND state = 'planned'
GROUP BY activity_id
"""
"""Each activity's locked planned sessions, as the ranges of its time (local wall clock)."""


def upgrade() -> None:
    op.drop_constraint("source", "slot", type_="check")
    op.create_check_constraint("source", "slot", "source IN ('user', 'coach', 'daylight', 'time')")
    op.execute(sa.text(HELD).bindparams(tz=Settings().timezone))
    op.execute(  # a time the user gave: never overwritten by a source (``ops.protected``)
        "UPDATE activity SET user_modified = true WHERE id IN "
        "(SELECT activity_id FROM plan_item WHERE locked AND kind = 'session' "
        "AND state = 'planned')"
    )
    op.drop_constraint("lock_only_session", "plan_item", type_="check")
    op.drop_column("plan_item", "locked")


def downgrade() -> None:
    op.add_column(
        "plan_item",
        sa.Column("locked", sa.Boolean(), server_default="false", nullable=False),
    )
    op.create_check_constraint("lock_only_session", "plan_item", "kind = 'session' OR NOT locked")
    op.execute(
        "UPDATE plan_item SET locked = true WHERE kind = 'session' AND state = 'planned' "
        "AND activity_id IN (SELECT activity_id FROM slot WHERE source = 'time')"
    )
    op.execute("DELETE FROM slot WHERE source = 'time'")
    op.execute("UPDATE recurrence_series SET template = template - 'time_minutes'")
    op.drop_constraint("source", "slot", type_="check")
    op.create_check_constraint("source", "slot", "source IN ('user', 'coach', 'daylight')")
