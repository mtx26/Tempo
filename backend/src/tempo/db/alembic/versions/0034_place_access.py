"""one table of access points, permanent and dated

Step 2 of the places unification (request of 04/12): a transport access point of a place,
permanent (``place.access_place_id`` + ``access_minutes``) or for a period (table
``temporary_access``), becomes a row of ``place_access``. Without dates it is the place's
permanent access point (at most one per place, partial unique index); with dates it is used
during its period. No behaviour changes.

Upgrade: each row of ``temporary_access`` (same identifier) and each permanent access point of
``place`` becomes a row of ``place_access``; the access columns of ``place`` and the table
``temporary_access`` are dropped.

Downgrade: the permanent rows go back to their place, the dated ones to ``temporary_access``
(same identifier); nothing is lost.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-06 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | Sequence[str] | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PLACE_CHECKS = {  # the constraints of the access columns of place, word for word (0007, 0032)
    "access_complete": "(access_place_id IS NULL) = (access_minutes IS NULL)",
    "access_minutes_positive": "access_minutes > 0",
    "access_other": "access_place_id IS NULL OR access_place_id <> id",
}
COLUMNS = "id, place_id, access_place_id, access_minutes, start_at, end_at"


def upgrade() -> None:
    for name in PLACE_CHECKS:
        op.drop_constraint(op.f(f"ck_place_{name}"), "place", type_="check")
    # Same name as the foreign key of place_access.place_id created below.
    op.drop_constraint(op.f("fk_place_access_place_id_place"), "place", type_="foreignkey")
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "place_access",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=False),
        sa.Column("access_place_id", sa.String(length=50), nullable=False),
        sa.Column("access_minutes", sa.Integer(), nullable=False),
        sa.Column("start_at", timestamp, nullable=True),
        sa.Column("end_at", timestamp, nullable=True),
        sa.CheckConstraint(
            "access_minutes > 0", name=op.f("ck_place_access_access_minutes_positive")
        ),
        sa.CheckConstraint(
            "access_place_id <> place_id", name=op.f("ck_place_access_access_other")
        ),
        sa.CheckConstraint(
            "(start_at IS NULL) = (end_at IS NULL)", name=op.f("ck_place_access_period_complete")
        ),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_place_access_positive_duration")),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_place_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["access_place_id"],
            ["place.id"],
            name=op.f("fk_place_access_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_place_access")),
    )
    op.create_index(
        "ix_place_access_permanent",
        "place_access",
        ["place_id"],
        unique=True,
        postgresql_where=sa.text("start_at IS NULL"),
    )
    op.execute(f"INSERT INTO place_access ({COLUMNS}) SELECT {COLUMNS} FROM temporary_access")  # noqa: S608 - constant
    op.execute(
        "INSERT INTO place_access (id, place_id, access_place_id, access_minutes) "
        "SELECT gen_random_uuid(), id, access_place_id, access_minutes FROM place "
        "WHERE access_place_id IS NOT NULL"
    )
    op.drop_column("place", "access_minutes")
    op.drop_column("place", "access_place_id")
    op.drop_table("temporary_access")


def downgrade() -> None:
    op.add_column("place", sa.Column("access_place_id", sa.String(length=50), nullable=True))
    op.add_column("place", sa.Column("access_minutes", sa.Integer(), nullable=True))
    op.execute(
        "UPDATE place SET access_place_id = a.access_place_id, access_minutes = a.access_minutes "
        "FROM place_access a WHERE a.place_id = place.id AND a.start_at IS NULL"
    )
    timestamp = sa.DateTime(timezone=True)
    op.create_table(  # as 0013 and 0032 left it
        "temporary_access",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=False),
        sa.Column("access_place_id", sa.String(length=50), nullable=False),
        sa.Column("access_minutes", sa.Integer(), nullable=False),
        sa.Column("start_at", timestamp, nullable=False),
        sa.Column("end_at", timestamp, nullable=False),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_temporary_access_positive_duration")),
        sa.CheckConstraint(
            "access_minutes > 0", name=op.f("ck_temporary_access_access_minutes_positive")
        ),
        sa.CheckConstraint(
            "access_place_id <> place_id", name=op.f("ck_temporary_access_access_other")
        ),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_temporary_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["access_place_id"],
            ["place.id"],
            name=op.f("fk_temporary_access_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_temporary_access")),
    )
    op.execute(
        f"INSERT INTO temporary_access ({COLUMNS}) SELECT {COLUMNS} FROM place_access "  # noqa: S608 - constant
        "WHERE start_at IS NOT NULL"
    )
    op.drop_table("place_access")
    op.create_foreign_key(
        op.f("fk_place_access_place_id_place"),
        "place",
        "place",
        ["access_place_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    for name, check in PLACE_CHECKS.items():
        op.create_check_constraint(op.f(f"ck_place_{name}"), "place", check)
