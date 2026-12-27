"""Database side of planning: load inputs, run the engine, persist the outcome.

A re-plan is a calculation (``calculate``: plain data) then its publication (``publish``),
the only one: a preview keeps the plan it computed and its agreement publishes it as it is,
without computing again (user's decision of 19/12, issue #2).

Persistence rules:
- A valid outcome (``complete``, ``partial``) is published: the computation
  becomes the ``active`` version (the previous one is ``superseded``, the journal of the
  calculations) and the plan becomes the rows of ``plan_item``, each keeping its identifier
  (``_publish_sessions``, ``_publish_journeys``). ``invalid`` and
  ``no_solution`` never replace the published plan: recorded ``rejected`` (with their journeys
  that are not routed) and notified (a technical failure never destroys the last valid
  schedule). MOTIS unavailable: no outcome at all, the published plan stays
  (``RoutingUnavailableError``, notified and tried again by the worker).
- Sessions under way are never moved: an overlap with another commitment is notified.
  Everything else, the current day included, is placed again by the model (stability is a
  cost; a time the user gave holds by its condition, ``Rules.allowed``).
- Questions, issues and conflicts are published through the shared notification service
  (``db.store``), de-duplicated by their identity (an issue by its kind and subject, never by
  its wording); a question or issue that disappeared from the latest plan is resolved
  automatically (acknowledged).
"""

import math
import uuid
from collections.abc import Collection, Iterator
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.orm import Session

from tempo.const import DAYLIGHT_WEIGHT, DEPARTURE_LOOKAHEAD, SESSION_SETTING, WORK_CATEGORIES
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    NotificationRow,
    PlanItemRow,
    ScheduleVersion,
    series_ref,
)
from tempo.db.store import (
    access_routing,
    acknowledge_replan,
    active_version,
    attended,
    audit,
    base_locations,
    declared_stays,
    digest,
    get_setting,
    notify,
    phone_position,
    place_directory,
    replan_state,
    residence_alternation,
    resolve_absent,
    trip_conditions,
)
from tempo.domain.models import Range
from tempo.domain.ops import close, given_at, logged, remaining, set_minutes
from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    Conflict,
    Heading,
    OutcomeStatus,
    PlanningInput,
    PlanningOutcome,
    free_minutes,
    position_place,
)
from tempo.planning.planner import plan
from tempo.planning.profiles import Key, reader
from tempo.planning.views import last_planned_place, schedule_items
from tempo.scheduler.model import (
    SESSION_PREFERENCE_KEYS,
    Preferences,
    SoftCondition,
    enough,
)
from tempo.scheduler.model import (
    Session as PlannedSession,
)
from tempo.timeutil import Interval, end_of_day, local_midnight, subtract, utc
from tempo.transport.itinerary import journey_payload
from tempo.transport.location import (
    DeclaredStay,
    PhonePosition,
    PositionStatus,
    assess_position,
    is_at,
    last_change,
)
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import RoutingProvider
from tempo.transport.travel import Issue, TravelBlock, TravelStatus

ACTIVITY_KINDS = {"race": CommitmentKind.RACE, "training": CommitmentKind.TRAINING}
ACTOR = "planner"


def _kind(act: ActivityRow) -> CommitmentKind:
    """How a commitment is named: a class (an exam, or maybe one: named so until the user
    answers), a race, a training, another activity."""
    if act.kind == "class":
        return CommitmentKind.CLASS if act.late_allowed else CommitmentKind.EXAM
    return ACTIVITY_KINDS.get(act.kind, CommitmentKind.OTHER)


def _trained_today(session: Session, now: datetime, tz: ZoneInfo) -> bool:
    """A training is over earlier today (a session not missed, or a fixed training attended):
    the day is taken, no flexible training goes there (demande du 08/12)."""
    since = local_midnight(now.astimezone(tz).date(), tz)
    over = session.scalars(
        select(PlanItemRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(
            ActivityRow.kind == "training",
            PlanItemRow.kind == "session",
            PlanItemRow.start_at >= since,
            PlanItemRow.end_at <= now,
            PlanItemRow.state.not_in(("missed", "cancelled")),
        )
        .limit(1)
    ).first()
    if over is not None:
        return True
    fixed = session.scalars(
        select(ActivityRow).where(
            ActivityRow.kind == "training",
            ActivityRow.scheduling == "fixed",
            ActivityRow.status != "cancelled",
            ActivityRow.earliest_start_at >= since,
            ActivityRow.latest_end_at <= now,
        )
    ).all()
    return any(act.attended() is not None for act in fixed)


class PlanningNotConfiguredError(RuntimeError):
    """A prerequisite (residence) is missing: Tempo asks instead of guessing."""


def _days(start: datetime, end: datetime, tz: ZoneInfo) -> list[date]:
    day, last = start.astimezone(tz).date(), end.astimezone(tz).date()
    out = []
    while day <= last:
        out.append(day)
        day += timedelta(days=1)
    return out


NEAR = timedelta(days=7)
"""Ranges read around the horizon: the nearest range of a weekly condition before or after a
session (its distance counts across days)."""


@dataclass(frozen=True, slots=True)
class Condition:
    """A stored condition expanded over the days read (``load_rules``)."""

    wanted: bool
    weight: int | None
    """None: strict."""
    category: str | None
    activity: str | None
    spans: tuple[Interval, ...]
    days: tuple[Interval, ...] | None
    """Dated (every range dated): the days it concerns; None: every session of its scope."""
    after: tuple[str, ...]

    def concerns(self, category: str, activity: str | None) -> bool:
        if self.activity is not None:
            return self.activity == activity
        return self.category in (None, category)


@dataclass(frozen=True, slots=True)
class Rules:
    """The conditions of one horizon, the same mechanism for every flexible activity
    (ARCHITECTURE.md §5, §8): strict ones bound where a session may lie, soft ones cost
    (``SoftCondition``), the {after} ranges give the order."""

    conditions: list[Condition]

    def allowed(
        self, window: Interval, category: str, activity: str | None = None
    ) -> list[Interval]:
        """``window`` less what the strict conditions forbid: an avoided one its spans, a
        wanted one everything outside its spans (on the days it concerns, every day for one of
        an activity: the user's decision of 22/12, #43, a time given to it holds it there)."""
        allowed = [window]
        for c in self.conditions:
            if c.weight is not None or not c.concerns(category, activity):
                continue
            if c.wanted:
                free = c.days is not None and c.activity is None
                keep = [*c.spans, *(subtract(window, c.days or ()) if free else [])]
                allowed = [part for w in allowed for part in subtract(w, subtract(w, keep))]
            else:
                allowed = [part for w in allowed for part in subtract(w, c.spans)]
        return allowed

    def soft(self, category: str, activity: str | None = None) -> tuple[SoftCondition, ...]:
        return tuple(
            SoftCondition(c.weight, c.wanted, c.spans, c.days)
            for c in self.conditions
            if c.weight is not None and c.concerns(category, activity)
        )

    def after(self, activity: str) -> tuple[str, ...]:
        return tuple(a for c in self.conditions if c.activity == activity for a in c.after)


def load_rules(session: Session, start: datetime, end: datetime, tz: ZoneInfo) -> Rules:
    """Every condition of the schedule (those of the journeys: ``store.trip_conditions``; of
    an activity, only one still to place; a dated one whose dates are over, none), its ranges
    expanded on the local days from ``start`` to ``end`` and ``NEAR`` around, with the daylight
    of the outdoor trainings (``_daylight``)."""
    days = _days(start - NEAR, end + NEAR, tz)
    placeable = select(ActivityRow.id).where(
        ActivityRow.status == "active", ActivityRow.ends_after(start)
    )
    rows = session.scalars(
        select(ConditionRow).where(
            ConditionRow.trips.is_(False),
            or_(ConditionRow.activity_id.is_(None), ConditionRow.activity_id.in_(placeable)),
        )
    )
    stated = [
        (
            row.wanted,
            row.weight,
            row.category,
            row.activity_id,
            [Range.model_validate(item) for item in row.ranges],
        )
        for row in rows
    ] + [
        (True, DAYLIGHT_WEIGHT, None, activity, [light])
        for activity, light in _daylight(session, days, start, tz)
    ]
    conditions = []
    for wanted, weight, category, activity, ranges in stated:
        timed = [r for r in ranges if r.after is None]
        spans = [span for day in days for r in timed if (span := r.on(day, tz)) is not None]
        dated = bool(timed) and all(r.dated() for r in timed)
        if timed and all(r.over(start, tz) for r in timed):
            continue  # its dates are over: a time given and gone no longer holds its activity
        conditions.append(
            Condition(
                wanted,
                weight,
                category,
                None if activity is None else str(activity),
                tuple(sorted(spans, key=lambda i: utc(i.start))),
                tuple(
                    Interval(local_midnight(day, tz), end_of_day(day, tz))
                    for day in days
                    if any(r.concerns(day, tz) for r in timed)
                )
                if dated
                else None,
                tuple(r.after for r in ranges if r.after is not None),
            )
        )
    return Rules(conditions)


def _daylight(
    session: Session, days: list[date], start: datetime, tz: ZoneInfo
) -> Iterator[tuple[uuid.UUID, Range]]:
    """Daylight (§5): an active flexible outdoor training still to place is wanted from sunrise
    to sunset at its place, else at the base location of the day, on each of ``days`` in its
    window. Read with the plan, never stored: it follows the window, the place and the
    residences as they are now (#66)."""
    from astral import Observer
    from astral.sun import sun

    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.status == "active",
            ActivityRow.ends_after(start),
            ActivityRow.kind == "training",
            ActivityRow.scheduling == "flexible",
            ActivityRow.indoor.is_(False),
        )
    ).all()
    if not rows:
        return
    directory = place_directory(session)
    bases = base_locations(session, directory)
    for row in rows:
        place = None if row.place_id is None else directory.get(row.place_id)
        first = row.earliest_start_at.astimezone(tz).date()
        for day in days:
            if day < first or (
                row.latest_end_at is not None
                and utc(local_midnight(day, tz)) >= utc(row.latest_end_at)
            ):
                continue
            where = place or next((b.place for b in bases if b.covers(day)), None)
            if where is None:
                continue
            spot = where.coordinates
            times = sun(Observer(spot.lat, spot.lon), date=day, tzinfo=tz)
            yield (
                row.id,
                Range(
                    from_=day.isoformat(),
                    to=day.isoformat(),
                    start=times["sunrise"].strftime("%H:%M"),
                    end=times["sunset"].strftime("%H:%M"),
                ),
            )


@dataclass(frozen=True, slots=True)
class LoadedInput:
    data: PlanningInput
    spread: dict[str, int] = field(default_factory=dict)
    """Flexible activities whose window ends beyond the horizon -> minutes planned in this
    horizon."""
    warnings: list[Issue] = field(default_factory=list)
    """Load to watch (``pace``): the regular distribution no longer suffices."""
    questions: dict[str, datetime] = field(default_factory=dict)
    """Questions about the sources (e.g. is this an exam?), with when the answer is needed."""
    question_subject: dict[str, dict[str, Any]] = field(default_factory=dict)
    """What each of them is about (``notification.subject``, issue #36)."""
    beyond: list[dict[str, Any]] = field(default_factory=list)
    """Sessions of the activities the user gave a time after the horizon, as ``calculate``
    returns them: at that time, whatever the rest of the plan."""


def _spread(
    session: Session,
    requests: list[ActivityRequest],
    kinds: dict[str, str],
    now: datetime,
    horizon_end: datetime,
    tz: ZoneInfo,
    grid: int,
) -> tuple[dict[str, int], list[Issue]]:
    """The share of the work due after the horizon to plan now (split activities), on the
    ``grid``: proportional to its allowed time of the horizon, and at least what the known
    allowed time after it cannot absorb, taken in order (earliest first, with the classes and
    fixed events known), never less than one session that is not brief (``model.enough``), and
    all of it when the rest would be shorter than that. An occurrence of a recurring goal
    starting later with no allowed time left in the
    horizon waits for the next one. Work shorter than one session counts for no share and no
    pace warning (``pace``: the regular distribution no longer suffices)."""
    warnings: list[Issue] = []

    def minutes(request: ActivityRequest) -> int:
        return int(request.duration.total_seconds() // 60)

    def held_whole(request: ActivityRequest) -> bool:
        """Whether a free period of the horizon is long enough for its one block."""
        return any(
            min(utc(w.end), utc(horizon_end)) - max(utc(w.start), utc(now)) >= request.duration
            for w in request.allowed
        )

    # One block is planned whole or waits: nothing is read after the horizon (issue #60).
    spread = {
        r.activity_id: minutes(r) if held_whole(r) else 0
        for r in requests
        if r.sessions is None and r.latest_end and utc(r.latest_end) > utc(horizon_end)
    }

    far = sorted(
        (
            r
            for r in requests
            if r.sessions is not None
            and r.latest_end is not None
            and utc(r.latest_end) > utc(horizon_end)
            and minutes(r) >= r.sessions[0]
        ),
        key=lambda r: utc(r.latest_end or horizon_end),
    )
    if not far:
        return spread, warnings
    last = max((r.latest_end or horizon_end for r in far), key=utc)
    rules = load_rules(session, now, last, tz)
    known = [Interval(start, end) for _, start, end in attended(session, now, last)]
    needed, planned_now = 0, 0
    for item in far:
        assert item.latest_end is not None and item.sessions is not None  # noqa: S101 - far
        since = max(now, item.earliest_start, key=utc)
        deadline = item.latest_end
        allowed = rules.allowed(
            Interval(since, deadline), kinds[item.activity_id], item.activity_id
        )
        within = free_minutes(allowed, known, horizon_end, since)
        total = free_minutes(allowed, known, deadline, since)
        work = minutes(item)
        needed += work
        if needed > total:
            until = (deadline - timedelta(minutes=1)).astimezone(tz).date().isoformat()
            warnings.append(
                Issue(
                    "pace",
                    f"{item.title}@{until}",
                    f"« {item.title} » : avec les échéances plus proches, {needed} min à faire "
                    f"pour {total} min disponibles d'ici le {until} : la répartition régulière "
                    "ne suffit plus, à revoir avec l'utilisateur",
                )
            )
        proportional = work if total <= 0 else work * within / total
        unabsorbed = needed - free_minutes(allowed, known, deadline, horizon_end) - planned_now
        floor = enough(*item.sessions, grid)
        share = math.ceil(max(proportional, unabsorbed, floor) / grid) * grid
        if work - share < floor:  # never leave a rest too short to plan, or brief
            share = work
        later = utc(item.earliest_start) > utc(now) and within <= 0
        spread[item.activity_id] = 0 if later else min(work, share)
        planned_now += spread[item.activity_id]
    return spread, warnings


def _commitment(
    act: ActivityRow,
    ref: str,
    start: datetime,
    end: datetime,
    place: Place | None,
    departure: Place | None,
    *,
    late: bool,
) -> Commitment:
    """A fixed activity, or a session of one that never moves (under way): a
    commitment, at the residence in force for a training without place."""
    return Commitment(
        ref,
        act.title,
        start,
        end,
        _kind(act),
        place,
        late_allowed=late,
        at_home=act.kind == "training" and place is None,
        travel_to=act.travel_to,
        travel_back=act.travel_back,
        depart_from=departure,
    )


def _horizon_end(session: Session, now: datetime, tz: ZoneInfo) -> datetime:
    horizon_days = int(get_setting(session, "horizon_days"))
    return end_of_day((now + timedelta(days=horizon_days)).astimezone(tz).date(), tz)


def read_until(session: Session, now: datetime, tz: ZoneInfo) -> datetime:
    """How far a calculation reads the fixed activities: the end of the local day of its
    horizon, or of the latest deadline of flexible work beyond it (``_spread`` reads the classes
    up to there, the residence alternation the whole day of a change). A class change entirely
    later asks for no new plan (issue #9)."""
    horizon_end = _horizon_end(session, now, tz)
    deadline = session.scalar(  # of the flexible work a calculation reads (``build_input``)
        select(func.max(ActivityRow.latest_end_at)).where(
            ActivityRow.status == "active",
            ActivityRow.scheduling == "flexible",
            ActivityRow.earliest_start_at < horizon_end,
        )
    )
    if deadline is None or deadline <= horizon_end:
        return horizon_end
    return end_of_day(deadline.astimezone(tz).date(), tz)


def build_input(session: Session, now: datetime, tz: ZoneInfo) -> LoadedInput:
    """The input of a calculation: the commitments (classes, fixed activities, sessions kept
    as they are with journeys), and the rest of every flexible activity to place
    (ARCHITECTURE.md §8)."""
    directory = place_directory(session)
    alternation = residence_alternation(session, directory, tz, now)
    if alternation is None:
        raise PlanningNotConfiguredError("aucune résidence configurée")
    horizon_end = _horizon_end(session, now, tz)
    rules = load_rules(session, now, horizon_end, tz)

    commitments: list[Commitment] = []
    questions: dict[str, datetime] = {}
    exams: dict[str, str] = {}  # question -> title of its classes

    requests: list[ActivityRequest] = []
    kept: list[PlannedSession] = []
    kinds: dict[str, str] = {}
    beyond: list[dict[str, Any]] = []
    overdue: list[Issue] = []
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.status == "active",
            ActivityRow.duration_minutes.is_not(None),
            # Work whose deadline passed with work left too (a missed deadline, never placed);
            # a recurring goal's period over is not.
            or_(
                ActivityRow.ends_after(now),
                ActivityRow.kind.in_(WORK_CATEGORIES) & ActivityRow.series_id.is_(None),
            ),
            or_(
                ActivityRow.earliest_start_at < horizon_end,
                (ActivityRow.scheduling == "flexible")
                & ActivityRow.id.in_(
                    select(ConditionRow.activity_id).where(ConditionRow.source == "time")
                ),
            ),
        )
    ).all()
    done = logged(session, [act.id for act in rows])
    at_a_time = set_minutes(session, [act.id for act in rows])
    for act in rows:
        if not act.blocks_time():
            continue  # informative all-day event: shown, blocks nothing
        ref = f"activity:{act.id}"
        place = None if act.all_day else directory.get(act.place_id)
        departure = directory.get(act.depart_place_id)
        if act.scheduling == "fixed":
            times = act.attended()
            if times is None:
                continue  # a class the user does not attend: no journey, its time free
            if act.kind == "class" and act.late_allowed is None:
                # Maybe an exam: asked once per title, the answer covering every series of it
                # (user's decision of 19/12, #36); meanwhile no lateness tolerated (safe side).
                # Stable text: never re-notified.
                question = (
                    f"« {act.title} » est-il un examen ? (réponse valable pour toutes ses "
                    "séances ; en attendant, je garde toute la marge d'arrivée)"
                )
                questions[question] = min(questions.get(question, times[0]), times[0], key=utc)
                exams[question] = act.title
            # Not at the times the user stated (attendance): they are his own.
            late = bool(act.late_allowed) and act.attendance is None
            commitments.append(_commitment(act, ref, *times, place, departure, late=late))
            continue
        # Its sessions under way never move: commitments (with their journeys), or kept as
        # they are without journeys.
        key = str(act.id)
        planned = [s for s in act.sessions if s.state == "planned"]
        held = [s for s in planned if s.start_at <= now < s.end_at]
        journeys = place is not None or act.kind == "training" or not act.split
        for item in held:
            if journeys:
                block = f"block:{item.id}" if act.split else ref
                late = bool(act.late_allowed)
                commitments.append(
                    _commitment(act, block, item.start_at, item.end_at, place, departure, late=late)
                )
            else:
                kept.append(
                    PlannedSession(
                        key,
                        act.title,
                        item.start_at,
                        item.end_at,
                        held=True,
                        ref=f"block:{item.id}",
                    )
                )
        minutes = (
            (remaining(act, done) or 0)
            - sum(int((s.end_at - s.start_at).total_seconds() // 60) for s in held)
            - at_a_time.get(act.id, 0)
        )
        if minutes <= 0 and (journeys or not held):
            continue  # nothing left to place, and no session kept as it is without journeys
        given = given_at(session, act.id, tz)
        if given is not None and (end := utc(given) + timedelta(minutes=minutes)) > utc(
            horizon_end
        ):
            beyond.append(
                {
                    "activity": key,
                    "start": utc(given).isoformat(),
                    "end": end.isoformat(),
                    "ref": None,
                }
            )
            if act.latest_end_at is not None and end > utc(act.latest_end_at):
                overdue.append(
                    Issue(
                        "pace",
                        f"{act.title}@{given.isoformat()}",
                        f"« {act.title} » : l'heure donnée ({given.astimezone(tz):%d/%m à %H:%M}) "
                        "dépasse son échéance, à revoir avec l'utilisateur",
                    )
                )
            continue
        if act.earliest_start_at >= horizon_end:
            continue
        window = Interval(act.earliest_start_at, act.latest_end_at or horizon_end)
        kinds[key] = act.kind
        requests.append(
            ActivityRequest(
                key,
                act.title,
                timedelta(minutes=max(0, minutes)),
                act.earliest_start_at,
                act.latest_end_at,
                place=place,
                sessions=None
                if act.session_min is None or act.session_max is None
                else (act.session_min, act.session_max),
                previous=tuple(Interval(s.start_at, s.end_at) for s in planned if s not in held),
                allowed=tuple(rules.allowed(window, act.kind, key)),
                conditions=rules.soft(act.kind, key),
                after=rules.after(key),
                training=act.kind == "training",
                work=act.kind in WORK_CATEGORIES,
                travel_to=act.travel_to,
                travel_back=act.travel_back,
                depart_from=departure,
            )
        )
    preferences = Preferences(
        **{
            k: v
            for k, v in (get_setting(session, SESSION_SETTING) or {}).items()
            if k in SESSION_PREFERENCE_KEYS
        }
    )
    grid = preferences.granularity_minutes
    spread, warnings = _spread(session, requests, kinds, now, horizon_end, tz, grid)
    requests = [
        r
        if r.activity_id not in spread
        else replace(r, duration=timedelta(minutes=spread[r.activity_id]), latest_end=horizon_end)
        for r in requests
        if spread.get(r.activity_id) != 0
    ]

    stays = declared_stays(session, directory, tz)
    position = phone_position(session)
    if assess_position(position, now) is not PositionStatus.FRESH:
        position = None
    since = last_change(now, stays, alternation)
    reached = get_setting(session, "phone_place")
    # The known place the phone reached after the last declared change of base, and when.
    arrived = None if not reached else datetime.fromisoformat(reached["at"])
    if arrived is not None and utc(arrived) <= utc(since):
        arrived = None

    data = PlanningInput(
        now=now,
        horizon_end=horizon_end,
        timezone=tz,
        alternation=alternation,
        commitments=commitments,
        activities=requests,
        kept=kept,
        trained_today=_trained_today(session, now, tz),
        stays=stays,
        initial_place=next(
            (stay.place for stay in stays if utc(stay.start) <= utc(now) < utc(stay.end)),
            None,
        )
        or directory.get(
            last_planned_place(
                schedule_items(
                    session,
                    since,
                    now,
                    tz=tz,
                    as_of=now,
                ),
                now,
            )
        ),
        reached=None if arrived is None else directory.get(reached["id"]),
        reached_at=arrived,
        position=position,
        heading=_heading(session, stays, position, reached, now),
        trips=trip_conditions(session, tz),
        preferences=preferences,
        buffer=timedelta(minutes=int(get_setting(session, "buffer_minutes"))),
        class_tolerance=timedelta(minutes=int(get_setting(session, "class_tolerance_minutes"))),
        max_journey=timedelta(minutes=int(get_setting(session, "max_journey_minutes"))),
        # Read by the planner (``planner.plan``); the day before ``now``: a journey just after
        # midnight reads the table of its deadline's day.
        profiles=reader(
            session,
            now.astimezone(tz).date() - timedelta(days=1),
            horizon_end.astimezone(tz).date(),
            tz,
            compromised_pairs(session, tz),
        ),
    )
    # The subject of an exam question: every series of its title stored, also those this
    # calculation does not read (beyond the horizon, already answered), the answer covering
    # them all; one class of each (``set_exam`` answers for its series), its first.
    series: dict[str, dict[str, str]] = {}  # title -> series -> class
    for title, source_ref, activity in session.execute(
        select(ActivityRow.title, ActivityRow.source_ref, ActivityRow.id)
        .where(ActivityRow.kind == "class", ActivityRow.title.in_(set(exams.values())))
        .order_by(ActivityRow.earliest_start_at, ActivityRow.id)
    ):
        series.setdefault(title, {}).setdefault(series_ref(source_ref or ""), str(activity))
    subjects: dict[str, dict[str, Any]] = {
        question: {"type": "exam", "activities": list(series[title].values())}
        for question, title in exams.items()
    }
    return LoadedInput(data, spread, warnings + overdue, questions, subjects, beyond)


def _heading(
    session: Session,
    stays: list[DeclaredStay],
    position: PhonePosition | None,
    reached: dict[str, Any] | None,
    now: datetime,
) -> Heading | None:
    """The planned location the user is on the way to (« je suis sur le trajet », 11/12): in
    force now, with a journey there, its fresh phone position away from it, and no known place
    reached since it began nor its place reached last (``reached``,
    ``worker.trip_tracking._follow_phone_place``: the user is then somewhere known, or was there and
    has gone out). Its journey leaves from the next stop of the vehicle the departure check
    found the user on board with that position (``vehicle_sighting.ride``), when it has not
    got there yet, else from the position now."""
    if position is None:
        return None
    for stay in stays:
        known = reached is not None and (
            reached["id"] == stay.place.id
            or utc(datetime.fromisoformat(reached["at"])) >= utc(stay.start)
        )
        if (
            stay.travel_to
            and not known
            and utc(stay.start) <= utc(now) < utc(stay.end)
            and not is_at(position, stay.place.coordinates)
        ):
            ride = (get_setting(session, "vehicle_sighting") or {}).get("ride")
            if (
                ride is not None
                and utc(datetime.fromisoformat(ride["seen"])) == utc(position.observed_at)
                and utc(leaves := datetime.fromisoformat(ride["arrival"])) > utc(now)
            ):
                # Not the phone position, but standing for it (id ``planner.GPS``): the worker
                # follows the ride from there like one from the position.
                stop = Coordinates(**ride["next_stop"])
                return Heading(stay, Place("gps", "Arrêt suivant", stop), leaves)
            return Heading(stay, position_place(position), now)
    return None


LABELS = {
    CommitmentKind.CLASS: "le cours",
    CommitmentKind.EXAM: "l'examen",
    CommitmentKind.RACE: "la compétition",
    CommitmentKind.TRAINING: "l'entraînement",
    CommitmentKind.OTHER: "l'activité",
}


def _conflicts(conflicts: list[Conflict], tz: ZoneInfo) -> list[dict[str, Any]]:
    """The conflicts of a calculation as it publishes them (``_publish_conflicts``): the
    notification of each (nothing moves, the user arbitrates),
    its description in the summary and how a new one is told."""
    found = []
    for conflict in conflicts:
        other = conflict.other
        race = CommitmentKind.RACE in (conflict.subject_kind, other.kind)
        subject = (
            "la séance en cours" if conflict.subject_kind is None else LABELS[conflict.subject_kind]
        )
        when = other.start.astimezone(tz).isoformat(timespec="minutes")
        found.append(
            {
                "kind": "race_conflict" if race else "fixed_conflict",
                "title": "Conflit avec une compétition"
                if race
                else "Conflit entre engagements fixes",
                "message": f"{subject.capitalize()} '{conflict.subject_title}' chevauche "
                f"{LABELS[other.kind]} '{other.title}' ({when}). Rien n'est déplacé "
                "automatiquement : à arbitrer.",
                "key": f"conflict:{conflict.subject_ref}:{other.ref}:"
                f"{utc(conflict.subject_start).isoformat()}:{utc(other.start).isoformat()}",
                "describe": conflict.describe(),
                "told": f"« {conflict.subject_title} » chevauche « {other.title} » le "
                f"{conflict.subject_start.astimezone(tz):%d/%m à %H:%M}",
                # The item its text names first, and whether it is a session kept as it is
                # (under way), issue #36.
                "subject": {
                    "type": "conflict",
                    "item": conflict.subject_ref,
                    "held": conflict.subject_kind is None,
                },
            }
        )
    return found


def _publish_conflicts(session: Session, conflicts: list[dict[str, Any]]) -> set[str]:
    """One notification per conflict (``_conflicts``; one saved before 0.24, in a preview,
    has no subject). Returns their keys."""
    for conflict in conflicts:
        notify(
            session,
            conflict["kind"],
            conflict["title"],
            conflict["message"],
            conflict["key"],
            subject=conflict.get("subject"),
        )
    return {conflict["key"] for conflict in conflicts}


def _notices(outcome: PlanningOutcome, pace: list[Issue], now: datetime) -> list[dict[str, Any]]:
    """The questions, issues and load alerts of a calculation as it publishes them
    (``_publish_notices``), keyed by their identity."""
    notices = [
        {
            "kind": "question",
            "title": "Tempo a besoin d'une précision",
            "message": question,
            "key": f"question:{digest(question)}",
            "due_at": None
            if (due := outcome.question_due.get(question)) is None
            else due.isoformat(),
            "subject": outcome.question_subject.get(question),
        }
        for question in outcome.questions
    ]
    # The next commitment reached by a journey: the departure check follows that one.
    followed = min(
        (
            utc(b.event_start)
            for b in outcome.travel
            if not b.returning and b.event_start is not None and utc(b.end) > utc(now)
        ),
        default=None,
    )
    for issue in outcome.issues:
        if (
            issue.code == "impossible_connection"
            and issue.at is not None
            and followed is not None
            and utc(issue.at) <= followed
            and utc(issue.at) - utc(now) <= DEPARTURE_LOOKAHEAD
        ):
            continue  # the departure check tells the next ride that gets there (10/12)
        key = f"issue:{issue.code}:{digest(issue.subject)}"
        notices.append(
            {
                "kind": "plan_issue",
                "title": "Tempo : point à vérifier",
                "message": issue.text,
                "key": key,
                "due_at": None,
            }
        )
    for alert in pace:
        notices.append(
            {
                "kind": "plan_issue",
                "title": "Tempo : charge à surveiller",
                "message": alert.text,
                "key": f"pace:{digest(alert.subject)}",
                "due_at": None,
            }
        )
    return notices


def _publish_notices(session: Session, notices: list[dict[str, Any]], now: datetime) -> None:
    """Questions, issues and load alerts (``_notices``) through the shared notification service;
    those no longer raised by the latest plan are resolved (acknowledged): one
    unresolved-issue tracking. A published plan also ends the routing outage notice
    (``worker.jobs.replan_job``). A question saved before 0.24, in a preview, has no
    subject."""
    for notice in notices:
        due = notice["due_at"]
        notify(
            session,
            notice["kind"],
            notice["title"],
            notice["message"],
            notice["key"],
            due_at=None if due is None else datetime.fromisoformat(due),
            subject=notice.get("subject"),
        )
    raised = {notice["key"] for notice in notices}
    # A published plan also ends what was said of the plans that could not be: rejected, or
    # waiting for the residences (#59).
    kinds = ("question", "plan_issue", "routing_outage", "plan_rejected", "setup")
    resolve_absent(session, kinds, raised, now)
    # ... and the question of an element that no longer waits for its duration.
    waiting = {
        str(i)
        for i in session.scalars(select(ActivityRow.id).where(ActivityRow.status == "to_confirm"))
    }
    for row in session.scalars(
        select(NotificationRow).where(
            NotificationRow.kind == "coach_plan_confirm", NotificationRow.resolved_at.is_(None)
        )
    ):
        if (row.subject or {}).get("activity") not in waiting:
            row.resolved_at = now
            row.acknowledged_at = row.acknowledged_at or now


def mark_missed_blocks(session: Session, now: datetime, tz: ZoneInfo) -> int:
    """Past sessions of open work (``const.WORK_CATEGORIES``) never reported done become
    ``missed``; their work is planned again, without a notification (user's request of 10/12:
    the reminder of the new session says it). One set at a time is then closed, placed or not:
    its task places its minutes again. Cancelled sessions and sessions of closed activities are
    never reported as missed."""
    rows = session.scalars(
        select(PlanItemRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(
            PlanItemRow.kind == "session",
            PlanItemRow.state == "planned",
            PlanItemRow.end_at <= now,
            ActivityRow.kind.in_(WORK_CATEGORIES),
            ActivityRow.status == "active",
        )
    ).all()
    for row in rows:
        row.state = "missed"
    timed = (
        select(ActivityRow, ConditionRow.ranges)
        .join(ConditionRow, ConditionRow.activity_id == ActivityRow.id)
        .where(
            ActivityRow.part_of.is_not(None),
            ActivityRow.status == "active",
            ConditionRow.source == "time",
        )
    )
    for part, ranges in session.execute(timed).all():
        if Range.model_validate(ranges[0]).over(now, tz):
            close(session, part, "missed")
    return len(rows)


def close_periods(session: Session, now: datetime) -> int:
    """The occurrences of a recurring goal whose period is over: partly done or missed by the
    work logged on them (done ones are closed when their work is logged), as migration 0027
    closed the past periods. Returns their number."""
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.series_id.is_not(None),
            ActivityRow.kind.in_(WORK_CATEGORIES),
            ActivityRow.status == "active",
            ActivityRow.latest_end_at <= now,
        )
    ).all()
    done = logged(session, [row.id for row in rows])
    for row in rows:
        close(session, row, "partial" if done.get(row.id, 0) > 0 else "missed")
    return len(rows)


REPLAN_LOCK = 0x7E4D0
"""PostgreSQL advisory lock shared by planning and its input writers."""


def compromised_pairs(session: Session, tz: ZoneInfo) -> set[Key]:
    """Places and local date of the published journeys found compromised in real time
    (``observed.compromised``, ``worker.trip_tracking._observe``): routed directly, never read
    in the travel profiles, while they stay published (``_write_journey``)."""
    return {
        (row.origin_id, row.destination_id, row.start_at.astimezone(tz).date())
        for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        if row.origin_id and row.destination_id and (row.observed or {}).get("compromised")
    }


def lock_replan(session: Session) -> None:
    """Take the planner lock before locking or changing any of its input rows."""
    session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": REPLAN_LOCK})


def _journey_row(block: TravelBlock) -> dict[str, Any]:
    """A journey of the computed plan as its row publishes it (``_write_journey``): its
    anchor, places, times, status and the itinerary published."""
    journey = block.journey
    return {
        "anchor": block.anchor,
        "start_at": block.start.isoformat(),
        "end_at": block.end.isoformat(),
        "state": block.status.value,
        "origin_id": block.origin.id,
        "destination_id": block.destination.id,
        "journey": {
            "origin_name": block.origin.name,
            "destination_name": block.destination.name,
            "returning": block.returning,
            "serves": list(block.serves),
            "event_title": block.event_title,
            "event_start": None if block.event_start is None else block.event_start.isoformat(),
            "event_end": None if block.event_end is None else block.event_end.isoformat(),
            **journey_payload(journey, operator_key="agency"),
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
        },
    }


def _write_journey(row: PlanItemRow, trip: dict[str, Any], version: ScheduleVersion) -> None:
    """A journey of the computed plan (``_journey_row``) written into its row; the worker's
    observation starts over, but for the memory of a compromised journey (its itinerary), kept
    while the row (its anchor) joins the same places: neither told nor planned again, its pair
    routed directly (``compromised_pairs``; user's decision of 19/12, issue #18)."""
    same_places = (row.origin_id, row.destination_id) == (trip["origin_id"], trip["destination_id"])
    compromised = same_places and (row.observed or {}).get("compromised")
    row.start_at = datetime.fromisoformat(trip["start_at"])
    row.end_at = datetime.fromisoformat(trip["end_at"])
    row.state, row.origin_id, row.destination_id = (
        trip["state"],
        trip["origin_id"],
        trip["destination_id"],
    )
    row.journey = trip["journey"]
    row.observed = {"compromised": compromised} if compromised else None
    row.version_id = version.id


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


class _Placed(NamedTuple):
    """A session placed by a calculation (``calculate``: ``sessions``), as it is published."""

    demand: str
    start: datetime
    end: datetime
    ref: str | None


def _match_sessions(
    old: list[tuple[uuid.UUID | None, datetime, datetime]],
    new: list[tuple[uuid.UUID | None, datetime, datetime]],
) -> dict[int, int]:
    """Old session index -> new session index, activity by activity (``(activity, start,
    end)``): pairs by closest start, then closest duration, then earlier old and earlier new
    start, taken greedily one to one, whatever the distance (a change of day is a move)."""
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
        for i, (o_activity, o_start, o_end) in enumerate(old)
        for j, (n_activity, n_start, n_end) in enumerate(new)
        if o_activity == n_activity
    )
    matched: dict[int, int] = {}
    taken: set[int] = set()
    for _, i, j in pairs:
        if i not in matched and j not in taken:
            matched[i] = j
            taken.add(j)
    return matched


def _publish_sessions(
    session: Session, computed: dict[str, Any], version: ScheduleVersion, now: datetime
) -> dict[str, Any]:
    """The sessions of the plan, at the time it was computed (``now``): under-way ones keep
    their row, and so do past ones of activities this calculation did not place.
    Every other planned session is matched, activity by activity, to a new one
    (``_match_sessions``): a matched row is moved (start changed) or resized, the others are
    removed or added. The computation stamps every planned
    session of its plan, which gives the next one what it published; why a session has no
    journey is keyed by its row (``block:<id>``, as the schedule shows it)."""
    placed = set(computed["placed"])
    mobile = [
        row
        for row in session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.kind == "session",
                PlanItemRow.state == "planned",
            )
        )
        if not row.start_at <= now < row.end_at
        and (row.start_at > now or str(row.activity_id) in placed)
    ]
    fresh = [
        _Placed(
            s["activity"],
            datetime.fromisoformat(s["start"]),
            datetime.fromisoformat(s["end"]),
            s["ref"],
        )
        for s in computed["sessions"]
    ]
    matched = _match_sessions(
        [(row.activity_id, row.start_at, row.end_at) for row in mobile],
        [(uuid.UUID(s.demand), s.start, s.end) for s in fresh],
    )
    moved: list[dict[str, str]] = []
    resized: list[str] = []
    removed: list[str] = []
    same = shift = 0
    owners: dict[uuid.UUID | None, ActivityRow] = {}

    def owner(activity: uuid.UUID | None) -> ActivityRow:
        # Through its activity (held here): the sessions it holds stay those of the plan.
        if activity not in owners:
            owners[activity] = session.get_one(ActivityRow, activity)
        return owners[activity]

    rows: dict[int, PlanItemRow] = {}
    for i, row in enumerate(mobile):
        if i not in matched:
            if row.version_id is not None:  # else placed by the request alone, in no plan yet
                removed.append(str(row.activity_id))
            owner(row.activity_id).sessions.remove(row)
            continue
        item = fresh[matched[i]]
        rows[matched[i]] = row
        if utc(row.start_at) != utc(item.start):
            moved.append(
                {
                    "id": str(row.activity_id),
                    "from": utc(row.start_at).isoformat(),
                    "to": utc(item.start).isoformat(),
                }
            )
            shift += int(abs(utc(item.start) - utc(row.start_at)).total_seconds() // 60)
        elif utc(row.end_at) != utc(item.end):
            resized.append(str(row.activity_id))
        else:
            same += 1
        row.start_at, row.end_at = item.start, item.end
    taken = set(matched.values())
    added = [item for j, item in enumerate(fresh) if j not in taken]
    for j, item in enumerate(fresh):
        if j not in taken:
            rows[j] = PlanItemRow(
                kind="session", start_at=item.start, end_at=item.end, state="planned"
            )
            owner(uuid.UUID(item.demand)).sessions.append(rows[j])
    session.flush()
    refs = {fresh[j].ref: f"block:{row.id}" for j, row in rows.items() if fresh[j].ref}
    reasons = version.summary.get("no_journey") or {}
    version.summary = {
        **version.summary,
        "no_journey": {refs.get(ref, ref): why for ref, why in reasons.items()},
    }
    session.execute(
        update(PlanItemRow)
        .where(
            PlanItemRow.kind == "session",
            PlanItemRow.state == "planned",
            PlanItemRow.end_at > now,
        )
        .values(version_id=version.id)
    )
    return {
        "added_sessions": sorted(item.demand for item in added),
        "removed_sessions": sorted(removed),
        "moved_sessions": moved,
        "resized_sessions": sorted(resized),
        "kept_sessions": same,
        "total_shift_minutes": shift,
    }


def _publish_journeys(
    session: Session, trips: list[dict[str, Any]], version: ScheduleVersion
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
    for trip in trips:
        found = journeys.pop(trip["anchor"], None)
        if found is None:
            found = PlanItemRow(kind="travel", anchor=trip["anchor"])
            session.add(found)
        before = None if found.start_at is None else _journey_shape(found)
        _write_journey(found, trip, version)
        changed = changed or before != _journey_shape(found)
    for row in journeys.values():
        session.delete(row)
        changed = True
    return {"journeys_changed": changed}


def _troubles(trips: list[dict[str, Any]], version: ScheduleVersion) -> list[dict[str, Any]]:
    """The journeys of a rejected attempt that are not routed, as published journeys read
    (``explain_plan``): the attempt is never published, only these are kept."""
    troubles = []
    for trip in trips:
        if trip["state"] != TravelStatus.ROUTED.value:
            row = PlanItemRow(kind="travel")
            _write_journey(row, trip, version)
            troubles.append(row.trip)
    return troubles


Requested = tuple[uuid.UUID | None, list[str] | None]
"""The re-plan request a plan answers: its revision and causes (``pending_replan``)."""


def pending_replan(session: Session) -> Requested:
    """The re-plan request the next plan published answers, read under the planner lock before
    it is computed. Counted per plan (issue #9): a plan rejected, or a request arriving
    meanwhile, keeps these causes for the next attempt too."""
    lock_replan(session)
    state = replan_state(session)
    return state.revision, (state.reasons if state.revision is not None else None)


def calculate(
    session: Session,
    routing: RoutingProvider,
    now: datetime,
    tz: ZoneInfo,
    *,
    mode: str = "local",
    solver_seconds: float | None = None,
) -> dict[str, Any]:
    """A new plan computed within ``solver_seconds`` (else ``PlanningInput.solver_seconds``,
    the worker's budget), as ``publish`` publishes it: plain data, which a preview keeps to
    publish it as it is once agreed (user's decision of 19/12, issue #2).

    ``mode = "global"`` (explicit request only) drops stability. Under-way items stay protected,
    and a time given holds its activity, in every mode. MOTIS unavailable:
    ``RoutingUnavailableError``, nothing computed (the published plan stays until MOTIS answers
    again)."""
    routing_with_access = access_routing(session, routing)
    missed = mark_missed_blocks(session, now, tz)
    close_periods(session, now)
    loaded = build_input(session, now, tz)
    if mode == "global":
        loaded = replace(
            loaded,
            data=replace(
                loaded.data,
                activities=[replace(r, previous=()) for r in loaded.data.activities],
            ),
        )
    data = (
        loaded.data
        if solver_seconds is None
        else replace(loaded.data, solver_seconds=solver_seconds)
    )
    outcome = plan(data, routing_with_access)
    for question, due in loaded.questions.items():
        outcome.questions.append(question)
        outcome.question_due[question] = due
    outcome.question_subject.update(loaded.question_subject)
    if loaded.questions and outcome.status is OutcomeStatus.COMPLETE:
        outcome.status = OutcomeStatus.PARTIAL  # an open question is never a complete plan
    result = outcome.result
    spread = loaded.spread
    work = {r.activity_id for r in loaded.data.activities if r.work}  # its effort is reported
    # A share planned for a far deadline is not a missed deadline: reported as a warning.
    misses = [t for t in outcome.deadline_misses if t not in spread]
    behind = [t for t in outcome.deadline_misses if t in spread]
    summary: dict[str, Any] = {
        "missed_blocks": missed,
        "spread": spread,
        "mode": mode,
        "planned_at": now.isoformat(),
        "horizon_end": loaded.data.horizon_end.isoformat(),
        "status": outcome.status.value,
        "issues": [issue.text for issue in outcome.issues],
        # Those a re-plan adds are told as its new problems (an activity not placed has its own).
        "journey_issues": [i.text for i in outcome.issues if i.code != "unplaced"],
        "warnings": outcome.warnings + [warning.text for warning in loaded.warnings],
        "violations": outcome.violations,
        "unplaced_activities": outcome.unplaced_activities,
        "unplanned_minutes": outcome.unplanned_minutes,
        "deadline_misses": misses,
        "effort": {}
        if result is None
        else {
            activity: asdict(effort)
            for activity, effort in result.effort.items()
            if activity in work
        },
        "behind_regular_pace": behind,
        "deadline_capacity": {k: v for k, v in outcome.deadline_capacity.items() if k in misses},
        "study_capacity": outcome.study_capacity,
        "no_journey": outcome.no_journey,
        "conflicts": [c.describe() for c in outcome.conflicts],
        "questions": outcome.questions,
    }
    return {
        "summary": summary,
        "solver_status": outcome.measures.get("solver_status", "")[:20],
        "placed": sorted(r.activity_id for r in loaded.data.activities),
        "sessions": []
        if result is None
        else [
            {
                "activity": s.demand,
                "start": s.start.isoformat(),
                "end": s.end.isoformat(),
                "ref": s.ref,
            }
            for s in result.sessions
            if not s.held
        ]
        + loaded.beyond,
        "journeys": [_journey_row(trip) for trip in outcome.travel],
        "conflicts": _conflicts(outcome.conflicts, tz),
        "notices": _notices(outcome, loaded.warnings, now),
        "measures": outcome.measures,
    }


def publish(
    session: Session,
    computed: dict[str, Any],
    now: datetime,
    tz: ZoneInfo,
    *,
    reason: str,
    requested: Requested,
    written: Collection[str] = (),
) -> ScheduleVersion:
    """Publish a plan computed (``calculate``), now or earlier (a preview agreed: user's
    decision of 19/12, issue #2), under the rules of this module; ``requested``
    (``pending_replan``) is acknowledged once a valid plan is published. The summary keeps why
    it was published (``reason``, ``causes``, the ``request`` it answers) and the plan it
    replaces (``previous``). An activity the request wrote (``written``) and still not planned is
    told even when it already was not (issue #87)."""
    revision, causes = requested
    previous = active_version(session)
    previous_summary = {} if previous is None else previous.summary
    summary: dict[str, Any] = {
        **computed["summary"],
        "reason": reason,
        "causes": causes,
        "request": None if revision is None else str(revision),
        "previous": None if previous is None else str(previous.id),
    }
    usable = summary["status"] in (OutcomeStatus.COMPLETE.value, OutcomeStatus.PARTIAL.value)
    version = ScheduleVersion(
        state="active" if usable else "rejected",
        solver_status=computed["solver_status"],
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
        # The plan becomes the rows of ``plan_item``, each keeping its identifier; the diff
        # says what changed, by identifier.
        diff = {
            # Sessions as the calculation saw them (a preview agreed later: the same rows kept).
            **_publish_sessions(
                session, computed, version, datetime.fromisoformat(summary["planned_at"])
            ),
            **_publish_journeys(session, computed["journeys"], version),
        }
        # What this re-plan makes worse (earlier problems are not repeated), and the deadlines
        # it no longer misses.
        misses = summary["deadline_misses"]
        missed_before = set(previous_summary.get("deadline_misses", []))
        unplanned_before = previous_summary.get("unplanned_minutes", {})
        diff.update(
            new_deadline_misses=sorted(set(misses) - missed_before),
            resolved_deadline_misses=sorted(missed_before - set(misses)),
            new_unplanned={
                activity: minutes
                for activity, minutes in summary["unplanned_minutes"].items()
                if activity in written or minutes > unplanned_before.get(activity, 0)
            },
            new_unplaced_activities=sorted(
                set(summary["unplaced_activities"])
                - (set(previous_summary.get("unplaced_activities", [])) - set(written))
            ),
            new_issues=[
                text
                for text in summary.get("journey_issues", [])
                if text not in previous_summary.get("issues", [])
            ],
            new_conflicts=[
                c["told"]
                for c in computed["conflicts"]
                if c["describe"] not in previous_summary.get("conflicts", [])
            ],
        )
        version.summary = {**summary, "diff": diff}
        conflicts = _publish_conflicts(session, computed["conflicts"])
        resolve_absent(session, ("fixed_conflict", "race_conflict"), conflicts, now)
        _publish_notices(session, computed["notices"], now)
        # A journey no longer published: its news (« Trajet compromis », a new platform) are closed.
        kept = {
            f"transport:{digest(trip['journey']['itinerary_id'])}:"
            for trip in computed["journeys"]
            if trip["journey"].get("itinerary_id")
        }
        for row in session.scalars(
            select(NotificationRow).where(
                NotificationRow.kind == "transport", NotificationRow.resolved_at.is_(None)
            )
        ):
            if not row.dedupe_key.startswith(tuple(kept)):
                row.resolved_at = now
                row.acknowledged_at = row.acknowledged_at or now
        titles = activity_titles(session, misses)
        for activity in misses:
            minutes = (
                summary["deadline_capacity"]
                .get(activity, {})
                .get("uncovered_at_deadline_minutes", summary["unplanned_minutes"].get(activity, 0))
            )
            notify(
                session,
                "deadline",
                "Échéance non couverte par le planning",
                f"« {titles.get(activity, activity)} » : {minutes} min restent non couvertes "
                "avant l'échéance dans ce calcul. Demandez à Tempo de simuler une nouvelle "
                "échéance.",
                f"deadline:{activity}",
            )
        resolve_absent(session, ("deadline",), {f"deadline:{a}" for a in misses}, now)
    else:
        reason_text = "; ".join(summary["violations"] or summary["issues"])
        notify(
            session,
            "plan_rejected",
            "Planification impossible à valider",
            f"Le nouveau planning n'a pas été appliqué (l'ancien reste actif) : {reason_text}",
            f"rejected:{digest(reason_text)}:{now.date()}",
        )
        _publish_conflicts(session, computed["conflicts"])
        version.summary = {
            **summary,
            "journeys_with_problems": _troubles(computed["journeys"], version),
        }
    audit(
        session,
        ACTOR,
        "replan",
        "schedule_version",
        str(version.id),
        reason=reason,
        status=summary["status"],
        # What asked for it and what it cost (issue #9).
        causes=causes,
        **computed["measures"],
    )
    if usable and revision is not None:
        acknowledge_replan(session, revision)
    return version


def replan(
    session: Session,
    routing: RoutingProvider,
    now: datetime,
    tz: ZoneInfo,
    *,
    reason: str,
    mode: str = "local",
    solver_seconds: float | None = None,
) -> ScheduleVersion:
    """Compute (``calculate``) and publish (``publish``) a new plan, answering the re-plan
    request waiting before it (``pending_replan``)."""
    requested = pending_replan(session)
    computed = calculate(session, routing, now, tz, mode=mode, solver_seconds=solver_seconds)
    return publish(session, computed, now, tz, reason=reason, requested=requested)


def activity_titles(session: Session, ids: Any) -> dict[str, str]:
    """The titles of these activities (ids as text)."""
    keys = [uuid.UUID(i) for i in ids]
    if not keys:
        return {}
    return {
        str(row.id): row.title
        for row in session.scalars(select(ActivityRow).where(ActivityRow.id.in_(keys)))
    }


__all__ = [
    "LoadedInput",
    "PlanningNotConfiguredError",
    "build_input",
    "calculate",
    "load_rules",
    "mark_missed_blocks",
    "pending_replan",
    "publish",
    "replan",
]
