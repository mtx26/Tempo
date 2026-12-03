"""trip conditions (table ``slot``, ``trips``)

The transport preferences (setting ``transport_preferences``, permanent, and their temporary
values in ``temporary_preferences``) become conditions of the journeys (ARCHITECTURE.md §5,
§7): ``trips`` true, every journey, wanted, strict (``weight`` NULL) or soft (weight 15 000),
the criteria in ``criteria``, when they apply in ``ranges`` (dated periods; none: always).

Upgrade (local wall clock, timezone ``TEMPO_TIMEZONE``, Europe/Brussels by default):
- a permanent preference becomes a condition without ranges, its name as note; line, mode,
  stop and max_transfers are kept, a boarding time t becomes the window [t - 15, t + 15]
  (two windows across midnight), the origin and destination place names the place ids (a
  place of that name each, ignoring case: one condition per place when several share it);
  a preference whose place no place has was never applied: dropped, logged;
- a temporary preference is the same condition over the period ``{from, to}`` (local instants,
  ``to`` excluded); one that replaced a preference of the same name, or disabled it (None),
  cuts the period out of that preference's ranges (``{to: start}``, ``{from: end}``, the same
  instants: no overlap): what it replaced no longer applies then. Limit case lost: a temporary
  preference of the same name limited to a place, or to a place no place has, now cuts the
  permanent one on every route. A temporary preference entirely past (its end before the
  migration) is ignored, as the former code ignored it;
- both settings are deleted (``temporary_preferences`` held only transport preferences).

Downgrade (what the former settings can hold; the rest is lost, logged): every wanted trip
condition of every journey, its ranges dated periods only, whose criteria the former
preference has (a window of 30 min, or two of 30 min around midnight, gives back its boarding
time; place ids their names): without ranges, or with ranges from always to always cut by
periods, a permanent preference named after its note (and a None temporary value over each
cut); with bounded periods, a temporary preference over each. A condition of an activity's
journeys, avoided, with weekdays, a via stop, a departure or arrival time is lost; a weight
becomes the former soft preference (weights did not exist).

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-04 15:00:00

"""

import itertools
import json
import logging
import os
import uuid
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | Sequence[str] | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PREFERRED = 15_000
TOLERANCE = 15
"""A former boarding time matched departures this close (minutes)."""
DAY = 1440
LOG = logging.getLogger("alembic.runtime.migration")

type Period = tuple[str | None, str | None]
"""From (included) and to (excluded), local instants ``YYYY-MM-DDTHH:MM``; None: unbounded."""


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TEMPO_TIMEZONE", "Europe/Brussels"))


def _hm(minutes: int) -> str:
    return "24:00" if minutes == DAY else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _minutes(text: str) -> int:
    hours, minutes = text.split(":")[:2]
    return int(hours) * 60 + int(minutes)


def _setting(conn: sa.Connection, key: str) -> Any:
    value = conn.scalar(sa.text("SELECT value FROM app_setting WHERE key = :key"), {"key": key})
    return None if value is None else value.get("value")


def _local(text: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(text).astimezone(tz).strftime("%Y-%m-%dT%H:%M")


def _boarding(departure: str) -> list[dict[str, str]]:
    low, high = _minutes(departure) - TOLERANCE, _minutes(departure) + TOLERANCE
    if low < 0:
        return [{"start": _hm(low + DAY), "end": "24:00"}, {"start": "00:00", "end": _hm(high)}]
    if high >= DAY:
        return [{"start": _hm(low), "end": "24:00"}, {"start": "00:00", "end": _hm(high - DAY)}]
    return [{"start": _hm(low), "end": _hm(high)}]


def _cut(periods: list[Period], start: str, end: str) -> list[Period]:
    """``periods`` less [start, end)."""
    kept: list[Period] = []
    for first, last in periods:
        if first is None or first < start:
            kept.append((first, start if last is None else min(last, start)))
        if last is None or last > end:
            kept.append((end if first is None else max(first, end), last))
    return [(f, t) for f, t in kept if f is None or t is None or f < t]


def upgrade() -> None:
    conn = op.get_bind()
    tz = _tz()
    places: dict[str, list[str]] = {}
    for place_id, name in conn.execute(sa.text("SELECT id, name FROM place ORDER BY id")):
        places.setdefault(name.casefold(), []).append(place_id)
    rows: list[dict[str, Any]] = []
    named: dict[str, list[dict[str, Any]]] = {}

    def add(name: str, rule: dict[str, Any], period: Period) -> None:
        criteria: dict[str, Any] = {
            k: rule[k] for k in ("line", "mode", "stop", "max_transfers") if rule.get(k) is not None
        }
        if rule.get("departure"):
            criteria["boarding"] = _boarding(rule["departure"])
        ends: list[list[str | None]] = []
        for key in ("origin", "destination"):
            found: list[str | None] = (
                [None] if rule.get(key) is None else [*places.get(rule[key].casefold(), [])]
            )
            if not found:
                LOG.warning(
                    "0026: transport preference %r dropped: no place named %r", name, rule[key]
                )
                return
            ends.append(found)
        for origin in ends[0]:
            for destination in ends[1]:
                row: dict[str, Any] = {
                    "weight": None if rule.get("strict") else PREFERRED,
                    "criteria": {
                        **criteria,
                        **({"from_place": origin} if origin else {}),
                        **({"to_place": destination} if destination else {}),
                    },
                    "periods": [period],
                    "note": name,
                }
                rows.append(row)
                named.setdefault(name, []).append(row)

    for name, rule in (_setting(conn, "transport_preferences") or {}).items():
        if rule is not None:
            add(name, rule, (None, None))
    now = datetime.now(tz)
    for item in _setting(conn, "temporary_preferences") or []:
        if item.get("key") != "transport_preferences":
            continue
        if datetime.fromisoformat(item["end"]) <= now:
            continue  # entirely past: the former code ignored it
        start, end = _local(item["start"], tz), _local(item["end"], tz)
        for name, rule in item["value"].items():
            for row in named.get(name, []):
                row["periods"] = _cut(row["periods"], start, end)
            if rule is not None:
                add(name, rule, (start, end))
    for row in rows:
        if not row["periods"]:
            continue  # replaced all along its periods: never applied
        ranges = [
            {**({"from": f} if f else {}), **({"to": t} if t else {})} for f, t in row["periods"]
        ]
        conn.execute(
            sa.text(
                "INSERT INTO slot (id, wanted, weight, trips, criteria, ranges, source, note) "
                "VALUES (:id, true, :weight, true, CAST(:criteria AS jsonb), "
                "CAST(:ranges AS jsonb), 'user', :note)"
            ),
            {
                "id": uuid.uuid4(),
                "weight": row["weight"],
                "criteria": json.dumps(row["criteria"]),
                "ranges": json.dumps([] if ranges == [{}] else ranges),
                "note": row["note"],
            },
        )
    op.execute(
        "DELETE FROM app_setting WHERE key IN ('transport_preferences', 'temporary_preferences')"
    )


def _departure(boarding: list[dict[str, str]]) -> str | None:
    """The former boarding time of a window of ±15 min (two around midnight), else None."""
    spans = [(_minutes(b["start"]), _minutes(b["end"])) for b in boarding]
    if len(spans) == 1 and spans[0][1] - spans[0][0] == 2 * TOLERANCE:
        center = spans[0][0] + TOLERANCE
    elif (
        len(spans) == 2
        and spans[0][1] == DAY
        and spans[1][0] == 0
        and DAY - spans[0][0] + spans[1][1] == 2 * TOLERANCE
    ):
        center = (spans[0][0] + TOLERANCE) % DAY
    else:
        return None
    return time(center // 60, center % 60).isoformat()


def _rule(criteria: dict[str, Any], weight: int | None, names: dict[str, str]) -> Any:
    """The former preference of these criteria, or None."""
    left = dict(criteria)
    rule: dict[str, Any] = {
        k: left.pop(k) for k in ("line", "mode", "stop", "max_transfers") if k in left
    }
    if "boarding" in left:
        departure = _departure(left.pop("boarding"))
        if departure is None:
            return None
        rule["departure"] = departure
    for key, former in (("from_place", "origin"), ("to_place", "destination")):
        if key in left:
            place = names.get(left.pop(key))
            if place is None:
                return None
            rule[former] = place
    if left:
        return None
    return {**rule, "strict": weight is None}


def _period(item: dict[str, Any]) -> Period | None:
    """A dated range as instants (a date: from its start, to the end of that day)."""
    if set(item) - {"from", "to"}:
        return None

    def bound(text: str | None, last: bool) -> str | None:
        if text is None or "T" in text:
            return text
        day = date.fromisoformat(text) + timedelta(days=int(last))
        return f"{day.isoformat()}T00:00"

    return bound(item.get("from"), False), bound(item.get("to"), True)


def downgrade() -> None:
    conn = op.get_bind()
    tz = _tz()
    names = {pid: name for pid, name in conn.execute(sa.text("SELECT id, name FROM place"))}
    permanent: dict[str, Any] = {}
    cuts: dict[tuple[str, str], dict[str, Any]] = {}
    temporary: dict[tuple[str, str], dict[str, Any]] = {}
    rows = conn.execute(
        sa.text(
            "SELECT id, wanted, weight, activity_id, criteria, ranges, note FROM slot "
            "WHERE trips ORDER BY created_at, id"
        )
    )
    for cid, wanted, weight, activity_id, criteria, ranges, note in rows:
        rule = _rule(criteria, weight, names) if wanted and activity_id is None else None
        found = [_period(item) for item in ranges]
        periods = sorted((p for p in found if p is not None), key=lambda p: p[0] or "")
        if rule is None or len(periods) < len(found):
            LOG.warning("0026 downgrade: trip condition %s lost (no former preference)", cid)
            continue
        name = note or f"condition_{str(cid)[:8]}"
        if not periods or (periods[0][0] is None and periods[-1][1] is None):
            while name in permanent:
                name += "_"
            permanent[name] = rule
            for (_, gap_start), (gap_end, _) in itertools.pairwise(periods):
                if gap_start is not None and gap_end is not None:
                    cuts.setdefault((gap_start, gap_end), {})[name] = None
        elif all(f is not None and t is not None for f, t in periods):
            for f, t in periods:
                assert f is not None and t is not None  # noqa: S101 - checked above
                values = temporary.setdefault((f, t), {})
                while name in values:
                    name += "_"
                values[name] = rule
        else:
            LOG.warning("0026 downgrade: trip condition %s lost (half-open period)", cid)
    items = [
        {
            "key": "transport_preferences",
            "value": {**cuts.get(period, {}), **temporary.get(period, {})},
            "start": datetime.fromisoformat(period[0]).replace(tzinfo=tz).isoformat(),
            "end": datetime.fromisoformat(period[1]).replace(tzinfo=tz).isoformat(),
        }
        for period in sorted(cuts.keys() | temporary.keys())
    ]
    for key, value in (("transport_preferences", permanent), ("temporary_preferences", items)):
        if value:
            conn.execute(
                sa.text(
                    "INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb)) "
                    "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
                ),
                {"key": key, "value": json.dumps({"value": value})},
            )
    op.execute("DELETE FROM slot WHERE trips")
