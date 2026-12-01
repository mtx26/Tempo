"""Database side of planning: load inputs, run the engine, persist the outcome.

Persistence rules:
- A valid outcome (``complete``, ``partial``, ``pending_approval``) is published: the computation
  becomes the ``active`` version (the previous one is ``superseded``, the journal of the
  calculations) and the plan becomes the rows of ``plan_item``, each keeping its identifier
  (``_publish_sessions``, ``_publish_placements``, ``_publish_journeys``). ``invalid`` and
  ``no_solution`` never replace the published plan: recorded ``rejected`` (with their journeys
  that are not routed) and notified (a technical failure never destroys the last valid
  schedule).
- Locked blocks and activities are never moved (``unlock_*`` proposals on conflict). Existing
  placements of the current day are pinned: when one no longer fits, its move is proposed
  (``move_block`` / ``move_activity``) and its alternative slot held until the user decides;
  the same holds for an activity whose real journey no longer fits its planned slot.
- Questions, issues and proposals are published through the shared notification and proposal
  services (``db.store``), de-duplicated by their identity (an issue by its kind and subject,
  never by its wording); a question or issue that disappeared from the latest plan is resolved
  automatically (acknowledged).
"""

import math
import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from tempo.const import EXAM_SETTING, WORKER_SOLVER_SECONDS
from tempo.db.models import (
    ActivityRow,
    AvailabilityExceptionRow,
    AvailabilityRow,
    CategoryWindowRow,
    PlanItemRow,
    ProposalRow,
    ScheduleVersion,
    StudyTaskRow,
)
from tempo.db.store import (
    access_routing,
    acknowledge_replan,
    active_version,
    attended_classes,
    audit,
    declared_stays,
    digest,
    get_setting,
    notify,
    phone_position,
    place_directory,
    propose,
    replan_request,
    residence_alternation,
    resolve_absent,
    temporary_preferences,
    transport_preferences,
)
from tempo.domain.models import TargetKind, exam_status
from tempo.domain.ops import (
    later_periods,
    needs_session,
    refresh_task_sessions,
    remaining_minutes,
)
from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    Conflict,
    ConflictKind,
    OutcomeStatus,
    PendingMove,
    PlanningInput,
    PlanningOutcome,
    free_minutes,
)
from tempo.planning.planner import plan
from tempo.planning.profiles import reader
from tempo.planning.views import last_planned_place, schedule_items, task_label
from tempo.scheduler.model import (
    STUDY_PREFERENCE_KEYS,
    TRAINING_PREFERENCE_KEYS,
    PlannedBlock,
    PlanResult,
    Preferences,
    StudyDemand,
    TemporaryPreference,
    TrainingPreferences,
)
from tempo.timeutil import Interval, end_of_day, local_midnight, subtract, utc
from tempo.transport.itinerary import journey_payload
from tempo.transport.location import PositionStatus, assess_position, last_change
from tempo.transport.places import Place
from tempo.transport.routing import Journey, Leg, RoutingProvider
from tempo.transport.travel import Issue, Previous, TravelBlock, TravelStatus

ACTIVITY_KINDS = {"race": CommitmentKind.RACE, "training": CommitmentKind.TRAINING}
ACTOR = "planner"
MOVE_KINDS = ("move_activity", "move_block")


class PlanningNotConfiguredError(RuntimeError):
    """A prerequisite (residence) is missing: Tempo asks instead of guessing."""


def _wall_clock(day: date, start: int, end: int, tz: ZoneInfo) -> tuple[datetime, datetime]:
    # Wall-clock minutes (DST-safe): build local times, not midnight + offset.
    begin = datetime.combine(day, time(start // 60, start % 60), tzinfo=tz)
    finish = (
        end_of_day(day, tz)
        if end == 1440
        else datetime.combine(day, time(end // 60, end % 60), tzinfo=tz)
    )
    return begin, finish


def _days(start: datetime, end: datetime, tz: ZoneInfo) -> list[date]:
    day, last = start.astimezone(tz).date(), end.astimezone(tz).date()
    out = []
    while day <= last:
        out.append(day)
        day += timedelta(days=1)
    return out


@dataclass(frozen=True, slots=True)
class Rules:
    """Availability rules of one horizon, the same mechanism for every category: weekly
    windows (study availability, category windows) widened by dated extra time and reduced by
    dated unavailability, general (all flexible activities) or of one category."""

    study: list[Interval]
    windows: dict[str, list[Interval]]
    blocked: dict[str | None, list[Interval]]

    def blocked_for(self, kind: str) -> tuple[Interval, ...]:
        return tuple(self.blocked.get(None, []) + self.blocked.get(kind, []))


def load_rules(session: Session, start: datetime, end: datetime, tz: ZoneInfo) -> Rules:
    days = _days(start, end, tz)
    exceptions = list(
        session.scalars(
            select(AvailabilityExceptionRow).where(
                AvailabilityExceptionRow.day >= days[0] - timedelta(days=1),
                AvailabilityExceptionRow.day <= days[-1],
            )
        )
    )
    weekly = [
        (row.weekday, row.start_minute, row.end_minute)
        for row in session.scalars(select(AvailabilityRow))
    ]
    if not weekly:  # specific study windows are optional: the active hours of every day
        opens, closes = _hours(get_setting(session, "activity_hours"))
        active = (opens.hour * 60 + opens.minute, closes.hour * 60 + closes.minute)
        weekly = [(weekday, *active) for weekday in range(7)]
    categories = list(session.scalars(select(CategoryWindowRow)))
    study: list[Interval] = []
    windows: dict[str, list[Interval]] = {}
    blocked: dict[str | None, list[Interval]] = {}
    for day in days:
        for weekday, start_minute, end_minute in weekly:
            if weekday == day.weekday():
                study.append(Interval(*_wall_clock(day, start_minute, end_minute, tz)))
        for cat in categories:
            if cat.weekday == day.weekday():
                windows.setdefault(cat.kind, []).append(
                    Interval(*_wall_clock(day, cat.start_minute, cat.end_minute, tz))
                )
        for exc in (e for e in exceptions if e.day == day):
            span = Interval(*_wall_clock(day, exc.start_minute, exc.end_minute, tz))
            if not exc.available:
                blocked.setdefault(exc.kind, []).append(span)
                continue
            if exc.kind in (None, "study"):
                study.append(span)
            for kind in windows if exc.kind is None else [exc.kind]:
                if kind in windows:
                    windows[kind].append(span)
    study_blocked = blocked.get(None, []) + blocked.get("study", [])
    study = [p for w in study for p in subtract(w, study_blocked)]
    return Rules(study, windows, blocked)


class _Due(NamedTuple):
    """Study work due: a task, or a later period of a recurring goal (from ``start``)."""

    key: str
    task: StudyTaskRow
    minutes: int
    start: datetime | None
    last: date | None
    """Last day it is due on (its target date)."""


class _StudyDemands(NamedTuple):
    demands: list[StudyDemand]
    task_ids: dict[str, uuid.UUID]
    spread: dict[str, int]
    warnings: list[Issue]
    periods: list[tuple[uuid.UUID, str, datetime, datetime]]
    """Later goal periods: task, demand key, start and end (to file the existing blocks)."""


@dataclass(frozen=True, slots=True)
class LoadedInput:
    data: PlanningInput
    task_ids: dict[str, uuid.UUID]
    spread: dict[str, int] = field(default_factory=dict)
    """Tasks whose deadline is beyond the horizon -> minutes planned in this horizon."""
    warnings: list[Issue] = field(default_factory=list)
    """Load to watch (``pace``): the regular distribution no longer suffices."""
    questions: dict[str, datetime] = field(default_factory=dict)
    """Questions about the sources (e.g. is this an exam?), with when the answer is needed."""


def _previous_travel(session: Session) -> Previous:
    """Itineraries of the published plan by leg, reused (not revalidated) when MOTIS is down."""
    known: dict[tuple[str | None, str | None, datetime, bool], Journey] = {}
    for row in session.scalars(
        select(PlanItemRow).where(
            PlanItemRow.kind == "travel", PlanItemRow.state.in_(("routed", "stale"))
        )
    ):
        trip = row.trip
        if not trip.get("legs"):
            continue
        legs = tuple(
            Leg(
                leg["mode"],
                leg.get("from") or "",
                leg.get("to") or "",
                datetime.fromisoformat(leg["start"]),
                datetime.fromisoformat(leg["end"]),
                datetime.fromisoformat(leg.get("scheduled_start") or leg["start"]),
                datetime.fromisoformat(leg.get("scheduled_end") or leg["end"]),
                False,  # The previous plan is a fallback, not a live observation.
                line=leg.get("line"),
                agency=leg.get("agency"),
                departure_track=leg.get("departure_track"),
                arrival_track=leg.get("arrival_track"),
                scheduled_departure_track=leg.get("scheduled_departure_track"),
                scheduled_arrival_track=leg.get("scheduled_arrival_track"),
                skipped_stops=tuple(leg.get("skipped_stops") or ()),
            )
            for leg in trip["legs"]
        )
        journey = Journey(
            legs,
            datetime.fromisoformat(trip["departure"]),
            datetime.fromisoformat(trip["arrival"]),
            max(0, sum(1 for leg in legs if leg.mode not in ("WALK", "ACCESS")) - 1),
            "previous plan",
        )
        outbound = not trip.get("returning")
        # The leg's identity: the official start reached, or the official end left.
        at = (
            (trip.get("event_start") or trip["end"])
            if outbound
            else (trip.get("event_end") or trip["start"])
        )
        known[(row.origin_id, row.destination_id, utc(datetime.fromisoformat(at)), outbound)] = (
            journey
        )

    def lookup(origin: Place, destination: Place, at: datetime, outbound: bool) -> Journey | None:
        return known.get((origin.id, destination.id, utc(at), outbound))

    return lookup


def _study_demands(
    session: Session,
    now: datetime,
    horizon_end: datetime,
    tz: ZoneInfo,
    held_minutes: dict[str, int],
    declined: set[str],
    tomorrow: datetime,
) -> _StudyDemands:
    # Study demands: the work due within the horizon, each later period of a recurring goal
    # from its start. Work due after the horizon plans its share now: proportional to the
    # study capacity of the horizon, and at least what the known capacity after it cannot
    # absorb, taken in order (earliest first, with the classes and fixed events known).
    task_ids: dict[str, uuid.UUID] = {}
    demands: list[StudyDemand] = []
    spread: dict[str, int] = {}
    warnings: list[Issue] = []
    last_day = (horizon_end - timedelta(minutes=1)).astimezone(tz).date()
    due: list[_Due] = []
    for task in session.scalars(select(StudyTaskRow).where(StudyTaskRow.archived.is_(False))):
        if needs_session(task):
            continue
        task_ids[str(task.id)] = task.id
        remaining = max(0, (remaining_minutes(task) or 0) - held_minutes.get(str(task.id), 0))
        if remaining:
            due.append(_Due(str(task.id), task, remaining, None, task.target_date))
        for start, last_of in later_periods(task, now, horizon_end, tz):
            key = f"{task.id}@{start.date().isoformat()}"
            task_ids[key] = task.id
            due.append(_Due(key, task, task.effort_minutes or 0, start, last_of))
    far = sorted(
        (d for d in due if d.last is not None and d.last > last_day),
        key=lambda d: d.last or date.max,
    )
    if far:
        last = end_of_day(max(d.last or last_day for d in far), tz)
        far_rules = load_rules(session, now, last, tz)
        known = [Interval(c.start, c.end) for c in attended_classes(session, now, last)] + [
            Interval(a.earliest_start_at, a.latest_end_at)
            for a in session.scalars(
                select(ActivityRow).where(
                    ActivityRow.status == "active",
                    ActivityRow.scheduling == "fixed",
                    ActivityRow.latest_end_at > now,
                    ActivityRow.earliest_start_at < last,
                )
            )
        ]
        needed, planned_now = 0, 0
        for item in far:
            since = item.start or now
            deadline = end_of_day(item.last or last_day, tz)
            within = free_minutes(far_rules.study, known, horizon_end, since)
            total = free_minutes(far_rules.study, known, deadline, since)
            needed += item.minutes
            if needed > total:
                until = (item.last or last_day).isoformat()
                warnings.append(
                    Issue(
                        "pace",
                        f"{item.task.subject}@{until}",
                        f"« {item.task.subject} » : avec les échéances plus proches, {needed} "
                        f"min à faire pour {total} min d'étude disponibles d'ici le {until} : "
                        "la répartition régulière ne suffit plus, à revoir avec l'utilisateur",
                    )
                )
            proportional = item.minutes if total <= 0 else item.minutes * within / total
            unabsorbed = (
                needed - free_minutes(far_rules.study, known, deadline, horizon_end) - planned_now
            )
            share = math.ceil(max(proportional, unabsorbed, 15) / 15) * 15
            # A later period with no study time left in the horizon waits for the next one.
            spread[item.key] = 0 if item.start and within <= 0 else min(item.minutes, share)
            planned_now += spread[item.key]
    for item in due:
        target = None if item.last is None else end_of_day(item.last, tz)
        minutes = item.minutes
        if item.key in spread:
            target, minutes = horizon_end, spread[item.key]
        if minutes <= 0:
            continue
        declined_task = f"task:{item.task.id}" in declined
        demands.append(
            StudyDemand(
                item.key,
                item.task.subject,
                minutes,
                target,
                item.task.target_kind,
                priority=item.task.priority,
                not_before=item.start or (tomorrow if declined_task else None),
                completed_minutes=0 if item.start else item.task.completed_minutes,
            )
        )
    periods = [
        (d.task.id, d.key, d.start, end_of_day(d.last, tz))
        for d in due
        if d.start is not None and d.last is not None
    ]
    return _StudyDemands(demands, task_ids, spread, warnings, periods)


def build_input(
    session: Session, now: datetime, tz: ZoneInfo, *, allow_today: bool = False
) -> LoadedInput:
    directory = place_directory(session)
    alternation = residence_alternation(session, directory, tz, now)
    if alternation is None:
        raise PlanningNotConfiguredError(
            "no residence configured (say where you live: set_residence_alternation)"
        )
    horizon_days = int(get_setting(session, "horizon_days"))
    horizon_end = end_of_day((now + timedelta(days=horizon_days)).astimezone(tz).date(), tz)
    today = now.astimezone(tz).date()
    tomorrow = datetime.combine(today + timedelta(days=1), time(0), tzinfo=tz)
    rules = load_rules(session, now, horizon_end, tz)
    declined = {  # same-day moves the user refused today: not placed again before tomorrow
        p.details["ref"] if p.kind == "move_activity" else f"task:{p.details['task_id']}"
        for p in session.scalars(
            select(ProposalRow).where(
                ProposalRow.status == "rejected",
                ProposalRow.kind.in_(MOVE_KINDS),
                ProposalRow.decided_at >= local_midnight(today, tz),
                ProposalRow.decided_at < tomorrow,
            )
        )
    }
    pending = list(
        session.scalars(
            select(ProposalRow).where(
                ProposalRow.status == "pending", ProposalRow.kind.in_(MOVE_KINDS)
            )
        )
    )
    held_refs = {p.details["ref"] for p in pending}
    reserved = [
        Interval(
            datetime.fromisoformat(p.details["to_start"]),
            datetime.fromisoformat(p.details["to_end"]),
        )
        for p in pending
        if p.details.get("to_start")
    ]
    held_minutes: dict[str, int] = {}
    for p in pending:
        if p.kind == "move_block" and p.details.get("task_id"):
            task = p.details["task_id"]
            held_minutes[task] = held_minutes.get(task, 0) + int(p.details.get("minutes", 0))

    commitments: list[Commitment] = []
    answers = get_setting(session, EXAM_SETTING, {}) or {}
    questions: dict[str, datetime] = {}
    for ref, title, start, end, location, uid, exact in attended_classes(session, now, horizon_end):
        exam = answers.get(uid, exam_status(title))
        if exam is None:  # uncertain: asked once per series (the answer covers all of it);
            # meanwhile the full arrival margin (safe side). Stable text: never re-notified.
            question = (
                f"« {title} » est-il un examen ? (réponse valable pour toutes ses séances ; en "
                "attendant, je garde toute la marge d'arrivée)"
            )
            questions[question] = min(questions.get(question, start), start, key=utc)
        commitments.append(
            Commitment(
                ref,
                title,
                start,
                end,
                CommitmentKind.CLASS if exam is False else CommitmentKind.EXAM,
                directory.resolve(location),
                location,
                exact_times=exact,
            )
        )

    requests: list[ActivityRequest] = []
    rows = list(
        session.scalars(
            select(ActivityRow).where(
                ActivityRow.status == "active",
                ActivityRow.latest_end_at > now,
                ActivityRow.earliest_start_at < horizon_end,
            )
        )
    )
    tasks = {t.id: t for t in session.scalars(select(StudyTaskRow))}
    for act in rows:
        ref = f"activity:{act.id}"
        if act.duration_minutes is None or ref in held_refs:
            continue  # duration to confirm, or a move waiting for the user's decision
        if act.all_day and not act.busy:
            continue  # informative all-day event: shown, blocks nothing
        travels = act.place_id is not None and not (act.remote or act.all_day)
        place = directory.get(act.place_id) if travels and act.place_id else None
        duration = timedelta(minutes=act.duration_minutes)
        planned = None if act.placement is None else act.placement.start_at
        underway = (
            act.scheduling == "flexible"
            and planned is not None
            and planned <= now < planned + duration
        )
        pinned = (
            act.scheduling == "flexible"
            and not act.locked
            and not underway
            and not allow_today
            and planned is not None
            and planned > now
            and planned.astimezone(tz).date() == today
        )
        fixed_start = (
            act.earliest_start_at
            if act.scheduling == "fixed"
            else planned
            if underway or pinned
            else (planned or act.preferred_start_at)
            if act.locked
            else None
        )
        task = tasks.get(act.task_id) if act.task_id is not None else None
        if fixed_start is not None:
            commitments.append(
                Commitment(
                    ref,
                    act.title,
                    fixed_start,
                    fixed_start + duration,
                    ACTIVITY_KINDS.get(act.kind, CommitmentKind.OTHER),
                    place,
                    movable=act.scheduling == "flexible" and act.locked and not underway,
                    underway=underway,
                    pinned=pinned,
                    at_home=act.kind == "training" and place is None,
                )
            )
            if not pinned:
                continue  # a pinned item also gets a request: its alternative when displaced
        earliest = act.earliest_start_at
        if ref in declined:
            earliest = max(earliest, tomorrow, key=utc)
            if utc(earliest) >= utc(act.latest_end_at):
                continue
        requests.append(
            ActivityRequest(
                str(act.id),
                act.title,
                duration,
                earliest,
                act.latest_end_at,
                place=place,
                preferred_start=act.preferred_start_at,
                previous_start=planned,
                preferred_day=act.preferred_day,
                sequence_group=act.sequence_group,
                sequence_index=act.sequence_index or 0,
                rest_days=act.rest_days,
                allowed=None if act.kind not in rules.windows else tuple(rules.windows[act.kind]),
                blocked=rules.blocked_for(act.kind),
                task_id=None if task is None else str(task.id),
                deadline=None
                if task is None or task.target_date is None
                else end_of_day(task.target_date, tz),
                strict=task is not None and task.target_kind is TargetKind.HARD,
                training=act.kind == "training",
                outdoor=not act.indoor,
                priority=act.priority,
            )
        )
    expired: dict[str, int] = {}
    for act in session.scalars(
        select(ActivityRow).where(
            ActivityRow.status == "active",
            ActivityRow.task_id.is_not(None),
            ActivityRow.latest_end_at <= now,
        )
    ):
        task = tasks.get(act.task_id) if act.task_id is not None else None
        if (
            task is not None
            and not task.archived
            and task.target_kind is TargetKind.HARD
            and act.duration_minutes
        ):
            expired[str(task.id)] = expired.get(str(task.id), 0) + act.duration_minutes

    study = _study_demands(session, now, horizon_end, tz, held_minutes, declined, tomorrow)
    demands, task_ids, spread, warnings = (
        study.demands,
        study.task_ids,
        study.spread,
        study.warnings,
    )
    subjects = {d.task_id: d.subject for d in demands}

    def key_of(block: PlanItemRow) -> str:
        """The demand a planned block serves: its task, or the goal period it lies in."""
        return next(
            (
                key
                for task, key, start, end in study.periods
                if task == block.task_id and start <= block.start_at < end
            ),
            str(block.task_id),
        )

    def blocks_of(rows_: Any, *, locked: bool) -> list[PlannedBlock]:
        return [
            PlannedBlock(
                key,
                subjects[key],
                b.start_at,
                b.end_at,
                locked=locked,
                ref=f"block:{b.id}",
            )
            for b in rows_
            if (key := key_of(b)) in subjects
        ]

    sessions = list(
        session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.kind == "study",
                PlanItemRow.state == "planned",
                PlanItemRow.end_at > now,
            )
        )
    )
    locked_blocks = blocks_of([b for b in sessions if b.locked], locked=True)
    current = blocks_of([b for b in sessions if not b.locked], locked=False)
    underway_blocks = [
        replace(b, locked=True, ref=None) for b in current if utc(b.start) <= utc(now)
    ]
    pinned_blocks = [
        b
        for b in current
        if utc(b.start) > utc(now) and b.start.astimezone(tz).date() == today and not allow_today
    ]
    previous = [b for b in current if utc(b.start) > utc(now) and b not in pinned_blocks]

    study_prefs = {
        k: v
        for k, v in (get_setting(session, "study_preferences", {}) or {}).items()
        if k in STUDY_PREFERENCE_KEYS
    }
    training = _training(get_setting(session, "training_preferences", {}) or {})
    temporary = [
        TemporaryPreference(
            datetime.fromisoformat(item["start"]),
            datetime.fromisoformat(item["end"]),
            training=_training(
                {**(get_setting(session, "training_preferences", {}) or {}), **item["value"]}
            )
            if item["key"] == "training_preferences"
            else None,
            activity_hours=_hours(item["value"]) if item["key"] == "activity_hours" else None,
        )
        for item in temporary_preferences(session, now)
    ]
    stays = declared_stays(session, directory, tz)
    position = phone_position(session)
    compromised = {  # journeys found compromised in real time: their pairs routed directly
        (row.origin_id, row.destination_id, row.start_at.astimezone(tz).date())
        for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        if (row.observed or {}).get("refresh_status") == "disrupted"
    }

    data = PlanningInput(
        now=now,
        horizon_end=horizon_end,
        timezone=tz,
        alternation=alternation,
        commitments=commitments,
        activities=requests,
        availability=rules.study,
        demands=demands,
        fixed_blocks=locked_blocks + underway_blocks,
        pinned_blocks=pinned_blocks,
        previous_blocks=previous,
        stays=stays,
        initial_place=next(
            (stay.place for stay in stays if utc(stay.start) <= utc(now) < utc(stay.end)),
            None,
        )
        or directory.get(
            last_planned_place(
                schedule_items(
                    session,
                    last_change(now, stays, alternation),
                    now,
                    tz=tz,
                    as_of=now,
                    done=True,
                ),
                now,
            )
        ),
        position=position if assess_position(position, now) is PositionStatus.FRESH else None,
        transport_preferences=transport_preferences(session, now, tz),
        reserved=reserved,
        preferences=Preferences(**study_prefs),
        training_preferences=training,
        temporary=temporary,
        activity_hours=_hours(get_setting(session, "activity_hours")),
        buffer=timedelta(minutes=int(get_setting(session, "buffer_minutes"))),
        class_tolerance=timedelta(minutes=int(get_setting(session, "class_tolerance_minutes"))),
        max_journey=timedelta(minutes=int(get_setting(session, "max_journey_minutes"))),
        previous_travel=_previous_travel(session),
        # Read only by the step-6 planner (``planner.plan``); the day before ``now``: a journey
        # just after midnight reads the table of its deadline's day.
        profiles=reader(
            session,
            now.astimezone(tz).date() - timedelta(days=1),
            horizon_end.astimezone(tz).date(),
            tz,
            compromised,
        ),
        expired_strict_tasks=expired,
    )
    return LoadedInput(data, task_ids, spread, warnings, questions)


def _training(raw: dict[str, Any]) -> TrainingPreferences:
    return TrainingPreferences(**{k: v for k, v in raw.items() if k in TRAINING_PREFERENCE_KEYS})


def _hours(value: dict[str, str]) -> tuple[time, time]:
    return time.fromisoformat(value["start"]), time.fromisoformat(value["end"])


LABELS = {
    CommitmentKind.CLASS: "le cours",
    CommitmentKind.EXAM: "l'examen",
    CommitmentKind.RACE: "la compétition",
    CommitmentKind.TRAINING: "l'entraînement",
    CommitmentKind.OTHER: "l'activité",
}


def _publish_conflicts(session: Session, conflicts: list[Conflict], tz: ZoneInfo) -> set[str]:
    """Proposals when approval can resolve a conflict (unlock), else a notification."""
    keys: set[str] = set()
    for conflict in conflicts:
        other = conflict.other
        if conflict.kind is ConflictKind.LOCKED_BLOCK:
            block_id = conflict.subject_ref.removeprefix("block:")
            propose(
                session,
                "unlock_block",
                f"'{other.title}' chevauche un bloc d'étude verrouillé",
                {
                    "block_id": block_id,
                    "block_start": conflict.subject_start.isoformat(),
                    "commitment": other.ref,
                    "commitment_start": other.start.isoformat(),
                },
                f"unlock:{block_id}:{other.ref}:{other.start.isoformat()}",
            )
        elif conflict.kind is ConflictKind.LOCKED_ACTIVITY:
            assert conflict.subject_kind is not None  # noqa: S101 - activities have a kind
            propose(
                session,
                "unlock_activity",
                f"{LABELS[other.kind].capitalize()} '{other.title}' chevauche "
                f"{LABELS[conflict.subject_kind]} verrouillé(e) '{conflict.subject_title}'",
                {
                    "activity_id": conflict.subject_ref.removeprefix("activity:"),
                    "commitment": other.ref,
                    "commitment_start": other.start.isoformat(),
                },
                f"unlock_activity:{conflict.subject_ref}:{other.ref}:{other.start.isoformat()}",
            )
        else:
            assert conflict.subject_kind is not None  # noqa: S101 - commitments have a kind
            race = CommitmentKind.RACE in (conflict.subject_kind, other.kind)
            when = other.start.astimezone(tz).isoformat(timespec="minutes")
            key = (
                f"conflict:{conflict.subject_ref}:{other.ref}:{conflict.subject_start.isoformat()}:"
                f"{other.start.isoformat()}"
            )
            keys.add(key[:300])
            notify(
                session,
                "race_conflict" if race else "fixed_conflict",
                "Conflit avec une compétition" if race else "Conflit entre engagements fixes",
                f"{LABELS[conflict.subject_kind].capitalize()} '{conflict.subject_title}' "
                f"chevauche {LABELS[other.kind]} '{other.title}' ({when}). Rien n'est déplacé "
                "automatiquement : à arbitrer.",
                key,
            )
    return keys


def _publish_moves(session: Session, pending: list[PendingMove], tz: ZoneInfo) -> None:
    """One proposal per move waiting for approval; its target slot is held meanwhile."""
    for move in pending:
        when = move.start.astimezone(tz).strftime("%d/%m %H:%M")
        target = (
            "aucun autre créneau trouvé : la retirer de la journée ?"
            if move.to_start is None
            else f"proposition : {move.to_start.astimezone(tz).strftime('%d/%m %H:%M')}"
        )
        why = (
            "le trajet réel ne permet plus d'y arriver"
            if move.reason == "itinerary"
            else "elle ne tient plus dans la journée"
        )
        kind = "move_block" if move.ref.startswith("block") else "move_activity"
        details: dict[str, Any] = {
            "ref": move.ref,
            "task_id": move.task_id,
            "title": move.title,
            "from_start": move.start.isoformat(),
            "from_end": move.end.isoformat(),
            "to_start": None if move.to_start is None else move.to_start.isoformat(),
            "to_end": None if move.to_end is None else move.to_end.isoformat(),
            "minutes": int((utc(move.end) - utc(move.start)).total_seconds() // 60),
            "reason": move.reason,
        }
        if kind == "move_activity":
            details["activity_id"] = move.ref.removeprefix("activity:")
        propose(
            session,
            kind,
            f"Déplacer « {move.title} » ({when}) : {why} ; {target}",
            details,
            f"move:{move.ref}:{move.start.isoformat()}",
        )


def _expire_moves(session: Session, now: datetime) -> None:
    """A move proposal whose slot has passed can no longer be applied."""
    for row in session.scalars(
        select(ProposalRow).where(ProposalRow.status == "pending", ProposalRow.kind.in_(MOVE_KINDS))
    ):
        moment = row.details.get("to_start") or row.details["from_start"]
        if datetime.fromisoformat(moment) <= now:
            row.status, row.decided_at = "obsolete", now


def _publish_issues(
    session: Session,
    outcome: PlanningOutcome,
    pace: list[Issue],
    now: datetime,
    tz: ZoneInfo,
    keep: set[str],
) -> None:
    """Questions, issues and load alerts through the shared notification service, keyed by
    their identity; those no longer raised by the latest plan are resolved (acknowledged): one
    unresolved-issue tracking."""
    raised = set(keep)
    for question in outcome.questions:
        key = f"question:{digest(question)}"
        raised.add(key)
        notify(
            session,
            "question",
            "Tempo a besoin d'une précision",
            question,
            key,
            due_at=outcome.question_due.get(question),
        )
    outage = [i for i in outcome.issues if i.code == "routing_unavailable"]
    if outage:
        key = f"routing_outage:{now.astimezone(tz).date().isoformat()}"
        raised.add(key)
        notify(
            session,
            "routing_outage",
            "Routage indisponible",
            f"Le calcul d'itinéraire est indisponible ({len(outage)} trajet(s) non revalidé(s)) : "
            "les itinéraires déjà calculés sont gardés, le reste du temps autour des engagements "
            "est bloqué, rien n'est inventé. Ce n'est pas une impossibilité ; recalcul "
            "automatique dès le retour du service.",
            key,
        )
    for issue in outcome.issues:
        if issue.code in ("routing_unavailable", "unknown_location"):
            continue  # grouped above / asked as a question
        key = f"issue:{issue.code}:{digest(issue.subject)}"
        raised.add(key)
        notify(session, "plan_issue", "Tempo : point à vérifier", issue.text, key)
    for alert in pace:
        key = f"pace:{digest(alert.subject)}"
        raised.add(key)
        notify(session, "plan_issue", "Tempo : charge à surveiller", alert.text, key)
    resolve_absent(session, ("question", "plan_issue", "routing_outage"), raised, now)


def mark_missed_blocks(session: Session, now: datetime) -> int:
    """Past sessions of the plan never reported done become ``missed`` and are notified once;
    their effort is planned again. Cancelled sessions and sessions of completed tasks are never
    reported as missed."""
    open_tasks = {
        t.id: t.subject
        for t in session.scalars(select(StudyTaskRow).where(StudyTaskRow.archived.is_(False)))
    }
    rows = [
        r
        for r in session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.kind == "study",
                PlanItemRow.state == "planned",
                PlanItemRow.end_at <= now,
            )
        )
        if r.task_id in open_tasks
    ]
    for row in rows:
        row.state = "missed"
        assert row.task_id is not None  # noqa: S101 - a study session has its task
        notify(
            session,
            "missed_block",
            "Session d'étude manquée",
            f"La session « {open_tasks[row.task_id]} » du "
            f"{row.start_at.isoformat(timespec='minutes')} n'a pas été marquée comme faite : "
            "son temps est replanifié. Marquez-la comme faite si vous l'avez réalisée.",
            f"missed:{row.id}",
        )
    return len(rows)


REPLAN_LOCK = 0x7E4D0
"""PostgreSQL advisory lock shared by planning and its input writers."""


def lock_replan(session: Session) -> None:
    """Take the planner lock before locking or changing any of its input rows."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": REPLAN_LOCK})


def _write_journey(row: PlanItemRow, block: TravelBlock, version: ScheduleVersion) -> None:
    """A journey of the computed plan written into its row: places, times, status and the
    itinerary published; the worker's observation starts over."""
    journey = block.journey
    row.start_at, row.end_at, row.state = block.start, block.end, block.status.value
    row.origin_id, row.destination_id = block.origin.id, block.destination.id
    row.journey = {
        "origin_name": block.origin.name,
        "destination_name": block.destination.name,
        "returning": block.returning,
        "event_title": block.event_title,
        "event_start": None if block.event_start is None else block.event_start.isoformat(),
        "event_end": None if block.event_end is None else block.event_end.isoformat(),
        **journey_payload(journey, operator_key="agency", stale=block.status is TravelStatus.STALE),
        # MOTIS refreshes its own itineraries; a GPS origin is not a native one.
        "itinerary_id": None
        if journey is None or block.origin.id == "gps"
        else journey.itinerary_id,
        "arrival_margin_seconds": None
        if journey is None or block.returning or block.event_start is None
        else int((utc(block.event_start) - utc(journey.arrival)).total_seconds()),
        "alternatives": [
            {
                "departure": alt.departure.isoformat(),
                "arrival": alt.arrival.isoformat(),
                "transfers": alt.transfers,
                "realtime_reported": alt.uses_realtime,
            }
            for alt in block.alternatives
        ],
    }
    row.observed, row.version_id = None, version.id


LEG_KEYS = (
    "mode",
    "line",
    "agency",
    "from",
    "to",
    "start",
    "end",
    "scheduled_start",
    "scheduled_end",
    "departure_track",
    "arrival_track",
    "scheduled_departure_track",
    "scheduled_arrival_track",
    "skipped_stops",
)
"""What a change of a leg is (realtime flags and freshness are not)."""


def _journey_shape(row: PlanItemRow) -> tuple[Any, ...]:
    """What the user sees of a journey: a change of it is reported (``journeys_changed``)."""
    journey = row.journey or {}
    legs = tuple(
        tuple(tuple(v) if isinstance(v := leg.get(key), list) else v for key in LEG_KEYS)
        for leg in journey.get("legs", [])
    )
    times = (utc(row.start_at), utc(row.end_at))
    places = (row.state, row.origin_id, row.destination_id)
    return (*places, *times, legs, tuple(journey.get("warnings", [])))


def _placements(
    session: Session, version: ScheduleVersion | None, horizon: Interval
) -> dict[str, tuple[datetime, timedelta]]:
    """Activity placements a computation published in the horizon: start and duration."""
    if version is None:
        return {}
    return {
        str(row.activity_id): (row.start_at, row.end_at - row.start_at)
        for row in session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.kind == "activity",
                PlanItemRow.version_id == version.id,
                PlanItemRow.start_at >= horizon.start,
                PlanItemRow.start_at < horizon.end,
            )
        )
    }


def _match_sessions(
    old: list[tuple[uuid.UUID | None, datetime, datetime]],
    new: list[tuple[uuid.UUID | None, datetime, datetime]],
) -> dict[int, int]:
    """Old session index -> new session index, task by task (``(task, start, end)``): pairs by
    closest start, then closest duration, then earlier old and earlier new start, taken
    greedily one to one, whatever the distance (a change of day is a move)."""
    pairs = sorted(
        (
            (
                abs(utc(n_start) - utc(o_start)),
                abs((utc(n_end) - utc(n_start)) - (utc(o_end) - utc(o_start))),
                utc(o_start),
                utc(n_start),
            ),
            i,
            j,
        )
        for i, (o_task, o_start, o_end) in enumerate(old)
        for j, (n_task, n_start, n_end) in enumerate(new)
        if o_task == n_task
    )
    matched: dict[int, int] = {}
    taken: set[int] = set()
    for _, i, j in pairs:
        if i not in matched and j not in taken:
            matched[i] = j
            taken.add(j)
    return matched


def _publish_sessions(
    session: Session,
    loaded: LoadedInput,
    outcome: PlanningOutcome,
    result: PlanResult,
    version: ScheduleVersion,
    now: datetime,
) -> dict[str, Any]:
    """Study sessions: locked, past, under-way and pinned ones keep their row; a move of the day
    waiting for the user's approval leaves the plan (the approval brings it back with its
    identifier). Every other planned session is matched, task by task, to a new one
    (``_match_sessions``): a matched row is moved (start changed) or resized, the others are
    removed or added."""
    stored = set(loaded.data.fixed_blocks) | set(outcome.kept_blocks)
    kept = {b.ref for b in outcome.kept_blocks}
    held = {move.ref for move in outcome.pending}
    mobile: list[PlanItemRow] = []
    removed = 0
    for row in session.scalars(
        select(PlanItemRow).where(
            PlanItemRow.kind == "study",
            PlanItemRow.locked.is_(False),
            PlanItemRow.state == "planned",
            PlanItemRow.start_at > now,
        )
    ):
        if f"block:{row.id}" in held:
            session.delete(row)
            removed += 1
        elif f"block:{row.id}" not in kept:
            mobile.append(row)
    fresh = [b for b in result.blocks if b not in stored]
    matched = _match_sessions(
        [(row.task_id, row.start_at, row.end_at) for row in mobile],
        [(loaded.task_ids[block.task_id], block.start, block.end) for block in fresh],
    )
    moved = resized = same = shift = 0
    for i, row in enumerate(mobile):
        if i not in matched:
            session.delete(row)
            removed += 1
            continue
        block = fresh[matched[i]]
        if utc(row.start_at) != utc(block.start):
            moved += 1
            shift += int(abs(utc(block.start) - utc(row.start_at)).total_seconds() // 60)
        elif utc(row.end_at) != utc(block.end):
            resized += 1
        else:
            same += 1
        row.start_at, row.end_at = block.start, block.end
    taken = set(matched.values())
    for j, block in enumerate(fresh):
        if j not in taken:
            session.add(
                PlanItemRow(
                    kind="study",
                    task_id=loaded.task_ids[block.task_id],
                    start_at=block.start,
                    end_at=block.end,
                    state="planned",
                )
            )
    session.flush()
    session.execute(
        update(PlanItemRow)
        .where(
            PlanItemRow.kind == "study",
            PlanItemRow.locked.is_(False),
            PlanItemRow.state == "planned",
            PlanItemRow.end_at > now,
        )
        .values(version_id=version.id)
    )
    underway = sum(1 for b in loaded.data.fixed_blocks if b.ref is None)
    return {
        "added_blocks": len(fresh) - len(matched),
        "removed_blocks": removed,
        "moved_blocks": moved,
        "resized_blocks": resized,
        "kept_blocks": same + len(outcome.kept_blocks) + underway,
        "total_shift_minutes": shift,
    }


def _publish_placements(
    session: Session,
    outcome: PlanningOutcome,
    version: ScheduleVersion,
    previous: ScheduleVersion | None,
    horizon: Interval,
) -> dict[str, Any]:
    """Flexible activities: one placement each, moved, created or removed (unplaced); a
    placement the planner did not decide (under way, locked, waiting for approval) stays. The
    computation stamps every placement of its plan, which gives the next one what it
    published."""
    before = _placements(session, previous, horizon)
    for placed in outcome.activities:
        act = session.get(ActivityRow, uuid.UUID(placed.activity_id))
        if act is not None:
            act.place(placed.start)
    for missing in outcome.unplaced_activities:
        act = session.get(ActivityRow, uuid.UUID(missing))
        if act is not None:
            act.place(None)
    session.flush()
    in_plan = select(ActivityRow.id).where(
        ActivityRow.status == "active", ActivityRow.scheduling == "flexible"
    )
    session.execute(
        update(PlanItemRow)
        .where(
            PlanItemRow.kind == "activity",
            PlanItemRow.activity_id.in_(in_plan),
            PlanItemRow.start_at >= horizon.start,
            PlanItemRow.start_at < horizon.end,
        )
        .values(version_id=version.id)
    )
    after = {
        activity: (start, timedelta(minutes=act.duration_minutes or 0))
        for activity, (start, _) in _placements(session, version, horizon).items()
        if (act := session.get(ActivityRow, uuid.UUID(activity))) is not None
    }
    shared = before.keys() & after.keys()
    return {
        "added_activities": sorted(after.keys() - before.keys()),
        "removed_activities": sorted(before.keys() - after.keys()),
        "moved_activities": [
            {"id": a, "from": utc(before[a][0]).isoformat(), "to": utc(after[a][0]).isoformat()}
            for a in sorted(shared)
            if utc(before[a][0]) != utc(after[a][0])
        ],
        "resized_activities": sorted(a for a in shared if before[a][1] != after[a][1]),
    }


def _publish_journeys(
    session: Session, outcome: PlanningOutcome, version: ScheduleVersion
) -> dict[str, Any]:
    """Journeys by anchor: rewritten, added or removed. Returns whether the user sees a change
    (times, status, places, legs, notices; never the realtime flags nor the observation)."""
    journeys: dict[str, PlanItemRow] = {}
    changed = False
    for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel")):
        if row.anchor is None:
            session.delete(row)  # a journey migrated without anchor: published anew
            changed = True
        else:
            journeys[row.anchor] = row
    for trip in outcome.travel:
        found = journeys.pop(trip.anchor, None)
        if found is None:
            found = PlanItemRow(kind="travel", anchor=trip.anchor)
            session.add(found)
        before = None if found.start_at is None else _journey_shape(found)
        _write_journey(found, trip, version)
        changed = changed or before != _journey_shape(found)
    for row in journeys.values():
        session.delete(row)
        changed = True
    return {"journeys_changed": changed}


def _troubles(outcome: PlanningOutcome, version: ScheduleVersion) -> list[dict[str, Any]]:
    """The journeys of a rejected attempt that are not routed, as published journeys read
    (``explain_plan``): the attempt is never published, only these are kept."""
    troubles = []
    for trip in outcome.travel:
        if trip.status is not TravelStatus.ROUTED:
            row = PlanItemRow(kind="travel")
            _write_journey(row, trip, version)
            troubles.append(row.trip)
    return troubles


def replan(
    session: Session,
    routing: RoutingProvider,
    now: datetime,
    tz: ZoneInfo,
    *,
    reason: str,
    mode: str = "local",
    allow_today: bool = False,
    solver_seconds: float = WORKER_SOLVER_SECONDS,
) -> ScheduleVersion:
    """Compute and publish a new plan within ``solver_seconds`` (the worker's budget unless
    the caller gives its own).

    ``mode = "global"`` (explicit request only) drops stability; ``allow_today`` (explicit
    request to reorganise the current day, implied by global) lets today's placements move
    without a proposal. Locked and under-way items stay protected in every mode."""
    lock_replan(session)
    requested = replan_request(session)
    routing_with_access = access_routing(session, routing)
    refresh_task_sessions(session, now, tz)
    _expire_moves(session, now)
    missed = mark_missed_blocks(session, now)
    loaded = build_input(session, now, tz, allow_today=allow_today or mode == "global")
    previous = active_version(session)
    previous_summary = {} if previous is None else previous.summary
    horizon = Interval(now, loaded.data.horizon_end)
    if mode == "global":
        loaded = replace(
            loaded,
            data=replace(
                loaded.data,
                previous_blocks=[],
                activities=[replace(t, previous_start=None) for t in loaded.data.activities],
            ),
        )
    outcome = plan(replace(loaded.data, solver_seconds=solver_seconds), routing_with_access)
    for question, due in loaded.questions.items():
        outcome.questions.append(question)
        outcome.question_due[question] = due
    if loaded.questions and outcome.status in (
        OutcomeStatus.COMPLETE,
        OutcomeStatus.PENDING_APPROVAL,
    ):
        outcome.status = OutcomeStatus.PARTIAL  # an open question is never a complete plan
    result = outcome.result
    spread = loaded.spread
    # A share planned for a far deadline is not a missed deadline: reported as a warning.
    misses = [t for t in outcome.deadline_misses if t not in spread]
    behind = [t for t in outcome.deadline_misses if t in spread]
    summary: dict[str, Any] = {
        "missed_blocks": missed,
        "spread": spread,
        "reason": reason,
        "mode": mode,
        "planned_at": now.isoformat(),
        "horizon_end": loaded.data.horizon_end.isoformat(),
        "status": outcome.status.value,
        "issues": [issue.text for issue in outcome.issues],
        "warnings": outcome.warnings + [warning.text for warning in loaded.warnings],
        "violations": outcome.violations,
        "unplaced_activities": outcome.unplaced_activities,
        "unplanned_minutes": outcome.unplanned_minutes,
        "hard_deadline_misses": [t for t in outcome.hard_deadline_misses if t not in spread],
        "deadline_misses": misses,
        "study_effort": {}
        if result is None
        else {task: asdict(effort) for task, effort in result.study_effort.items()},
        "behind_regular_pace": behind,
        "outside_hours": outcome.outside_hours,
        "deadline_capacity": {k: v for k, v in outcome.deadline_capacity.items() if k in misses},
        "study_capacity": outcome.study_capacity,
        "no_journey": outcome.no_journey,
        "conflicts": [c.describe() for c in outcome.conflicts],
        "questions": outcome.questions,
        "pending_approval": [
            {
                "ref": p.ref,
                "title": p.title,
                "from": p.start.isoformat(),
                "to": None if p.to_start is None else p.to_start.isoformat(),
            }
            for p in outcome.pending
        ],
        "unconfirmed_journeys": outcome.unconfirmed_journeys,
        "journeys_to_refresh": sum(
            1
            for b in outcome.travel
            if b.status in (TravelStatus.STALE, TravelStatus.UNCONFIRMED, TravelStatus.UNKNOWN)
        ),
    }
    usable = outcome.status in (
        OutcomeStatus.COMPLETE,
        OutcomeStatus.PARTIAL,
        OutcomeStatus.PENDING_APPROVAL,
    )
    version = ScheduleVersion(
        state="active" if usable else "rejected",
        solver_status=(result.solver_status if result else "")[:20],
        summary=summary,
    )
    if usable:
        session.execute(
            update(ScheduleVersion)
            .where(ScheduleVersion.state == "active")
            .values(state="superseded")
        )
    session.add(version)
    session.flush()

    if usable:
        assert result is not None  # noqa: S101 - a usable outcome carries its solver result
        # The plan becomes the rows of ``plan_item``, each keeping its identifier; the diff
        # says what changed, by identifier.
        diff = {
            **_publish_sessions(session, loaded, outcome, result, version, now),
            **_publish_placements(session, outcome, version, previous, horizon),
            **_publish_journeys(session, outcome, version),
        }
        _publish_moves(session, outcome.pending, tz)
        diff.update(
            new_deadline_misses=sorted(
                set(misses) - set(previous_summary.get("deadline_misses", []))
            ),
            resolved_deadline_misses=sorted(
                set(previous_summary.get("deadline_misses", [])) - set(misses)
            ),
            # Only what this re-plan makes worse: earlier problems are not repeated.
            new_unplanned={
                task: minutes
                for task, minutes in summary["unplanned_minutes"].items()
                if minutes > previous_summary.get("unplanned_minutes", {}).get(task, 0)
            },
            new_unplaced_activities=sorted(
                set(summary["unplaced_activities"])
                - set(previous_summary.get("unplaced_activities", []))
            ),
            new_conflicts=[
                f"« {c.subject_title} » chevauche « {c.other.title} » le "
                f"{c.subject_start.astimezone(tz):%d/%m à %H:%M}"
                for c in outcome.conflicts
                if c.describe() not in previous_summary.get("conflicts", [])
            ],
        )
        version.summary = {**summary, "diff": diff}
        keep = _publish_conflicts(session, outcome.conflicts, tz)
        _publish_issues(session, outcome, loaded.warnings, now, tz, keep)
        subjects = {str(t.id): t.subject for t in session.scalars(select(StudyTaskRow))}
        deadline_keys = {f"deadline:{task}" for task in misses}
        for task in misses:
            minutes = outcome.deadline_capacity.get(task, {}).get(
                "uncovered_at_deadline_minutes", outcome.unplanned_minutes.get(task, 0)
            )
            strict = task in outcome.hard_deadline_misses
            notify(
                session,
                "deadline",
                "Échéance non couverte par le planning" + (" (stricte)" if strict else ""),
                f"« {task_label(task, subjects)} » : {minutes} min restent non couvertes avant "
                "l'échéance dans ce calcul. Demandez les alternatives à Tempo.",
                f"deadline:{task}",
            )
        resolve_absent(session, ("deadline",), deadline_keys, now)
    else:
        reason_text = "; ".join(outcome.violations) or (
            "calcul inconclusif dans le temps imparti (ce n'est pas une impossibilité)"
        )
        notify(
            session,
            "plan_rejected",
            "Planification impossible à valider",
            f"Le nouveau planning n'a pas été appliqué (l'ancien reste actif) : {reason_text}",
            f"rejected:{digest(reason_text)}:{now.date()}",
        )
        _publish_conflicts(session, outcome.conflicts, tz)
        version.summary = {**summary, "journeys_with_problems": _troubles(outcome, version)}
    audit(
        session,
        ACTOR,
        "replan",
        "schedule_version",
        str(version.id),
        reason=reason,
        status=outcome.status.value,
    )
    if usable and requested is not None:
        acknowledge_replan(session, requested)
    return version


__all__ = [
    "LoadedInput",
    "PlanningNotConfiguredError",
    "build_input",
    "load_rules",
    "mark_missed_blocks",
    "replan",
]
