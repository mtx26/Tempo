"""base locations in a table, one row per place and rhythm

Step 3 of the places unification (request of 04/12, answers 1 to 4, 9, 11 and 12 of the user):
the residence alternation (setting ``residence_alternation``: residences in rotation order, a
stated change day ``first_day``, ``period_days``, ``switch_at``) becomes rows of
``base_location``: ``place_id`` for ``length_days`` days every ``every_days`` days, one period
starting on ``start_day`` (the rhythm runs before it too). Rhythms may be unequal and a place may
have several rows; the rows give exactly one place to every day, checked when they are written.

Upgrade: residence ``i`` of ``n`` becomes the row (``first_day + i·period_days``,
``period_days``, ``n·period_days``): the same residence every day and the same change days. An
alternation naming a deleted place, or the same residence twice, was not read by the
application: no row. The time stated for
every change (``switch_at``) becomes the setting ``residence_switch_at``. The times stated for
one date (setting ``residence_switches``) are dropped: only the time of every change remains
(answers 4 and 11); a change day without class nor that time is asked again.

Downgrade: rows that form an equal rotation (one row per place, one length, a cycle of that
length times the number of rows, starts one length apart) go back to the setting, the earliest
start as ``first_day``. Anything else (unequal rhythms, several rows of one place, or a time of
every change without any row) cannot be stated by the former setting: the downgrade refuses
rather than lose it.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-07 12:00:00

"""

import json
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | Sequence[str] | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ALTERNATION = "residence_alternation"
SWITCHES = "residence_switches"
SWITCH_AT = "residence_switch_at"


def _setting(conn: sa.Connection, key: str) -> Any:
    raw = conn.execute(sa.text("SELECT value FROM app_setting WHERE key = :k"), {"k": key}).scalar()
    return None if raw is None else raw.get("value")


def _set(conn: sa.Connection, key: str, value: Any) -> None:
    conn.execute(
        sa.text("INSERT INTO app_setting (key, value) VALUES (:k, CAST(:v AS jsonb))"),
        {"k": key, "v": json.dumps({"value": value})},
    )


def _drop_settings(conn: sa.Connection, *keys: str) -> None:
    for key in keys:
        conn.execute(sa.text("DELETE FROM app_setting WHERE key = :k"), {"k": key})


def upgrade() -> None:
    op.create_table(
        "base_location",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=False),
        sa.Column("start_day", sa.Date(), nullable=False),
        sa.Column("length_days", sa.Integer(), nullable=False),
        sa.Column("every_days", sa.Integer(), nullable=False),
        sa.CheckConstraint("length_days >= 1", name=op.f("ck_base_location_length_positive")),
        sa.CheckConstraint("every_days >= length_days", name=op.f("ck_base_location_within_cycle")),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_base_location_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_base_location")),
    )
    conn = op.get_bind()
    alternation = _setting(conn, ALTERNATION) or {}
    residences = alternation.get("residences") or []
    known = set(conn.execute(sa.text("SELECT id FROM place")).scalars())
    if residences and set(residences) <= known and len(set(residences)) == len(residences):
        first, period = (
            date.fromisoformat(alternation["first_day"]),
            int(alternation["period_days"]),
        )
        for i, place in enumerate(residences):
            conn.execute(
                sa.text(
                    "INSERT INTO base_location (id, place_id, start_day, length_days, every_days) "
                    "VALUES (gen_random_uuid(), :place, :start, :length, :every)"
                ),
                {
                    "place": place,
                    "start": first + timedelta(days=i * period),
                    "length": period,
                    "every": len(residences) * period,
                },
            )
    if alternation.get("switch_at"):
        _set(conn, SWITCH_AT, alternation["switch_at"])
    _drop_settings(conn, ALTERNATION, SWITCHES)


def downgrade() -> None:
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT place_id, start_day, length_days, every_days FROM base_location "
            "ORDER BY start_day"
        )
    ).all()
    switch_at = _setting(conn, SWITCH_AT)
    if rows:
        length = rows[0].length_days
        cycle = length * len(rows)
        first = rows[0].start_day
        turns = {(r.start_day - first).days % cycle: r.place_id for r in rows}
        if (
            any((r.length_days, r.every_days) != (length, cycle) for r in rows)
            or len({r.place_id for r in rows}) != len(rows)
            or sorted(turns) != [i * length for i in range(len(rows))]
        ):
            raise RuntimeError(
                "downgrade refused: the base locations are not an equal rotation, the former "
                "setting residence_alternation cannot state them (nothing would be kept)"
            )
        _drop_settings(conn, ALTERNATION)
        _set(
            conn,
            ALTERNATION,
            {
                "residences": [turns[offset] for offset in sorted(turns)],
                "first_day": first.isoformat(),
                "switch_at": switch_at,
                "period_days": length,
            },
        )
    elif switch_at:
        raise RuntimeError(
            "downgrade refused: a time of every change without base location cannot be kept by "
            "the former setting residence_alternation"
        )
    _drop_settings(conn, SWITCH_AT)
    op.drop_table("base_location")
