"""Domain operations shared by the API, the conversational assistant and the worker.

One implementation per business rule (no duplicate logic between HTTP routes and AI tools):

- work log: the work done on an activity of a work category (``const.WORK_CATEGORIES``) is the
  SUM of its ``work_log`` entries (idempotent by key; a correction is a negative entry); its
  rest is its duration less that sum (``remaining``); reaching its duration closes it;
- closing an activity (done or cancelled): every remaining planned session is cancelled;
  history (done sessions, work log) is kept;
- a session set at a time (``ActivityRow.part_of``) is an activity of one block that counts in
  the work of its task: open, its minutes are not placed elsewhere (``set_minutes``); done, they
  are logged on the task; missed or removed, they are the task's to place again;
- deleting an activity (``delete_activity``, the only way): the order ranges {after: id} that
  point to it go too;
- recurrence: RRULE series (python-dateutil) materialised as activity rows on a bounded
  horizon, wall-clock times in the series' timezone (DST-safe), each occurrence once (its
  original key): one cancelled or changed alone keeps its own row, never recreated nor
  rebuilt; editing one occurrence, the following ones or the whole series (a series replaced
  from one occurrence keeps the bounds of its rule); a recurring goal is a series whose
  occurrences last their period (``per``);
- conditions written for an activity by a source (the coach's day and order, the time the
  user gives it) replace only that source's conditions of the activity;
- an element of a service of the API (``source`` + ``source_ref``, e.g. the coach's sessions
  sent by coachbox) is written by ``upsert_from_source`` only: created, updated in place,
  never overwritten once the user protected it (a proposal when its source changed it); the
  classes of an imported calendar are written by its synchronisation alone
  (``sync.ics_repository``).
"""

import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.parser import parse
from dateutil.relativedelta import relativedelta
from dateutil.rrule import rrule, rrulestr
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tempo.const import CALENDAR_FUTURE, PREFERRED_WEIGHT
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    PlanItemRow,
    RecurrenceSeriesRow,
    ReminderRow,
    WorkLogRow,
    column_length,
)
from tempo.db.store import notify, propose
from tempo.domain.models import Range
from tempo.timeutil import local_midnight, utc

ACTIVE_STATES = ("active", "to_confirm")
REPORTED = ("done", "partial", "missed")
"""The outcomes of an activity or a session: done, partly done or missed."""


class DomainError(ValueError):
    """A request that breaks a business rule; the message is safe to show to the user."""


# --- work log ------------------------------------------------------------------------------------


def logged(session: Session, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The minutes of work logged on each of these activities, in one query (absent: none)."""
    query = (
        select(WorkLogRow.activity_id, func.sum(WorkLogRow.minutes))
        .where(WorkLogRow.activity_id.in_(list(ids)))
        .group_by(WorkLogRow.activity_id)
    )
    return {activity: int(minutes) for activity, minutes in session.execute(query)}


def remaining(row: ActivityRow, done: Mapping[uuid.UUID, int]) -> int | None:
    """The rest of an activity: its duration less its work (``done``, from ``logged``); None:
    duration unknown."""
    if row.duration_minutes is None:
        return None
    return max(0, row.duration_minutes - done.get(row.id, 0))


def set_minutes(session: Session, ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The minutes of the open sessions set at a time of each of these tasks (absent: none):
    work already placed, taken off what the planner places."""
    query = (
        select(ActivityRow.part_of, func.sum(ActivityRow.duration_minutes))
        .where(ActivityRow.part_of.in_(list(ids)), ActivityRow.status == "active")
        .group_by(ActivityRow.part_of)
    )
    return {task: int(minutes or 0) for task, minutes in session.execute(query) if task is not None}


def open_parts(session: Session, row: ActivityRow) -> list[ActivityRow]:
    """The open sessions set at a time of a task."""
    query = select(ActivityRow).where(
        ActivityRow.part_of == row.id, ActivityRow.status.in_(ACTIVE_STATES)
    )
    return list(session.scalars(query))


def end_parts(session: Session, row: ActivityRow) -> None:
    """The deadline of a task is that of its open sessions set at a time."""
    for part in open_parts(session, row):
        part.earliest_start_at = min(part.earliest_start_at, row.earliest_start_at)
        part.latest_end_at = row.latest_end_at


def record_work(
    session: Session,
    row: ActivityRow,
    minutes: int,
    *,
    now: datetime,
    block_id: uuid.UUID | None = None,
    key: str | None = None,
    note: str = "",
) -> bool:
    """Add a work-log entry (negative = correction): reaching its duration closes the activity
    (``done``), a correction below it re-opens one done.

    Returns False when ``key`` was already recorded (idempotent retry: nothing changes)."""
    if minutes == 0:
        raise DomainError("durée de travail nulle")
    done = logged(session, [row.id]).get(row.id, 0)
    if done + minutes < 0:
        raise DomainError(f"correction impossible : seulement {done} min enregistrées")
    statement = insert(WorkLogRow).values(
        id=uuid.uuid4(),
        activity_id=row.id,
        block_id=block_id,
        minutes=minutes,
        recorded_at=now,
        note=note,
        idempotency_key=key,
    )
    if key is not None:
        statement = statement.on_conflict_do_nothing(index_elements=["idempotency_key"])
    inserted = session.execute(statement.returning(WorkLogRow.id)).first() is not None
    left = remaining(row, logged(session, [row.id]))
    if left == 0:
        close(session, row, "done")
    elif left is not None and row.status == "done":
        row.status = "active"  # a correction re-opens work marked complete too early
    return inserted


def close(session: Session, row: ActivityRow, status: str) -> int:
    """The activity is done or cancelled: every remaining planned session is cancelled,
    never reported as missed, and its reminders with them; so are its sessions set at a time.
    Returns the number of sessions."""
    row.status = status
    parts = sum(close(session, part, "cancelled") for part in open_parts(session, row))
    if status != "partial":
        _cancel_reminders(session, row)
    planned = [s for s in row.sessions if s.state == "planned"]
    for planned_session in planned:
        planned_session.state = "cancelled"
    return len(planned) + parts


def _cancel_reminders(session: Session, row: ActivityRow) -> None:
    """The reminders of an activity closed or deleted, in the same change: undone together."""
    session.execute(
        update(ReminderRow)
        .where(
            ReminderRow.target_type == "activity",
            ReminderRow.target_id == str(row.id),
            ReminderRow.status == "active",
        )
        .values(status="cancelled")
    )


def complete_block(
    session: Session,
    block: PlanItemRow,
    now: datetime,
    minutes: int | None,
    *,
    key: str | None = None,
    note: str = "",
) -> int:
    """A session of a work activity reported done (fully, or the ``minutes`` the user says,
    more than its length included): logged once per session (``key``: of the request), on its
    task when it was set at a time."""
    length = int((block.end_at - block.start_at).total_seconds() // 60)
    if minutes is not None and minutes <= 0:
        raise DomainError("durée invalide : au moins 1 min pour cette séance")
    worked = length if minutes is None else minutes
    row = session.get(ActivityRow, block.activity_id)
    if row is None:
        raise DomainError("activité introuvable")
    block.state = "done" if worked >= length else "partial"
    if row.part_of is not None:
        close(session, row, block.state)
        row = session.get_one(ActivityRow, row.part_of)
    key = key or f"block:{block.id}"
    record_work(session, row, worked, now=now, block_id=block.id, key=key, note=note)
    return worked


def delete_activity(session: Session, row: ActivityRow) -> None:
    """Delete an activity (the only way): the order ranges {after: id} of the other
    conditions that point to it go too, a condition left without range with them; so do its
    sessions set at a time."""
    for part in session.scalars(select(ActivityRow).where(ActivityRow.part_of == row.id)):
        delete_activity(session, part)
    ref = {"after": str(row.id)}
    for condition in session.scalars(
        select(ConditionRow).where(ConditionRow.ranges.contains([ref]))
    ):
        condition.ranges = [r for r in condition.ranges if r != ref]
        if not condition.ranges:
            session.delete(condition)
    _cancel_reminders(session, row)
    session.delete(row)


# --- recurrence ----------------------------------------------------------------------------------

TEMPLATE_FIELDS = frozenset(
    {
        "title",
        "kind",
        "scheduling",
        "duration_minutes",
        "session_min",
        "session_max",
        "window_minutes",
        "time_minutes",
        "shift_minutes",
        "per",
        "place_id",
        "notes",
        "all_day",
        "busy",
        "travel_to",
        "travel_back",
        "depart_place_id",
        "indoor",
        "late_allowed",
    }
)


PERIODS = {
    "day": relativedelta(days=1),
    "week": relativedelta(weeks=1),
    "month": relativedelta(months=1),
}
"""The window of an occurrence of a recurring goal (template ``per``): its whole period."""
SHORTEST_PERIOD = {"day": 24 * 60, "week": 7 * 24 * 60, "month": 28 * 24 * 60}
"""Minutes of the shortest period of a recurring goal: a time it is held at (``time_minutes``)
ends within it, so within every period (a month: by the 28th at the latest)."""
RULES = {"day": "FREQ=DAILY", "week": "FREQ=WEEKLY", "month": "FREQ=MONTHLY"}
"""The rule of a recurring goal, from the start of a period (Monday, the 1st of a month)."""


def period_start(per: str, now: datetime, tz: ZoneInfo) -> datetime:
    """Local start of the day, week (Monday) or month containing ``now``."""
    today = now.astimezone(tz).date()
    if per == "week":
        today -= timedelta(days=today.weekday())
    elif per == "month":
        today = today.replace(day=1)
    return local_midnight(today, tz)


@dataclass(frozen=True, slots=True)
class Occurrence:
    key: str
    start: datetime


def occurrence_key(local_start: datetime) -> str:
    return local_start.replace(tzinfo=None).isoformat(timespec="minutes")


def _recurrence_rule(text: str, local_start: datetime) -> rrule:
    parts = text.upper().removeprefix("RRULE:").split(";")
    try:
        for index, part in enumerate(parts):
            if part.startswith("UNTIL="):
                until = parse(part.removeprefix("UNTIL="))
                if until.tzinfo is None:
                    until = until.replace(tzinfo=local_start.tzinfo)
                parts[index] = "UNTIL=" + until.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        rule = rrulestr(";".join(parts), dtstart=local_start)
    except (ValueError, TypeError) as exc:
        raise DomainError(f"règle de récurrence invalide : {exc}") from exc
    if not isinstance(rule, rrule):
        raise DomainError("règle de récurrence invalide")
    return rule


def recurrence_starts(
    text: str, anchor: datetime, tz: ZoneInfo, start: datetime, end: datetime
) -> list[datetime]:
    """Expand wall-clock occurrences within an exact half-open interval of instants."""
    rule = _recurrence_rule(text, anchor.astimezone(tz))
    lower = start.astimezone(tz) - timedelta(days=1)
    upper = end.astimezone(tz) + timedelta(days=1)
    start_utc, end_utc = start.astimezone(UTC), end.astimezone(UTC)
    found: list[datetime] = []
    for local in rule.xafter(lower, inc=True):
        if local >= upper:
            break
        if start_utc <= local.astimezone(UTC) < end_utc:
            found.append(local)
    return found


def _shift(series: RecurrenceSeriesRow) -> timedelta:
    """How far the series was moved from its rule, on the local clock (template
    ``shift_minutes``): its rule and the keys of its occurrences never change, so none is lost."""
    return timedelta(minutes=int(series.template.get("shift_minutes") or 0))


def _start(series: RecurrenceSeriesRow, key: str) -> datetime:
    """When the occurrence ``key`` of the series starts."""
    return (datetime.fromisoformat(key) + _shift(series)).replace(tzinfo=ZoneInfo(series.timezone))


def occurrences(series: RecurrenceSeriesRow, start: datetime, end: datetime) -> list[Occurrence]:
    tz, shift, day = ZoneInfo(series.timezone), _shift(series), timedelta(days=1)
    ruled = recurrence_starts(
        series.rrule, series.dtstart, tz, start - shift - day, end - shift + day
    )
    found = [Occurrence(key, _start(series, key)) for key in map(occurrence_key, ruled)]
    return [o for o in found if start <= o.start.astimezone(UTC) < end]


def starts_from(series: RecurrenceSeriesRow, start: datetime) -> bool:
    """Whether the series still has an occurrence starting at or after ``start``."""
    tz = ZoneInfo(series.timezone)
    rule = _recurrence_rule(series.rrule, series.dtstart.astimezone(tz))
    later = rule.xafter(start.astimezone(tz) - _shift(series) - timedelta(days=1), inc=True)
    return any(_start(series, occurrence_key(o)).astimezone(UTC) >= start for o in later)


def validate_rrule(rule: str) -> str:
    text = rule.strip().upper().removeprefix("RRULE:")
    if not text or "\n" in text or "\r" in text:
        raise DomainError("règle de récurrence invalide")
    _recurrence_rule(text, datetime(2026, 1, 1, tzinfo=UTC))
    if {"FREQ=SECONDLY", "FREQ=MINUTELY", "FREQ=HOURLY"}.intersection(text.split(";")):
        raise DomainError("récurrence trop fréquente (au plus quotidienne)")
    return text


def _apply_template(row: ActivityRow, template: dict[str, Any], start: datetime) -> None:
    duration = int(template.get("duration_minutes") or 0)
    if duration <= 0:
        raise DomainError("durée de l'occurrence inconnue")
    window = max(duration, int(template.get("window_minutes") or duration))
    row.kind = template.get("kind", "personal")
    row.title = str(template.get("title", "Événement"))[: column_length(ActivityRow.title)]
    row.notes = str(template.get("notes", ""))
    row.scheduling = template.get("scheduling", "fixed")
    row.duration_minutes = duration
    row.earliest_start_at = start
    row.latest_end_at = start + timedelta(minutes=duration if row.scheduling == "fixed" else window)
    if template.get("per") in PERIODS:  # a recurring goal: its whole period (wall clock)
        row.latest_end_at = start + PERIODS[template["per"]]
    row.session_min, row.session_max = template.get("session_min"), template.get("session_max")
    row.place_id = template.get("place_id")
    row.all_day = bool(template.get("all_day", False))
    row.busy = bool(template.get("busy", True))
    row.travel_to = bool(template.get("travel_to", True))
    row.travel_back = bool(template.get("travel_back", True))
    row.depart_place_id = template.get("depart_place_id")
    # Absent from templates stored before this field was part of them: keep the row's value.
    row.indoor = bool(template.get("indoor", row.indoor))
    if "late_allowed" in template:  # else the row's value, or the default of its kind
        row.late_allowed = bool(template["late_allowed"])


def expand_series(
    session: Session,
    series: RecurrenceSeriesRow,
    now: datetime,
    new_id: Callable[[], uuid.UUID] = uuid.uuid4,
) -> int:
    """Materialise missing occurrences up to ``now + CALENDAR_FUTURE``. Existing rows (possibly
    edited or cancelled by the user) are never recreated nor overwritten. Returns the number of
    rows created."""
    if series.ended_at is not None:
        return 0
    existing = set(
        session.scalars(
            select(ActivityRow.occurrence_key).where(ActivityRow.series_id == series.id)
        )
    )
    created = 0
    for occurrence in occurrences(series, now, now + CALENDAR_FUTURE):
        if occurrence.key in existing:
            continue
        row = ActivityRow(
            id=new_id(),
            series_id=series.id,
            occurrence_key=occurrence.key,
            source="series",
            status="active",
        )
        _apply_template(row, series.template, occurrence.start)
        session.add(row)
        _series_time(session, row, series)
        created += 1
    session.flush()
    return created


def expand_all_series(session: Session, now: datetime) -> int:
    """Worker: keep recurring events materialised on the rolling horizon."""
    created = 0
    for series in session.scalars(
        select(RecurrenceSeriesRow).where(RecurrenceSeriesRow.ended_at.is_(None))
    ):
        try:
            created += expand_series(session, series, now)
        except DomainError:
            continue  # an invalid stored rule never blocks the other series
    return created


def create_series(
    session: Session,
    *,
    rule: str,
    first_start: datetime,
    tz: ZoneInfo,
    template: dict[str, Any],
    now: datetime,
    new_id: Callable[[], uuid.UUID] = uuid.uuid4,
) -> RecurrenceSeriesRow:
    unknown = set(template) - TEMPLATE_FIELDS
    if unknown:
        raise DomainError(f"champs inconnus : {', '.join(sorted(unknown))}")
    series = RecurrenceSeriesRow(
        rrule=validate_rrule(rule),
        dtstart=first_start,
        timezone=str(tz),
        template=template,
    )
    session.add(series)
    session.flush()
    expand_series(session, series, now, new_id)
    return series


def _future_rows(
    session: Session, series: RecurrenceSeriesRow, from_key: str | None
) -> list[ActivityRow]:
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.series_id == series.id, ActivityRow.status.in_(ACTIVE_STATES)
        )
    )
    return [r for r in rows if from_key is None or (r.occurrence_key or "") >= from_key]


def continuation_rule(series: RecurrenceSeriesRow, from_key: str) -> str:
    """Rule of the series that continues ``series`` from occurrence ``from_key`` ("this and
    following"): same bounds, UNTIL unchanged, COUNT reduced by the occurrences
    before ``from_key``. ``from_key`` is always a materialised occurrence of ``series``, so at
    least one occurrence is left; only the occurrences before it are enumerated."""
    parts = series.rrule.split(";")
    count = next((int(p[6:]) for p in parts if p.upper().startswith("COUNT=")), None)
    if count is None:
        return series.rrule
    tz = ZoneInfo(series.timezone)
    first = datetime.fromisoformat(from_key).replace(tzinfo=tz)
    before = 0
    for local in _recurrence_rule(series.rrule, series.dtstart.astimezone(tz)):
        if local >= first:
            break
        before += 1
    left = count - before
    return ";".join(f"COUNT={left}" if p.upper().startswith("COUNT=") else p for p in parts)


def split_series(
    session: Session, series: RecurrenceSeriesRow, from_key: str, now: datetime
) -> RecurrenceSeriesRow:
    """The series of occurrence ``from_key`` and the following ones, to change apart: the same
    rule, and the same occurrences, those changed or cancelled alone included. ``series``
    itself when it has none before, or has ended (cancelled, one of it restored since)."""
    if series.ended_at is not None:
        return series
    tz = ZoneInfo(series.timezone)
    rule = _recurrence_rule(series.rrule, series.dtstart.astimezone(tz))
    if occurrence_key(next(iter(rule))) >= from_key:
        return series
    new = RecurrenceSeriesRow(
        rrule=continuation_rule(series, from_key),
        dtstart=datetime.fromisoformat(from_key).replace(tzinfo=tz),
        timezone=series.timezone,
        template=series.template,
    )
    session.add(new)
    session.flush()
    session.execute(
        update(ActivityRow)
        .where(ActivityRow.series_id == series.id, ActivityRow.occurrence_key >= from_key)
        .values(series_id=new.id)
    )
    end_series_before(session, series, from_key, now)
    return new


def end_series_before(
    session: Session, series: RecurrenceSeriesRow, from_key: str, now: datetime
) -> None:
    """Stop the series before occurrence ``from_key`` (scope "this and following")."""
    tz = ZoneInfo(series.timezone)
    cut = datetime.fromisoformat(from_key).replace(tzinfo=tz).astimezone(UTC) - timedelta(seconds=1)
    parts = [p for p in series.rrule.split(";") if not p.upper().startswith(("UNTIL=", "COUNT="))]
    parts.append("UNTIL=" + cut.strftime("%Y%m%dT%H%M%SZ"))
    series.rrule = ";".join(parts)
    for row in _future_rows(session, series, from_key):
        close(session, row, "cancelled")
    if not starts_from(series, now):
        series.ended_at = now


def cancel_series(session: Session, series: RecurrenceSeriesRow, now: datetime) -> int:
    rows = [r for r in _future_rows(session, series, None) if r.earliest_start_at >= now]
    for row in rows:
        close(session, row, "cancelled")
    series.ended_at = now
    return len(rows)


def update_series(
    session: Session, series: RecurrenceSeriesRow, changes: dict[str, Any], now: datetime
) -> int:
    """Change the whole series: future occurrences not changed alone (``user_modified``) are
    rebuilt, with the series' time (``shift_minutes``, ``time_minutes``). One the move would
    start in the past keeps its start."""
    unknown = set(changes) - TEMPLATE_FIELDS
    if unknown:
        raise DomainError(f"champs inconnus : {', '.join(sorted(unknown))}")
    series.template = {**series.template, **changes}
    updated = 0
    for row in _future_rows(session, series, None):
        if row.earliest_start_at < now or row.user_modified:
            continue
        start = _start(series, row.occurrence_key or "")
        _apply_template(row, series.template, start if start >= now else row.earliest_start_at)
        _series_time(session, row, series)
        updated += 1
    session.flush()
    return updated


# --- conditions ----------------------------------------------------------------------------------


def set_conditions(
    session: Session,
    activity_id: uuid.UUID,
    source: str,
    wanted: bool,
    conditions: Sequence[tuple[int | None, list[Range]]],
) -> None:
    """Replace the wanted (or avoided) conditions of ``source`` (the coach, a time given:
    never a condition of the journeys) on this activity by ``conditions`` (weight, None:
    strict; ranges); the other conditions stay. The same ones stay as they are: a service that
    sends its element again changes nothing."""
    own = (
        ConditionRow.activity_id == activity_id,
        ConditionRow.source == source,
        ConditionRow.wanted.is_(wanted),
    )
    new = [(weight, [r.payload() for r in ranges]) for weight, ranges in conditions]
    stored = [(row.weight, row.ranges) for row in session.scalars(select(ConditionRow).where(*own))]
    if len(stored) == len(new) and all(condition in new for condition in stored):
        return
    session.execute(delete(ConditionRow).where(*own))
    session.add_all(
        ConditionRow(
            wanted=wanted, weight=weight, activity_id=activity_id, source=source, ranges=ranges
        )
        for weight, ranges in new
    )


def given_time(
    session: Session, row: ActivityRow, begin: datetime, minutes: int, tz: ZoneInfo
) -> None:
    """The time the user gives to a flexible activity (#43, user's decisions of 21/12 and
    22/12): placed there for ``minutes`` and held by a strict wanted condition of its own
    (source ``time``), which replaces the time given before; the condition removed, or its
    time over (``planning.service.load_rules``), the activity is free again."""
    start = utc(begin)
    end = start + timedelta(minutes=minutes)  # real minutes, as its session
    held = Range(
        from_=f"{start.astimezone(tz):%Y-%m-%dT%H:%M}", to=f"{end.astimezone(tz):%Y-%m-%dT%H:%M}"
    )
    set_conditions(session, row.id, "time", True, [(None, [held])])
    row.place(start, minutes=minutes)


def given_at(session: Session, activity_id: uuid.UUID, tz: ZoneInfo) -> datetime | None:
    """The time given to an activity (its condition ``time``), None without one."""
    ranges = session.scalar(
        select(ConditionRow.ranges).where(
            ConditionRow.activity_id == activity_id, ConditionRow.source == "time"
        )
    )
    return Range.model_validate(ranges[0]).period(tz)[0] if ranges else None


def _series_time(session: Session, row: ActivityRow, series: RecurrenceSeriesRow) -> None:
    """An occurrence of a flexible series given a time (template ``time_minutes``: after the
    start of its window, on the local clock: the same day and hour in each period of a goal)
    gets it, as one activity given that time (``given_time``); the time of the series removed,
    the occurrence is free again."""
    offset = series.template.get("time_minutes")
    if offset is None:
        set_conditions(session, row.id, "time", True, [])
    elif row.scheduling == "flexible" and row.duration_minutes is not None:
        tz = ZoneInfo(series.timezone)
        begin = row.earliest_start_at.astimezone(tz) + timedelta(minutes=int(offset))
        given_time(session, row, begin, row.duration_minutes, tz)


# --- elements of a source ------------------------------------------------------------------------


def protected(row: ActivityRow) -> bool:
    """Edited by the user (a time given included), or no longer open (done, partly done,
    missed or cancelled): its source never overwrites nor removes it."""
    return row.user_modified or row.status not in ACTIVE_STATES


def suggested(
    day: date | None, at: time | None = None, minutes: int | None = None
) -> list[tuple[int | None, list[Range]]]:
    """The conditions of the day a source suggests (wanted soft, on its weekday) and of its
    time (those hours for ``minutes``; unknown: until midnight)."""
    if day is None:
        return []
    found: list[tuple[int | None, list[Range]]] = [
        (PREFERRED_WEIGHT, [Range(days=[day.weekday()])])
    ]
    if at is not None:
        found.append((PREFERRED_WEIGHT, [Range.at(datetime.combine(day, at), minutes or 0)]))
    return found


def ask_to_confirm(session: Session, activity: uuid.UUID, label: str, origin: str) -> None:
    """Tell the user that an element of a source (``activity``, shown as ``label``) waits for
    its duration (and a race for its start) before being planned (``update_event``): one
    notification per ``origin``, naming its activity (#36)."""
    notify(
        session,
        "coach_plan_confirm",
        "Séances à confirmer",
        f"Durée (et heure de départ pour une compétition) à préciser avant planification : {label}",
        f"coach_plan_confirm:{origin}",
        subject={"type": "duration", "activity": str(activity)},
    )


def upsert_from_source(
    session: Session,
    source: str,
    ref: str,
    values: dict[str, Any],
    *,
    origin: str,
    who: str,
    day: date | None = None,
    at: time | None = None,
    after: Sequence[uuid.UUID] = (),
    new_id: Callable[[], uuid.UUID] = uuid.uuid4,
) -> tuple[ActivityRow, str]:
    """Write the element ``ref`` of ``source`` (``values``: its columns) as the source sends
    it: created, or updated in place (same id: its place in the plan stays). The day and time
    the source suggests (``suggested``) and its order (never before the end of the activities
    ``after``) are its conditions of source ``coach``. The version sent is kept
    (``received``). One the user protected (``protected``) is never overwritten: a version
    different from the one received before becomes a proposal ``coach_plan_change`` (once per
    ``origin``) that carries it, applied on approval.

    Returns the row and what happened: ``created``, ``updated``, ``unchanged`` (the version
    received before, or the same columns) or ``proposed``."""
    version = {
        key: value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value
        for key, value in values.items()
    }
    if day is not None:
        version["preferred_day"] = day.isoformat()
    if at is not None:
        version["preferred_time"] = at.isoformat()
    if after:
        version["after"] = [str(before) for before in after]
    row = session.scalars(
        select(ActivityRow).where(ActivityRow.source == source, ActivityRow.source_ref == ref)
    ).one_or_none()
    outcome = "unchanged"
    if row is None:
        row = ActivityRow(id=new_id(), source=source, source_ref=ref, **values)
        session.add(row)
        outcome = "created"
    elif protected(row):
        changed = version != row.received
        row.received = version
        if changed:
            title = f"{who} a modifié « {values['title']} »"
            propose(
                session,
                "coach_plan_change",
                title if day is None else f"{title} ({day:%d/%m})",
                {
                    "activity_id": str(row.id),
                    "values": version,
                    "previous": {"title": row.title, "notes": row.notes},
                },
                f"coach_plan_change:{row.id}:{origin}",
            )
            outcome = "proposed"
        return row, outcome
    elif any(getattr(row, key) != value for key, value in values.items()):
        for key, value in values.items():
            setattr(row, key, value)
        end_parts(session, row)
        outcome = "updated"
    row.received = version
    set_conditions(session, row.id, "coach", True, suggested(day, at, row.duration_minutes))
    order = [(None, [Range(after=str(before)) for before in after])] if after else []
    set_conditions(session, row.id, "coach", False, order)
    return row, outcome
