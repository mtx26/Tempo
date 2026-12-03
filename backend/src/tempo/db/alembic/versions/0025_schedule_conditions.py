"""schedule conditions (table ``slot``)

One mechanism, the conditions (ARCHITECTURE.md §5, §8), replaces the study windows
(``availability_window``), the category windows (``category_window``), the dated exceptions
(``availability_exception``), the activity hours (setting ``activity_hours`` and its temporary
values), the coach's suggested day (``activity.preferred_day``), the preferred start
(``activity.preferred_start_at``), the order of the coach's week (``activity.sequence_group``,
``sequence_index``) and the dark computed by the planner. A condition is wanted or avoided,
strict (``weight`` NULL) or soft with a weight, on everything flexible, one category or one
activity, over ranges (one of them suffices). ``trips`` and ``criteria`` are kept for the
conditions of the journeys (not used yet).

Upgrade (local wall clock, timezone ``TEMPO_TIMEZONE``, Europe/Brussels by default):
- the study windows become ONE wanted soft condition (weight 15 000) of the category study, a
  range per window; the windows of a category one such condition of that category: the
  windows were hard, they are preferences now (approved change);
- an unavailability becomes an avoided strict condition (same id, same scope, its reason as
  note); an extra time a dated range of the conditions it widens (study when it applies to all
  or to the study, each category that has windows when it applies to all or to it); its
  reason is lost; a past one (its day before today) is dropped, as the former code ignored it;
- the activity hours become the avoided strict condition « Nuit » for everything, ranges
  [{end: opening}, {start: closing}]; nothing allowed becomes forbidden: a window or an extra
  time beyond these hours reduces the night (ranges by weekday, dated ranges for the day of an
  extra time), and the temporary activity hours give the night of their days from today (a
  day belongs to a temporary period when its noon does, the former rule) in dated ranges;
- ``preferred_day`` becomes a wanted soft condition of the activity, source coach, on that
  weekday; ``preferred_start_at`` a wanted soft condition of the activity on that weekday from
  that time for its duration, source coach for an activity of the coach (weekly plan, e-mail),
  else user;
- in a group (``sequence_group``, by ``sequence_index``; never the sessions of a task, all
  alike), every session but the first gets an avoided strict condition, source coach, with a
  range {after: id} for each earlier one;
- every active flexible outdoor training gets a wanted condition per local day of its window,
  sunrise to sunset at its place (else the first residence), weight 30 000, source daylight;
- the setting ``activity_hours`` and the temporary activity hours are deleted (the temporary
  transport preferences stay).

Downgrade (what the former schema can hold; the rest is lost):
- the undated ranges of a weekday of the wanted soft conditions of the study (of a category)
  become study (category) windows, one per weekday; their ranges of one or several whole days
  with hours, available extra time of that kind (study, category);
- an avoided strict condition of everything or of a category, made of ranges of days with
  hours, unavailability (its id for its first day, its note as reason);
- the night made of exactly [{end: opening}, {start: closing}] gives the activity hours back;
- a wanted soft condition of an activity on one weekday gives its ``preferred_day`` (the date
  of that weekday in its window), with a time its ``preferred_start_at``; the {after} ranges
  give the groups back (index: the number of earlier sessions, group: the coach's week);
- every other condition (daylight, other forms, the temporary night) is lost; ids made from the
  condition's id and the range's rank where one condition gives several rows.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-04 09:00:00

"""

import hashlib
import json
import os
import uuid
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | Sequence[str] | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVITY_HOURS = {"start": "06:00", "end": "22:00"}
"""The default of the former setting ``activity_hours``."""
PREFERRED = 15_000
DAYLIGHT = 30_000
COACH_SOURCES = ("coach_plan", "email", "email_llm")
CATEGORIES = ("study", "training", "personal", "task")
NIGHT = "Nuit"
"""The note of the night: the activity hours come back from it."""
DAY = 1440

type Span = tuple[int, int]


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TEMPO_TIMEZONE", "Europe/Brussels"))


def _hm(minutes: int) -> str:
    return "24:00" if minutes == DAY else f"{minutes // 60:02d}:{minutes % 60:02d}"


def _minutes(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def _hours(start: int, end: int) -> dict[str, str]:
    """The hours of a range (none at midnight or at the end of the day)."""
    return {**({"start": _hm(start)} if start else {}), **({"end": _hm(end)} if end < DAY else {})}


def _subtract(spans: list[Span], removed: list[Span]) -> list[Span]:
    result: list[Span] = []
    for start, end in spans:
        cursor = start
        for r_start, r_end in sorted(removed):
            if r_end <= cursor or r_start >= end:
                continue
            if r_start > cursor:
                result.append((cursor, r_start))
            cursor = max(cursor, r_end)
        if cursor < end:
            result.append((cursor, end))
    return result


def _setting(conn: sa.Connection, key: str) -> Any:
    value = conn.scalar(sa.text("SELECT value FROM app_setting WHERE key = :key"), {"key": key})
    return None if value is None else value.get("value")


def _insert(conn: sa.Connection, **values: Any) -> None:
    row = {
        "id": uuid.uuid4(),
        "weight": None,
        "category": None,
        "activity_id": None,
        "source": "user",
        "note": "",
        **values,
    }
    conn.execute(
        sa.text(
            "INSERT INTO slot (id, wanted, weight, category, activity_id, ranges, source, note) "
            "VALUES (:id, :wanted, :weight, :category, :activity_id, CAST(:ranges AS jsonb), "
            ":source, :note)"
        ),
        {**row, "ranges": json.dumps(row["ranges"])},
    )


def _night(
    conn: sa.Connection,
    tz: ZoneInfo,
    windows: dict[int, list[Span]],
    extra: dict[date, list[Span]],
) -> list[dict[str, Any]]:
    """The ranges of the night: outside the activity hours (temporary ones on their days from
    today), less every window of its weekday and every extra time of its day."""
    hours = _setting(conn, "activity_hours") or ACTIVITY_HOURS
    temporary = [
        (datetime.fromisoformat(i["start"]), datetime.fromisoformat(i["end"]), i["value"])
        for i in _setting(conn, "temporary_preferences") or []
        if i.get("key") == "activity_hours"
    ]

    def hours_on(day: date) -> dict[str, str]:
        noon = datetime.combine(day, time(12), tzinfo=tz)
        return next((h for s, e, h in reversed(temporary) if s <= noon < e), hours)

    def night(day_hours: dict[str, str], weekday: int, day: date | None = None) -> list[Span]:
        opens, closes = _minutes(day_hours["start"]), _minutes(day_hours["end"])
        base = [s for s in ((0, opens), (closes, DAY)) if s[1] > s[0]]
        return _subtract(base, windows.get(weekday, []) + (extra.get(day, []) if day else []))

    weekly = {w: night(hours, w) for w in range(7)}
    candidates = set(extra)
    for start, end, _ in temporary:
        day = start.astimezone(tz).date()
        while day <= end.astimezone(tz).date():
            candidates.add(day)
            day += timedelta(days=1)
    special = {}
    today = datetime.now(tz).date()  # past days: the former code ignored them
    for day in sorted(d for d in candidates if d >= today):
        found = night(hours_on(day), day.weekday(), day)
        if found != weekly[day.weekday()]:
            special[day] = found
    runs: list[tuple[date, date, list[Span]]] = []
    for day, spans in sorted(special.items()):
        if runs and runs[-1][1] + timedelta(days=1) == day and runs[-1][2] == spans:
            runs[-1] = (runs[-1][0], day, spans)
        else:
            runs.append((day, day, spans))

    def every_week(bounds: dict[str, str]) -> list[dict[str, Any]]:
        groups: dict[tuple[Span, ...], list[int]] = {}
        for weekday, spans in weekly.items():
            groups.setdefault(tuple(spans), []).append(weekday)
        return [
            {**({} if len(days) == 7 else {"days": days}), **_hours(*span), **bounds}
            for spans, days in groups.items()
            for span in spans
        ]

    ranges: list[dict[str, Any]] = []
    after: date | None = None
    for first, last, spans in runs:
        until = first - timedelta(days=1)
        if after is None or after <= until:
            gap = {"to": until.isoformat()}
            ranges += every_week(gap if after is None else {"from": after.isoformat(), **gap})
        bounds = {"from": first.isoformat(), "to": last.isoformat()}
        ranges += [{**_hours(*span), **bounds} for span in spans]
        after = last + timedelta(days=1)
    return ranges + every_week({} if after is None else {"from": after.isoformat()})


def _daylight(conn: sa.Connection, tz: ZoneInfo) -> None:
    from astral import Observer
    from astral.sun import sun

    alternation = _setting(conn, "residence_alternation") or {}
    first = (alternation.get("residences") or [None])[0]
    places = {
        pid: (lat, lon)
        for pid, lat, lon in conn.execute(sa.text("SELECT id, latitude, longitude FROM place"))
    }
    trainings = conn.execute(
        sa.text(
            "SELECT id, place_id, earliest_start_at, latest_end_at FROM activity WHERE "
            "kind = 'training' AND scheduling = 'flexible' AND status = 'active' AND NOT indoor"
        )
    )
    for activity_id, place_id, earliest, latest in trainings:
        where = places.get(place_id) or places.get(first)
        if where is None:
            continue
        observer = Observer(*where)
        day = earliest.astimezone(tz).date()
        while datetime.combine(day, time(0), tzinfo=tz) < latest:
            times = sun(observer, date=day, tzinfo=tz)
            _insert(
                conn,
                wanted=True,
                weight=DAYLIGHT,
                activity_id=activity_id,
                source="daylight",
                ranges=[
                    {
                        "from": day.isoformat(),
                        "to": day.isoformat(),
                        "start": times["sunrise"].strftime("%H:%M"),
                        "end": times["sunset"].strftime("%H:%M"),
                    }
                ],
            )
            day += timedelta(days=1)


def upgrade() -> None:
    op.create_table(
        "slot",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("wanted", sa.Boolean(), nullable=False),
        sa.Column("weight", sa.Integer(), nullable=True),
        sa.Column("category", sa.String(length=10), nullable=True),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("trips", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("criteria", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("ranges", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source", sa.String(length=10), server_default="user", nullable=False),
        sa.Column("note", sa.Text(), server_default="", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "category IS NULL OR activity_id IS NULL", name=op.f("ck_slot_one_scope")
        ),
        sa.CheckConstraint(
            "category IS NULL OR category IN ('study', 'training', 'personal', 'task')",
            name=op.f("ck_slot_category"),
        ),
        sa.CheckConstraint("NOT trips OR category IS NULL", name=op.f("ck_slot_trips_scope")),
        sa.CheckConstraint("(criteria IS NULL) = (NOT trips)", name=op.f("ck_slot_criteria")),
        sa.CheckConstraint("trips OR jsonb_array_length(ranges) > 0", name=op.f("ck_slot_ranges")),
        sa.CheckConstraint("weight IS NULL OR weight >= 0", name=op.f("ck_slot_weight")),
        sa.CheckConstraint("source IN ('user', 'coach', 'daylight')", name=op.f("ck_slot_source")),
        sa.ForeignKeyConstraint(
            ["activity_id"],
            ["activity.id"],
            name=op.f("fk_slot_activity_id_activity"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_slot")),
    )
    op.create_index(op.f("ix_slot_activity_id"), "slot", ["activity_id"])
    conn = op.get_bind()
    tz = _tz()
    windows: dict[str, list[tuple[int, int, int]]] = {}
    for kind, weekday, start, end in conn.execute(
        sa.text(
            "SELECT 'study', weekday, start_minute, end_minute FROM availability_window "
            "UNION ALL SELECT kind, weekday, start_minute, end_minute FROM category_window "
            "ORDER BY 1, 2, 3, 4"
        )
    ):
        windows.setdefault(kind, []).append((weekday, start, end))
    widened: dict[str, list[dict[str, Any]]] = {kind: [] for kind in windows}
    extra: dict[date, list[Span]] = {}
    today = datetime.now(tz).date()
    for exc_id, day, start, end, available, kind, reason in conn.execute(
        sa.text(
            "SELECT id, day, start_minute, end_minute, available, kind, reason "
            "FROM availability_exception ORDER BY day, start_minute, id"
        )
    ):
        dated = {"from": day.isoformat(), "to": day.isoformat(), **_hours(start, end)}
        if not available:
            _insert(conn, id=exc_id, wanted=False, category=kind, ranges=[dated], note=reason)
            continue
        if day < today:
            continue  # past extra time: the former code ignored it
        extra.setdefault(day, []).append((start, end))
        for widens in widened if kind is None else [kind]:
            if widens in widened:
                widened[widens].append(dated)
    for kind, rows in windows.items():
        ranges = [{"days": [weekday], **_hours(start, end)} for weekday, start, end in rows]
        _insert(
            conn,
            wanted=True,
            weight=PREFERRED,
            category=kind,
            ranges=ranges + widened[kind],
        )
    every: dict[int, list[Span]] = {}
    for rows in windows.values():
        for weekday, start, end in rows:
            every.setdefault(weekday, []).append((start, end))
    night = _night(conn, tz, every, extra)
    if night:  # none when the windows cover every hour of every day
        _insert(conn, wanted=False, ranges=night, note=NIGHT)
    coach = conn.execute(
        sa.text(
            "SELECT id, source, duration_minutes, preferred_day, preferred_start_at FROM activity "
            "WHERE preferred_day IS NOT NULL OR preferred_start_at IS NOT NULL ORDER BY id"
        )
    )
    for activity_id, source, duration, day, start in coach:
        if day is not None:
            ranges = [{"days": [day.weekday()]}]
            _insert(
                conn,
                wanted=True,
                weight=PREFERRED,
                activity_id=activity_id,
                source="coach",
                ranges=ranges,
            )
        if start is not None:
            local = start.astimezone(tz)
            begins = local.hour * 60 + local.minute
            hours = {"start": _hm(begins)}
            if duration:
                hours["end"] = _hm(min(begins + duration, DAY))
            _insert(
                conn,
                wanted=True,
                weight=PREFERRED,
                activity_id=activity_id,
                source="coach" if source in COACH_SOURCES else "user",
                ranges=[{"days": [local.weekday()], **hours}],
            )
    groups: dict[str, list[uuid.UUID]] = {}
    for activity_id, group in conn.execute(
        sa.text(
            "SELECT id, sequence_group FROM activity WHERE sequence_group IS NOT NULL AND "
            "sequence_group NOT LIKE 'task:%' ORDER BY sequence_group, sequence_index, "
            "created_at, id"
        )
    ):
        groups.setdefault(group, []).append(activity_id)
    for members in groups.values():
        for index, activity_id in enumerate(members[1:], start=1):
            _insert(
                conn,
                wanted=False,
                activity_id=activity_id,
                source="coach",
                ranges=[{"after": str(before)} for before in members[:index]],
            )
    _daylight(conn, tz)
    op.execute("DELETE FROM app_setting WHERE key = 'activity_hours'")
    op.execute(
        "UPDATE app_setting SET value = jsonb_set(value, '{value}', COALESCE(("
        "SELECT jsonb_agg(item ORDER BY n) "
        "FROM jsonb_array_elements(value->'value') WITH ORDINALITY AS e(item, n) "
        "WHERE item->>'key' IS DISTINCT FROM 'activity_hours'), '[]'::jsonb)) "
        "WHERE key = 'temporary_preferences' AND jsonb_typeof(value->'value') = 'array'"
    )
    op.drop_table("availability_window")
    op.drop_table("category_window")
    op.drop_table("availability_exception")
    for column in ("preferred_start_at", "sequence_group", "sequence_index", "preferred_day"):
        op.drop_column("activity", column)


def _row_id(condition: uuid.UUID, rank: int) -> uuid.UUID:
    """The id of the ``rank``-th row a condition gives back."""
    return uuid.UUID(hashlib.md5(f"{condition}:{rank}".encode()).hexdigest())  # noqa: S324


def _days(item: dict[str, Any]) -> list[date]:
    """The days of a dated range (dates only), else none."""
    first, last = item.get("from"), item.get("to")
    if not isinstance(first, str) or not isinstance(last, str) or "T" in first + last:
        return []
    day, until = date.fromisoformat(first), date.fromisoformat(last)
    found = []
    while day <= until:
        found.append(day)
        day += timedelta(days=1)
    return found


def _span(item: dict[str, Any]) -> tuple[int, int]:
    return _minutes(item.get("start", "00:00")), _minutes(item.get("end", "24:00"))


def _local_day(start: datetime, latest: datetime, weekday: int, tz: ZoneInfo) -> date | None:
    """The first day of that weekday in the window of an activity."""
    day = start.astimezone(tz).date()
    for _ in range(7):
        if day.weekday() == weekday:
            return day if datetime.combine(day, time(0), tzinfo=tz) < latest else None
        day += timedelta(days=1)
    return None


def _preferred(conn: sa.Connection, act: Any, ranges: list[dict[str, Any]], tz: ZoneInfo) -> None:
    """A wanted soft condition of an activity on one weekday: its ``preferred_day``, with a
    time its ``preferred_start_at`` (the day of that weekday in its window)."""
    if len(ranges) != 1 or set(ranges[0]) - {"days", "start", "end"}:
        return
    (item,) = ranges
    days = item.get("days") or []
    if len(days) != 1:
        return
    day = _local_day(act.earliest_start_at, act.latest_end_at, days[0], tz)
    if day is None:
        return
    if "start" in item:
        value: Any = datetime.combine(day, time.fromisoformat(item["start"]), tzinfo=tz)
        column = "preferred_start_at"
    elif "end" not in item:
        value, column = day, "preferred_day"
    else:
        return
    conn.execute(
        sa.text(f"UPDATE activity SET {column} = :value WHERE id = :id"),  # noqa: S608 - constant
        {"value": value, "id": act.id},
    )


def _rows(
    conn: sa.Connection,
    cid: uuid.UUID,
    wanted: bool,
    weight: int | None,
    category: str | None,
    ranges: list[dict[str, Any]],
    note: str,
) -> None:
    """The windows and exceptions a condition of everything or of a category gives back: a
    wanted soft one of a category, its windows (undated ranges) and extra time (ranges of
    whole days with hours); an avoided strict one, unavailability (ranges of days)."""
    if not wanted and weight is None:
        days = [
            (day, *_span(item))
            for item in ranges
            if set(item) <= {"from", "to", "start", "end"}
            for day in _days(item)
        ]
        for n, (day, start, end) in enumerate(days):
            conn.execute(
                sa.text(
                    "INSERT INTO availability_exception (id, day, start_minute, end_minute, "
                    "available, kind, reason) VALUES (:id, :day, :start, :end, false, :kind, "
                    ":reason)"
                ),
                {
                    "id": cid if n == 0 else _row_id(cid, n),
                    "day": day,
                    "start": start,
                    "end": end,
                    "kind": category,
                    "reason": note,
                },
            )
        return
    if not wanted or weight is None or category is None:
        return
    for rank, item in enumerate(ranges):
        start, end = _span(item)
        if set(item) <= {"days", "start", "end"}:
            for weekday in item.get("days") or range(7):
                conn.execute(
                    sa.text(
                        "INSERT INTO availability_window (id, weekday, start_minute, end_minute) "
                        "VALUES (:id, :weekday, :start, :end)"
                        if category == "study"
                        else "INSERT INTO category_window (id, kind, weekday, start_minute, "
                        "end_minute) VALUES (:id, :kind, :weekday, :start, :end)"
                    ),
                    {
                        "id": _row_id(cid, rank * 7 + weekday),
                        "kind": category,
                        "weekday": weekday,
                        "start": start,
                        "end": end,
                    },
                )
        elif set(item) <= {"from", "to", "start", "end"}:
            for n, day in enumerate(_days(item)):
                conn.execute(
                    sa.text(
                        "INSERT INTO availability_exception (id, day, start_minute, end_minute, "
                        "available, kind) VALUES (:id, :day, :start, :end, true, :kind)"
                    ),
                    {
                        "id": _row_id(cid, rank * 1000 + n),
                        "day": day,
                        "start": start,
                        "end": end,
                        "kind": category,
                    },
                )


def downgrade() -> None:
    op.create_table(
        "availability_window",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "end_minute > start_minute", name=op.f("ck_availability_window_positive_duration")
        ),
        sa.CheckConstraint(
            "start_minute >= 0 AND end_minute <= 1440",
            name=op.f("ck_availability_window_minute_range"),
        ),
        sa.CheckConstraint(
            "weekday BETWEEN 0 AND 6", name=op.f("ck_availability_window_weekday_range")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_availability_window")),
    )
    op.create_table(
        "category_window",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('training', 'personal', 'task')", name=op.f("ck_category_window_kind")
        ),
        sa.CheckConstraint(
            "weekday BETWEEN 0 AND 6", name=op.f("ck_category_window_weekday_range")
        ),
        sa.CheckConstraint(
            "end_minute > start_minute", name=op.f("ck_category_window_positive_duration")
        ),
        sa.CheckConstraint(
            "start_minute >= 0 AND end_minute <= 1440",
            name=op.f("ck_category_window_minute_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_category_window")),
    )
    op.create_table(
        "availability_exception",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), server_default="", nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=True),
        sa.CheckConstraint(
            "end_minute > start_minute", name=op.f("ck_availability_exception_positive_duration")
        ),
        sa.CheckConstraint(
            "start_minute >= 0 AND end_minute <= 1440",
            name=op.f("ck_availability_exception_minute_range"),
        ),
        sa.CheckConstraint(
            "kind IS NULL OR kind IN ('study', 'training', 'personal', 'task')",
            name=op.f("ck_availability_exception_kind"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_availability_exception")),
    )
    op.add_column(
        "activity", sa.Column("preferred_start_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("activity", sa.Column("sequence_group", sa.String(length=100), nullable=True))
    op.add_column("activity", sa.Column("sequence_index", sa.Integer(), nullable=True))
    op.add_column("activity", sa.Column("preferred_day", sa.Date(), nullable=True))
    conn = op.get_bind()
    tz = _tz()
    activities = {
        row.id: row
        for row in conn.execute(
            sa.text("SELECT id, earliest_start_at, latest_end_at, source, source_ref FROM activity")
        )
    }
    after: dict[uuid.UUID, list[uuid.UUID]] = {}
    conditions = conn.execute(
        sa.text(
            "SELECT id, wanted, weight, category, activity_id, ranges, note FROM slot "
            "WHERE NOT trips ORDER BY created_at, id"
        )
    )
    for cid, wanted, weight, category, activity_id, ranges, note in conditions:
        if activity_id is not None:
            if not wanted and weight is None and all("after" in r for r in ranges):
                after[activity_id] = [uuid.UUID(r["after"]) for r in ranges]
            elif wanted and weight is not None:
                _preferred(conn, activities[activity_id], ranges, tz)
        elif not wanted and weight is None and note == NIGHT:
            if [set(r) for r in ranges] == [{"end"}, {"start"}]:
                hours = {"start": ranges[0]["end"], "end": ranges[1]["start"]}
                conn.execute(
                    sa.text(
                        "INSERT INTO app_setting (key, value) VALUES ('activity_hours', "
                        "CAST(:value AS jsonb)) ON CONFLICT (key) DO NOTHING"
                    ),
                    {"value": json.dumps({"value": hours})},
                )
        elif category is None or category in CATEGORIES:
            _rows(conn, cid, wanted, weight, category, ranges, note)
    roots: dict[uuid.UUID, uuid.UUID] = {}
    for activity_id, before in sorted(after.items(), key=lambda item: len(item[1])):
        first = next((b for b in before if b not in after), before[0])
        roots[activity_id] = roots.get(first, first)
    for activity_id, root in [*roots.items(), *((r, r) for r in set(roots.values()))]:
        known = activities.get(root)
        if known is None:
            continue
        group = (
            f"coach_plan:{known.source_ref.split(':')[0]}"
            if known.source == "coach_plan" and known.source_ref
            else f"order:{root}"
        )
        conn.execute(
            sa.text(
                "UPDATE activity SET sequence_group = :group, sequence_index = :index "
                "WHERE id = :id"
            ),
            {"group": group, "index": len(after.get(activity_id, [])), "id": activity_id},
        )
    op.drop_index(op.f("ix_slot_activity_id"), table_name="slot")
    op.drop_table("slot")
