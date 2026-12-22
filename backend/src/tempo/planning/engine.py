"""Deterministic planning pipeline (ARCHITECTURE.md §7-8).

Pure function over plain inputs (no database, no clock), so it can be tested exhaustively and
re-run by the worker:

1. Fixed commitments (classes, exams, races, fixed, locked and under-way items) and their
   journeys: one chronological chain from where the user is, directly from one commitment to
   the next; only a declared presence (planned location, residence change) adds a stop
   (``route_outings``). The same chain gives the user's presence.
2. ONE CP-SAT model places the sessions of every activity (one form of demand) and their
   journeys together (``planner.plan``, the single planner).
3. The independent validator checks the WHOLE final plan; with violations nothing is
   published (``status = invalid``).

This module holds the input and outcome of a calculation and the rules shared with the
planner: the chain of journeys (``route_outings``), the conclusion and the validation.

Status: ``complete`` only when all work and activities are placed, every journey is routed and
nothing waits for the user; ``partial`` when something is missing (an impossible journey or an
unreachable planned location included), reported or asked; ``no_solution`` when the solver gave
no answer in its time (inconclusive, the previous plan stays); ``invalid`` on violations.
"""

import functools
import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, tzinfo
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from tempo.const import (
    BUFFER,
    DEPARTURE_LOOKAHEAD,
    HOME_STAY,
    MAX_JOURNEY,
    WORKER_SOLVER_SECONDS,
)
from tempo.scheduler.model import (
    Demand,
    PlanningProblem,
    PlanResult,
    Preferences,
    Session,
    SoftCondition,
)
from tempo.scheduler.validate import (
    Leg,
    Occupied,
    Stop,
    Trip,
    validate_journeys,
    validate_plan,
)
from tempo.timeutil import Interval, end_of_day, local_midnight, subtract, utc
from tempo.transport.access import AccessRouting
from tempo.transport.itinerary import (
    TravelProfile,
    TripConditions,
)
from tempo.transport.location import (
    Alternation,
    DeclaredStay,
    LocatedEvent,
    PhonePosition,
    base_at,
    is_at,
    last_change,
    same_place,
)
from tempo.transport.places import Place
from tempo.transport.travel import (
    Issue,
    TravelBlock,
    TravelPlan,
    TravelStatus,
)

MINUTE = timedelta(minutes=1)

type Legs = Callable[..., TravelPlan]
"""What gives the journeys of one part of the chain (``planner._Legs``: the travel tables, or
the journeys the model chose)."""


class CommitmentKind(StrEnum):
    CLASS = "class"
    EXAM = "exam"
    RACE = "race"
    TRAINING = "training"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class Commitment:
    """A fixed commitment (iCal class or exam, race, fixed, locked or under-way item). The kind
    names it (labels), and a training's keeps its day from flexible trainings
    (``_training_days``); the tolerance depends on ``late_allowed`` alone."""

    ref: str
    title: str
    start: datetime
    end: datetime
    kind: CommitmentKind
    place: Place | None = None
    late_allowed: bool = field(kw_only=True)
    """Lateness tolerated (always given: a class that is not an exam, an activity's « retard
    toléré »): the published journey may arrive up to ``PlanningInput.class_tolerance`` late or
    leave that early (``_presence``)."""
    at_home: bool = False
    """A training without place: at the residence in force."""
    travel_to: bool = True
    travel_back: bool = True
    depart_from: Place | None = None
    """Its journeys there and back (``LocatedEvent``)."""


@dataclass(frozen=True, slots=True)
class ActivityRequest:
    """An activity to place: ``duration`` of work (its rest, less its sessions kept as they
    are) in its window ``earliest_start`` .. ``latest_end`` (its deadline; None: none, the
    horizon), in one block or split in sessions of ``sessions`` minutes (shortest,
    longest)."""

    activity_id: str
    title: str
    duration: timedelta
    earliest_start: datetime
    latest_end: datetime | None
    place: Place | None = None
    sessions: tuple[int, int] | None = None
    """Split: the bounds of its sessions; None: one block."""
    previous: tuple[Interval, ...] = ()
    """Its sessions in the published plan (stability)."""
    allowed: tuple[Interval, ...] = field(kw_only=True)
    """Its window less what its strict conditions forbid: its sessions lie inside them."""
    conditions: tuple[SoftCondition, ...] = ()
    """Its soft conditions."""
    after: tuple[str, ...] = ()
    """Never before the end of these activities (ids, the order)."""
    training: bool = False
    work: bool = False
    """Its work is logged (``const.WORK_CATEGORIES``): work left unplanned and a missed
    deadline are reported."""
    travel_to: bool = True
    travel_back: bool = True
    depart_from: Place | None = None
    """Its journeys there and back (``LocatedEvent``)."""

    @property
    def at_home(self) -> bool:
        """A training without place happens at the residence in force."""
        return self.training and self.place is None

    @property
    def located(self) -> bool:
        """It has journeys: its place, or the residence for a training without place."""
        return self.place is not None or self.at_home


type ProfileReader = Callable[[AccessRouting, Place, Place, date], TravelProfile | None]
"""The travel profile of a pair of places and a date in the current context, or None (absent:
the pair is routed directly). The routing gives the access points and the journey limit."""


@dataclass(frozen=True, slots=True)
class Heading:
    """The planned location the user is on the way to (« je suis sur le trajet », 11/12):
    begun, with a journey there, not reached since its start, the phone position away from it;
    its journey leaves from ``origin`` at ``leaves``: the phone position now, or the next stop
    of the vehicle the user is on when it gets there (``planning.service._heading``)."""

    stay: DeclaredStay
    origin: Place
    leaves: datetime


@dataclass(frozen=True, slots=True)
class PlanningInput:
    now: datetime
    horizon_end: datetime
    timezone: ZoneInfo
    alternation: Alternation
    commitments: list[Commitment]
    activities: list[ActivityRequest]
    kept: list[Session] = field(default_factory=list)
    """Sessions kept as they are (locked or under way) of activities without journeys (the
    others are commitments)."""
    stays: list[DeclaredStay] = field(default_factory=list)
    preferences: Preferences = field(default_factory=Preferences)
    buffer: timedelta = BUFFER
    class_tolerance: timedelta = timedelta(0)
    """How late the user may arrive at a commitment whose lateness is tolerated
    (``Commitment.late_allowed``) and how early they may leave it: only when that gives a
    better published journey (``planner._Legs._publish``), never in the model."""
    max_journey: timedelta = MAX_JOURNEY
    solver_seconds: float = WORKER_SOLVER_SECONDS
    initial_place: Place | None = None
    """Where the user is now (planned location, else the last planned stop)."""
    reached: Place | None = None
    """The known place the phone last reached, unless a declared change of base came after
    (``worker.jobs._follow_phone_place``): the user is there now, before ``initial_place``."""
    reached_at: datetime | None = None
    """When the phone reached ``reached``: a commitment under way elsewhere then is over
    (``_current``)."""
    position: PhonePosition | None = None
    """Fresh and accurate phone position: the origin of the next journey when away."""
    heading: Heading | None = None
    """The planned location the user is on the way to (``Heading``): its journey
    (``heading_journey``) comes first, the next one leaves once it has arrived."""
    trips: TripConditions = field(default_factory=TripConditions)
    """The conditions of the journeys (``slot.trips``), read by the travel tables."""
    profiles: ProfileReader | None = None
    """The stored travel profiles (``planning.profiles.reader``), read by ``plan`` only."""
    trained_today: bool = False
    """A training is over earlier today (no longer a commitment): no flexible training today."""


@dataclass(frozen=True, slots=True)
class Conflict:
    """One overlap between items the planner never moves (fixed, locked or under way):
    notified, nothing moves; the user arbitrates (``set_lock`` frees a locked item). ``subject``
    is the earlier commitment, or the kept session (``subject_kind`` None)."""

    subject_ref: str
    subject_title: str
    subject_start: datetime
    subject_kind: CommitmentKind | None
    other: Commitment

    def describe(self) -> str:
        what = "session" if self.subject_kind is None else self.subject_kind.value
        return (
            f"{what} '{self.subject_title}' "
            f"({self.subject_start.isoformat(timespec='minutes')}) overlaps "
            f"{self.other.kind.value} '{self.other.title}' "
            f"({self.other.start.isoformat(timespec='minutes')})"
        )


def find_conflicts(
    commitments: list[Commitment], kept: list[Session], now: datetime
) -> list[Conflict]:
    """Every overlap between commitments, and between a kept session and a commitment.
    Detection only: publication is ``planning.service``'s job."""
    found: list[Conflict] = []
    items = sorted((c for c in commitments if utc(c.end) > utc(now)), key=lambda c: utc(c.start))
    for i, first in enumerate(items):
        for second in items[i + 1 :]:
            if utc(second.start) >= utc(first.end):
                break
            found.append(Conflict(first.ref, first.title, first.start, first.kind, second))
    for block in kept:
        if block.ref is None or utc(block.end) <= utc(now):
            continue
        for commitment in items:
            if block.interval.overlaps(Interval(commitment.start, commitment.end)):
                found.append(Conflict(block.ref, block.title, block.start, None, commitment))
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
    unplaced_activities: list[str] = field(default_factory=list)
    travel: list[TravelBlock] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    deadline_capacity: dict[str, dict[str, Any]] = field(default_factory=dict)
    study_capacity: dict[str, int] = field(default_factory=dict)
    no_journey: dict[str, str] = field(default_factory=dict)
    unplanned_minutes: dict[str, int] = field(default_factory=dict)
    deadline_misses: list[str] = field(default_factory=list)
    conflicts: list[Conflict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    """Missing information to ask the user; only the affected items and periods wait."""
    question_due: dict[str, datetime] = field(default_factory=dict)
    question_subject: dict[str, dict[str, Any]] = field(default_factory=dict)
    """What a question about the sources is about (``notification.subject``, issue #36); the
    planner's own questions have none."""
    measures: dict[str, Any] = field(default_factory=dict)
    """``PlanResult.measures``, kept when the solver found nothing too."""


def free_minutes(
    availability: Sequence[Interval],
    busy: list[Interval],
    until: datetime,
    since: datetime | None = None,
) -> int:
    """Minutes of ``availability`` before ``until`` not taken by busy time (an upper bound
    shared by every activity allowed there: the diagnosis of a missed deadline)."""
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
    """Where and when the user must be, with the tolerance of a commitment whose lateness is
    tolerated (never down to nothing: the attended part stays longer than nothing)."""
    start, end = commitment.start, commitment.end
    allowed = commitment.late_allowed and end - start > 2 * tolerance
    return LocatedEvent(
        start,
        end,
        commitment.place,
        commitment.ref,
        commitment.title,
        tolerance if allowed else timedelta(0),
        commitment.travel_to,
        commitment.travel_back,
        commitment.depart_from,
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
    """Periods before a commitment whose origin is unknown: nothing is planned."""
    unknown_base: list[Interval] = field(default_factory=list)
    """When the base in force is unknown, each asked (``_unknown_bases``): uncertain periods,
    two planned locations at once. A training at the residence happens at the base in force (a
    planned location included), so it is not placed then; during an outing it stays possible (the
    journeys home and back are then planned). The user's place is unknown at the end of each
    (``_validate``)."""
    starts: list[DeclaredStay] = field(default_factory=list)
    """Planned locations the user is at when they end (``_at_end``), between two parts of the
    chain: where the chain starts again (``route_outings``; the circuit takes those of the chain
    on time)."""
    later: dict[datetime, datetime] = field(default_factory=dict)
    """Changes of base (UTC instant) the user cannot make on time on the fixed chain, and when
    they are made instead (``_defer``): the whole calculation plans with them so made
    (``joined``), the publication never again."""
    unreachable: list[str] = field(default_factory=list)
    """The planned locations (refs) the user is never at: within an event elsewhere, or left
    for the base in force when the way there arrives once they are over (``_late``); reported
    with those the changes made later leave with no time (``planner.plan``)."""


def activity_event(
    data: PlanningInput, request: ActivityRequest, ref: str, start: datetime, duration: timedelta
) -> LocatedEvent | None:
    """The located event of a session ``ref`` of the activity placed at ``start`` (None: no
    journey)."""
    place = _activity_place(data, request, start)
    if place is None:
        return None
    return LocatedEvent(
        start,
        start + duration,
        place,
        ref,
        request.title,
        travel_to=request.travel_to,
        travel_back=request.travel_back,
        depart_from=request.depart_from,
    )


def _base(data: PlanningInput, at: datetime) -> Place | None:
    return base_at(at, data.stays, data.alternation)


def _origin(data: PlanningInput, start: datetime, after: datetime | None) -> Place | None:
    """Where a chain whose first event starts at ``start`` leaves from, the user free from
    ``after``: the base just before it (an event at the very start of a planned location is
    reached from where the user was), or the base when the part before ends if it only ends
    then or later (its stop is that base: ``leaving``, ``_late``)."""
    free = start - MINUTE if after is None or utc(after) < utc(start) else after
    return base_at(free, data.stays, data.alternation)


def _last_change(data: PlanningInput, at: datetime) -> datetime:
    """The latest change of base up to ``at`` (``last_change``) that moves the base, the one
    notion of the chain and the model: a change that leaves the user in the same place (a
    planned location at the residence, two in a row at one place) is none, with no journey and
    nothing waiting for it. Before now: as declared."""
    moment = last_change(at, data.stays, data.alternation)
    while utc(moment) > utc(data.now) and _base(data, moment - MINUTE) == _base(data, moment):
        moment = last_change(moment - MINUTE, data.stays, data.alternation)
    return moment


def _until(data: PlanningInput) -> datetime:
    """The end of the calculation: the horizon, or later the end of a commitment begun before
    it or the deadline of an activity (a session may lie after the horizon)."""
    ends = [c.end for c in _current(data)] + [r.latest_end for r in data.activities]
    return max([data.horizon_end, *(e for e in ends if e is not None)], key=utc)


def _per_input[T](compute: Callable[[PlanningInput], T]) -> Callable[[PlanningInput], T]:
    """``compute`` read once per calculation input: the changes of base are asked at every
    start of every activity (``_back_to``, for the model). ``data`` is immutable (a new one
    for other changes, ``joined``): the value of the last one is kept, by identity."""
    last: list[tuple[PlanningInput, T]] = []

    @functools.wraps(compute)
    def read(data: PlanningInput) -> T:
        held = last[0] if last else None
        if held is not None and held[0] is data:
            return held[1]
        value = compute(data)
        last[:] = [(data, value)]
        return value

    return read


@_per_input
def _switches(data: PlanningInput) -> dict[datetime, date]:
    """The residence changes of the calculation by UTC instant, with their change day, from
    the day before now: the change in force at now may be yesterday's (``_last_change``, its
    anchor ``_change_anchor``)."""
    changes = data.alternation.changes(data.now - timedelta(days=1), _until(data))
    return {utc(moment): day for day, moment in changes}


@_per_input
def _changes(data: PlanningInput) -> tuple[datetime, ...]:
    """Every change of base after now in the calculation (``_until``), in order
    (``_last_change``): the planned locations that begin or end and the residence changes
    (``_switches``)."""
    found = {utc(m): m for s in data.stays for m in (s.start, s.end)}
    for instant in _switches(data):
        found.setdefault(instant, instant.astimezone(data.timezone))
    now, end = utc(data.now), utc(_until(data))
    return tuple(
        m
        for instant, m in sorted(found.items())
        if now < instant < end and _base(data, m - MINUTE) != _base(data, m)
    )


def _since(
    data: PlanningInput, start: datetime, after: datetime | None, legs: Legs
) -> datetime | None:
    """When a journey from the declared base before ``start`` (``_origin``), or from its own
    departure place, may leave, the user being free from ``after``: once at that base. A change
    of base later than ``after`` and than now is none of the chain's stops: its own journey
    takes the user there (``_base_changes``), and the journey leaves once that one has arrived
    (by the change itself for a planned location that begins, ``_move``)."""
    moment = _last_change(data, start - MINUTE)
    if utc(moment) <= utc(data.now) or (after is not None and utc(moment) <= utc(after)):
        return after
    return _arrival(moment, _move(data, moment, legs))


def _arrival(moment: datetime, move: TravelPlan) -> datetime:
    """When the user is at the new base of the change at ``moment`` (``_move``)."""
    return max([moment, *(b.end for b in move.blocks)], key=utc)


def _changed(data: PlanningInput, after: datetime, before: datetime) -> bool:
    return utc(_last_change(data, before)) > utc(after)


type _Ended = tuple[LocatedEvent, TravelBlock | None, datetime]
"""How a part of the chain ended: its last event, its way back and when it is over (the end of
its span: ``route_outings``, ``planner._Network._back``)."""


def _at_end(data: PlanningInput, stay: DeclaredStay, ended: _Ended | None) -> bool:
    """Whether the user is at planned location ``stay`` when it ends, the part of the chain
    before having ended as ``ended`` (None: no part before, the declared bases): there strictly
    before that end (on site at the event's official end, at their base after an event they go
    back from by their own means, or arrived), or elsewhere with the part over before the base
    became that place (that change of base takes them there, the part covering it otherwise;
    the start of a planned location in a row at the same place is none: ``_last_change``). A
    way back not routed leaves the place unknown."""
    if ended is None:
        return True
    last, back, over = ended
    when = last.end if back is None else back.end
    routed = back is not None and back.status is TravelStatus.ROUTED
    if back is None:
        where = last.place if last.travel_back else _base(data, when)
    else:
        where = back.destination if routed else None
    return utc(when) < utc(stay.end) and (
        where == stay.place
        or (where is not None and utc(over) < utc(_last_change(data, stay.start)))
    )


def _leaves_from(
    data: PlanningInput,
    event: LocatedEvent,
    ended: _Ended | None,
    stays: list[DeclaredStay],
    legs: Legs,
) -> DeclaredStay | None:
    """The planned location among ``stays`` the part of the chain whose first event is
    ``event`` leaves from, after its end: the user is there then (``_at_end``, ``ended``),
    that end is the last change of base before (no planned location begins then:
    ``_change_anchor``), later than now, the event is that day and, by the rule of the way
    back (``_back_to``, from its end), the user cannot stay at the base at least ``HOME_STAY``
    between its return and their departure for the event. The journey to the event replaces
    its return; the user stays there until it leaves."""
    tz = data.timezone
    start = event.start
    moment = _last_change(data, start - MINUTE)
    if utc(moment) <= utc(data.now) or utc(start) >= utc(
        end_of_day(moment.astimezone(tz).date(), tz)
    ):
        return None
    change = _change_anchor(data, moment)
    stay = next(
        (
            s
            for s in stays
            if utc(s.end) == utc(moment)
            and change == f"stay-out:{s.ref}"
            and _base(data, moment - MINUTE) == s.place
            and _base(data, moment) not in (None, s.place)
            and _at_end(data, s, ended)
        ),
        None,
    )
    if stay is None or _taken(data, moment):  # left by other means: no journey to replace
        return None
    end = LocatedEvent(moment - MINUTE, moment, stay.place)
    return stay if _back_to(data, end, event, legs)[0] is None else None


def _late(data: PlanningInput, place: Place | None, arrival: datetime) -> datetime | None:
    """When the user, at ``place`` from ``arrival`` before it is their base (the rule of the
    way back chose a base in force from a later change, ``_back_to``), is there as at their
    base: that change, one of the chain's stops. None: it is their base then (or no place)."""
    if place is None or _base(data, arrival) == place:
        return None
    return next(
        (m for m in _changes(data) if utc(m) > utc(arrival) and _base(data, m) == place), None
    )


def evening(end: datetime, tz: tzinfo) -> date:
    """The day whose evening an event ending at ``end`` belongs to: that of its last minute (an
    end at midnight is the evening before)."""
    return (end - MINUTE).astimezone(tz).date()


def home_tonight(data: PlanningInput, end: datetime) -> bool:
    """Whether the user goes back to their base after an event ending at ``end`` when nothing
    follows it that evening (decision of the user of 06/12, replacing « no return is invented
    between two days » of 29/11: back to the base every evening; sleeping elsewhere is a
    planned location). Yes unless a planned location beginning later that evening is joined
    instead (``leaving``, ``stay-in:``); one covering ``end`` is that base. Shared by the chain
    (``leaving``) and the model (``Chain.home_tonight``)."""
    tz = data.timezone
    day_end = end_of_day(evening(end, tz), tz)
    return any(utc(s.start) <= utc(end) < utc(s.end) for s in data.stays) or not any(
        utc(end) < utc(s.start) < utc(day_end) for s in data.stays
    )


type Exit = tuple[Place | None, datetime | None, str]
"""Where the user goes after the last event of a part of the chain, by when, and the anchor of
that journey (``leaving``)."""


def leaving(
    data: PlanningInput,
    last: LocatedEvent,
    following: LocatedEvent | None,
    legs: Legs,
    ending: DeclaredStay | None = None,
) -> Exit | None:
    """Where the user goes after ``last``, by when, and the anchor of that journey, the next
    event being ``following`` (None: end of the chain; ``ending``: the chain stops before the
    end of that planned location with an event later that day, the way back to it then is
    anchored to it, ``back:``, the evening return of the day being ``home:``). ``(None, by,
    "")``: nowhere, the next journey leaves from the declared base after ``by``: the base
    changed between two days (``by`` None), or the user goes back from ``last`` by their own
    means or is taken to the next base with no journey (``_taken``; ``by``: its end, whatever
    else). None: the chain goes on directly to ``following``.

    The rule of the way back (decision of the user, 07/12) decides every return, by one call
    of ``_back_to``: back to where the user must be, the planned location in force, else the
    residence, when they can stay there at least ``HOME_STAY`` before their next departure,
    else directly to the next place. A planned location beginning after ``last`` is reached by
    its start (``stay-in:``, ``by`` its start: a late arrival is reported), or taken there
    with no journey. A change of base during ``last`` is joined after it (its anchor); a
    planned location that begins then is never passed. Otherwise the return is anchored to
    ``last`` (``home:<ref>``); after the evening's last event (``home_tonight``) to its day
    (``home:<day>``) and always made, to a base in force before ``following``: the last one
    is kept even with no transport to it (``always``: a ``no_return``), never passed for one
    in force only after ``following`` (issue #21)."""
    tz = data.timezone
    end = last.end
    if not last.travel_back or _taken_back(data, last):
        return None, end, ""
    after = _base(data, end)
    moment = _last_change(data, end)
    changed = after is not None and after != _base(data, last.start)
    start = None if following is None else following.start
    night = start is None or utc(start) >= utc(end_of_day(evening(end, tz), tz))
    tonight = night and home_tonight(data, end)
    # The base changed during ``last`` to a planned location that begins: joined after it.
    stay_in = changed and _change_anchor(data, moment).startswith("stay-in:")
    joined = night or stay_in
    # The search stops at ``following``, save for that planned location within the day:
    # joined whatever follows.
    until = None if stay_in and not night else following
    back, since = _back_to(data, last, until, legs, always=night)
    if joins(data, end, since):
        if back is not None:
            return back, since, _change_anchor(data, since)
        if not tonight:  # taken there with no journey, wherever the user is
            return None, end, ""
    if back is None and not joined:
        return None
    back = back or after
    if back is None:  # the base unknown (asked): no return
        changes = start is not None and _changed(data, end, start - MINUTE)
        return (None, None, "") if night and changes else None
    if changed:
        return back, None, _change_anchor(data, moment)
    if tonight:
        day = evening(end, tz).isoformat()
        return back, None, f"home:{day}" if ending is None else f"back:{ending.ref}"
    return back, None, f"home:{last.ref}"


def _back_to(
    data: PlanningInput,
    last: LocatedEvent,
    following: LocatedEvent | None,
    legs: Legs,
    *,
    always: bool = False,
) -> tuple[Place | None, datetime]:
    """The rule of the way back (decision of the user, 07/12), the one decision of every
    return, for the chain and the model: once ``last`` is over the user goes back to where they
    must be, the first base in force from its end (``_base``: the planned location in force,
    else the residence) where they already are, or arrive before it changes and can stay at
    least ``HOME_STAY`` before their next departure (``_fits``): the journey of the next change
    of base (``_change_departure``) or, after the last change before ``following``, their
    departure for it (``_departure``); with no ``following``, or ``always`` (the night:
    ``leaving``), the base after the last change (before ``following``) whatever the stay.
    Followed by nothing, the base in force that evening (the residence, or a planned location
    in force) is never passed for one in force only after that evening, even with no transport
    to it: its way back is reported (decision of the user of 22/12, issue #21); a planned
    location that begins later keeps its rules. A
    residence the user cannot stay at long enough is passed: directly to the next base, or to
    ``following`` when none is left (None); a planned location is never passed, the user is
    there before it ends (its end is the next stop: ``_leaves_from``, ``_made_later``) or goes
    there once it begins (``stay-in:``; taken there, with no journey: no stop), the base before
    it following the rule; one they would reach once over is. Also gives when that base is in force
    (its change, or the end of ``last``: the period of the base, ``_Network.returns``). None:
    a base unknown."""
    end = last.end
    midnight = end_of_day(evening(end, data.timezone), data.timezone)
    until = None if following is None else following.start
    changes = [
        m for m in _changes(data) if utc(end) < utc(m) and (until is None or utc(m) < utc(until))
    ]
    for since, change in itertools.zip_longest([end, *changes], changes):
        base = _base(data, since)
        if base is None:
            return None, since
        if base == last.place:  # already there: no journey to save, the user stays
            return base, since
        if since is not end and _change_anchor(data, since).startswith("stay-in:"):
            # A planned location that begins is never passed; one the user is taken to is
            # reached with no journey from wherever they are, the end of one left by other
            # means only from there (the bases before passed: the user is still at ``last``).
            return (None, since) if _taken(data, since, last.place) else (base, since)
        arrival = _arrival_at(data, last, base, legs)
        if (
            following is None
            and arrival is None
            and change is not None
            and utc(since) < utc(midnight) <= utc(change)
            and not _change_anchor(data, change).startswith("stay-in:")
        ):
            # Followed by nothing, the base of that evening is never passed for one in force
            # only after it, save a planned location that begins (joined as before): without
            # transport, its way back is reported (decision of the user of 22/12, #21).
            return base, since
        if change is None:
            if following is None or always or _fits(arrival, _departure(data, following, legs)):
                return base, since
            return None, since
        if (
            arrival is not None
            and utc(arrival) < utc(change)
            and (
                # A planned location before its end: its end is the next stop (``_leaves_from``).
                any(utc(s.start) <= utc(since) < utc(s.end) for s in data.stays)
                or _fits(arrival, _change_departure(data, change, legs))
            )
        ):
            return base, since
    return None, end  # never reached: the last base is decided above


def joins(data: PlanningInput, end: datetime, since: datetime) -> bool:
    """Whether the base ``_back_to`` chose after an event ending at ``end``, in force from
    ``since``, is a planned location beginning after it: reached by its start (``leaving``,
    ``planner._Network.pause``), a late arrival reported."""
    return utc(since) != utc(end) and _change_anchor(data, since).startswith("stay-in:")


def _arrival_at(
    data: PlanningInput, last: LocatedEvent, base: Place | None, legs: Legs
) -> datetime | None:
    """When the user is at ``base`` once ``last`` is over: its end when held there, else the
    earliest arrival, on time (``on_time``: as the model has it, the tolerance of the
    publication aside). None: no such journey (``base`` unknown) or impossible."""
    if base is None or last.place is None:
        return None
    if last.place == base:
        return last.end
    (back,) = legs([last], end_place=base, on_time=True).blocks
    return back.end if back.status is TravelStatus.ROUTED else None


def _departure(data: PlanningInput, event: LocatedEvent, legs: Legs) -> datetime | None:
    """When the user leaves where they are for ``event``: the latest journey arriving on time
    (``on_time``) from its departure place (the user must be there then; counter review of
    07/12, M3), else from the base in force just before it; its start when they take no
    journey (reached by their own means, or held where they leave from). None: the base
    unknown or no journey."""
    if not event.travel_to:
        return event.start
    origin = event.depart_from or _base(data, event.start - MINUTE)
    if event.place == origin:
        return event.start
    if origin is None or event.place is None:
        return None
    (out,) = legs([event], start_place=origin, on_time=True).blocks
    return out.start if out.status is TravelStatus.ROUTED else None


def _change_departure(data: PlanningInput, moment: datetime, legs: Legs) -> datetime | None:
    """When the user leaves for the change of base at ``moment``: the journey to a planned
    location that begins then (``_move``), else that moment (the end of a planned location, a
    residence change, or no journey: ``_taken``). None: that journey is impossible."""
    if _taken(data, moment) or not _change_anchor(data, moment).startswith("stay-in:"):
        return moment
    move = _move(data, moment, legs).blocks
    return move[0].start if move and move[0].status is TravelStatus.ROUTED else None


def _fits(arrival: datetime | None, departure: datetime | None) -> bool:
    """The rule of the way back: whether the user can stay where they must be at least
    ``HOME_STAY`` (1 h 30, value of the user) between ``arrival`` and ``departure`` (None: no
    such journey)."""
    return (
        arrival is not None and departure is not None and utc(departure) - utc(arrival) >= HOME_STAY
    )


def _start(
    data: PlanningInput,
    event: LocatedEvent,
    events: list[LocatedEvent],
    previous: Interval | None,
    legs: Legs,
) -> tuple[Place | None, bool, datetime | None]:
    """Where the part of the chain beginning with ``event`` leaves from (None: unknown), whether
    that is known (False: the user goes there by their own means), and its earliest departure:
    once what comes before is over (the events before it, the part before up to its last stop:
    ``previous``, its span), from its departure place, else from the declared base before it
    (``_origin``), once the user is at that base in both cases (``_since``); the first journey
    of the plan from where the user is now (``first_origin``)."""
    over = [e.end for e in events if utc(e.start) < utc(event.start)]
    after = max(over + ([] if previous is None else [previous.end]), key=utc, default=None)
    if not event.travel_to:
        return None, False, after
    base = event.depart_from or _origin(data, event.start, after)
    if previous is None:
        base, gps = first_origin(data, event.start, base, event.depart_from)
        after = after if gps is None else gps
        arrival = [b.end for b in heading_journey(data, legs).blocks]
        after = max([*arrival, *([] if after is None else [after])], key=utc, default=None)
    return base, True, _since(data, event.start, after, legs)


def first_origin(
    data: PlanningInput, first: datetime, base: Place | None, departure: Place | None = None
) -> tuple[Place | None, datetime | None]:
    """Where the first outing of the plan leaves from, its first event starting at ``first``
    and the declared base being ``base``: where the user is now (the known place the phone
    reached, else the planned location, else the last planned stop; its own ``departure``
    place instead when it has one) unless the base changes before, or the phone position when
    it is fresh, away from there and the departure close; with the earliest departure (now
    for the position and the place reached: the user is there now)."""
    now = utc(data.now)
    if utc(first) <= now or _changed(data, now, first):
        return departure or base, None
    base = departure or data.reached or data.initial_place or base
    if (
        data.heading is None  # on the way: from where it goes (``heading_journey``)
        and data.position is not None
        and utc(first) - now <= DEPARTURE_LOOKAHEAD
        and (base is None or not is_at(data.position, base.coordinates))
    ):
        return position_place(data.position), now
    reached = departure is None and base is not None and base == data.reached
    return base, now if reached else None


def position_place(position: PhonePosition) -> Place:
    """The phone position as the origin of a journey (its coordinates stay in Tempo)."""
    return Place("gps", "Position actuelle", position.coordinates)


def heading_journey(data: PlanningInput, legs: Legs) -> TravelPlan:
    """The journey of the planned location the user is on the way to (``data.heading``),
    arriving as early as it can, published as a journey to its place (not a way back: the
    worker follows the ride on board, ``worker.jobs.departure_job``), its arrival standing for
    the start. None found: nothing (the user at the place, as before it began)."""
    if data.heading is None:
        return TravelPlan()
    stay, leaves = data.heading.stay, data.heading.leaves
    here = LocatedEvent(leaves - MINUTE, leaves, data.heading.origin)
    found = legs([here], end_place=stay.place, anchor=f"stay-in:{stay.ref}")
    return TravelPlan(
        [
            replace(b, returning=False, event_title=stay.place.name, event_start=b.end)
            for b in found.blocks
            if b.status is TravelStatus.ROUTED
        ],
        warnings=found.warnings,
    )


def under_way(origin: str | None, anchor: str | None) -> bool:
    """A published journey (its origin and anchor) is the one the user is on
    (``heading_journey``): from the phone position, or the next stop of the vehicle, to the
    planned location it heads for."""
    return origin == "gps" and (anchor or "").startswith("stay-in:")


type _Parts = list[tuple[Interval, LocatedEvent, tuple[LocatedEvent, TravelBlock | None]]]
"""The parts of the chain (``route_outings``): span, first event, last event and way back."""


def route_outings(
    events: list[LocatedEvent],
    data: PlanningInput,
    *,
    avoid: tuple[Interval, ...] = (),
    legs: Legs,
    starts: list[DeclaredStay] | None = None,
) -> Outings:
    """Route the chronological chain of located events.

    Once a place is over, the user goes back to where they must be by the rule of the way back
    (``leaving``, ``_back_to``): the base in force when they can stay there at least
    ``HOME_STAY`` before their next departure, else directly on, through a planned location
    that begins in between. After the evening's last event the user goes back to the
    base (``home_tonight``, ``home:``), or to the planned location for the night beginning
    later that evening by the same rule; the next journey then leaves from there once the user
    is there (``_since``). A change of base during an event (residence change after the last
    class) is joined right after it. Changes of base outside the chain have their own journeys
    (``_base_changes``). Each part of the chain leaves once the one before is over, its way
    back arrived (``_start``).

    A planned location the user is at when it ends (``_at_end``: the part of the chain before
    ended there, strictly before, or before it began) is where the chain starts again
    (``Outings.starts``): the next part leaves from there after its end when its first event
    is that day with no other change of base since and the user cannot stay at the base long
    enough in between (``_leaves_from``), the journey replacing its return. Otherwise the chain
    goes on from where it is, never through the planned location after its end. ``starts``:
    those of the plan's circuit (publication), the chain stopping before each; None: found
    here, with the changes of base the user cannot make on time (``Outings.later``), never
    sought again at the publication.

    Each journey is anchored to what it serves (``TravelBlock.anchor``): the event it reaches,
    else the planned location it reaches, leaves or goes back to before its end (``back:``),
    the residence change of its change day, the return to the base after an event within the
    day (``home:<ref>``) or the evening return of the day (``home:<day>``).

    A planned location the user is never at (``Outings.unreachable``): within an event
    elsewhere, or begun during a part of the chain whose way back to it arrives once it is
    over (``_late``)."""
    tz = data.timezone
    out = Outings()
    # Each part of the chain: its span (from its first journey, or just before its first event
    # where ``_origin`` places the user, to its last stop), its first event, its last event and
    # way back (``_at_end``).
    parts: _Parts = []
    route = functools.partial(_route, data, out, parts, legs, avoid)
    heading = heading_journey(data, legs)
    out.travel += heading.blocks
    out.warnings += heading.warnings

    chain: list[LocatedEvent] = []
    departure: tuple[Place | None, bool, datetime | None] = (None, True, None)
    ordered = sorted(events, key=lambda e: utc(e.start))
    for index, event in enumerate(ordered):
        # Reached by the user's own means, or from its departure place: the chain breaks.
        own = not event.travel_to or event.depart_from is not None
        if chain:
            last = _last(chain)
            # A planned location of ``starts`` ending in between: the chain stops before it.
            ending = next(
                (s for s in starts or () if utc(last.end) <= utc(s.end) <= utc(event.start)),
                None,
            )
            # Two commitments at once (a conflict, ``find_conflicts``): no stop between them,
            # whatever the way to the second (the user is at the first).
            overlap = utc(event.start) < utc(last.end)
            # Without ``event`` the way back still never passes ``ending``: in force before
            # it, never passed once the user can be there before its end, the only case it
            # is one of ``starts`` (``_at_end``).
            following = None if ending else event
            night = utc(event.start) >= utc(end_of_day(evening(last.end, tz), tz))
            back_to = None if night else ending  # the evening return stays ``home:``
            stop = None if overlap else leaving(data, last, following, legs, back_to)
            moment = _last_change(data, last.end)
            if (
                stop is None
                and not overlap
                and starts is None
                and _base(data, last.end) not in (None, _base(data, last.start))
                and _declared(data, moment)
            ):  # changed during ``last``, no time at the new base: made after the next event
                _defer(out, _changes(data), moment, event.end)
            if overlap or (stop is None and ending is None and not own):
                chain.append(event)
                continue
            route(chain, departure, stop)
            chain = []
        # A new part: from a planned location the user is at when it ends (once each, by the
        # first event after its end; the circuit's ``starts``: ``_Network.leave``), else as
        # ``_start`` says.
        previous = None if starts is not None or not parts else (*parts[-1][2], parts[-1][0].end)
        unused = [
            s
            for s in (data.stays if starts is None else starts)
            if s not in out.starts and (index == 0 or utc(ordered[index - 1].start) < utc(s.end))
        ]
        stay = _leaves_from(data, event, previous, unused, legs)
        if stay is not None:  # the chain starts at its end, from there
            chain.append(LocatedEvent(stay.end - MINUTE, stay.end, stay.place))
            out.starts.append(stay)
            departure = (stay.place, True, None)
        if own and chain:  # the end of a planned location left by the user's own means: no return
            route(chain, departure, None)
            chain = []
        if not chain:
            departure = _start(data, event, events, parts[-1][0] if parts else None, legs)
        chain.append(event)
    if chain:
        last = _last(chain)
        route(chain, departure, leaving(data, last, None, legs))
    _base_changes(data, parts, out, legs, defer=starts is None)
    last_end = max([data.now, *(e.end for e in events)], key=utc)
    _unknown_bases(data, out, last_end)
    out.unreachable += _within(data, events)
    return out


def _route(
    data: PlanningInput,
    out: Outings,
    parts: _Parts,
    legs: Legs,
    avoid: tuple[Interval, ...],
    outing: list[LocatedEvent],
    departure: tuple[Place | None, bool, datetime | None],
    stop: Exit | None,
) -> None:
    """Route one part of the chain (``route_outings``): ``outing`` from ``departure``
    (``_start``: its base, whether it is known, its earliest departure) to ``stop``
    (``leaving``); its journeys, issues and span go to ``out`` and ``parts``."""
    first, last = outing[0], _last(outing)
    start_base, start_known, depart_after = departure
    if start_known and start_base is None:
        _origin_unknown(data, out, first.start)
    # Already under way: the departure check (worker) handles the current trip.
    start_place = None if utc(first.start) <= utc(data.now) or not start_known else start_base
    _no_journey(data, out, outing, start_place)
    end_place, return_by, anchor = (None, None, "") if stop is None else stop
    plan = legs(
        outing,
        start_place=start_place,
        end_place=end_place,
        return_by=return_by,
        avoid=avoid,
        earliest_departure=depart_after,
        anchor=anchor,
    )
    back = next((b for b in plan.blocks if b.returning), None)
    arrived = last.end if back is None else back.end
    routed = back is None or back.status is TravelStatus.ROUTED
    late = _late(data, end_place, arrived) if return_by is None and routed else None
    passed = _base(data, last.end)
    if return_by is None and end_place is not None and passed not in (None, end_place):
        out.unreachable += [  # the base at its end passed (``_back_to``): never there
            s.ref
            for s in data.stays
            if s.place == passed
            and utc(first.start) <= utc(s.start) <= utc(last.end) < utc(s.end)
            and not any(e.place == s.place and _overlaps(e, s) for e in outing)
        ]
    out.travel += plan.blocks
    out.issues += plan.issues
    out.warnings += [w for w in plan.warnings if w not in out.warnings]
    span = Interval(  # up to that change of base too: one of the chain's stops (``_late``)
        min([first.start - MINUTE, *(b.start for b in plan.blocks)], key=utc),
        max([late or return_by or last.end, *(b.end for b in plan.blocks)], key=utc),
    )
    parts.append((span, first, (last, back)))


def _origin_unknown(data: PlanningInput, out: Outings, start: datetime) -> None:
    """A part of the chain beginning at ``start`` leaves from an unknown place: reported,
    asked, and the time before it uncertain (nothing planned)."""
    local = start.astimezone(data.timezone)
    text = f"Lieu de départ inconnu le {local:%d/%m} à {local:%H:%M}"
    out.issues.append(Issue("origin_unknown", start.isoformat(timespec="minutes"), text))
    _ask(
        out,
        f"D'où partez-vous / où rentrez-vous le {local.strftime('%d/%m')} vers "
        f"{local.strftime('%H:%M')} ? (lieu prévu inconnu ou ambigu)",
        start,
    )
    out.uncertain.append(Interval(start - data.max_journey - data.buffer, start))


def _no_journey(
    data: PlanningInput, out: Outings, outing: list[LocatedEvent], start_place: Place | None
) -> None:
    """Why each upcoming event of ``outing`` reached with a journey has none
    (``Outings.no_journey``): no known place before it, or already there."""
    before = start_place
    for event in outing:
        own = not event.travel_to  # its own data says why (``views.no_journey``)
        if (
            event.ref
            and utc(event.start) > utc(data.now)
            and not own
            and before in (None, event.place)
        ):
            out.no_journey[event.ref] = (
                "point de départ inconnu"
                if before is None
                else f"déjà sur place : {before.name}, lieu de la présence précédente"
            )
        before = event.place


def _within(data: PlanningInput, events: list[LocatedEvent]) -> list[str]:
    """The planned locations (refs) wholly within an event elsewhere: the user is never there
    (``Outings.unreachable``)."""
    return [
        s.ref
        for s in data.stays
        if utc(s.end) > utc(data.now)
        and any(
            e.place not in (None, s.place)
            and utc(e.start) <= utc(s.start) < utc(s.end) <= utc(e.end)
            for e in events
        )
    ]


def _overlaps(event: LocatedEvent, stay: DeclaredStay) -> bool:
    return utc(event.start) < utc(stay.end) and utc(stay.start) < utc(event.end)


def _ask(out: Outings, question: str, when: datetime) -> None:
    """Ask ``question`` once, its answer needed by ``when``."""
    if question not in out.questions:
        out.questions.append(question)
        out.question_due[question] = when


def _last(events: list[LocatedEvent]) -> LocatedEvent:
    """The event a part of the chain ends with: the one ending last; at the same end (commitments
    at once), one the user does not go back from by their own means (``validate_journeys``)."""
    return max(events, key=lambda e: (utc(e.end), e.travel_back))


def _unknown_bases(data: PlanningInput, out: Outings, last: datetime) -> None:
    """When the base in force is unknown (``Outings.unknown_base``): the uncertain periods
    (``route_outings``) and, from now on, those with no base (``base_at``): two planned
    locations at once at different places. Each is asked up to the horizon or the end of the
    last event (``last``); after it nothing happens."""
    tz = data.timezone
    instants = [data.now, *_changes(data), _until(data)]
    unknown = [Interval(a, b) for a, b in itertools.pairwise(instants) if _base(data, a) is None]
    out.unknown_base += out.uncertain + unknown
    bound = max(data.horizon_end, last, key=utc)

    def asked(start: datetime, end: datetime) -> bool:
        return utc(start) < min(utc(end), utc(bound)) and any(
            utc(u.start) < utc(end) and utc(start) < utc(u.end) for u in unknown
        )

    for a, b in itertools.combinations(data.stays, 2):
        start, end = max(a.start, b.start, key=utc), min(a.end, b.end, key=utc)
        if asked(start, end):
            since, until = start.astimezone(tz), end.astimezone(tz)
            _ask(
                out,
                f"Les lieux prévus {a.place.name} et {b.place.name} se chevauchent du "
                f"{since:%d/%m %H:%M} au {until:%d/%m %H:%M} : où serez-vous ?",
                start,
            )


def _base_changes(
    data: PlanningInput, parts: _Parts, out: Outings, legs: Legs, *, defer: bool
) -> None:
    """Journeys of a change of base outside the chain, from the declared base, one per change
    (``_changes``, ``_move``) up to the horizon or the end of the chain, the user free once the
    part of the chain before it is over. A change the chain is under way at (``_covered``) is
    already one of its stops, joined after the part's last event; a part leaving the new base
    after it leaves once its journey has arrived (``_since``). A change whose next part has to
    leave before the user is at the new base (``_joined_after``) is joined after the first event
    of that part: with ``defer`` (the fixed chain) it is made later (``_made_later``), at the
    publication it has no journey, the chain going on as on the fixed chain (an activity reached
    by the user's own means may cut it there). The end of a planned location the user is at then
    (``_at_end``), its return routed, is where the chain starts again."""
    changes = _changes(data)
    if defer:
        _made_later(data, parts, changes, out, legs)
    until = max([data.horizon_end, *(span.end for span, _, _ in parts)], key=utc)
    for moment in changes:
        if utc(moment) in out.later or utc(moment) >= utc(until) or _covered(data, parts, moment):
            continue
        free = max(
            (s.end for s, _, _ in parts if utc(s.start) < utc(moment)), key=utc, default=None
        )
        plan = _move(data, moment, legs, _since(data, moment, free, legs))
        if not plan.blocks or _joined_after(data, parts, moment, plan, legs) is not None:
            continue
        out.travel += plan.blocks
        out.issues += plan.issues
        out.warnings += [w for w in plan.warnings if w not in out.warnings]
        ended = next(
            ((*e, span.end) for span, _, e in reversed(parts) if utc(span.end) < utc(moment)), None
        )
        move = plan.blocks[-1]
        stay = next(
            (
                s
                for s in data.stays
                if utc(s.end) == utc(moment) and move.anchor == f"stay-out:{s.ref}"
            ),
            None,
        )
        if (
            stay is not None
            and stay.place == move.origin
            and move.status is TravelStatus.ROUTED
            and _at_end(data, stay, ended)
        ):
            out.starts.append(stay)


def _covered(data: PlanningInput, parts: _Parts, moment: datetime) -> bool:
    """Whether a part of the chain is under way at ``moment``: begun strictly before (from its
    first journey, or just before its first event) and not over, the change at ``moment`` one
    of its stops. Not when it takes the user away from the part's last event with no journey
    (``_taken_back``): they are where it takes them (``_taken_to``), its own journey leaving
    from there once the part is over (``_move``; review of the point 4, M-A)."""
    return any(
        utc(span.start) < utc(moment) <= utc(span.end)
        and not (_taken_back(data, last) and utc(_last_change(data, last.end)) == utc(moment))
        for span, _, (last, _) in parts
    )


def _joined_after(
    data: PlanningInput,
    parts: _Parts,
    moment: datetime,
    move: TravelPlan,
    legs: Legs,
    stay: timedelta = timedelta(0),
) -> LocatedEvent | None:
    """The first event of the next part when the user has to leave for it before they have
    been ``stay`` at the new base of the change at ``moment`` (its own journey ``move``,
    ``_early``): the change is joined after that event (decision 1 of the review of 3f649b6;
    with ``HOME_STAY``, the rule of the way back: ``_made_later``). None: the change is made
    on time."""
    event = next((e for _, e, _ in parts if utc(moment) < utc(e.start)), None)
    if event is None or not _early(data, event, _arrival(moment, move) + stay, legs):
        return None
    return event


def _early(data: PlanningInput, event: LocatedEvent, ready: datetime, legs: Legs) -> bool:
    """Whether the user has to leave for ``event`` (``_departure``) before ``ready``; not
    when that departure is unknown (the base unknown, or no journey: reported)."""
    leaves = _departure(data, event, legs)
    return leaves is not None and utc(leaves) < utc(ready)


def _made_later(
    data: PlanningInput, parts: _Parts, changes: Sequence[datetime], out: Outings, legs: Legs
) -> None:
    """The changes of base the user does not make on the fixed chain, made later (``_defer``;
    the whole calculation plans with them so made: ``joined``), by the rule of the way back at
    the end of a planned location: a base the user cannot stay at least ``HOME_STAY`` before
    their next departure is passed (``_stay``).
    After the first event of the next part when its journey leaves before the way back from
    the event the change happens during arrives (``leaving`` decides by the rule), or before
    the user has stayed that long at the new base after the change's own journey
    (``_joined_after``), else with the next change when its journey
    leaves, or the user is taken away with no journey (``_taken``), before then, the chain out
    then or not (from the base before the first to the one after the second). A change with no
    journey is never made later: it only takes the user to the base at its moment, the next
    journey leaving from there (``_since``). One the chain is under way at (``_covered``) or
    another change (``_stay``) asks no stay: only that the user be there before leaving."""
    for (_, _, (last, back)), (_, following, _) in itertools.pairwise(parts):
        moment = _last_change(data, last.end)
        if (
            back is not None
            and _base(data, last.end) not in (None, _base(data, last.start))
            and _declared(data, moment)
            and utc(last.end) <= utc(following.start)
            and _early(data, following, back.end, legs)
        ):  # the journey to ``following`` leaves before the way to the new base arrives
            _defer(out, changes, moment, following.end)
    # A change with no journey (``_taken``) is made at its moment, never later (decision of the
    # counter review of 07/12, M4: it only takes the user to the base); it takes the user away
    # then, a departure for the change before it.
    moves = [(m, plan) for m in changes if (plan := _move(data, m, legs)).blocks or _taken(data, m)]
    for (moment, plan), after in itertools.zip_longest(moves, moves[1:]):
        if utc(moment) in out.later or _taken(data, moment):
            continue
        covered = _covered(data, parts, moment)
        stay = timedelta(0) if covered else _stay(data, moment)
        event = None if covered else _joined_after(data, parts, moment, plan, legs, stay)
        if after is None or _taken(data, after[0]):
            leaves = None if after is None else after[0]
        else:
            first = after[1].blocks[0]
            leaves = first.start if first.status is TravelStatus.ROUTED else None
        if event is not None:
            _defer(out, changes, moment, event.end)
        elif leaves is not None and utc(leaves) < utc(_arrival(moment, plan) + stay):
            _defer(out, changes, moment, after[0])


def _stay(data: PlanningInput, moment: datetime) -> timedelta:
    """How long the user must be able to stay at the new base of the change at ``moment`` for
    it to be made on time: ``HOME_STAY`` at the end of a planned location (one of the stops of
    the rule of the way back), nothing for a residence change or a planned location that
    begins (never passed, ``_back_to``)."""
    return HOME_STAY if _change_anchor(data, moment).startswith("stay-out:") else timedelta(0)


def _declared(data: PlanningInput, moment: datetime) -> bool:
    """Whether the change at ``moment`` is declared, a planned location that begins or ends or
    a residence change: ``joined`` makes it later."""
    instant = utc(moment)
    switches = data.alternation.changes(data.now, _until(data))
    return any(instant in (utc(s.start), utc(s.end)) for s in data.stays) or any(
        utc(m) == instant for _, m in switches
    )


def _defer(out: Outings, changes: Sequence[datetime], moment: datetime, until: datetime) -> None:
    """The change of base at ``moment`` is made at ``until``, or at the next change if that
    comes first (then made together): an event its journey cannot arrive before is reached
    from the base before it, the new base right after it, as for a change during that event
    (§7)."""
    following = next((m for m in changes if utc(m) > utc(moment)), until)
    out.later[utc(moment)] = min(until, following, key=utc)


def joined(data: PlanningInput, later: dict[datetime, datetime]) -> PlanningInput:
    """``data`` with the changes of base of ``later`` made then (``Outings.later``). A planned
    location they leave with no time is planned without (reported: ``unreachable``)."""

    def moved(moment: datetime) -> datetime:
        return later.get(utc(moment), moment)

    stays = [
        replace(stay, start=moved(stay.start), end=moved(stay.end))
        for stay in data.stays
        if utc(moved(stay.start)) < utc(moved(stay.end))
    ]
    alternation = data.alternation
    moments = alternation.changes(data.now, _until(data))
    switches = {**alternation.switches, **{d: moved(m) for d, m in moments}}
    return replace(data, stays=stays, alternation=replace(alternation, switches=switches))


def unreachable(data: PlanningInput, stays: list[DeclaredStay]) -> list[Issue]:
    """The alert of each planned location of ``stays`` the user cannot be at, with its declared
    hours: the plan is partial (``_conclude``)."""
    tz = data.timezone
    return [
        Issue(
            "stay_unreachable",
            f"stay:{stay.ref}",
            f"Lieu prévu {stay.place.name} du {stay.start.astimezone(tz):%d/%m %H:%M} au "
            f"{stay.end.astimezone(tz):%d/%m %H:%M} : l'utilisateur n'y est jamais (engagement "
            "ailleurs pendant, trajet ou autre changement juste avant) ; planifié sans lui, à "
            "revoir avec l'utilisateur",
        )
        for stay in stays
    ]


def _move(
    data: PlanningInput, moment: datetime, legs: Legs, free: datetime | None = None
) -> TravelPlan:
    """The journey of the change of base at ``moment`` from the declared base before it to the
    one after (none when either is unknown: asked elsewhere), anchored to that change
    (``_change_anchor``): arriving by then when a planned location begins, leaving no earlier
    than ``free`` (the user busy until then: impossible if too late), else leaving then. A
    change with no journey (``_taken``) takes the user where it does at its moment
    (``_taken_to``): none when that is the new base, else the journey leaves from there, no
    earlier than then (a late arrival reported)."""
    before, after = _base(data, moment - MINUTE), _base(data, moment)
    if _taken(data, moment):
        before = _taken_to(data, moment)
        free = max(moment, free or moment, key=utc)
    if before is None or after is None or before == after:
        return TravelPlan()
    anchor = _change_anchor(data, moment)
    title = f"Vers {after.name}"
    if anchor.startswith("stay-in:"):
        target = LocatedEvent(moment, moment + MINUTE, after, "", title)
        return legs(
            [target],
            buffer=timedelta(0),
            start_place=before,
            earliest_departure=free,
            anchor=anchor,
        )
    leave = LocatedEvent(moment - MINUTE, moment, before, "", title)
    return legs([leave], end_place=after, anchor=anchor)


def _taken_back(data: PlanningInput, event: LocatedEvent) -> bool:
    """Whether the user is at their base with no journey once ``event`` is over: the last
    change of base during it or at its end has none for them there (``_taken``), even when the
    base ends as it began (a planned location there that ends with it, variants 41351)."""
    moment = _last_change(data, event.end)
    return utc(moment) > utc(event.start) and _taken(data, moment, event.place)


def _taken(data: PlanningInput, moment: datetime, at: Place | None = None) -> bool:
    """Whether the change of base at ``moment`` has no journey for the user at ``at`` (None:
    at the base before it), at the new base from then, as if teleported (decision of the user,
    07/12): a planned location beginning then that they are taken to (``travel_to`` false),
    wherever they were, or one ending then that they leave by other means (``travel_back``
    false), if they are there."""
    return any(
        (utc(s.start) == utc(moment) and not s.travel_to)
        or (utc(s.end) == utc(moment) and not s.travel_back and at in (None, s.place))
        for s in data.stays
    )


def _taken_to(data: PlanningInput, moment: datetime) -> Place | None:
    """Where the change of base with no journey at ``moment`` (``_taken``) takes the user, at
    its moment: the planned location beginning then that they are taken to, else the base the
    end of one left by other means takes them back to, as if none began then (decision 2 of the
    review of the point 4, M-A: only back to the base, a planned location beginning then
    reached from there, ``_move``). None: the base unknown."""
    begun = [s for s in data.stays if utc(s.start) == utc(moment)]
    if any(not s.travel_to for s in begun):
        return _base(data, moment)
    left = [s for s in data.stays if utc(s.start) != utc(moment)]
    return base_at(moment, left, data.alternation)


def _change_anchor(data: PlanningInput, moment: datetime) -> str:
    """Anchor of the journey a change of base at ``moment`` brings: the planned location that
    begins, else the one that ends then, else the residence change of its change day."""
    starting = next((s for s in data.stays if utc(s.start) == utc(moment)), None)
    if starting is not None:
        return f"stay-in:{starting.ref}"
    ending = next((s for s in data.stays if utc(s.end) == utc(moment)), None)
    if ending is not None:
        return f"stay-out:{ending.ref}"
    day = _switches(data).get(utc(moment), moment.astimezone(data.timezone).date())
    return f"switch:{day.isoformat()}"


def _busy(blocks: list[TravelBlock]) -> list[Interval]:
    return [Interval(b.start, b.end) for b in blocks if utc(b.end) > utc(b.start)]


def _current(data: PlanningInput) -> list[Commitment]:
    """The commitments of the horizon not yet over, save those the phone left
    (``_phone_left``)."""
    now = utc(data.now)
    return [
        c
        for c in data.commitments
        if utc(c.end) > now and utc(c.start) < utc(data.horizon_end) and not _phone_left(data, c)
    ]


def _phone_left(data: PlanningInput, commitment: Commitment) -> bool:
    """Whether the phone reached another known place while ``commitment`` was under way
    (decision 1 of the user on issue #21, 19/12): it is over for the planning, which leaves from
    that place (``first_origin``, decision of 09/12). Places that count as one (``same_place``)
    are the same place; a training at the residence is held at the base."""
    reached, since = data.reached, data.reached_at
    place = commitment.place
    if place is None and commitment.at_home:
        place = _base(data, commitment.start)
    return (
        reached is not None
        and since is not None
        and place is not None
        and utc(commitment.start) <= utc(since) < utc(commitment.end)
        and not same_place(reached.coordinates, place.coordinates)
    )


def _events(data: PlanningInput, items: list[Commitment]) -> list[LocatedEvent]:
    """Where the commitments are held (``_presence``); a training without place at the
    residence in force."""
    located: list[LocatedEvent] = []
    for c in items:
        if c.place is not None:
            located.append(_presence(c, data.class_tolerance))
        elif c.at_home:
            where = base_at(c.start, data.stays, data.alternation)
            if where is not None:
                located.append(replace(_presence(c, data.class_tolerance), place=where))
    return located


def _training_days(data: PlanningInput) -> list[Interval]:
    """The local days (of their start, as the solver counts a session's day) of the fixed
    trainings (fixed time, locked or under way: decided by the user) and today when a training
    is already over: a flexible training never goes there (demande du 08/12)."""
    days = {
        c.start.astimezone(data.timezone).date()
        for c in data.commitments
        if c.kind is CommitmentKind.TRAINING
    }
    if data.trained_today:
        days.add(data.now.astimezone(data.timezone).date())
    return [Interval(local_midnight(d, data.timezone), end_of_day(d, data.timezone)) for d in days]


def _demand(data: PlanningInput, request: ActivityRequest, outings: Outings) -> Demand:
    """The activity as the solver places it: what its strict conditions allow less the
    uncertain periods (for a training at the residence, every period whose base is unknown) and,
    for a training, the days of the fixed trainings; never after its deadline."""
    removed = outings.unknown_base if request.at_home else outings.uncertain
    if request.training:
        removed = [*removed, *_training_days(data)]
    minutes = int(request.duration.total_seconds() // 60)
    low, high = request.sessions or (minutes, minutes)
    return Demand(
        request.activity_id,
        request.title,
        minutes,
        low,
        high,
        request.earliest_start,
        request.latest_end,
        allowed=tuple(p for w in request.allowed for p in subtract(w, removed)),
        conditions=request.conditions,
        after=request.after,
        previous=request.previous,
        located=request.located,
        work=request.work,
        training=request.training,
    )


def _conclude(
    data: PlanningInput,
    problem: PlanningProblem,
    result: PlanResult,
    fixed: list[Commitment],
    by_id: dict[str, ActivityRequest],
    final: Outings,
    *,
    conflicts: list[Conflict],
    fixed_travel: list[Interval],
) -> PlanningOutcome:
    """The outcome of a solved plan whose journeys are ``final``: the diagnostics, the
    independent validation of the final plan and the status (``invalid`` on violations: nothing
    is published). An activity of one block not placed is reported unplaced; the work of a
    work category left unplanned and its missed deadlines too. ``fixed_travel``: the journeys
    of the fixed chain, not in the problem's busy time (the capacity of a deadline)."""
    work = {a for a, r in by_id.items() if r.work}
    outcome = PlanningOutcome(
        status=OutcomeStatus.COMPLETE,
        result=result,
        measures=result.measures,
        unplaced_activities=list(result.unplaced),
        travel=final.travel,
        issues=final.issues,
        warnings=final.warnings,
        no_journey=final.no_journey,
        unplanned_minutes={a: m for a, m in result.unplanned_minutes.items() if a in work},
        deadline_misses=[a for a in result.deadline_misses if a in work],
        conflicts=conflicts,
        questions=final.questions,
        question_due=final.question_due,
    )
    for missing in result.unplaced:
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
    _deadline_capacity(data, problem, outcome, fixed_travel)
    _capacity(problem, outcome)
    outcome.violations = _validate(data, problem, result, fixed, final, by_id)
    if outcome.violations:
        outcome.status = OutcomeStatus.INVALID
    elif (
        outcome.unplanned_minutes
        or outcome.deadline_misses
        or outcome.unplaced_activities
        or any(b.status is not TravelStatus.ROUTED for b in final.travel)
        or outcome.issues
        or outcome.questions
    ):
        outcome.status = OutcomeStatus.PARTIAL
    return outcome


def _placed(result: PlanResult) -> list[Session]:
    """The sessions placed at enumerated starts (not kept as they are, not of a family)."""
    return [s for s in result.sessions if s.ref is not None and not s.locked]


def _validate(
    data: PlanningInput,
    problem: PlanningProblem,
    result: PlanResult,
    fixed: list[Commitment],
    final: Outings,
    by_id: dict[str, ActivityRequest],
) -> list[str]:
    held = [_presence(c, data.class_tolerance) for c in fixed]
    # Its attended part: a journey may use the tolerance at either end.
    occupied = [
        Occupied(e.title, Interval(e.start + e.tolerance, e.end - e.tolerance))
        for e in held
        if utc(e.end) > utc(e.start)
    ]
    placed = _placed(result)
    refs = {s.ref for s in placed}
    journeys = [b for b in final.travel if utc(b.end) > utc(b.start)]
    trips = [
        Trip(
            f"{b.origin.name} -> {b.destination.name}",
            Interval(b.start, b.end),
            b.status is TravelStatus.ROUTED,
            next((r for r in b.serves if r in refs), None),
        )
        for b in journeys
    ]
    at_home = frozenset(s.ref for s in placed if s.ref and by_id[s.demand].at_home)
    # The day as the user lives it: every located commitment (official times; a journey may use
    # the tolerance of one whose lateness is tolerated) and every placed located session, and
    # the real journeys.
    located = [e for e in held if e.place is not None]
    sessions = [
        event
        for s in placed
        if (event := activity_event(data, by_id[s.demand], s.ref or "", s.start, s.duration))
        is not None
    ]

    def stop(e: LocatedEvent, label: str) -> Stop:
        assert e.place is not None  # noqa: S101 - located
        # Back by their own means, or the base changed during it with no journey for the user
        # there (``leaving``): at the base from its end.
        back = e.travel_back and not _taken_back(data, e)
        base = None if back else _base(data, e.end)
        return Stop(
            label,
            e.place.id,
            Interval(e.start, e.end),
            e.tolerance,
            travel_to=e.travel_to and e.depart_from != e.place,  # « départ depuis » that place
            travel_back=back,
            base=None if base is None else base.id,
        )

    stops = [stop(e, e.title) for e in located]
    stops += [stop(e, f"{e.title} {e.start.isoformat()}") for e in sessions]
    # A change of base serves no event, and the journey from a departure place follows none:
    # they leave from where the user is said to be (``_base_changes``, ``route_outings``).
    departs = {e.ref: e.depart_from.id for e in located + sessions if e.depart_from}
    legs = [
        Leg(
            f"{t.label} for {t.serves}" if t.serves else t.label,
            b.origin.id,
            b.destination.id,
            Interval(b.start, b.end),
            from_base=not b.serves
            or (not b.returning and departs.get(b.serves[-1]) == b.origin.id),
        )
        for b, t in zip(journeys, trips, strict=True)
        if t.feasible
    ]
    # The user's place is unknown, for a reason the plan reports (a question or an issue), once
    # a base unknown is known again (the user there by whatever way), at a commitment reached
    # from an unknown place, and from an impossible journey (whatever its length: none left,
    # ``planner._Legs.outbound``): from its start, or the start of the event it cannot reach.
    unknown = [u.end for u in final.unknown_base]
    unknown += [
        min(b.start, b.end, key=utc) for b in final.travel if b.status is not TravelStatus.ROUTED
    ]
    # A change of base with no journey (``_taken``): taken to a planned location from wherever
    # the user is, or back to the base from one (``_taken_to``).
    moved: list[tuple[datetime, str | None, str]] = []
    for moment in _changes(data):
        after, left = _taken_to(data, moment), _base(data, moment - MINUTE)
        if after is None or not _taken(data, moment):
            continue
        to = any(utc(s.start) == utc(moment) and not s.travel_to for s in data.stays)
        moved.append((moment, None if to or left is None else left.id, after.id))
    return validate_plan(
        problem,
        result,
        occupied=occupied,
        trips=trips,
        unknown_base=final.unknown_base,
        at_home=at_home,
    ) + validate_journeys(legs, stops, unknown, moved)


def _families(problem: PlanningProblem) -> list[Demand]:
    """The split demands without journeys (daily families of sessions)."""
    return [d for d in problem.demands if not d.block and not d.located]


def _capacity(problem: PlanningProblem, outcome: PlanningOutcome) -> None:
    """Time of the horizon for the split work without journeys, computed, never asked: where
    it may lie (its allowed time), free once commitments, the other sessions and journeys are
    placed, what the plan uses of it, and its weekly average."""
    start, end = problem.horizon.start, problem.horizon.end
    families = _families(problem)
    allowed = [w for d in families for w in d.allowed] if families else [problem.horizon]
    mine = {d.id for d in families}
    sessions = [] if outcome.result is None else outcome.result.sessions
    taken = (
        problem.busy
        + [s.interval for s in sessions if s.demand not in mine]
        + _busy(outcome.travel)
    )
    free = free_minutes(_union(allowed), taken, end, start)
    planned = sum(
        int((min(utc(s.end), utc(end)) - max(utc(s.start), utc(start))).total_seconds() // 60)
        for s in sessions
        if s.demand in mine and utc(s.end) > utc(start) and utc(s.start) < utc(end)
    )
    days = (utc(end) - utc(start)) / timedelta(days=1)
    outcome.study_capacity = {
        "free_minutes": free,
        "planned_minutes": planned,
        "weekly_free_minutes": round(free * 7 / days) if days > 0 else 0,
    }


def _union(intervals: Sequence[Interval]) -> list[Interval]:
    merged: list[Interval] = []
    for item in sorted(intervals, key=lambda i: utc(i.start)):
        if merged and utc(item.start) <= utc(merged[-1].end):
            last = merged[-1]
            merged[-1] = Interval(last.start, max(last.end, item.end, key=utc))
        else:
            merged.append(item)
    return merged


def _deadline_capacity(
    data: PlanningInput,
    problem: PlanningProblem,
    outcome: PlanningOutcome,
    fixed_travel: list[Interval],
) -> None:
    by_id = {d.id: d for d in problem.demands}
    fixed = problem.busy + fixed_travel + [k.interval for k in problem.fixed]
    sessions = [] if outcome.result is None else outcome.result.sessions
    taken = fixed + [s.interval for s in sessions if s.ref is not None] + _busy(outcome.travel)
    for activity_id in outcome.deadline_misses:
        demand = by_id.get(activity_id)
        if demand is None or demand.end is None:
            continue
        allowed = list(demand.allowed)
        since = max(problem.horizon.start, demand.start, key=utc)
        until = min(problem.horizon.end, demand.end, key=utc)
        fixed_minutes = sum(
            max(0, int((min(utc(k.end), utc(demand.end)) - utc(k.start)).total_seconds() // 60))
            for k in problem.fixed
            if k.demand == activity_id
        )
        free = free_minutes(allowed, taken, until, since)
        upper_bound = free_minutes(allowed, fixed, until, since) + fixed_minutes
        effort = None if outcome.result is None else outcome.result.effort.get(activity_id)
        needed = demand.minutes + fixed_minutes if effort is None else effort.remaining_minutes
        outcome.deadline_capacity[activity_id] = {
            "deadline": (demand.end - MINUTE).astimezone(data.timezone).date().isoformat(),
            "deadline_end": demand.end.isoformat(),
            "needed_minutes": needed,
            "free_minutes_before_deadline": free,
            "fixed_minutes_before_deadline": fixed_minutes,
            "minimum_missing_minutes": max(0, needed - upper_bound),
            "capacity_upper_bound_minutes": upper_bound,
            "uncovered_at_deadline_minutes": needed
            if effort is None
            else max(0, needed - (effort.before_deadline_minutes or 0)),
        }
