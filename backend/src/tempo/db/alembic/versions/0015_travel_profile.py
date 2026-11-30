"""travel profiles

One row per timetable version, ordered pair of places, service date and routing context: the
answers of one whole-day MOTIS search (built by the worker, read by the planner). New table
only: no existing row changes. The downgrade drops it (a cache, rebuilt from MOTIS).

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-30 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "travel_profile",
        sa.Column("feed_version", sa.String(length=64), nullable=False),
        sa.Column("origin_place_id", sa.String(length=50), nullable=False),
        sa.Column("destination_place_id", sa.String(length=50), nullable=False),
        sa.Column("service_date", sa.Date(), nullable=False),
        sa.Column("context_hash", sa.String(length=64), nullable=False),
        sa.Column("journeys", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("computed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["origin_place_id"],
            ["place.id"],
            name=op.f("fk_travel_profile_origin_place_id_place"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["destination_place_id"],
            ["place.id"],
            name=op.f("fk_travel_profile_destination_place_id_place"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "feed_version",
            "origin_place_id",
            "destination_place_id",
            "service_date",
            "context_hash",
            name=op.f("pk_travel_profile"),
        ),
    )


def downgrade() -> None:
    op.drop_table("travel_profile")
