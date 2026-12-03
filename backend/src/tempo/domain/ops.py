"""Domain operations shared by the API, the conversational assistant and the worker.

One implementation per business rule (no duplicate logic between HTTP routes and AI tools):

- work log: completed work is the SUM of ``work_log`` entries (idempotent by key; a correction
  is a negative entry); ``study_task.completed_minutes`` is only a cache of that sum;
- task sessions: a task that must not be split is planned as ONE flexible activity (kind
  ``task``); a splittable task with a place as several located sessions (each with its
  journeys); other tasks as study blocks. Splitting depends on the task, never on its place;
- closing a task (completed or abandoned): every remaining planned session is cancelled,
  locked ones included; history (done sessions, work log) is kept;
- recurrence: RRULE series (python-dateutil) materialised as activity rows on a bounded
  horizon, wall-clock times in the series' timezone (DST-safe); exceptions keep the original
  occurrence key; editing one occurrence, the following ones or the whole series (a series
  replaced from one occurrence keeps the bounds of its rule);
- conditions written for an activity by a source (the coach's day and order, the daylight of
  an outdoor training) replace only that source's conditions of the activity.
"""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.parser import parse
from dateutil.rrule import rrule, rrulestr
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tempo.const import (
    CALENDAR_FUTURE,
    DAYLIGHT_WEIGHT,
    GRID_MINUTES,
    MIN_SESSION_MINUTES,
    SESSION_MINUTES,
)
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    PlaceRow,
    PlanItemRow,
    RecurrenceExceptionRow,
    RecurrenceSeriesRow,
    StudyTaskRow,
    WorkLogRow,
    column_length,
)
from tempo.db.store import get_setting, reference_residence
from tempo.domain.models import Range
from tempo.timeutil import end_of_day, local_midnight, utc

ACTIVE_STATES = ("active", "to_confirm")


class DomainError(ValueError):
    """A request that breaks a business rule; the message is safe to show to the user."""


# --- work log ------------------------------------------------------------------------------------


def record_work(
    session: Session,
    task: StudyTaskRow,
    minutes: int,
    *,
    now: datetime,
    tz: ZoneInfo,
    block_id: uuid.UUID | None = None,
    key: str | None = None,
    note: str = "",
) -> bool:
    """Add a work-log entry (negative = correction) and recompute the task's done minutes.

    Returns False when ``key`` was already recorded (idempotent retry: nothing changes)."""
    if minutes == 0:
        raise DomainError("durée de travail nulle")
    done = _logged(session, task.id)
    if done + minutes < 0:
        raise DomainError(f"correction impossible : seulement {done} min enregistrées")
    statement = insert(WorkLogRow).values(
        id=uuid.uuid4(),
        task_id=task.id,
        block_id=block_id,
        minutes=minutes,
        recorded_at=now,
        note=note,
        idempotency_key=key,
    )
    if key is not None:
        statement = statement.on_conflict_do_nothing(index_elements=["idempotency_key"])
    inserted = session.execute(statement.returning(WorkLogRow.id)).first() is not None
    task.completed_minutes = _logged(session, task.id)
    renew_period(session, task, now, tz)
    if (
        task.period is None
        and task.effort_minutes is not None
        and task.completed_minutes >= task.effort_minutes
    ):
        close_task(session, task, now, tz)
        return inserted
    if task.archived and task.effort_minutes is not None:
        task.archived = False  # a correction re-opens a task marked complete too early
    sync_task_session(session, task, now, tz)
    return inserted


def close_task(session: Session, task: StudyTaskRow, now: datetime, tz: ZoneInfo) -> int:
    """The task is completed (or abandoned): cancel every remaining planned study block,
    locked ones included, and its sessions; never reported as missed. Returns the number of
    cancelled blocks."""
    task.archived = True
    blocks = list(
        session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.task_id == task.id, PlanItemRow.state == "planned"
            )
        )
    )
    for block in blocks:
        block.state = "cancelled"
    sync_task_session(session, task, now, tz)
    return len(blocks)


def _logged(session: Session, task_id: uuid.UUID, since: datetime | None = None) -> int:
    query = select(func.coalesce(func.sum(WorkLogRow.minutes), 0)).where(
        WorkLogRow.task_id == task_id
    )
    if since is not None:
        query = query.where(WorkLogRow.recorded_at >= since)
    return int(session.scalar(query) or 0)


def current_period(period: str, now: datetime, tz: ZoneInfo) -> tuple[datetime, date]:
    """Local start and last day of the day, week (Monday..Sunday) or month containing ``now``."""
    today = now.astimezone(tz).date()
    if period == "day":
        first, last = today, today
    elif period == "week":
        first = today - timedelta(days=today.weekday())
        last = first + timedelta(days=6)
    else:
        first = today.replace(day=1)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    return local_midnight(first, tz), last


def later_periods(
    task: StudyTaskRow, now: datetime, until: datetime, tz: ZoneInfo
) -> list[tuple[datetime, date]]:
    """Start and last day of a recurring goal's periods after the current one that begin
    before ``until``: each is due again in full."""
    periods: list[tuple[datetime, date]] = []
    if task.period is None or not task.effort_minutes:
        return periods
    last = current_period(task.period, now, tz)[1]
    while (start := end_of_day(last, tz)) < until:
        start, last = current_period(task.period, start, tz)
        periods.append((start, last))
    return periods


def renew_period(session: Session, task: StudyTaskRow, now: datetime, tz: ZoneInfo) -> None:
    """A recurring goal targets its current period and counts only the work done in it."""
    if task.period is not None:
        start, task.target_date = current_period(task.period, now, tz)
        task.completed_minutes = _logged(session, task.id, start)


def remaining_minutes(task: StudyTaskRow) -> int | None:
    if task.effort_minutes is None:
        return None
    return max(0, task.effort_minutes - task.completed_minutes)


def complete_block(
    session: Session, block: PlanItemRow, now: datetime, tz: ZoneInfo, minutes: int | None
) -> int:
    """A study block reported done (fully, or ``minutes`` of it): logged once per block."""
    length = int((block.end_at - block.start_at).total_seconds() // 60)
    if minutes is not None and not 0 < minutes <= length:
        raise DomainError(f"durée invalide : entre 1 et {length} min pour cette séance")
    worked = length if minutes is None else minutes
    task = session.get(StudyTaskRow, block.task_id)
    if task is None:
        raise DomainError("tâche introuvable")
    block.state = "done" if worked >= length else "partial"
    record_work(session, task, worked, now=now, tz=tz, block_id=block.id, key=f"block:{block.id}")
    return worked


# --- task sessions -------------------------------------------------------------------------------


def needs_session(task: StudyTaskRow) -> bool:
    """Planned as activities (sessions) rather than study blocks: non-splittable work, or work
    at a given place (each located session gets its journeys)."""
    return task.place_id is not None or not task.splittable


def session_lengths(remaining: int) -> list[int]:
    """Sessions of a splittable located task: ``SESSION_MINUTES`` each, the last one at
    least ``MIN_SESSION_MINUTES``."""
    count = -(-remaining // SESSION_MINUTES)
    lengths = [SESSION_MINUTES] * (count - 1) + [remaining - SESSION_MINUTES * (count - 1)]
    if count > 1 and lengths[-1] < MIN_SESSION_MINUTES:
        lengths[-2] -= MIN_SESSION_MINUTES - lengths[-1]
        lengths[-1] = MIN_SESSION_MINUTES
    return lengths


def sync_task_session(
    session: Session, task: StudyTaskRow, now: datetime, tz: ZoneInfo
) -> list[ActivityRow]:
    """Keep the session activities of a task in line with it (remaining work, place, window).

    Window: from now to the local end of the deadline day (work is never planned after a
    deadline without the user's approval); without deadline, the planning
    horizon (no artificial deadline). A non-splittable task is one session; a splittable
    located one is several, created for the work due within that horizon (regular
    distribution, never everything at once)."""
    current = list(  # the longest first, as the lengths are (each row keeps its length)
        session.scalars(
            select(ActivityRow)
            .where(ActivityRow.task_id == task.id, ActivityRow.status.in_(ACTIVE_STATES))
            .order_by(ActivityRow.duration_minutes.desc(), ActivityRow.created_at, ActivityRow.id)
        )
    )
    remaining = remaining_minutes(task)
    if task.archived or not needs_session(task) or not remaining:
        for row in current:
            row.status = "cancelled"
        return []
    start = now
    horizon = timedelta(days=int(get_setting(session, "horizon_days")))
    if task.target_date is not None:
        end = end_of_day(task.target_date, tz)
        if end <= start:
            start = end - timedelta(minutes=remaining)  # passed: kept visible, reported
    else:
        end = now + horizon
    if not task.splittable:
        lengths = [remaining]
    else:
        due = remaining
        if task.target_date is not None and end - now > horizon:
            share = remaining * horizon / (end - now)
            grid = GRID_MINUTES
            due = min(remaining, max(MIN_SESSION_MINUTES, -(-int(share) // grid) * grid))
        lengths = session_lengths(due)
    rows: list[ActivityRow] = []
    for index, minutes in enumerate(lengths):
        if index < len(current):
            row = current[index]
        else:
            row = ActivityRow(
                kind="task", source="task", task_id=task.id, scheduling="flexible", status="active"
            )
            session.add(row)
        row.title = task.subject
        row.notes = task.notes
        row.duration_minutes = minutes
        row.earliest_start_at = min(start, end - timedelta(minutes=minutes))
        row.latest_end_at = max(end, row.earliest_start_at + timedelta(minutes=minutes))
        row.place_id = task.place_id
        rows.append(row)
    for row in current[len(lengths) :]:
        row.status = "cancelled"
    session.flush()
    return rows


def refresh_task_sessions(session: Session, now: datetime, tz: ZoneInfo) -> None:
    """Re-derive every recurring goal period and task session window from its task (run before
    each re-plan, so a period or window computed days ago never silently expires)."""
    for task in session.scalars(select(StudyTaskRow).where(StudyTaskRow.archived.is_(False))):
        renew_period(session, task, now, tz)
        if needs_session(task):
            sync_task_session(session, task, now, tz)


# --- recurrence ----------------------------------------------------------------------------------

TEMPLATE_FIELDS = frozenset(
    {
        "title",
        "kind",
        "scheduling",
        "duration_minutes",
        "window_minutes",
        "place_id",
        "notes",
        "all_day",
        "busy",
        "remote",
        "indoor",
        "late_allowed",
    }
)


DAYLIGHT_FIELDS = frozenset(
    {"kind", "scheduling", "duration_minutes", "window_minutes", "place_id", "indoor"}
)
"""The template fields a daylight condition depends on (``daylight``)."""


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
    """Replace the wanted (or avoided) schedule conditions of ``source`` on this activity by
    ``conditions`` (weight, None: strict; ranges); the other conditions, those of its journeys
    included, stay."""
    session.execute(
        delete(ConditionRow).where(
            ConditionRow.activity_id == activity_id,
            ConditionRow.source == source,
            ConditionRow.wanted.is_(wanted),
            ConditionRow.trips.is_(False),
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
    if outdoor and row.status == "active":
        place = None if row.place_id is None else session.get(PlaceRow, row.place_id)
        if place is not None:
            where = place.coordinates
        elif (residence := reference_residence(session)) is not None:
            where = residence.coordinates
    if where is not None:
        observer = Observer(where.lat, where.lon)
        day = row.earliest_start_at.astimezone(tz).date()
        while utc(local_midnight(day, tz)) < utc(row.latest_end_at):
            try:
                times = sun(observer, date=day, tzinfo=tz)
            except ValueError:  # no sunrise or sunset that day
                times = None
            if times is not None:
                rise, sets = times["sunrise"], times["sunset"]
                opens = rise.hour * 60 + rise.minute + bool(rise.second or rise.microsecond)
                text = day.isoformat()
                light = Range(
                    from_=text,
                    to=text,
                    start=f"{opens // 60:02d}:{opens % 60:02d}",
                    end=sets.strftime("%H:%M"),
                )
                conditions.append((DAYLIGHT_WEIGHT, [light]))
            day += timedelta(days=1)
    set_conditions(session, row.id, "daylight", True, conditions)
