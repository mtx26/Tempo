"""Domain operations shared by the API, the conversational assistant and the worker.

One implementation per business rule (no duplicate logic between HTTP routes and AI tools):

- work log: the work done on an activity of a work category (``const.WORK_CATEGORIES``) is the
  SUM of its ``work_log`` entries (idempotent by key; a correction is a negative entry); its
  rest is its duration less that sum (``remaining``); reaching its duration closes it;
- closing an activity (done or cancelled): every remaining planned session is cancelled,
  locked ones included; history (done sessions, work log) is kept;
- deleting an activity (``delete_activity``, the only way): the order ranges {after: id} that
  point to it go too;
- recurrence: RRULE series (python-dateutil) materialised as activity rows on a bounded
  horizon, wall-clock times in the series' timezone (DST-safe); exceptions keep the original
  occurrence key; editing one occurrence, the following ones or the whole series (a series
  replaced from one occurrence keeps the bounds of its rule); a recurring goal is a series
  whose occurrences last their period (``per``);
- conditions written for an activity by a source (the coach's day and order, the daylight of
  an outdoor training) replace only that source's conditions of the activity.
"""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.parser import parse
from dateutil.relativedelta import relativedelta
from dateutil.rrule import rrule, rrulestr
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tempo.const import CALENDAR_FUTURE, DAYLIGHT_WEIGHT
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    PlaceRow,
    PlanItemRow,
    RecurrenceExceptionRow,
    RecurrenceSeriesRow,
    WorkLogRow,
    column_length,
)
from tempo.db.store import reference_residence
from tempo.domain.models import Range
from tempo.timeutil import local_midnight, utc

ACTIVE_STATES = ("active", "to_confirm")


class DomainError(ValueError):
    """A request that breaks a business rule; the message is safe to show to the user."""


# --- work log ------------------------------------------------------------------------------------


def logged(session: Session, activity_id: uuid.UUID) -> int:
    """The minutes of work logged on an activity."""
    query = select(func.coalesce(func.sum(WorkLogRow.minutes), 0)).where(
        WorkLogRow.activity_id == activity_id
    )
    return int(session.scalar(query) or 0)


def remaining(session: Session, row: ActivityRow) -> int | None:
    """Its duration less its logged work (None: duration unknown)."""
    if row.duration_minutes is None:
        return None
    return max(0, row.duration_minutes - logged(session, row.id))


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
    done = logged(session, row.id)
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
    left = remaining(session, row)
    if left == 0:
        close(session, row, "done")
    elif left is not None and row.status == "done":
        row.status = "active"  # a correction re-opens work marked complete too early
    return inserted


def close(session: Session, row: ActivityRow, status: str) -> int:
    """The activity is done or cancelled: every remaining planned session is cancelled,
    locked ones included, never reported as missed. Returns their number."""
    row.status = status
    planned = [s for s in row.sessions if s.state == "planned"]
    for planned_session in planned:
        planned_session.state = "cancelled"
    return len(planned)


def complete_block(session: Session, block: PlanItemRow, now: datetime, minutes: int | None) -> int:
    """A session of a work activity reported done (fully, or ``minutes`` of it): logged once
    per session."""
    length = int((block.end_at - block.start_at).total_seconds() // 60)
    if minutes is not None and not 0 < minutes <= length:
        raise DomainError(f"durée invalide : entre 1 et {length} min pour cette séance")
    worked = length if minutes is None else minutes
    row = session.get(ActivityRow, block.activity_id)
    if row is None:
        raise DomainError("activité introuvable")
    block.state = "done" if worked >= length else "partial"
    record_work(session, row, worked, now=now, block_id=block.id, key=f"block:{block.id}")
    return worked


def delete_activity(session: Session, row: ActivityRow) -> None:
    """Delete an activity (the only way): the order ranges {after: id} of the other
    conditions that point to it go too, a condition left without range with them."""
    ref = {"after": str(row.id)}
    for condition in session.scalars(
        select(ConditionRow).where(ConditionRow.ranges.contains([ref]))
    ):
        condition.ranges = [r for r in condition.ranges if r != ref]
        if not condition.ranges:
            session.delete(condition)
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
        "per",
        "place_id",
        "notes",
        "all_day",
        "busy",
        "remote",
        "indoor",
        "late_allowed",
    }
)


DAYLIGHT_FIELDS = frozenset({"kind", "scheduling", "window_minutes", "place_id", "indoor"})
"""The template fields a daylight condition depends on (``daylight``)."""
PERIODS = {
    "day": relativedelta(days=1),
    "week": relativedelta(weeks=1),
    "month": relativedelta(months=1),
}
"""The window of an occurrence of a recurring goal (template ``per``): its whole period."""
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


def occurrences(series: RecurrenceSeriesRow, start: datetime, end: datetime) -> list[Occurrence]:
    tz = ZoneInfo(series.timezone)
    return [
        Occurrence(occurrence_key(local), local)
        for local in recurrence_starts(series.rrule, series.dtstart, tz, start, end)
    ]


def validate_rrule(rule: str) -> str:
    text = rule.strip().upper().removeprefix("RRULE:")
    if not text or len(text) > 400 or "\n" in text or "\r" in text:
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
    row.remote = bool(template.get("remote", False))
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
    edited by the user) are never overwritten. Returns the number of rows created."""
    if series.ended_at is not None:
        return 0
    existing = set(
        session.scalars(
            select(ActivityRow.occurrence_key).where(ActivityRow.series_id == series.id)
        )
    )
    exceptions = {
        e.occurrence_key: e
        for e in session.scalars(
            select(RecurrenceExceptionRow).where(RecurrenceExceptionRow.series_id == series.id)
        )
    }
    created = 0
    for occurrence in occurrences(series, max(series.dtstart, now), now + CALENDAR_FUTURE):
        if occurrence.key in existing:
            continue
        exception = exceptions.get(occurrence.key)
        if exception is not None and exception.cancelled:
            continue
        template = dict(series.template)
        start = occurrence.start
        if exception is not None:
            overrides = exception.overrides
            template.update({k: v for k, v in overrides.items() if k in TEMPLATE_FIELDS})
            if "start" in overrides:
                start = datetime.fromisoformat(overrides["start"])
        row = ActivityRow(
            id=new_id(),
            series_id=series.id,
            occurrence_key=occurrence.key,
            source="series",
            status="active",
        )
        _apply_template(row, template, start)
        session.add(row)
        daylight(session, row, ZoneInfo(series.timezone))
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


def edit_occurrence(
    session: Session,
    row: ActivityRow,
    *,
    cancel: bool = False,
    overrides: dict[str, Any] | None = None,
) -> None:
    """Change or cancel ONE occurrence; recorded as an exception so re-expansion keeps it."""
    if row.series_id is None or row.occurrence_key is None:
        raise DomainError("cette activité ne fait pas partie d'une série")
    values = dict(overrides or {})
    statement = insert(RecurrenceExceptionRow).values(
        id=uuid.uuid4(),
        series_id=row.series_id,
        occurrence_key=row.occurrence_key,
        cancelled=cancel,
        overrides=values,
    )
    session.execute(
        statement.on_conflict_do_update(
            constraint="exception_occurrence",
            set_={"cancelled": cancel, "overrides": values},
        )
    )
    if cancel:
        row.status = "cancelled"


def continuation_rule(series: RecurrenceSeriesRow, from_key: str) -> str:
    """Rule of the series that replaces ``series`` from occurrence ``from_key`` (moved, or
    "this and following"): same bounds, UNTIL unchanged, COUNT reduced by the occurrences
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
        if row.status != "done":
            row.status = "cancelled"
            daylight(session, row, tz)
    if cut <= now:
        series.ended_at = now


def cancel_series(session: Session, series: RecurrenceSeriesRow, now: datetime) -> int:
    rows = [r for r in _future_rows(session, series, None) if r.earliest_start_at >= now]
    for row in rows:
        row.status = "cancelled"
        daylight(session, row, ZoneInfo(series.timezone))
    series.ended_at = now
    return len(rows)


def update_series(
    session: Session, series: RecurrenceSeriesRow, changes: dict[str, Any], now: datetime
) -> int:
    """Change the whole series: future occurrences without their own exception are rebuilt."""
    unknown = set(changes) - TEMPLATE_FIELDS
    if unknown:
        raise DomainError(f"champs inconnus : {', '.join(sorted(unknown))}")
    series.template = {**series.template, **changes}
    excepted = set(
        session.scalars(
            select(RecurrenceExceptionRow.occurrence_key).where(
                RecurrenceExceptionRow.series_id == series.id
            )
        )
    )
    updated = 0
    for row in _future_rows(session, series, None):
        if row.earliest_start_at < now or row.locked or row.occurrence_key in excepted:
            continue
        _apply_template(row, series.template, row.earliest_start_at)
        if DAYLIGHT_FIELDS & set(changes):
            daylight(session, row, ZoneInfo(series.timezone))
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
    """Replace the wanted (or avoided) conditions of ``source`` (the coach, the daylight:
    never a condition of the journeys) on this activity by ``conditions`` (weight, None:
    strict; ranges); the other conditions stay."""
    session.execute(
        delete(ConditionRow).where(
            ConditionRow.activity_id == activity_id,
            ConditionRow.source == source,
            ConditionRow.wanted.is_(wanted),
        )
    )
    session.add_all(
        ConditionRow(
            wanted=wanted,
            weight=weight,
            activity_id=activity_id,
            source=source,
            ranges=[r.payload() for r in ranges],
        )
        for weight, ranges in conditions
    )


def daylight(session: Session, row: ActivityRow, tz: ZoneInfo) -> None:
    """The daylight conditions of an activity (ARCHITECTURE.md §8): for an active flexible
    outdoor training, one wanted condition per local day of its window, sunrise to sunset at
    its place (else the first residence), weight ``DAYLIGHT_WEIGHT``; none otherwise. Called
    when such a training is created or its window, place, indoor, kind, scheduling or status
    changes, never at each calculation: a daylight condition changed by hand holds until then.
    Only its daylight conditions are replaced."""
    from astral import Observer
    from astral.sun import sun

    session.flush()  # a new row gets its id and defaults (status)
    conditions: list[tuple[int | None, list[Range]]] = []
    outdoor = row.kind == "training" and row.scheduling == "flexible" and not row.indoor
    where = None
    if outdoor and row.status == "active" and row.latest_end_at is not None:
        place = None if row.place_id is None else session.get(PlaceRow, row.place_id)
        if place is not None:
            where = place.coordinates
        elif (residence := reference_residence(session)) is not None:
            where = residence.coordinates
    if where is not None:
        observer = Observer(where.lat, where.lon)
        day = row.earliest_start_at.astimezone(tz).date()
        while utc(local_midnight(day, tz)) < utc(row.latest_end_at or row.earliest_start_at):
            times = sun(observer, date=day, tzinfo=tz)
            light = Range(
                from_=day.isoformat(),
                to=day.isoformat(),
                start=times["sunrise"].strftime("%H:%M"),
                end=times["sunset"].strftime("%H:%M"),
            )
            conditions.append((DAYLIGHT_WEIGHT, [light]))
            day += timedelta(days=1)
    set_conditions(session, row.id, "daylight", True, conditions)
