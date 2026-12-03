"""a MOTIS outage keeps the published plan

A journey is now either ``routed`` (with its itinerary) or ``impossible`` (without): an outage no
longer publishes anything (ARCHITECTURE.md §8).

Upgrade: the published journeys of an outage take the remaining status that describes them: an
itinerary kept (``stale``) or read from the stored timetable (``unconfirmed``) becomes
``routed``; a journey without itinerary (``unknown``) becomes ``impossible``. The next published
plan rewrites every journey.

Downgrade: nothing to do; the former code reads ``routed`` and ``impossible`` the same way (the
former statuses do not come back).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-03 23:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0023"
down_revision: str | Sequence[str] | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE plan_item SET state = 'routed' "
        "WHERE kind = 'travel' AND state IN ('stale', 'unconfirmed')"
    )
    op.execute(
        "UPDATE plan_item SET state = 'impossible' WHERE kind = 'travel' AND state = 'unknown'"
    )


def downgrade() -> None:
    pass
