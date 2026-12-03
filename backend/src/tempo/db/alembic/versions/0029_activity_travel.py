"""the journeys of an activity: there, back and the place it leaves from replace ``remote``

Decision of the user (03/12): a journey always belongs to its activity, whose three fields say
whether a journey takes the user there (``travel_to``), whether the chain goes on from there
(``travel_back``; no: the user goes back by their own means and is at their base after it) and
where the journey there leaves from (``depart_place_id``; NULL: from where the chain is).

Upgrade: the three columns on ``activity`` (``travel_to`` and ``travel_back`` true by default,
``depart_place_id`` a place, set NULL when the place goes); ``remote`` goes. A remote activity
(no journey) goes there and back by the user's own means (``travel_to`` = ``travel_back`` =
false): an inexact equivalence, decided: the user is now on site during it and at their base
after it, where ``remote`` left it out of the chain. The same in the JSON holding activity
fields: series templates and proposals (the arguments and results of the steps of the
conversation's requests).

Downgrade: ``remote`` = neither there nor back; the departure place is lost (column and JSON
keys).

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-05 12:00:00

"""

import json
from collections.abc import Callable, Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | Sequence[str] | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DEPARTURE_KEYS = ("depart_from", "depart_place_id")
"""The departure place in a template (``depart_place_id``), in the arguments and results of a
step (``depart_from``)."""


def _upgrade(value: dict[str, Any]) -> dict[str, Any]:
    if "remote" not in value:
        return value
    out = {k: v for k, v in value.items() if k != "remote"}
    out["travel_to"] = out["travel_back"] = not value["remote"]
    return out


def _downgrade(value: dict[str, Any]) -> dict[str, Any]:
    keys = {"travel_to", "travel_back", *DEPARTURE_KEYS}
    if not keys & value.keys():
        return value
    out = {k: v for k, v in value.items() if k not in keys}
    if "travel_to" in value or "travel_back" in value:
        out["remote"] = not value.get("travel_to", True) and not value.get("travel_back", True)
    return out


def _json(how: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    """Every activity field ``how`` rewrites, wherever it lies in the templates and proposals."""

    def walk(value: Any) -> Any:
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, dict):
            return how({k: walk(v) for k, v in value.items()})
        return value

    conn = op.get_bind()
    for table, column in (("recurrence_series", "template"), ("proposal", "details")):
        rows = conn.execute(sa.text(f"SELECT id, {column} AS value FROM {table}")).all()  # noqa: S608
        for row in rows:
            changed = walk(row.value)
            if changed != row.value:
                conn.execute(
                    sa.text(f"UPDATE {table} SET {column} = CAST(:value AS jsonb) WHERE id = :id"),  # noqa: S608
                    {"id": row.id, "value": json.dumps(changed)},
                )


def upgrade() -> None:
    for name in ("travel_to", "travel_back"):
        op.add_column(
            "activity", sa.Column(name, sa.Boolean(), server_default="true", nullable=False)
        )
    op.add_column("activity", sa.Column("depart_place_id", sa.String(50), nullable=True))
    op.create_foreign_key(
        "fk_activity_depart_place_id_place",
        "activity",
        "place",
        ["depart_place_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.execute("UPDATE activity SET travel_to = false, travel_back = false WHERE remote")
    op.drop_column("activity", "remote")
    _json(_upgrade)


def downgrade() -> None:
    op.add_column(
        "activity", sa.Column("remote", sa.Boolean(), server_default="false", nullable=False)
    )
    op.execute("UPDATE activity SET remote = NOT travel_to AND NOT travel_back")
    op.drop_constraint("fk_activity_depart_place_id_place", "activity", type_="foreignkey")
    for name in ("depart_place_id", "travel_back", "travel_to"):
        op.drop_column("activity", name)
    _json(_downgrade)
