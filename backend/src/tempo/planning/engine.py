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
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo

from tempo.const import (
    ARRIVED_RADIUS_M,
    BUFFER,
    DEPARTURE_LOOKAHEAD,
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
from tempo.timeutil import Interval, end_of_day, subtract, utc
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
    last_change,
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
    only names it (labels); the tolerance depends on ``late_allowed`` alone."""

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
    position: PhonePosition | None = None
    """Fresh and accurate phone position: the origin of the next journey when away."""
    trips: TripConditions = field(default_factory=TripConditions)
    """The conditions of the journeys (``slot.trips``), read by the travel tables."""
    profiles: "ProfileReader | None" = None
    """The stored travel profiles (``planning.profiles.profile``), read by ``plan`` only."""


type ProfileReader = Callable[[AccessRouting, Place, Place, date], TravelProfile | None]
"""The travel profile of a pair of places and a date in the current context, or None (absent:
the pair is routed directly). The routing gives the access points and the journey limit."""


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
    two planned locations at once, change days of the residence without known moment outside
    the planned locations. A training at the residence happens at the base in force (a planned
    location included), so it is not placed then; during an outing it stays possible (the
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
    reached from where the user was), or the base then when the part before only ends then
    (its stop is that base: ``leaving``, ``_late``)."""
    busy = after is not None and utc(after) >= utc(start)
    return base_at(start if busy else start - MINUTE, data.stays, data.alternation)


def _last_change(data: PlanningInput, at: datetime) -> datetime:
    """The latest change of base up to ``at`` (``last_change``) that moves the base, the one
    notion of the chain and the model: a change that leaves the user in the same place (a
    planned location at the residence, two in a row at one place) is none, with no journey and
    nothing waiting for it. Before now: as declared."""
    moment = last_change(at, data.stays, data.alternation)
    while utc(moment) > utc(data.now) and _base(data, moment - MINUTE) == _base(data, moment):
        moment = last_change(moment - MINUTE, data.stays, data.alternation)
    return moment


def _changes(data: PlanningInput) -> list[datetime]:
    """Every change of base after now in the horizon, in order (``_last_change``): the planned
    locations that begin or end and the residence changes (a change day without known moment:
    its start and its end, the base unknown in between)."""
    tz = data.timezone
    found = {utc(m): m for s in data.stays for m in (s.start, s.end)}
    for day, moment in data.alternation.changes(data.now, data.horizon_end):
        days = (day, day + timedelta(days=1))
        bounds = (
            [datetime.combine(d, time(0), tzinfo=tz) for d in days] if moment is None else [moment]
        )
        for bound in bounds:
            found.setdefault(utc(bound), bound)
    now, end = utc(data.now), utc(data.horizon_end)
    return [
        m
        for instant, m in sorted(found.items())
        if now < instant < end and _base(data, m - MINUTE) != _base(data, m)
    ]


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


def _at_end(
    data: PlanningInput,
    stay: DeclaredStay,
    ended: tuple[LocatedEvent, TravelBlock | None] | None,
) -> bool:
    """Whether the user is at planned location ``stay`` when it ends, the part of the chain
    before having ended with an event and its way back (``ended``; None: no part before, the
    declared bases): there strictly before that end (on site at the event's official end, at
    their base after an event they go back from by their own means, or arrived), or elsewhere
    before it began (its change of base takes them there). A way back not routed leaves the
    place unknown."""
    if ended is None:
        return True
    last, back = ended
    when = last.end if back is None else back.end
    routed = back is not None and back.status is TravelStatus.ROUTED
    if back is None:
        where = last.place if last.travel_back else _base(data, when)
    else:
        where = back.destination if routed else None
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
    that end is the last change of base before (no planned location begins then:
    ``_change_anchor``), later than now, and the event is that day. The journey to the event
    replaces its return; the user stays there until it leaves."""
    tz = data.timezone
    moment = _last_change(data, start - MINUTE)
    if utc(moment) <= utc(data.now) or utc(start) >= utc(
        end_of_day(moment.astimezone(tz).date(), tz)
    ):
        return None
    change = _change_anchor(data, moment)
    return next(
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


def _late(data: PlanningInput, block: TravelBlock, by: datetime | None) -> datetime | None:
    """When ``block``, the way back to the base at the end of an event (``leaving``, with no
    time ``by`` to be there), arrives once that base has changed (a planned location ended),
    judged as leaving no earlier than the event's end: the publication may leave earlier with
    the tolerance (``planner._Legs._publish``), and then decides as the model did. The user
    goes back to the base in force then (``_base``) instead, never through the ended planned
    location; that change of base is one of the chain's stops. None: in time."""
    if by is None and block.status is TravelStatus.ROUTED and block.event_end is not None:
        arrival = max(block.end, block.event_end + (block.end - block.start), key=utc)
        if _base(data, arrival) not in (None, block.destination):
            return arrival
    return None


def leaving(
    data: PlanningInput, last: LocatedEvent, following: datetime | None
) -> tuple[Place | None, datetime | None, str] | None:
    """Where the user goes after ``last``, by when, and the anchor of that journey, the next
    event starting at ``following`` (None: end of the chain). ``(None, by, "")``: nowhere, the
    next journey leaves from the declared base after ``by``: the base changed between two days
    (``by`` None), or the user goes back from ``last`` by their own means (``by``: its end,
    whatever else). None: the chain goes on directly to the next event. A way back to the base
    at its end that arrives once that base has changed goes to the base in force then
    (``_late``)."""
    tz = data.timezone
    end = last.end
    if not last.travel_back:
        return None, end, ""
    after = _base(data, end)
    day_end = end_of_day(end.astimezone(tz).date(), tz)
    night = following is None or utc(following) >= utc(day_end)
    covered = any(utc(s.start) <= utc(end) < utc(s.end) for s in data.stays)
    if after is not None and after != _base(data, last.start):
        return after, None, _change_anchor(data, _last_change(data, end))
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
    # A change of base strictly before the next event: one at its very start (a planned
    # location beginning with it) leaves it reached from where the user is (``_origin``).
    if night and following is not None and _changed(data, end, following - MINUTE):
        return None, None, ""
    return None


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
    return base, True, _since(data, event.start, after, legs)


def first_origin(
    data: PlanningInput, first: datetime, base: Place | None, departure: Place | None = None
) -> tuple[Place | None, datetime | None]:
    """Where the first outing of the plan leaves from, its first event starting at ``first``
    and the declared base being ``base``: where the user is now (planned location, else the
    last planned stop; its own ``departure`` place instead when it has one) unless the base
    changes before, or the phone position when it is fresh, away from there and the departure
    close; with the earliest departure (now for the position)."""
    now = utc(data.now)
    if utc(first) <= now or _changed(data, now, first):
        return departure or base, None
    base = departure or data.initial_place or base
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
    origin until the declared base changes (``_last_change``): the next journey then leaves
    from the declared base once the user is there (``_since``), and no return is invented. A
    change of base during an event (residence change after the last class) is joined right
    after it, a planned location for the night after the day's last event. Changes of base
    outside the chain have their own journeys (``_base_changes``). Each part of the chain
    leaves once the one before is over, its way back arrived (``_start``).

    A planned location the user is at when it ends (``_at_end``: the part of the chain before
    ended there, strictly before, or before it began) is where the chain starts again
    (``Outings.starts``): the next part leaves from there after its end when its first event
    is that day with no other change of base since (``_leaves_from``), the journey replacing
    its return. Otherwise the chain goes on from where it is, never through the planned location
    after its end. ``starts``: those of the plan's circuit (publication), the chain stopping
    before each; None: found here, with the changes of base the user cannot make on time
    (``Outings.later``), never sought again at the publication.

    Each journey is anchored to what it serves (``TravelBlock.anchor``): the event it reaches,
    else the planned location it reaches or leaves, the residence change of the day, or the
    evening return of the day (``home:``)."""
    tz, now = data.timezone, utc(data.now)
    out = Outings()
    # Each part of the chain: its span (from its first journey, or just before its first event
    # where ``_origin`` places the user, to its last stop), its first event, its last event and
    # way back (``_at_end``).
    parts: list[tuple[Interval, LocatedEvent, tuple[LocatedEvent, TravelBlock | None]]] = []

    def route(
        outing: list[LocatedEvent],
        start_base: Place | None,
        start_known: bool,
        depart_after: datetime | None,
        stop: tuple[Place | None, datetime | None, str] | None,
    ) -> None:
        first = outing[0]
        last = _last(outing)
        if start_known and start_base is None:
            when = first.start.isoformat(timespec="minutes")
            out.issues.append(Issue("origin_unknown", when, f"travel origin unknown at {when}"))
            local = first.start.astimezone(tz)
            _ask(
                out,
                f"D'où partez-vous / où rentrez-vous le {local.strftime('%d/%m')} vers "
                f"{local.strftime('%H:%M')} ? (lieu prévu inconnu ou ambigu)",
                first.start,
            )
            low = first.start - data.max_journey - data.buffer
            out.uncertain.append(Interval(low, first.start))
        # Already under way: the departure check (worker) handles the current trip.
        start_place = None if utc(first.start) <= now or not start_known else start_base
        before = start_place
        for event in outing:
            own = not event.travel_to  # its own data says why (``views.no_journey``)
            if event.ref and utc(event.start) > now and not own and before in (None, event.place):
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
            min([first.start - MINUTE, *(b.start for b in plan.blocks)], key=utc),
            max([late or return_by or last.end, *(b.end for b in plan.blocks)], key=utc),
        )
        parts.append((span, first, (last, back)))

    chain: list[LocatedEvent] = []
    departure: tuple[Place | None, bool, datetime | None] = (None, True, None)
    for event in sorted(events, key=lambda e: utc(e.start)):
        # Reached by the user's own means, or from its departure place: the chain breaks.
        own = not event.travel_to or event.depart_from is not None
        if chain:
            last = _last(chain)
            # A planned location of ``starts`` ending in between: the chain stops before it.
            ended = any(utc(last.end) <= utc(s.end) <= utc(event.start) for s in starts or ())
            # Two commitments at once (a conflict, ``find_conflicts``): no stop between them,
            # whatever the way to the second (the user is at the first).
            overlap = utc(event.start) < utc(last.end)
            stop = None if overlap else leaving(data, last, None if ended else event.start)
            if overlap or (stop is None and not ended and not own):
                chain.append(event)
                continue
            route(chain, *departure, stop)
            chain = []
        # A new part: from a planned location the user is at when it ends (once each; the
        # circuit's ``starts``: ``_Network.leave``), else as ``_start`` says.
        previous = None if starts is not None or not parts else parts[-1][2]
        unused = [s for s in (data.stays if starts is None else starts) if s not in out.starts]
        stay = _leaves_from(data, event.start, previous, unused)
        if stay is not None:  # the chain starts at its end, from there
            chain.append(LocatedEvent(stay.end - MINUTE, stay.end, stay.place))
            out.starts.append(stay)
            departure = (stay.place, True, None)
        if own and chain:  # the end of a planned location left by the user's own means: no return
            route(chain, *departure, None)
            chain = []
        if not chain:
            departure = _start(data, event, events, parts[-1][0] if parts else None, legs)
        chain.append(event)
    if chain:
        last = _last(chain)
        route(chain, *departure, leaving(data, last, None))
    _base_changes(data, parts, out, legs, defer=starts is None)
    _unknown_bases(data, out)
    return out


def _ask(out: Outings, question: str, when: datetime) -> None:
    """Ask ``question`` once, its answer needed by ``when``."""
    if question not in out.questions:
        out.questions.append(question)
        out.question_due[question] = when


def _last(events: list[LocatedEvent]) -> LocatedEvent:
    """The event a part of the chain ends with: the one ending last; at the same end (commitments
    at once), one the user does not go back from by their own means (``validate_journeys``)."""
    return max(events, key=lambda e: (utc(e.end), e.travel_back))


def _unknown_bases(data: PlanningInput, out: Outings) -> None:
    """When the base in force is unknown (``Outings.unknown_base``), each period asked: the
    uncertain periods (``route_outings``) and, from now on, those with no base (``base_at``):
    two planned locations at once, a change day of the residence without known time outside
    the planned locations."""
    tz = data.timezone
    instants = [data.now, *_changes(data), data.horizon_end]
    unknown = [Interval(a, b) for a, b in itertools.pairwise(instants) if _base(data, a) is None]
    out.unknown_base += out.uncertain + unknown

    def asked(start: datetime, end: datetime) -> bool:
        return utc(start) < utc(end) and any(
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
    for day, moment in data.alternation.changes(data.now, data.horizon_end):
        start = datetime.combine(day, time(0), tzinfo=tz)
        if moment is None and asked(
            start, datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)
        ):
            _ask(
                out,
                f"Le {day:%d/%m} est un jour de changement de résidence sans cours : "
                "à quelle heure changez-vous de résidence ?",
                start,
            )


type _Parts = list[tuple[Interval, LocatedEvent, tuple[LocatedEvent, TravelBlock | None]]]
"""The parts of the chain (``route_outings``): span, first event, last event and way back."""


def _base_changes(
    data: PlanningInput, parts: _Parts, out: Outings, legs: Legs, *, defer: bool
) -> None:
    """Journeys of a change of base outside the chain, from the declared base (no return is
    invented), one per change (``_changes``, ``_move``), the user free once the part of the
    chain before it is over. A change the chain is under way at (``_covered``) is already one
    of its stops, joined after the part's last event; a part leaving the new base after it
    leaves once its journey has arrived (``_since``). With ``defer`` (the fixed chain), the
    changes the user cannot make on time are found (``_made_later``) and none is routed here.
    The end of a planned location the user is at then (``_at_end``), its return routed, is
    where the chain starts again."""
    changes = _changes(data)
    if defer:
        _made_later(data, parts, changes, out, legs)
    for moment in changes:
        if utc(moment) in out.later or _covered(parts, moment):
            continue
        free = max((s.end for s, _, _ in parts if utc(s.end) < utc(moment)), key=utc, default=None)
        plan = _move(data, moment, legs, free)
        if not plan.blocks:
            continue
        out.travel += plan.blocks
        out.issues += plan.issues
        out.warnings += [w for w in plan.warnings if w not in out.warnings]
        ended = next((e for span, _, e in reversed(parts) if utc(span.end) < utc(moment)), None)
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


def _covered(parts: _Parts, moment: datetime) -> bool:
    """Whether a part of the chain is under way at ``moment``: begun strictly before (from its
    first journey, or just before its first event) and not over."""
    return any(utc(span.start) < utc(moment) <= utc(span.end) for span, _, _ in parts)


def _made_later(
    data: PlanningInput, parts: _Parts, changes: list[datetime], out: Outings, legs: Legs
) -> None:
    """The changes of base the user cannot make on time on the fixed chain, made later
    (``_defer``; the whole calculation plans with them so made: ``joined``): after the first
    event of the next part when the way to the new base arrives after it begins (the way after
    the event the change happens during, or the change's own journey), else with the next
    change when its journey leaves before the user is at the new base, the chain out then or
    not (from the base before the first to the one after the second)."""
    for (_, _, (last, back)), (_, following, _) in itertools.pairwise(parts):
        if (
            back is not None
            and _base(data, last.end) not in (None, _base(data, last.start))
            and utc(last.end) <= utc(following.start) < utc(back.end)
        ):  # its way to the new base (``leaving``) arrives too late
            _defer(out, changes, _last_change(data, last.end), following.end)
    moves = [(m, plan) for m in changes if (plan := _move(data, m, legs)).blocks]
    for (moment, plan), after in itertools.zip_longest(moves, moves[1:]):
        arrival = _arrival(moment, plan)
        event = next((e for _, e, _ in parts if utc(moment) < utc(e.start)), None)
        leaves = None if after is None else after[1].blocks[0]
        if utc(moment) in out.later:
            continue
        if not _covered(parts, moment) and event and utc(event.start) < utc(arrival):
            _defer(out, changes, moment, event.end)
        elif leaves and leaves.status is TravelStatus.ROUTED and utc(leaves.start) < utc(arrival):
            _defer(out, changes, moment, after[0])


def _defer(out: Outings, changes: list[datetime], moment: datetime, until: datetime) -> None:
    """The change of base at ``moment`` is made at ``until``, or at the next change if that
    comes first (then made together): an event its journey cannot arrive before is reached
    from the base before it, the new base right after it, as for a change during that event
    (§7)."""
    following = next((m for m in changes if utc(m) > utc(moment)), until)
    out.later[utc(moment)] = min(until, following, key=utc)


def joined(
    data: PlanningInput, later: dict[datetime, datetime]
) -> tuple[PlanningInput, list[Issue]]:
    """``data`` with the changes of base of ``later`` made then (``Outings.later``). A planned
    location they leave with no time cannot be reached: reported, and planned without."""

    def moved(moment: datetime) -> datetime:
        return later.get(utc(moment), moment)

    tz = data.timezone
    stays: list[DeclaredStay] = []
    lost: list[Issue] = []
    for stay in data.stays:
        start, end = moved(stay.start), moved(stay.end)
        if utc(start) < utc(end):
            stays.append(replace(stay, start=start, end=end))
            continue
        since, until = stay.start.astimezone(tz), stay.end.astimezone(tz)
        lost.append(
            Issue(
                "stay_unreachable",
                f"stay:{stay.ref}",
                f"Lieu prévu {stay.place.name} du {since:%d/%m %H:%M} au {until:%d/%m %H:%M} : "
                "impossible à rejoindre à temps (engagement, trajet ou autre changement juste "
                "avant) ; planifié sans lui, à revoir avec l'utilisateur",
            )
        )
    alternation = data.alternation
    moments = alternation.changes(data.now, data.horizon_end)
    switches = {**alternation.switches, **{d: moved(m) for d, m in moments if m is not None}}
    return (
        replace(data, stays=stays, alternation=replace(alternation, switches=switches)),
        lost,
    )


def _move(
    data: PlanningInput, moment: datetime, legs: Legs, free: datetime | None = None
) -> TravelPlan:
    """The journey of the change of base at ``moment`` from the declared base before it to the
    one after (none when either is unknown: asked elsewhere), anchored to that change
    (``_change_anchor``): arriving by then when a planned location begins, leaving no earlier
    than ``free`` (the user busy until then: impossible if too late), else leaving then."""
    before, after = _base(data, moment - MINUTE), _base(data, moment)
    if before is None or after is None:
        return TravelPlan()
    anchor = _change_anchor(data, moment)
    title = f"Vers {after.name}"
    if anchor.startswith("stay-in:"):
        target = LocatedEvent(moment, moment + MINUTE, after, "", title)
        return legs(
            [target],
            buffer=timedelta(0),
            start_place=before,
            max_journey=data.max_journey,
            earliest_departure=free,
            anchor=anchor,
        )
    leave = LocatedEvent(moment - MINUTE, moment, before, "", title)
    return legs([leave], end_place=after, max_journey=data.max_journey, anchor=anchor)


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


def _demand(data: PlanningInput, request: ActivityRequest, outings: Outings) -> Demand:
    """The activity as the solver places it: what its strict conditions allow less the
    uncertain periods (for a training at the residence, every period whose base is unknown);
    never after its deadline."""
    removed = outings.unknown_base if request.at_home else outings.uncertain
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
        base = None if e.travel_back else _base(data, e.end)  # back by their own means
        return Stop(
            label,
            e.place.id,
            Interval(e.start, e.end),
            e.tolerance,
            travel_to=e.travel_to and e.depart_from != e.place,  # « départ depuis » that place
            travel_back=e.travel_back,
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
    return validate_plan(
        problem,
        result,
        occupied=occupied,
        trips=trips,
        unknown_base=final.unknown_base,
        at_home=at_home,
    ) + validate_journeys(legs, stops, unknown)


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
