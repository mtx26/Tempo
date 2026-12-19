"""Known places from the zones of Home Assistant (issue #34)

A place can be linked to one zone of Home Assistant (``place.zone``, its entity id, unique):
its name, coordinates and radius (``place.radius_m``) come from the zone, pushed by the
integration (``PUT /v1/zones``); Tempo keeps only what Home Assistant does not know, its MOTIS
stop and its accesses. The phone position records the chosen zones Home Assistant puts the
phone in (``phone_position.in_zones``): Home Assistant alone decides presence at those places.

Downgrade: the link, the radius and the zones of the position are dropped; the places stay.

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-19 20:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0040"
down_revision: str | Sequence[str] | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("place", sa.Column("zone", sa.String(255), nullable=True))
    op.add_column("place", sa.Column("radius_m", sa.Float(), nullable=True))
    op.create_unique_constraint("uq_place_zone", "place", ["zone"])
    op.create_check_constraint("ck_place_radius_positive", "place", "radius_m > 0")
    op.add_column("phone_position", sa.Column("in_zones", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("phone_position", "in_zones")
    op.drop_constraint("ck_place_radius_positive", "place", type_="check")
    op.drop_constraint("uq_place_zone", "place", type_="unique")
    op.drop_column("place", "radius_m")
    op.drop_column("place", "zone")
