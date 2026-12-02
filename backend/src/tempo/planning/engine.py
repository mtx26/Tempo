"""Deterministic planning pipeline (ARCHITECTURE.md §7-8).

Pure function over plain inputs (no database, no clock), so it can be tested exhaustively and
re-run by the worker:

1. Fixed commitments (classes, exams, races, fixed, locked and under-way items) and their
   journeys: one chronological chain from where the user is, directly from one commitment to
   the next; only a declared presence (planned location, residence change) adds a stop
   (``route_outings``). The same chain gives the user's presence.
2. ONE CP-SAT model places study blocks, flexible activities and their journeys together
   (``planner.plan``, the single planner).
3. The independent validator checks the WHOLE final plan; with violations nothing is
   published (``status = invalid``).

This module holds the input and outcome of a calculation and the rules shared with the
planner: the chain of journeys (``route_outings``), the conclusion and the validation.

Status: ``complete`` only when all work and activities are placed, every mandatory journey is
confirmed by MOTIS and nothing waits for the user; ``partial`` when something is missing,
unconfirmed or asked (reported); ``no_solution`` when the solver gave no answer in its time
(inconclusive, the previous plan stays); ``invalid`` on violations.
"""

import functools
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from tempo.const import (
    ACTIVITY_HOURS,
    ARRIVED_RADIUS_M,
    BUFFER,
    DEPARTURE_LOOKAHEAD,
    MAX_JOURNEY,
    WORKER_SOLVER_SECONDS,
)
from tempo.scheduler.model import (
    FlexibleActivity,
    PlacedActivity,
    PlannedBlock,
    PlanningProblem,
    PlanResult,
    Preferences,
    StudyDemand,
    TemporaryPreference,
    TrainingPreferences,
)
from tempo.scheduler.validate import (
    Leg,
    Occupied,
    PlacedSession,
    Stop,
    Trip,
    validate_journeys,
    validate_plan,
    validate_schedule,
)
from tempo.timeutil import Interval, end_of_day, subtract, utc
from tempo.transport.access import AccessRouting
from tempo.transport.itinerary import (
    TransportPreferences,
    TravelProfile,
)
from tempo.transport.location import (
    Alternation,
    DeclaredStay,
    LocatedEvent,
    PhonePosition,
    base_at,
    last_change,
)
from tempo.transport.places import Place
from tempo.transport.travel import (
    Issue,
    TravelBlock,
    TravelPlan,
    TravelStatus,
)

type Legs = Callable[..., TravelPlan]
"""What gives the journeys of one part of the chain (``planner._Legs``: the travel tables, or
the journeys the model chose)."""


class CommitmentKind(StrEnum):
    CLASS = "class"
    EXAM = "exam"
    """An examination: no attendance tolerance, the full arrival margin."""
    RACE = "race"
    TRAINING = "training"
    OTHER = "other"


UNIVERSITY = frozenset({CommitmentKind.CLASS, CommitmentKind.EXAM})


@dataclass(frozen=True, slots=True)
class Commitment:
    """A fixed commitment (iCal class or exam, race, fixed, locked or under-way item)."""

    ref: str
    title: str
    start: datetime
    end: datetime
    kind: CommitmentKind
    place: Place | None = None
    location_text: str | None = None
    exact_times: bool = False
    """Times stated by the user for this occurrence (partial attendance): no tolerance."""
    at_home: bool = False
    """A training without place: at the residence in force."""


@dataclass(frozen=True, slots=True)
class ActivityRequest:
    """A flexible activity to place (training, personal outing, task session)."""

    activity_id: str
    title: str
    duration: timedelta
    earliest_start: datetime
    latest_end: datetime
    place: Place | None = None
    preferred_start: datetime | None = None
    previous_start: datetime | None = None
    preferred_day: date | None = None
    sequence_group: str | None = None
    sequence_index: int = 0
    allowed: tuple[Interval, ...] | None = None
    """Category windows: the session must lie inside one of them."""
    blocked: tuple[Interval, ...] = ()
    """Unavailability (general or of this category)."""
    task_id: str | None = None
    deadline: datetime | None = None
    """End of the task's deadline day (never exceeded without approval)."""
    strict: bool = False
    training: bool = False
    outdoor: bool = True
    priority: int = 2

    @property
    def at_home(self) -> bool:
        """A training without place happens at the residence in force."""
        return self.training and self.place is None


@dataclass(frozen=True, slots=True)
class PlanningInput:
    now: datetime
    horizon_end: datetime
    timezone: ZoneInfo
    alternation: Alternation
    commitments: list[Commitment]
    activities: list[ActivityRequest]
    availability: list[Interval]
    """Study availability (time only), unavailability already removed."""
    demands: list[StudyDemand]
    fixed_blocks: list[PlannedBlock] = field(default_factory=list)
    """Locked and under-way blocks (always kept)."""
    previous_blocks: list[PlannedBlock] = field(default_factory=list)
    stays: list[DeclaredStay] = field(default_factory=list)
    preferences: Preferences = field(default_factory=Preferences)
    training_preferences: TrainingPreferences = field(default_factory=TrainingPreferences)
    temporary: list[TemporaryPreference] = field(default_factory=list)
    activity_hours: tuple[time, time] = ACTIVITY_HOURS
    buffer: timedelta = BUFFER
    class_tolerance: timedelta = timedelta(0)
    """The user may arrive this late at a class and leave it this early (never an exam)."""
    max_journey: timedelta = MAX_JOURNEY
    solver_seconds: float = WORKER_SOLVER_SECONDS
    expired_strict_tasks: dict[str, int] = field(default_factory=dict)
    """Task sessions whose strict deadline already passed with work left: task -> minutes."""
    initial_place: Place | None = None
    """Where the user is now (planned location, else the last planned stop)."""
    position: PhonePosition | None = None
    """Fresh and accurate phone position: the origin of the next journey when away."""
    transport_preferences: TransportPreferences | None = None
    profiles: "ProfileReader | None" = None
    """The stored travel profiles (``planning.profiles.profile``), read by ``plan`` only."""


type ProfileReader = Callable[[AccessRouting, Place, Place, date], TravelProfile | None]
"""The travel profile of a pair of places and a date in the current context, or None (absent:
the pair is routed directly). The routing gives the access points and the journey limit."""


def _daylight(place: Place) -> Callable[[date], tuple[datetime, datetime]]:
    """Sunrise and sunset at the reference residence (both residences are close)."""
    from astral import Observer
    from astral.sun import sun

    observer = Observer(place.coordinates.lat, place.coordinates.lon)

    @functools.cache
    def at(day: date) -> tuple[datetime, datetime]:
        times = sun(observer, date=day, tzinfo=UTC)
        return times["sunrise"], times["sunset"]

    return at


@dataclass(frozen=True, slots=True)
class Conflict:
    """One overlap between items the planner never moves (fixed, locked or under way):
    notified, nothing moves; the user arbitrates (``set_lock`` frees a locked item). ``subject``
    is the earlier commitment, or the locked study block (``subject_kind`` None)."""

    subject_ref: str
    subject_title: str
    subject_start: datetime
    subject_kind: CommitmentKind | None
    other: Commitment

    def describe(self) -> str:
        what = "study block" if self.subject_kind is None else self.subject_kind.value
        return (
            f"{what} '{self.subject_title}' "
            f"({self.subject_start.isoformat(timespec='minutes')}) overlaps "
            f"{self.other.kind.value} '{self.other.title}' "
            f"({self.other.start.isoformat(timespec='minutes')})"
        )


def find_conflicts(
    commitments: list[Commitment], locked_blocks: list[PlannedBlock], now: datetime
) -> list[Conflict]:
    """Every overlap between commitments, and between a locked study block and a commitment.
    Detection only: publication is ``planning.service``'s job."""
    found: list[Conflict] = []
    items = sorted((c for c in commitments if utc(c.end) > utc(now)), key=lambda c: utc(c.start))
    for i, first in enumerate(items):
        for second in items[i + 1 :]:
            if utc(second.start) >= utc(first.end):
                break
            found.append(Conflict(first.ref, first.title, first.start, first.kind, second))
    for block in locked_blocks:
        if block.ref is None or utc(block.end) <= utc(now):
            continue
        for commitment in items:
            if block.interval.overlaps(Interval(commitment.start, commitment.end)):
                found.append(Conflict(block.ref, block.subject, block.start, None, commitment))
    return found


class OutcomeStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NO_SOLUTION = "no_solution"
    INVALID = "invalid"
    """The validator rejected the plan: nothing may be published."""


@dataclass(slots=True)
class PlanningOutcome:
    status: OutcomeStatus
    result: PlanResult | None
    activities: list[PlacedActivity] = field(default_factory=list)
    unplaced_activities: list[str] = field(default_factory=list)
    travel: list[TravelBlock] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    deadline_capacity: dict[str, dict[str, Any]] = field(default_factory=dict)
    study_capacity: dict[str, int] = field(default_factory=dict)
    no_journey: dict[str, str] = field(default_factory=dict)
    unplanned_minutes: dict[str, int] = field(default_factory=dict)
    hard_deadline_misses: list[str] = field(default_factory=list)
    deadline_misses: list[str] = field(default_factory=list)
    outside_hours: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    """Missing information to ask the user; only the affected items and periods wait."""
    question_due: dict[str, datetime] = field(default_factory=dict)
    unconfirmed_journeys: int = 0


def free_minutes(
    availability: list[Interval],
    busy: list[Interval],
    until: datetime,
    since: datetime | None = None,
) -> int:
    """Study-window minutes before ``until`` not taken by busy time (an upper bound shared by
    every task: the diagnosis of a missed deadline)."""
    seconds = 0.0
    for window in sorted(availability, key=lambda w: utc(w.start)):
        start = utc(window.start) if since is None else max(utc(window.start), utc(since))
        end = min(utc(window.end), utc(until))
        if start < end:
            seconds += sum(
                (utc(p.end) - utc(p.start)).total_seconds()
                for p in subtract(Interval(start, end), busy)
            )
            since = end
    return int(seconds // 60)


def _presence(commitment: Commitment, tolerance: timedelta) -> LocatedEvent:
    """Where and when the user must be: a class allows arriving ``tolerance`` late and leaving
    ``tolerance`` early (never down to nothing); exams and other commitments are exact."""
    start, end = commitment.start, commitment.end
    if (
        commitment.kind is CommitmentKind.CLASS
        and not commitment.exact_times
        and end - start > 2 * tolerance
    ):
        start, end = start + tolerance, end - tolerance
    return LocatedEvent(
        start,
        end,
        commitment.place,
        commitment.ref,
        commitment.title,
        commitment.start,
        commitment.end,
    )


def _activity_place(data: PlanningInput, request: ActivityRequest, start: datetime) -> Place | None:
    """Where a placed activity happens: its place, or the residence in force for a training
    without place (None: no journey)."""
    if request.at_home:
        return base_at(start, data.stays, data.alternation)
    return request.place


@dataclass(slots=True)
class Outings:
    """Journeys of the plan and the user's presence derived from them (one model)."""

    travel: list[TravelBlock] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    question_due: dict[str, datetime] = field(default_factory=dict)
    no_journey: dict[str, str] = field(default_factory=dict)
    """Upcoming commitments reached without a journey, by ref: why (to explain it)."""
    """When each answer is needed (urgency order of the questions)."""
    uncertain: list[Interval] = field(default_factory=list)
    """Periods around a commitment whose place or origin is unknown: nothing is planned."""
    away: list[Interval] = field(default_factory=list)
    """When the user cannot be at the residence at all: stays elsewhere, unknown periods.
    During an outing a training at the residence stays possible (the journeys home and back
    are then planned), only avoided between two classes (soft, C1)."""
    starts: list[DeclaredStay] = field(default_factory=list)
    """Planned locations the user is at when they end (``_at_end``), between two parts of the
    chain: where the chain starts again (``route_outings``; the circuit takes those of the chain
    on time)."""


def activity_event(
    data: PlanningInput, request: ActivityRequest, start: datetime
) -> LocatedEvent | None:
    """The located event of the activity placed at ``start`` (None: no journey)."""
    place = _activity_place(data, request, start)
    if place is None:
        return None
    ref = f"activity:{request.activity_id}"
    return LocatedEvent(start, start + request.duration, place, ref, request.title, start)


def _base(data: PlanningInput, at: datetime) -> Place | None:
    return base_at(at, data.stays, data.alternation)


def _origin(data: PlanningInput, start: datetime) -> Place | None:
    """Where a chain whose first event starts at ``start`` leaves from: the base just before
    it (an event at the very start of a planned location is reached from where the user was)."""
    return base_at(start - timedelta(minutes=1), data.stays, data.alternation)


def _changed(data: PlanningInput, after: datetime, before: datetime) -> bool:
    return utc(last_change(before, data.stays, data.alternation)) > utc(after)


def _at_end(stay: DeclaredStay, ended: tuple[LocatedEvent, TravelBlock | None] | None) -> bool:
    """Whether the user is at planned location ``stay`` when it ends, the part of the chain
    before having ended with an event and its way back (``ended``; None: no part before, the
    declared bases): there strictly before that end (on site at the event's official end, or
    arrived), or elsewhere before it began (its change of base takes them there). A way back
    not routed leaves the place unknown."""
    if ended is None:
        return True
    last, back = ended
    when = last.official_end or last.end if back is None else back.end
    where = last.place if back is None else back.destination if back.status.feasible else None
    return utc(when) < utc(stay.end) and (
        where == stay.place or (where is not None and utc(when) < utc(stay.start))
    )


def _leaves_from(
    data: PlanningInput,
    start: datetime,
    ended: tuple[LocatedEvent, TravelBlock | None] | None,
    stays: list[DeclaredStay],
) -> DeclaredStay | None:
    """The planned location among ``stays`` the part of the chain whose first event starts at
    ``start`` leaves from, after its end: the user is there then (``_at_end``, ``ended``),
    that end is the last change of base before, later than now, and the event is that day.
    The journey to the event replaces its return; the user stays there until it leaves."""
    tz = data.timezone
    moment = last_change(start - timedelta(minutes=1), data.stays, data.alternation)
    if utc(moment) <= utc(data.now) or utc(start) >= utc(
        end_of_day(moment.astimezone(tz).date(), tz)
    ):
        return None
    return next(
        (
            s
            for s in stays
            if utc(s.end) == utc(moment)
            and _base(data, moment - timedelta(minutes=1)) == s.place
            and _base(data, moment) not in (None, s.place)
            and _at_end(s, ended)
        ),
        None,
    )


def _late(data: PlanningInput, block: TravelBlock, by: datetime | None) -> datetime | None:
    """When ``block``, the way back to the base at the end of an event (``leaving``, with no
    time ``by`` to be there), arrives once that base has changed (a planned location ended),
    judged as leaving at the event's official end (the class tolerance may leave earlier). The
    user goes back to the base in force then (``_base``) instead, never through the ended
    planned location; that change of base is one of the chain's stops. None: in time."""
    if by is None and block.status.feasible and block.event_end is not None:
        arrival = max(block.end, block.event_end + (block.end - block.start), key=utc)
        if _base(data, arrival) not in (None, block.destination):
            return arrival
    return None


def leaving(
    data: PlanningInput, last: LocatedEvent, following: datetime | None
) -> tuple[Place | None, datetime | None, str] | None:
    """Where the user goes after ``last``, by when, and the anchor of that journey, the next
    event starting at ``following`` (None: end of the chain). ``(None, None, "")``: nowhere,
    the next journey leaves from the declared base, which changed between two days. None: the
    chain goes on directly to the next event. A way back to the base at its end that arrives
    once that base has changed goes to the base in force then (``_late``)."""
    tz = data.timezone
    end = last.official_end or last.end
    after = _base(data, end)
    day_end = end_of_day(end.astimezone(tz).date(), tz)
    night = following is None or utc(following) >= utc(day_end)
    covered = any(utc(s.start) <= utc(end) < utc(s.end) for s in data.stays)
    if after is not None and after != _base(data, last.start):
        return after, None, _change_anchor(data, last_change(end, data.stays, data.alternation))
    if after is not None and night and covered:
        return after, None, f"home:{end.astimezone(tz).date().isoformat()}"
    limit = min(following or day_end, day_end, key=utc)  # a planned location of that day
    stay = min(
        (s for s in data.stays if utc(end) <= utc(s.start) < utc(limit)),
        key=lambda s: utc(s.start),
        default=None,
    )
    if stay is not None:
        return stay.place, stay.start, f"stay-in:{stay.ref}"
    if night and following is not None and _changed(data, end, following):
        return None, None, ""
    return None


def first_origin(
    data: PlanningInput, first: datetime, base: Place | None
) -> tuple[Place | None, datetime | None]:
    """Where the first outing of the plan leaves from, its first event starting at ``first``
    and the declared base being ``base``: where the user is now (planned location, else the
    last planned stop) unless the base changes before, or the phone position when it is fresh,
    away from there and the departure close; with the earliest departure (now for the
    position)."""
    now = utc(data.now)
    if utc(first) <= now or _changed(data, now, first):
        return base, None
    base = data.initial_place or base
    if (
        data.position is not None
        and utc(first) - now <= DEPARTURE_LOOKAHEAD
        and (
            base is None
            or data.position.coordinates.distance_m(base.coordinates)
            > max(ARRIVED_RADIUS_M, data.position.accuracy_m)
        )
    ):
        return Place("gps", "Position actuelle", data.position.coordinates), now
    return base, None


def route_outings(
    events: list[LocatedEvent],
    data: PlanningInput,
    *,
    avoid: tuple[Interval, ...] = (),
    legs: Legs,
    starts: list[DeclaredStay] | None = None,
) -> Outings:
    """Route the chronological chain of located events.

    Within a day the journeys follow each other: directly from one event to the next, through
    a planned location that begins in between. Between two days the last place stays the
    origin until the declared base changes (``last_change``): the next journey then leaves
    from the declared base, and no return is invented. A change of base during an event
    (residence change after the last class) is joined right after it, a planned location for
    the night after the day's last event. An event of unknown place breaks the chain. Changes
    of base outside the chain have their own journeys (``_base_changes``).

    A planned location the user is at when it ends (``_at_end``: the part of the chain before
    ended there, strictly before, or before it began) is where the chain starts again
    (``Outings.starts``): the next part leaves from there after its end when its first event
    is that day with no other change of base since (``_leaves_from``), the journey replacing
    its return. Otherwise the chain goes on from where it is, never through the planned location
    after its end. ``starts``: those of the plan's circuit (publication), the chain stopping
    before each; None: found here.

    Each journey is anchored to what it serves (``TravelBlock.anchor``): the event it reaches,
    else the planned location it reaches or leaves, the residence change of the day, or the
    evening return of the day (``home:``)."""
    tz, now = data.timezone, utc(data.now)
    out = Outings()
    # Each part of the chain: its span, its last event and way back (``_at_end``).
    parts: list[tuple[Interval, tuple[LocatedEvent, TravelBlock | None]]] = []

    def ask(when: datetime) -> None:
        local = when.astimezone(tz)
        question = (
            f"D'où partez-vous / où rentrez-vous le {local.strftime('%d/%m')} vers "
            f"{local.strftime('%H:%M')} ? (lieu prévu inconnu ou ambigu)"
        )
        if question not in out.questions:
            out.questions.append(question)
            out.question_due[question] = when

    def route(
        outing: list[LocatedEvent],
        start_base: Place | None,
        start_known: bool,
        depart_after: datetime | None,
        stop: tuple[Place | None, datetime | None, str] | None,
    ) -> None:
        first = outing[0]
        last = max(outing, key=lambda e: utc(e.end))
        if start_known and start_base is None:
            when = first.start.isoformat(timespec="minutes")
            out.issues.append(Issue("origin_unknown", when, f"travel origin unknown at {when}"))
            ask(first.start)
            low = first.start - data.max_journey - data.buffer
            out.uncertain.append(Interval(low, first.start))
        # Already under way: the departure check (worker) handles the current trip.
        start_place = None if utc(first.start) <= now or not start_known else start_base
        before = start_place
        for event in outing:
            if event.ref and utc(event.start) > now and (before is None or before == event.place):
                out.no_journey[event.ref] = (
                    "point de départ inconnu"
                    if before is None
                    else f"déjà sur place : {before.name}, lieu de la présence précédente"
                )
            before = event.place
        end_place, return_by, anchor = (None, None, "") if stop is None else stop
        way = functools.partial(
            legs,
            outing,
            buffer=data.buffer,
            start_place=start_place,
            return_by=return_by,
            max_journey=data.max_journey,
            avoid=avoid,
            earliest_departure=depart_after,
            preferences=data.transport_preferences,
            anchor=anchor,
        )
        plan = way(end_place=end_place)
        late = next((_late(data, b, return_by) for b in plan.blocks if b.returning), None)
        if late is not None:  # that base has changed on arrival: back to the one in force then
            plan = way(end_place=_base(data, late))
        back = next((b for b in plan.blocks if b.returning), None)
        out.travel += plan.blocks
        out.issues += plan.issues
        out.warnings += [w for w in plan.warnings if w not in out.warnings]
        span = Interval(  # up to that change of base too: one of the chain's stops (``_late``)
            min([first.start, *(b.start for b in plan.blocks)], key=utc),
            max([late or return_by or last.end, *(b.end for b in plan.blocks)], key=utc),
        )
        parts.append((span, (last, back)))

    chain: list[LocatedEvent] = []
    start_base: Place | None = None
    start_known = True
    depart_after: datetime | None = None
    for event in sorted(events, key=lambda e: utc(e.start)):
        last = max(chain, key=lambda e: utc(e.end)) if chain else None
        if last is not None:
            # A planned location of ``starts`` ending in between: the chain stops before it.
            ended = any(utc(last.end) <= utc(s.end) <= utc(event.start) for s in starts or ())
            stop = leaving(data, last, None if ended else event.start)
            if stop is not None or event.place is None or ended:
                route(chain, start_base, start_known, depart_after, stop)
                chain, start_known, depart_after = [], True, None if stop is None else stop[1]
        if event.place is None:  # unknown place: breaks the chain, nothing guessed
            out.no_journey[event.ref] = "lieu inconnu : question posée, aucun trajet deviné"
            low = event.start - data.max_journey - data.buffer
            if last is not None:
                low = max(low, last.end, key=utc)
            out.uncertain.append(
                Interval(min(low, event.start, key=utc), event.end + data.max_journey)
            )
            chain, start_known, depart_after = [], False, None
            continue
        if not chain and start_known:
            # The circuit's ``starts``: the user is there (``_Network.leave``).
            previous = None if starts is not None or not parts else parts[-1][1]
            stay = _leaves_from(
                data, event.start, previous, data.stays if starts is None else starts
            )
            start_base = _origin(data, event.start) if stay is None else stay.place
            if stay is not None:  # the chain starts at its end, from there
                chain.append(LocatedEvent(stay.end - timedelta(minutes=1), stay.end, stay.place))
                out.starts.append(stay)
            elif not parts:
                start_base, gps = first_origin(data, event.start, start_base)
                depart_after = depart_after if gps is None else gps
        chain.append(event)
    if chain:
        last = max(chain, key=lambda e: utc(e.end))
        route(chain, start_base, start_known, depart_after, leaving(data, last, None))
    _base_changes(data, parts, out, legs)
    _presence_questions(data, events, out)
    residences = {p.id for p in data.alternation.residences}
    out.away += [Interval(s.start, s.end) for s in data.stays if s.place.id not in residences]
    out.away += out.uncertain
    for day in data.alternation.unknown_days(data.now, data.horizon_end):
        start = datetime.combine(day, time(0), tzinfo=tz)
        end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
        if any(utc(s.start) <= utc(start) and utc(end) <= utc(s.end) for s in data.stays):
            continue  # a planned location covers the whole day: its change time is irrelevant
        out.away.append(Interval(start, end))
        question = (
            f"Le {day.strftime('%d/%m')} est un jour de changement de résidence sans cours : "
            "à quelle heure changez-vous de résidence ?"
        )
        if question not in out.questions:
            out.questions.append(question)
            out.question_due[question] = start
    return out


def _presence_questions(data: PlanningInput, events: list[LocatedEvent], out: Outings) -> None:
    """Planned locations that may be an obligation rather than a base, and are not
    compatible with the day: asked, never decided.

    - A short planned location (within one day) overlapping a commitment elsewhere: is it
      only where the user leaves from, or must they stay there? Meanwhile it is a base.
    - An explicit presence between two activities that the journeys cannot honour."""
    tz = data.timezone
    for stay in data.stays:
        local_start, local_end = stay.start.astimezone(tz), stay.end.astimezone(tz)
        if local_start.date() != (local_end - timedelta(minutes=1)).date():
            continue  # several days: the base of those days
        clash = next(
            (
                e
                for e in events
                if e.place is not None
                and e.place != stay.place
                and Interval(e.start, e.end).overlaps(Interval(stay.start, stay.end))
            ),
            None,
        )
        unreachable = any(
            b.status is TravelStatus.IMPOSSIBLE
            and stay.place in (b.origin, b.destination)
            and Interval(b.start, max(b.end, b.start + timedelta(minutes=1), key=utc)).overlaps(
                Interval(stay.start - data.max_journey, stay.end + data.max_journey)
            )
            for b in out.travel
        )
        when = (
            f"le {local_start.strftime('%d/%m')} de {local_start.strftime('%H:%M')} à "
            f"{local_end.strftime('%H:%M')}"
        )
        if clash is not None:
            question = (
                f"Vous serez à {stay.place.name} {when}, pendant « {clash.title} » à "
                f"{clash.place.name if clash.place else '?'} : est-ce seulement votre point de "
                "départ, ou devez-vous rester à cet endroit ?"
            )
        elif unreachable:
            question = (
                f"Être à {stay.place.name} {when} n'est pas faisable avec les trajets entre vos "
                "activités : voulez-vous rester sur place, ou changer cette période ?"
            )
        else:
            continue
        if question not in out.questions:
            out.questions.append(question)
            out.question_due[question] = stay.start


def _base_changes(
    data: PlanningInput,
    parts: list[tuple[Interval, tuple[LocatedEvent, TravelBlock | None]]],
    out: Outings,
    legs: Legs,
) -> None:
    """Journeys of a change of base outside the chain, from the declared base (no return is
    invented): going to a planned location at its start (arriving by then), coming back at its
    end, moving to the next residence at a stated change time (leaving then). A change within
    the chain (``parts``) is already one of its stops. The end of a planned location the user
    is at then (``_at_end``), its return routed, is where the chain starts again."""
    now, end = utc(data.now), utc(data.horizon_end)
    moments: list[tuple[datetime, bool, str, DeclaredStay | None]] = [
        m  # (instant, arrive by it?, anchor of its journey, planned location it ends)
        for s in data.stays
        for m in ((s.start, True, f"stay-in:{s.ref}", None), (s.end, False, f"stay-out:{s.ref}", s))
    ]
    alternation = data.alternation
    if len(alternation.residences) > 1:
        today = now.astimezone(data.timezone).date()
        index = (today - alternation.first_day).days // alternation.period_days
        while alternation.change_day(index) <= end.astimezone(data.timezone).date():
            if (moment := alternation.switch_moment(index)) is not None:
                day = moment.astimezone(data.timezone).date()
                moments.append((moment, False, f"switch:{day.isoformat()}", None))
            index += 1
    for moment, arrive, anchor, stay in sorted(moments, key=lambda m: utc(m[0])):
        if not now < utc(moment) < end or any(
            utc(s.start) <= utc(moment) <= utc(s.end) for s, _ in parts
        ):
            continue
        before = base_at(moment - timedelta(minutes=1), data.stays, data.alternation)
        after = base_at(moment, data.stays, data.alternation)
        if before is None or after is None or before == after:
            continue  # unknown bases are asked elsewhere; no move, no journey
        title = f"Vers {after.name}"
        if arrive:
            target = LocatedEvent(moment, moment + timedelta(minutes=1), after, "", title)
            plan = legs(
                [target],
                buffer=timedelta(0),
                start_place=before,
                max_journey=data.max_journey,
                preferences=data.transport_preferences,
                anchor=anchor,
            )
        else:
            leave = LocatedEvent(moment - timedelta(minutes=1), moment, before, "", title)
            plan = legs(
                [leave],
                end_place=after,
                max_journey=data.max_journey,
                preferences=data.transport_preferences,
                anchor=anchor,
            )
        out.travel += plan.blocks
        out.issues += plan.issues
        out.warnings += [w for w in plan.warnings if w not in out.warnings]
        ended = next((e for span, e in reversed(parts) if utc(span.end) < utc(moment)), None)
        if (
            stay is not None
            and stay.place == before
            and plan.blocks[-1].status.feasible
            and _at_end(stay, ended)
        ):
            out.starts.append(stay)


def _change_anchor(data: PlanningInput, moment: datetime) -> str:
    """Anchor of the journey a change of base at ``moment`` brings: the planned location that
    begins, else the one that ends then, else the residence change of that day."""
    starting = next((s for s in data.stays if utc(s.start) == utc(moment)), None)
    if starting is not None:
        return f"stay-in:{starting.ref}"
    ending = next((s for s in data.stays if utc(s.end) == utc(moment)), None)
    if ending is not None:
        return f"stay-out:{ending.ref}"
    return f"switch:{moment.astimezone(data.timezone).date().isoformat()}"


def _busy(blocks: list[TravelBlock]) -> list[Interval]:
    return [Interval(b.start, b.end) for b in blocks if utc(b.end) > utc(b.start)]


def _current(data: PlanningInput) -> list[Commitment]:
    """The commitments of the horizon not yet over."""
    now = utc(data.now)
    return [
        c for c in data.commitments if utc(c.end) > now and utc(c.start) < utc(data.horizon_end)
    ]


def _unknown_places(fixed: list[Commitment]) -> tuple[list[Issue], list[str], dict[str, datetime]]:
    """A commitment whose location text is unknown: reported and asked (when needed)."""
    issues: list[Issue] = []
    questions: list[str] = []
    due: dict[str, datetime] = {}
    for c in fixed:
        if c.place is None and c.location_text:
            issues.append(
                Issue(
                    "unknown_location",
                    c.ref,
                    f"unknown location '{c.location_text}' for '{c.title}': add a place alias "
                    "(time blocked, travel not planned)",
                )
            )
            question = (
                f"Où a lieu « {c.title} » (lieu indiqué : « {c.location_text} ») ? Donnez le "
                "lieu ou son adresse pour que je planifie le trajet."
            )
            questions.append(question)
            due[question] = c.start
    return issues, questions, due


def _events(data: PlanningInput, items: list[Commitment]) -> list[LocatedEvent]:
    """Where the commitments are attended (class tolerance included); a training without place
    at the residence in force."""
    located: list[LocatedEvent] = []
    for c in items:
        if c.place is not None or c.location_text:
            located.append(_presence(c, data.class_tolerance))
        elif c.at_home:
            where = base_at(c.start, data.stays, data.alternation)
            if where is not None:
                located.append(LocatedEvent(c.start, c.end, where, c.ref, c.title, c.start))
    return located


def _study_windows(data: PlanningInput) -> list[Interval]:
    """Study availability from now on."""
    now = utc(data.now)
    return [
        Interval(max(w.start, data.now, key=utc), w.end)
        for w in data.availability
        if utc(w.end) > now and utc(max(w.start, data.now, key=utc)) < utc(w.end)
    ]


def _flexible(
    request: ActivityRequest,
    outings: Outings,
    *,
    deadline: bool,
) -> FlexibleActivity:
    """The activity as the solver places it: its windows less the unavailability, the periods
    away (a training at the residence) or uncertain; never after its deadline; ``deadline``:
    its full placement weight."""
    blocked = list(request.blocked)
    windows = list(request.allowed or (Interval(request.earliest_start, request.latest_end),))
    removed = blocked + (outings.away if request.at_home else outings.uncertain)
    allowed = tuple(p for w in windows for p in subtract(w, removed))
    latest = request.latest_end
    if request.deadline is not None:
        latest = min(latest, request.deadline, key=utc)
    return FlexibleActivity(
        activity_id=request.activity_id,
        title=request.title,
        duration=request.duration,
        earliest_start=request.earliest_start,
        latest_end=latest if utc(latest) > utc(request.earliest_start) else request.latest_end,
        preferred_start=request.preferred_start,
        previous_start=request.previous_start,
        preferred_day=request.preferred_day,
        sequence_group=request.sequence_group,
        sequence_index=request.sequence_index,
        allowed=allowed,
        training=request.training,
        outdoor=request.outdoor,
        priority=request.priority,
        deadline=deadline,
    )


def _conclude(
    data: PlanningInput,
    problem: PlanningProblem,
    result: PlanResult,
    fixed: list[Commitment],
    by_id: dict[str, ActivityRequest],
    route: Callable[[set[str], PlanResult], Outings],
    *,
    issues: list[Issue],
    questions: list[str],
    due: dict[str, datetime],
    conflicts: list[Conflict],
    removed: set[str],
    fixed_travel: list[Interval],
) -> PlanningOutcome:
    """The outcome of a solved plan: the ``removed`` activities left unplaced, the journeys of
    the published plan (``route``: the kept activities, the plan), then the diagnostics, the
    independent validation of the final plan and the status. ``fixed_travel``: the journeys of
    the fixed chain, not in the problem's busy time (the capacity of a deadline)."""
    activities = [p for p in result.activities if p.activity_id not in removed]
    unplaced = [*result.unplaced, *removed]
    result = replace(result, activities=activities, unplaced=unplaced)
    final = route({p.activity_id for p in activities}, result)  # only what is placed

    outcome = PlanningOutcome(
        status=OutcomeStatus.COMPLETE,
        result=result,
        activities=activities,
        unplaced_activities=unplaced,
        travel=final.travel,
        issues=issues + final.issues,
        warnings=final.warnings,
        no_journey=final.no_journey,
        unplanned_minutes=dict(result.unplanned_minutes),
        hard_deadline_misses=list(result.hard_deadline_misses),
        deadline_misses=list(result.deadline_misses),
        outside_hours=result.outside_hours,
        conflicts=conflicts,
        questions=questions + [q for q in final.questions if q not in questions],
        question_due={**due, **final.question_due},
    )
    for missing in unplaced:
        request = by_id[missing]
        at_home = " à la résidence" if request.at_home else ""
        outcome.issues.append(
            Issue(
                "unplaced",
                request.title,
                f"« {request.title} » : aucun créneau libre{at_home} dans sa période sans "
                "enfreindre les contraintes (trajets compris) ; à replanifier avec l'utilisateur "
                "(autre jour, période plus large ou séance plus courte)",
            )
        )
    _task_sessions(data, outcome)
    _deadline_capacity(data, problem, outcome, fixed_travel)
    _study_capacity(problem, outcome)
    outcome.violations = _validate(data, problem, result, fixed, final, by_id)
    outcome.unconfirmed_journeys = sum(
        1 for b in final.travel if b.status is not TravelStatus.ROUTED
    )
    if outcome.violations:
        outcome.status = OutcomeStatus.INVALID
    elif (
        outcome.unplanned_minutes
        or outcome.deadline_misses
        or outcome.unplaced_activities
        or outcome.unconfirmed_journeys
        or outcome.questions
    ):
        outcome.status = OutcomeStatus.PARTIAL
    return outcome


def _validate(
    data: PlanningInput,
    problem: PlanningProblem,
    result: PlanResult,
    fixed: list[Commitment],
    final: Outings,
    by_id: dict[str, ActivityRequest],
) -> list[str]:
    def placed(p: PlacedActivity) -> PlacedSession:
        request = by_id[p.activity_id]
        return PlacedSession(
            ref=f"activity:{p.activity_id}",
            title=request.title,
            start=p.start,
            end=p.end,
            earliest_start=request.earliest_start,
            latest_end=request.latest_end,
            allowed=None
            if request.allowed is None
            else tuple(part for w in request.allowed for part in subtract(w, request.blocked)),
            deadline=request.deadline,
            sequence_group=request.sequence_group,
            sequence_index=request.sequence_index,
        )

    sessions = [placed(p) for p in result.activities]
    occupied = [
        Occupied(c.title, Interval(e.start, e.end))
        for c in fixed
        if utc((e := _presence(c, data.class_tolerance)).end) > utc(e.start)
    ]
    placed_refs = {f"activity:{p.activity_id}" for p in result.activities}
    journeys = [b for b in final.travel if utc(b.end) > utc(b.start)]
    trips = [
        Trip(
            f"{b.origin.name} -> {b.destination.name}",
            Interval(b.start, b.end),
            b.status.feasible,
            next((r for r in b.serves if r in placed_refs), None),
        )
        for b in journeys
    ]
    # Blocks the planner placed (locked ones in conflict are notified, not violations).
    study = [
        Occupied(f"study {b.subject}", b.interval)
        for b in result.blocks
        if b not in problem.fixed_blocks
    ]
    at_home = frozenset(f"activity:{a}" for a, r in by_id.items() if r.at_home)
    # The day as the user lives it: every located commitment (official times; a class lets a
    # journey use its tolerance) and every placed located activity, and the real journeys.
    stops = [
        Stop(
            c.title,
            c.place.id,
            Interval(c.start, c.end),
            data.class_tolerance
            if c.kind is CommitmentKind.CLASS and not c.exact_times
            else timedelta(0),
        )
        for c in fixed
        if c.place is not None
    ] + [
        Stop(
            f"{by_id[p.activity_id].title} {p.start.isoformat()}",
            where.id,
            Interval(p.start, p.end),
        )
        for p in result.activities
        if (where := _activity_place(data, by_id[p.activity_id], p.start)) is not None
    ]
    # A change of base serves no event: it leaves from the declared base (``_base_changes``).
    legs = [
        Leg(
            f"{t.label} for {t.serves}" if t.serves else t.label,
            b.origin.id,
            b.destination.id,
            Interval(b.start, b.end),
            b.status.feasible,
            from_base=not b.serves,
        )
        for b, t in zip(journeys, trips, strict=True)
    ]
    return (
        validate_plan(problem, result)
        + validate_schedule(
            sessions,
            occupied,
            trips,
            study=study,
            away=final.away,
            at_home=at_home,
        )
        + validate_journeys(legs, stops, final.uncertain)
    )


def _task_sessions(data: PlanningInput, outcome: PlanningOutcome) -> None:
    """Task sessions (non-splittable or located tasks) reported like study tasks."""
    placed = {p.activity_id for p in outcome.activities}
    for request in data.activities:
        if request.task_id is None or utc(request.latest_end) <= utc(data.now):
            continue
        if request.activity_id in placed:
            continue
        minutes = int(request.duration.total_seconds() // 60)
        outcome.unplanned_minutes[request.task_id] = (
            outcome.unplanned_minutes.get(request.task_id, 0) + minutes
        )
        if request.deadline is not None and request.task_id not in outcome.deadline_misses:
            outcome.deadline_misses.append(request.task_id)
        if request.strict and request.task_id not in outcome.hard_deadline_misses:
            outcome.hard_deadline_misses.append(request.task_id)
    for task_id, minutes in data.expired_strict_tasks.items():
        outcome.unplanned_minutes[task_id] = minutes
        for misses in (outcome.hard_deadline_misses, outcome.deadline_misses):
            if task_id not in misses:
                misses.append(task_id)
        outcome.issues.append(
            Issue(
                "deadline_passed",
                task_id,
                f"task {task_id}: strict deadline already passed with work left",
            )
        )


def _study_capacity(problem: PlanningProblem, outcome: PlanningOutcome) -> None:
    """Study time of the horizon, computed, never asked: free once commitments, activities and
    journeys are placed, what the plan uses of it, and its weekly average."""
    start, end = problem.horizon.start, problem.horizon.end
    taken = (
        problem.busy
        + [Interval(a.start, a.end) for a in outcome.activities]
        + _busy(outcome.travel)
    )
    free = free_minutes(problem.availability, taken, end, start)
    blocks = [] if outcome.result is None else outcome.result.blocks
    planned = sum(
        int((min(utc(b.end), utc(end)) - max(utc(b.start), utc(start))).total_seconds() // 60)
        for b in blocks
        if utc(b.end) > utc(start) and utc(b.start) < utc(end)
    )
    days = (utc(end) - utc(start)) / timedelta(days=1)
    outcome.study_capacity = {
        "free_minutes": free,
        "planned_minutes": planned,
        "weekly_free_minutes": round(free * 7 / days) if days > 0 else 0,
    }


def _deadline_capacity(
    data: PlanningInput,
    problem: PlanningProblem,
    outcome: PlanningOutcome,
    fixed_travel: list[Interval],
) -> None:
    by_task = {d.task_id: d for d in data.demands}
    fixed = problem.busy + fixed_travel + [b.interval for b in problem.fixed_blocks]
    taken = fixed + [Interval(a.start, a.end) for a in outcome.activities] + _busy(outcome.travel)
    for task_id in outcome.deadline_misses:
        demand = by_task.get(task_id)
        if demand is None or demand.target is None:
            continue
        since = max(problem.horizon.start, demand.not_before or problem.horizon.start, key=utc)
        until = min(problem.horizon.end, demand.target, key=utc)
        fixed_minutes = sum(
            max(0, int((min(utc(b.end), utc(demand.target)) - utc(b.start)).total_seconds() // 60))
            for b in problem.fixed_blocks
            if b.task_id == task_id
        )
        free = free_minutes(problem.availability, taken, until, since)
        upper_bound = free_minutes(problem.availability, fixed, until, since) + fixed_minutes
        outcome.deadline_capacity[task_id] = {
            "deadline": (demand.target - timedelta(minutes=1))
            .astimezone(data.timezone)
            .date()
            .isoformat(),
            "deadline_end": demand.target.isoformat(),
            "strict": task_id in outcome.hard_deadline_misses,
            "needed_minutes": demand.remaining_minutes,
            "free_minutes_before_deadline": free,
            "fixed_minutes_before_deadline": fixed_minutes,
            "minimum_missing_minutes": max(0, demand.remaining_minutes - upper_bound),
            "capacity_upper_bound_minutes": upper_bound,
            "uncovered_at_deadline_minutes": max(
                0,
                demand.remaining_minutes
                - (outcome.result.study_effort[task_id].before_deadline_minutes or 0),
            )
            if outcome.result is not None and task_id in outcome.result.study_effort
            else demand.remaining_minutes,
        }
