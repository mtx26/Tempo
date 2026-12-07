"""a planned location says whether a journey takes the user there and back

Decision of the user (07/12): « on m'y conduit », the place changes with no journey, as if
teleported (``travel_to`` false); « je rentre avec ma mère », no journey back, the user is at
their base from its end (``travel_back`` false). The same names and meaning as an activity's
(0029).

Upgrade: the two columns on ``planned_location``, true by default (the behaviour so far). The
setting ``home_place_id``, read by nothing since 0.6.4 (the residences come from the base
locations), goes.

Downgrade: the columns go (a planned location stated without a journey has its journeys
again); the setting does not come back (nothing reads it).

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-07 18:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | Sequence[str] | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WAYS = ("travel_to", "travel_back")


def upgrade() -> None:
    for name in WAYS:
        op.add_column(
            "planned_location",
            sa.Column(name, sa.Boolean(), server_default="true", nullable=False),
        )
    op.execute("DELETE FROM app_setting WHERE key = 'home_place_id'")


def downgrade() -> None:
    for name in WAYS:
        op.drop_column("planned_location", name)
