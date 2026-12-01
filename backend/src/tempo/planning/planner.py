"""The planner, with the journeys inside the single CP-SAT model (ARCHITECTURE.md §8): ``plan``
takes an ``engine.PlanningInput`` and gives an ``engine.PlanningOutcome``
(``planning.service.replan``).

1. Travel tables (``Tables``): for each pair of places and local date the calculation reads,
   the stored travel profile (``PlanningInput.profiles``), else one direct search of that day
   (realtime, through the access points); from the phone position, one direct search up to
   the departure look-ahead. Each is read or searched once. MOTIS unavailable (its probe, or
   a failed search): no further search in the calculation.
2. One implementation of a journey (``_Legs``): the routing's choice read in the tables, the
   latest departure arriving ``buffer`` before an event, the earliest arrival at a stop. The
   fixed chain (``engine.route_outings`` on the commitments) gives, for each gap between two
   fixed nodes, its journeys on time and with the class tolerance; the circuit (``_Network``)
   gives those of a located activity at each start, by the chain rules of ``route_outings``
   (``engine.leaving``, ``engine.first_origin``). The end of a planned location the user is at
   then is a fixed node where the chain starts again (``_Node.stay``).
3. One CP-SAT resolution (``scheduler.solver``, budget ``PlanningInput.solver_seconds`` from the
   start of the calculation).
4. Publication from the model's choices: ``route_outings`` on the final events gives the
   anchors, issues and questions, each journey being the one the model reserved
   (``PlanResult.passages``), never routed again. One exception (decision D1): on an arc to or
   from a class, the journey may be exchanged, by the rule of ``travel.class_trip`` (a
   tolerance minute against ``TOLERANCE_PER_MINUTE`` minutes of travel and waiting), for one
   that crosses neither the study nor the placed activities. During an outage the journeys of
   the stored timetable are ``unconfirmed``, each reported ``routing_unavailable``; a journey
   searched in this calculation stays ``routed``.
5. A session waiting for approval (displaced, or its slot no longer reachable) keeps its
   journeys at its current slot, with their real status (decision D2): a fixed node of the
   circuit; its alternative is solved like any activity and stays reserved, out of the
   published chain (the model's second circuit, ``solver._Builder._bypass``).
6. The independent validator decides last: when it names placed activities, one more
   resolution within the remaining budget, their slots excluded (the solution as a hint);
   otherwise, or if violations remain, they leave the plan (proposed when already planned). At
   most two resolutions; a solution found is never lost.
"""

import itertools
import time as clock
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any

from tempo.const import (
    BUFFER,
    DEPARTURE_LOOKAHEAD,
    GRID_MINUTES,
    JOURNEY_ALTERNATIVES,
    MAX_JOURNEY,
    MAX_TRAVEL,
)
from tempo.planning.engine import (
    UNIVERSITY,
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    Outings,
    PlanningInput,
    PlanningOutcome,
    _activity_place,
    _base,
    _conclude,
    _current,
    _daylight,
    _events,
    _flexible,
    _origin,
    _pinned_blocks,
    _presence,
    _requests,
    _settle,
    _study_windows,
    _unknown_places,
    activity_event,
    find_conflicts,
    first_origin,
    leaving,
    resuming,
    route_outings,
)
from tempo.planning.profiles import day_query
from tempo.scheduler.model import (
    Chain,
    ClassSlot,
    FlexibleActivity,
    Passage,
    PlanningProblem,
    PlanResult,
    PlanStatus,
)
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, end_of_day, subtract, utc
from tempo.transport.access import AccessRouting, Routing
from tempo.transport.itinerary import (
    Answer,
    TransportPreferences,
    TravelProfile,
    TripQuery,
    TripResult,
    _move_direct,
    search,
)
from tempo.transport.location import DeclaredStay, LocatedEvent, last_change
from tempo.transport.places import Place
from tempo.transport.routing import Journey, RoutingUnavailableError
from tempo.transport.travel import (
    Issue,
    TravelBlock,
    TravelPlan,
    TravelStatus,
    arrival_end,
    class_trip,
    journey_label,
    journey_warnings,
)

GPS = "gps"
"""Id of the place standing for the phone position (``engine.first_origin``)."""

MINUTE = timedelta(minutes=1)

type Key = tuple[str, str, date]
type Ranked = tuple[tuple[Any, ...], Journey]
type LegKey = tuple[bool, str, tuple[str, ...], str, str]
"""A journey's identity in the chain: returning?, anchor, what it serves, origin, destination."""


@dataclass(slots=True)
class _Level:
    """The journeys of one rank of the soft transport preferences, by arrival and departure."""

    arrivals: list[datetime] = field(default_factory=list)
    latest: list[Ranked] = field(default_factory=list)
    """Best (latest departure, then fewer transfers, shorter) among those arriving by then,
    with its ranking key."""
    departures: list[datetime] = field(default_factory=list)
    earliest: list[Ranked] = field(default_factory=list)
    """Best (earliest arrival, then fewer transfers, shorter) among those leaving from then,
    with its ranking key."""


class _Day:
    """The journeys of one day between two places, with the routing's two choices precomputed
    exactly as ``TravelProfile.trips`` makes them (``itinerary.Answer.acceptable`` and the
    ranking): the latest departure arriving by an instant (``TravelProfile.reserve``) and the
    earliest arrival leaving after one. Soft transport preferences rank first, strict ones
    filter."""

    def __init__(
        self,
        profile: TravelProfile,
        stored: bool,
        preference: Callable[[Journey], tuple[int, int]] | None,
    ) -> None:
        self.profile = profile
        self.stored = stored
        """Read from a stored profile (unconfirmed during an outage), not searched now."""
        self.preference = preference
        found: dict[int, list[Journey]] = {}
        self.directs: list[tuple[Answer, Journey]] = []
        for answer in profile.answers:
            d1, d2, a1, a2 = answer.bounds
            for journey in answer.itineraries:
                departure, arrival = utc(journey.departure), utc(journey.arrival)
                if not (d1 <= departure <= d2 and a1 <= arrival <= a2) or not self._accepted(
                    answer, journey
                ):
                    continue
                found.setdefault(self._missed(journey), []).append(journey)
            self.directs += [(answer, journey) for journey in answer.direct]
        self.levels: dict[int, _Level] = {}
        for missed in sorted(found):
            level = _Level()
            best: Ranked | None = None
            for journey in sorted(found[missed], key=lambda j: utc(j.arrival)):
                key: tuple[Any, ...] = (
                    -utc(journey.departure).timestamp(),
                    journey.transfers,
                    journey.duration,
                )
                if best is None or key < best[0]:
                    best = (key, journey)
                level.arrivals.append(utc(journey.arrival))
                level.latest.append(best)
            suffix: list[Ranked] = []
            best = None
            for journey in sorted(found[missed], key=lambda j: utc(j.departure), reverse=True):
                key = (utc(journey.arrival), journey.transfers, journey.duration)
                if best is None or key < best[0]:
                    best = (key, journey)
                level.departures.append(utc(journey.departure))
                suffix.append(best)
            level.departures.reverse()
            level.earliest = suffix[::-1]
            self.levels[missed] = level

    def _missed(self, journey: Journey) -> int:
        return 0 if self.preference is None else self.preference(journey)[1]

    def _accepted(self, answer: Answer, journey: Journey) -> bool:
        if answer.max_travel is not None and journey.duration > answer.max_travel:
            return False
        return self.preference is None or not self.preference(journey)[0]

    def _direct(
        self, bounds: tuple[datetime, datetime, datetime, datetime], late: bool
    ) -> Ranked | None:
        """The best undated route placed within ``bounds`` (``late``: as late as possible)."""
        best: Ranked | None = None
        for answer, walk in self.directs:
            d1, d2, a1, a2 = answer.bounds
            dep_min, dep_max = max(d1, bounds[0]), min(d2, bounds[1])
            arr_min, arr_max = max(a1, bounds[2]), min(a2, bounds[3])
            earliest = max(dep_min, arr_min - walk.duration)
            latest = min(dep_max, arr_max - walk.duration)
            if earliest > latest:
                continue
            for departure in (earliest, latest):
                moved = _move_direct(walk, departure)
                if not self._accepted(answer, moved):
                    continue
                order = (
                    (-departure.timestamp(), moved.transfers, moved.duration)
                    if late
                    else (departure + walk.duration, moved.transfers, moved.duration)
                )
                key = (self._missed(moved), *order)
                if best is None or key < best[0]:
                    best = (key, moved)
        return best

    def latest(self, deadline: datetime) -> Ranked | None:
        """``TravelProfile.reserve(deadline)``: the latest departure arriving by ``deadline``,
        within the door-to-door limit, with its ranking key."""
        deadline = utc(deadline)
        low = deadline - self.profile.max_journey
        best = self._direct((low, deadline, low, deadline), late=True)
        for missed, level in self.levels.items():
            if best is not None and best[0][0] < missed:
                break
            index = bisect_right(level.arrivals, deadline) - 1
            if index < 0:
                continue
            order, journey = level.latest[index]
            if utc(journey.departure) < low:
                continue
            if best is None or (missed, *order) < best[0]:
                best = ((missed, *order), journey)
            break
        return best

    def earliest(self, after: datetime, until: datetime) -> Ranked | None:
        """The earliest arrival by ``until`` leaving from ``after``, with its ranking key."""
        after, until = utc(after), utc(until)
        best = self._direct((after, until, after, until), late=False)
        for missed, level in self.levels.items():
            if best is not None and best[0][0] < missed:
                break
            index = bisect_left(level.departures, after)
            if index >= len(level.departures):
                continue
            order, journey = level.earliest[index]
            if utc(journey.arrival) > until:
                continue
            if best is None or (missed, *order) < best[0]:
                best = ((missed, *order), journey)
            break
        return best


class Tables:
    """The journeys one calculation reads, per pair of places and local date (``_Day``)."""

    def __init__(
        self, data: PlanningInput, routing: Routing, *, failure: RoutingUnavailableError | None
    ) -> None:
        self.data = data
        self.routing = (
            routing
            if isinstance(routing, AccessRouting)
            else AccessRouting(routing, [], data.max_journey)
        )
        self.failure = failure
        """Why MOTIS is unavailable (its probe, or a failed search): no further search."""
        self.days: dict[Key, _Day | None] = {}
        self.found: dict[tuple[Any, ...], Journey | None] = {}
        """The answers of ``latest`` and ``earliest``, read once."""

    @property
    def down(self) -> bool:
        return self.failure is not None

    def _preference(
        self, origin: Place, destination: Place
    ) -> Callable[[Journey], tuple[int, int]] | None:
        prefs = self.data.transport_preferences
        return None if prefs is None else prefs.for_route(origin.name, destination.name)

    def day(self, origin: Place, destination: Place, day: date) -> _Day | None:
        """The journeys of ``day`` (None: MOTIS unavailable and no profile)."""
        key = (origin.id, destination.id, day)
        if key in self.days:
            return self.days[key]
        found: _Day | None = None
        stored = (
            self.data.profiles(self.routing, origin, destination, day)
            if self.data.profiles is not None and origin.id != GPS
            else None
        )
        preference = self._preference(origin, destination)
        if stored is not None:
            found = _Day(stored, True, preference)
        elif self.failure is None:
            if origin.id == GPS:
                now = utc(self.data.now)
                query = TripQuery(
                    origin.coordinates,
                    destination.coordinates,
                    depart_after=now,
                    arrive_before=now + DEPARTURE_LOOKAHEAD,
                )
            else:
                query = replace(
                    day_query(origin, destination, day, self.data.timezone), realtime=True
                )
            try:
                answers = tuple(search(self.routing, query))
            except RoutingUnavailableError as exc:
                self.failure = exc
            else:
                found = _Day(
                    TravelProfile(
                        origin.coordinates,
                        destination.coordinates,
                        answers,
                        self.routing.max_journey,
                    ),
                    False,
                    preference,
                )
        self.days[key] = found
        return found

    def _day_of(self, origin: Place, instant: datetime) -> date:
        if origin.id == GPS:
            return utc(self.data.now).astimezone(self.data.timezone).date()
        return utc(instant).astimezone(self.data.timezone).date()

    def _tables(
        self, origin: Place, destination: Place, first: datetime, last: datetime
    ) -> list[_Day | None]:
        """The tables of the departures from ``first`` to ``last``: one day, or two across
        midnight (a window never reaches 24 h: the journey limit, or a stop the same day)."""
        day = self._day_of(origin, first)
        days = (self._day_of(origin, last) - day).days
        return [self.day(origin, destination, day + timedelta(days=n)) for n in range(days + 1)]

    def latest(self, origin: Place, destination: Place, deadline: datetime) -> Journey | None:
        key = (origin.id, destination.id, deadline)
        if key not in self.found:
            tables = self._tables(
                origin, destination, deadline - self.routing.max_journey, deadline - MINUTE
            )
            self.found[key] = _best(t.latest(deadline) for t in tables if t is not None)
        return self.found[key]

    def earliest(
        self, origin: Place, destination: Place, after: datetime, until: datetime
    ) -> Journey | None:
        key = (origin.id, destination.id, after, until)
        if key not in self.found:
            tables = self._tables(origin, destination, after, until)
            self.found[key] = _best(t.earliest(after, until) for t in tables if t is not None)
        return self.found[key]

    def unavailable(
        self, origin: Place, destination: Place, first: datetime, last: datetime
    ) -> bool:
        """Whether a lookup of the departures from ``first`` to ``last`` found no table because
        MOTIS is unavailable."""
        return any(t is None for t in self._tables(origin, destination, first, last))

    def stored(self, origin: Place, destination: Place, journey: Journey) -> bool:
        """Whether ``journey`` comes from a stored profile, not from a search of this
        calculation."""
        table = self.days.get((origin.id, destination.id, self._day_of(origin, journey.departure)))
        return table is None or table.stored

    def trips(
        self,
        origin: Place,
        destination: Place,
        query: TripQuery,
        rank: Callable[[Journey], Any] | None,
    ) -> TripResult | None:
        """The journeys of ``query`` in the tables of the days its departures span (one, or
        two across midnight), ranked as ``find_trips`` ranks them. None: a table is missing."""
        d1, d2, _, _ = query.bounds(self.routing.max_journey)
        tables = self._tables(origin, destination, d1, d2)
        if any(t is None for t in tables):
            return None
        answers = tuple(a for t in tables if t is not None for a in t.profile.answers)
        profile = TravelProfile(
            origin.coordinates, destination.coordinates, answers, self.routing.max_journey
        )
        return profile.trips(query, rank=rank)


def _best(found: Iterable[Ranked | None]) -> Journey | None:
    """The best-ranked of the journeys found in each table."""
    ranked = [r for r in found if r is not None]
    return min(ranked, key=lambda r: r[0])[1] if ranked else None


def _after(by: datetime | None, back: list[TravelBlock]) -> datetime | None:
    """When the way on may leave a stop: once there (``by``, else the arrival of ``back``)."""
    return max([*([by] if by else []), *(b.end for b in back[-1:])], key=utc, default=None)


def _key(block: TravelBlock) -> LegKey:
    return (block.returning, block.anchor, block.serves, block.origin.id, block.destination.id)


class _Legs:
    """The journeys of one part of the chain read from the travel tables (``engine.Legs``): the
    planner's single implementation of a journey.
    With ``chosen`` (publication) a journey the model reserved is taken as it is
    (``_publish``)."""

    def __init__(
        self,
        data: PlanningInput,
        tables: Tables,
        chosen: dict[LegKey, TravelBlock] | None = None,
    ) -> None:
        self.data = data
        self.tables = tables
        self.chosen = chosen

    def outbound(
        self,
        origin: Place,
        target: LocatedEvent,
        not_before: datetime | None,
        *,
        after: str = "",
        buffer: timedelta | None = None,
        max_journey: timedelta | None = None,
        anchor: str = "",
    ) -> TravelBlock:
        """To ``target`` (``after``: the ref of the event it leaves): the latest departure
        arriving ``buffer`` before its attended start, not before ``not_before``. Impossible
        or unknown (MOTIS unavailable), the block keeps the time it may take."""
        place = target.place
        assert place is not None  # noqa: S101 - unknown places are never routed
        buffer = self.data.buffer if buffer is None else buffer
        max_journey = self.data.max_journey if max_journey is None else max_journey
        official = target.official_start or target.start
        deadline = target.start - buffer

        def block(
            start: datetime, end: datetime, status: TravelStatus, journey: Journey | None = None
        ) -> TravelBlock:
            return TravelBlock(
                start,
                end,
                origin,
                place,
                status,
                journey,
                serves=tuple(r for r in (after, target.ref) if r),
                event_title=target.title,
                event_start=official,
                anchor=f"to:{target.ref}" if target.ref else anchor,
            )

        worst = deadline - max_journey
        gap_start = worst if not_before is None else max(not_before, worst, key=utc)
        if not_before is not None and utc(not_before) >= utc(deadline):
            return block(not_before, target.start, TravelStatus.IMPOSSIBLE)
        journey = self.tables.latest(origin, place, deadline)
        if journey is None and self.tables.unavailable(
            origin, place, deadline - self.tables.routing.max_journey, deadline - MINUTE
        ):
            return block(gap_start, target.start, TravelStatus.UNKNOWN)
        if journey is None or (not_before is not None and journey.departure < utc(not_before)):
            return block(gap_start, target.start, TravelStatus.IMPOSSIBLE)
        return block(
            journey.departure, arrival_end(journey, official, buffer), TravelStatus.ROUTED, journey
        )

    def back(
        self,
        last: LocatedEvent,
        where: Place,
        by: datetime,
        anchor: str,
        *,
        max_journey: timedelta | None = None,
    ) -> TravelBlock:
        """From ``last`` to its stop ``where``: the earliest arrival by ``by`` leaving after its
        attended end. Impossible or unknown, the block keeps the time it may take (none: no
        time left)."""
        origin = last.place
        assert origin is not None  # noqa: S101 - unknown places are never routed
        max_journey = self.data.max_journey if max_journey is None else max_journey
        start = last.end
        journey = None
        status = TravelStatus.IMPOSSIBLE
        end = start
        if utc(by) > utc(start):
            journey = self.tables.earliest(origin, where, start, by)
            if journey is not None:
                start, end, status = journey.departure, journey.arrival, TravelStatus.ROUTED
            else:
                if self.tables.unavailable(origin, where, start, by):
                    status = TravelStatus.UNKNOWN
                end = min(by, last.end + max_journey, key=utc)
        return TravelBlock(
            start,
            end,
            origin,
            where,
            status,
            journey,
            returning=True,
            serves=(last.ref,) if last.ref else (),
            event_end=last.official_end or last.end,
            anchor=anchor,
        )

    def __call__(
        self,
        events: Iterable[LocatedEvent],
        *,
        buffer: timedelta = BUFFER,
        start_place: Place | None = None,
        end_place: Place | None = None,
        return_by: datetime | None = None,
        max_journey: timedelta = MAX_JOURNEY,
        avoid: tuple[Interval, ...] = (),
        earliest_departure: datetime | None = None,
        preferences: TransportPreferences | None = None,
        anchor: str = "",
    ) -> TravelPlan:
        """The journeys of one part of the chain (``engine.Legs``): from ``start_place`` through
        ``events`` to ``end_place``, by ``return_by``; read in the tables, nothing published
        before is kept."""
        plan = TravelPlan()
        ordered = sorted((e for e in events if e.place is not None), key=lambda e: utc(e.start))
        if not ordered:
            return plan

        def reach(origin: Place, target: LocatedEvent, before: LocatedEvent | None) -> None:
            assert target.place is not None  # noqa: S101 - filtered above
            after = "" if before is None else before.ref
            not_before = earliest_departure if before is None else before.end
            serves = tuple(r for r in (after, target.ref) if r)
            way = f"to:{target.ref}" if target.ref else anchor
            block = self._taken((False, way, serves, origin.id, target.place.id))
            if block is None:
                block = self.outbound(
                    origin,
                    target,
                    not_before,
                    after=after,
                    buffer=buffer,
                    max_journey=max_journey,
                    anchor=anchor,
                )
            label = journey_label(
                origin, target.place, (block.event_start or target.start) - buffer
            )
            if block.status is TravelStatus.ROUTED and self.chosen is not None:
                worst = target.start - buffer - max_journey
                gap_start = worst if not_before is None else max(not_before, worst, key=utc)
                block = self._publish(
                    plan,
                    block,
                    label,
                    query=dict(
                        depart_after=gap_start,
                        arrive_before=target.start - buffer,
                        occupied_window=Interval(gap_start, target.start),
                        official_end=None if before is None else before.official_end or before.end,
                        official_start=block.event_start,
                        buffer=buffer,
                    ),
                    tolerant=(target.official_start not in (None, target.start))
                    or (before is not None and before.official_end not in (None, before.end)),
                    avoid=avoid,
                    preferences=preferences,
                )
            plan.blocks.append(block)
            if block.status is TravelStatus.IMPOSSIBLE:
                plan.issues.append(
                    Issue("impossible_connection", label, f"impossible connection {label}")
                )
            elif block.status is TravelStatus.UNKNOWN:
                failure = self.tables.failure
                text = f"routing unavailable for {label}: {failure}"
                plan.issues.append(Issue("routing_unavailable", label, text))

        first = ordered[0]
        if start_place is not None and start_place != first.place:
            reach(start_place, first, None)
        for before, current in itertools.pairwise(ordered):
            if before.place != current.place:
                assert before.place is not None  # noqa: S101 - filtered above
                reach(before.place, current, before)
        last = max(ordered, key=lambda e: utc(e.end))
        if end_place is None or end_place == last.place:
            return plan
        assert last.place is not None  # noqa: S101 - filtered above
        until = return_by or last.end + MAX_TRAVEL
        key = (True, anchor, (last.ref,) if last.ref else (), last.place.id, end_place.id)
        block = self._taken(key) or self.back(
            last, end_place, until, anchor, max_journey=max_journey
        )
        label = journey_label(last.place, end_place, last.official_end or last.end)
        if block.status is TravelStatus.ROUTED and self.chosen is not None:
            block = self._publish(
                plan,
                block,
                label,
                query=dict(
                    depart_after=utc(last.end),
                    arrive_before=until,
                    occupied_window=Interval(last.end, until),
                    official_end=utc(last.official_end or last.end),
                    official_start=None,
                    buffer=buffer,
                ),
                tolerant=last.official_end not in (None, last.end),
                avoid=avoid,
                preferences=preferences,
            )
        if block.status is TravelStatus.UNKNOWN:
            text = f"routing unavailable for return {label}: {self.tables.failure}"
            plan.issues.append(Issue("routing_unavailable", label, text))
        elif not block.status.feasible:
            plan.issues.append(Issue("no_return", label, f"no return journey found {label}"))
        if utc(block.end) > utc(block.start) or block.status.feasible:
            plan.blocks.append(block)
        return plan

    def _taken(self, key: LegKey) -> TravelBlock | None:
        return None if self.chosen is None else self.chosen.get(key)

    def _publish(
        self,
        plan: TravelPlan,
        block: TravelBlock,
        label: str,
        *,
        query: dict[str, Any],
        tolerant: bool,
        avoid: tuple[Interval, ...],
        preferences: TransportPreferences | None,
    ) -> TravelBlock:
        """A routed journey as published: on an arc to or from a class (``tolerant``), the best
        by ``travel.class_trip`` among those leaving no earlier (there) or arriving no later
        (back) than the model's, crossing neither ``avoid`` (the study and the placed
        activities): within the time the model kept for it and the class (D1); its alternatives;
        ``unconfirmed`` during an outage when it comes from a stored profile; its live
        notices."""
        journey = block.journey
        assert journey is not None  # noqa: S101 - routed
        search, rank = class_trip(
            block.origin, block.destination, avoid=avoid, preferences=preferences, **query
        )
        found = self.tables.trips(block.origin, block.destination, search, rank)
        journeys = [] if found is None else found.journeys
        if tolerant:  # later on the way there, earlier on the way back: in the model's time
            free = next(
                (
                    j
                    for j in journeys
                    if (
                        utc(j.arrival) <= utc(journey.arrival)
                        if block.returning
                        else utc(j.departure) >= utc(journey.departure)
                    )
                    and not _crosses(j, block, avoid, query)
                ),
                None,
            )
            if free is not None and free != journey:
                journey = free
                end = (
                    journey.arrival
                    if block.returning
                    else arrival_end(journey, query["official_start"], query["buffer"])
                )
                block = replace(block, start=journey.departure, end=end, journey=journey)
        block = replace(
            block,
            alternatives=tuple(j for j in journeys if j != journey)[:JOURNEY_ALTERNATIVES],
        )
        if self.tables.down and self.tables.stored(block.origin, block.destination, journey):
            plan.issues.append(
                Issue(
                    "routing_unavailable",
                    label,
                    f"routing unavailable for {label}: stored timetable kept, not confirmed",
                )
            )
            return replace(block, status=TravelStatus.UNCONFIRMED)
        journey_warnings(plan, journey, label)
        return block


def _crosses(
    journey: Journey, block: TravelBlock, avoid: tuple[Interval, ...], query: dict[str, Any]
) -> bool:
    end = (
        journey.arrival
        if block.returning
        else arrival_end(journey, query["official_start"], query["buffer"])
    )
    return any(utc(journey.departure) < utc(w.end) and utc(w.start) < utc(end) for w in avoid)


@dataclass(frozen=True, slots=True)
class _Node:
    """A fixed located node of the circuit: as published (official times) and as attended
    (class tolerance)."""

    official: LocatedEvent
    attended: LocatedEvent
    waiting: str = ""
    """The activity whose session waiting for approval it is, at its current slot (D2)."""
    stay: DeclaredStay | None = None
    """The planned location whose end it is (``Outings.starts``): no journey into it, the
    chain starts again there."""

    @property
    def place(self) -> Place | None:
        return self.official.place

    @property
    def tolerant(self) -> bool:
        return utc(self.attended.start) != utc(self.official.start)


class _Network:
    """The open circuit of one calculation (``scheduler.model.TravelNetwork``): every journey
    is a block of ``_Legs``."""

    def __init__(
        self,
        data: PlanningInput,
        legs: _Legs,
        nodes: list[_Node],
        requests: list[ActivityRequest],
        ways: list[list[Passage]],
        avoid: list[Interval],
    ) -> None:
        self.data = data
        self.legs = legs
        self.fixed_nodes = nodes
        self.requests = requests
        self.ways = ways
        self._avoid = avoid
        self.undetermined: set[int] = set()
        """Activities a journey of which could not be read (MOTIS unavailable)."""
        self._segments: dict[datetime, int] = {}
        self._chains: dict[tuple[int, datetime], Chain | None] = {}
        self._events: dict[tuple[int, datetime], LocatedEvent | None] = {}
        self._links: dict[tuple[str, int, datetime], Passage | None] = {}
        """Direct ways by place left, activity and start (``link``)."""

    @property
    def nodes(self) -> Sequence[tuple[datetime, datetime]]:
        now = self.data.now
        return [(now, now), *((n.official.start, n.official.end) for n in self.fixed_nodes)]

    @property
    def avoid(self) -> Sequence[Interval]:
        return self._avoid

    def located(self, activity: int) -> bool:
        request = self.requests[activity]
        return request.place is not None or request.at_home

    def owner(self, node: int) -> int | None:
        waiting = self.fixed_nodes[node - 1].waiting if node > 0 else ""
        return next(
            (i for i, r in enumerate(self.requests) if waiting and r.activity_id == waiting), None
        )

    def _skip(self, activity: int, node: int, step: int) -> int:
        """The first fixed node from ``node`` on (``step``: the direction) that is not the
        activity's own session waiting for approval: its alternative ignores it."""
        own = self.requests[activity].activity_id
        while 0 <= node < len(self.fixed_nodes) and self.fixed_nodes[node].waiting == own:
            node += step
        return node

    def fixed(self, gap: int) -> Sequence[Passage]:
        return self.ways[gap]

    def _event(self, activity: int, start: datetime) -> LocatedEvent | None:
        key = (activity, start)
        if key not in self._events:
            self._events[key] = activity_event(self.data, self.requests[activity], start)
        return self._events[key]

    def _routed(self, activity: int, block: TravelBlock) -> list[TravelBlock] | None:
        """The journey when it is routed; None otherwise (impossible, or unknown: noted)."""
        if block.status is TravelStatus.ROUTED:
            return [block]
        if block.status is TravelStatus.UNKNOWN:
            self.undetermined.add(activity)
        return None

    def _reach(
        self,
        activity: int,
        origin: Place,
        target: LocatedEvent,
        not_before: datetime | None,
        after: str = "",
    ) -> list[TravelBlock] | None:
        if origin == target.place:
            return []
        return self._routed(activity, self.legs.outbound(origin, target, not_before, after=after))

    def _back(
        self, activity: int, last: LocatedEvent, stop: tuple[Place | None, datetime | None, str]
    ) -> list[TravelBlock] | None:
        where, by, anchor = stop
        if where is None or where == last.place:
            return []
        return self._routed(
            activity, self.legs.back(last, where, by or last.end + MAX_TRAVEL, anchor)
        )

    def _into(
        self,
        activity: int,
        origin: Place,
        node: _Node,
        not_before: datetime | None,
        after: str = "",
    ) -> list[Passage]:
        """The ways to a fixed node: on time, and late within the class tolerance when that
        departs later (the tolerance used)."""
        if origin == node.place:
            return [Passage()]
        on_time = utc(node.official.start - self.data.buffer)
        found: list[Passage] = []
        for target in [node.official, *([node.attended] if node.tolerant else [])]:
            legs = self._routed(
                activity, self.legs.outbound(origin, target, not_before, after=after)
            )
            if legs is None or legs[0].journey is None:
                continue
            late = max(timedelta(0), utc(legs[0].journey.arrival) - on_time)
            if target is node.attended and not late:
                continue  # the same journey as on time
            found.append(Passage.of(legs, late=late))
        return found

    def arrive(self, gap: int, activity: int, start: datetime) -> Sequence[Passage]:
        event = self._event(activity, start)
        if event is None:
            return []
        gap = self._skip(activity, gap - 1, -1) + 1
        if gap == 0:
            origin, after = first_origin(self.data, start, _origin(self.data, start))
            if origin is None:
                return []
            legs = self._reach(activity, origin, event, after)
            return [] if legs is None else [Passage.of(legs)]
        node = self.fixed_nodes[gap - 1]
        if utc(start) < utc(node.official.end):
            return []
        if node.place is None:  # unknown place: no journey, « point de départ inconnu »
            return [Passage()]
        stop = (
            leaving(self.data, node.attended, start)
            if node.stay is None
            else resuming(self.data, node.stay, start)
        )
        if stop is None:
            legs = self._reach(activity, node.place, event, node.attended.end, node.official.ref)
            if legs is None:
                return []
            return [Passage.of(legs, early=self._early(node, legs))]
        origin = _origin(self.data, start)
        if origin is None:
            return []
        found: list[Passage] = []
        for back, early in self._out_of(activity, node, stop):
            out = self._reach(activity, origin, event, _after(stop[1], back))
            if out is not None:
                found.append(Passage.of(back + out, early=early))
        return found

    @staticmethod
    def _early(node: _Node, legs: list[TravelBlock]) -> timedelta:
        """The class tolerance a way leaving ``node`` uses: its departure before the end."""
        return (
            max(timedelta(0), utc(node.official.end) - utc(legs[0].start)) if legs else timedelta(0)
        )

    def _out_of(
        self, activity: int, node: _Node, stop: tuple[Place | None, datetime | None, str]
    ) -> list[tuple[list[TravelBlock], timedelta]]:
        """The ways back from a fixed node to its stop: on time, and early within the class
        tolerance when that leaves earlier (the tolerance used)."""
        found: list[tuple[list[TravelBlock], timedelta]] = []
        early_end = utc(node.attended.end) != utc(node.official.end)
        for left in [node.official, *([node.attended] if early_end else [])]:
            back = self._back(activity, left, stop)
            if back is None:
                continue
            early = self._early(node, back)
            if left is not node.official and not early:
                continue  # the same journey as on time
            found.append((back, early))
        return found

    def leave(self, activity: int, start: datetime, gap: int) -> Sequence[Passage]:
        event = self._event(activity, start)
        if event is None or event.place is None:
            return []
        gap = self._skip(activity, gap, 1)
        following = self.fixed_nodes[gap] if gap < len(self.fixed_nodes) else None
        if following is not None and utc(event.end) > utc(following.official.start):
            return []
        if following is not None and following.stay is not None:
            following = None  # the end of a planned location: the chain stops before it
        stop = leaving(self.data, event, None if following is None else following.official.start)
        before = [] if stop is None else self._back(activity, event, stop)
        if before is None:
            return []
        if following is None or following.place is None:
            return [Passage.of(before)]
        if stop is None:
            origin: Place | None = event.place
            not_before: datetime | None = event.end
        else:
            origin = _origin(self.data, following.official.start)
            not_before = _after(stop[1], before)
        if origin is None:
            return []
        after = event.ref if stop is None else ""
        return [
            Passage.of(before) + way
            for way in self._into(activity, origin, following, not_before, after)
        ]

    def link(self, before: int, after: int, start: datetime) -> Passage | None:
        origin = _activity_place(self.data, self.requests[before], start)
        if origin is None:
            return None
        key = (origin.id, after, start)
        if key not in self._links:  # the same way from every activity at that place
            event = self._event(after, start)
            legs = None if event is None else self._reach(after, origin, event, None)
            self._links[key] = None if legs is None else Passage.of(legs)
        way = self._links[key]
        if way is None:
            return None
        ref = f"activity:{self.requests[before].activity_id}"
        blocks = tuple(replace(b, serves=(ref, *b.serves)) for b in way.blocks)
        return Passage(way.spans, way.early, way.late, blocks)

    def pause(self, activity: int, start: datetime, stay: bool) -> Passage | None:
        event, chain = self._event(activity, start), self.chain(activity, start)
        if event is None or chain is None:
            return None
        following = None if not stay or chain.stay is None else chain.stay + MINUTE
        stop = leaving(self.data, event, following)
        if stop is None or stop[0] is None or stay != stop[2].startswith("stay-in:"):
            return None
        legs = self._back(activity, event, stop)
        return None if legs is None else Passage.of(legs)

    def resume(self, activity: int, start: datetime) -> Passage | None:
        event, origin = self._event(activity, start), _origin(self.data, start)
        if event is None or origin is None:
            return None
        legs = self._reach(activity, origin, event, None)
        return None if legs is None else Passage.of(legs)

    def chain(self, activity: int, start: datetime) -> Chain | None:
        key = (activity, start)
        if key not in self._chains:
            self._chains[key] = self._chain(activity, start)
        return self._chains[key]

    def _chain(self, activity: int, start: datetime) -> Chain | None:
        data, tz = self.data, self.data.timezone
        request = self.requests[activity]
        end = start + request.duration
        base, after = _base(data, start), _base(data, end)
        if base is None or after is None:
            return None

        def segment(at: datetime) -> int:
            moment = last_change(at, data.stays, data.alternation)
            return self._segments.setdefault(utc(moment), len(self._segments))

        day_end = end_of_day(end.astimezone(tz).date(), tz)
        return Chain(
            segment(start),
            segment(end),
            after != base,
            any(utc(s.start) <= utc(end) < utc(s.end) for s in data.stays),
            min(
                (s.start for s in data.stays if utc(end) <= utc(s.start) < utc(day_end)),
                key=utc,
                default=None,
            ),
            request.at_home,
        )


def _gap_ways(nodes: list[_Node], official: Outings, tolerated: Outings) -> list[list[Passage]]:
    """The ways along each gap when nothing is inserted: the journeys of the fixed chain on
    time and with the class tolerance (when it changes them). A tolerance that makes a journey
    feasible is the only way. An impossible or unknown journey keeps the time it blocks from
    the attended times, as the current planner."""
    refs = ["", *(n.official.ref for n in nodes)]

    def legs(outings: Outings, gap: int) -> list[TravelBlock]:
        start, end = refs[gap], refs[gap + 1] if gap + 1 < len(refs) else None
        stay = nodes[gap - 1].stay if gap > 0 else None
        return sorted(
            (
                b
                for b in outings.travel
                if (b.returning and start and b.serves[:1] == (start,))
                or (stay is not None and _return(stay, b))
                or (end and not b.returning and b.anchor == f"to:{end}")
            ),
            key=lambda b: utc(b.start),
        )

    def passage(blocks: list[TravelBlock], gap: int) -> tuple[Passage, bool]:
        early = late = timedelta(0)
        if gap > 0 and nodes[gap - 1].tolerant:
            node = nodes[gap - 1]
            first = next((b for b in blocks if b.serves[:1] == (node.official.ref,)), None)
            if first is not None and first.journey is not None:
                early = max(timedelta(0), utc(node.official.end) - utc(first.journey.departure))
        if gap < len(nodes) and nodes[gap].tolerant:
            node = nodes[gap]
            into = next((b for b in blocks if b.anchor == f"to:{node.official.ref}"), None)
            if into is not None and into.journey is not None and into.event_start is not None:
                # The block ends ``buffer`` after the arrival when it is late (arrival_end).
                late = max(timedelta(0), utc(into.end) - utc(into.event_start))
        return Passage.of(blocks, early, late), all(b.status.feasible for b in blocks)

    ways: list[list[Passage]] = []
    for gap in range(len(refs)):
        on_time, ok = passage(legs(official, gap), gap)
        tolerant, tolerated_ok = passage(legs(tolerated, gap), gap)
        if ok:
            ways.append([on_time, *([tolerant] if tolerated_ok and tolerant != on_time else [])])
        else:
            ways.append([tolerant])
    return ways


def _return(stay: DeclaredStay, block: TravelBlock) -> bool:
    """Whether ``block`` is the return from a planned location at its end (``_base_changes``)."""
    return (
        block.returning
        and not block.serves
        and block.origin == stay.place
        and block.event_end is not None
        and utc(block.event_end) == utc(stay.end)
    )


def _probe(routing: Routing) -> RoutingUnavailableError | None:
    """The routing service's own probe (``check``), when it has one: why it is unavailable."""
    inner = routing.inner if isinstance(routing, AccessRouting) else routing
    check = getattr(inner, "check", None)
    try:
        if callable(check):
            check()
    except RoutingUnavailableError as exc:
        return exc
    return None


@dataclass(slots=True)
class _Circuit:
    """The fixed chain of one calculation and its circuit."""

    items: list[Commitment]
    """The commitments, and the sessions waiting for approval at their current slot."""
    outings: Outings
    official: Outings
    """The same chain on time (without the class tolerance)."""
    network: _Network
    waiting: set[str]

    def fixed(self, block: TravelBlock) -> bool:
        """Whether ``block`` is a journey of the circuit's gaps, not a change of base outside
        the chain: it serves an event, or returns from a planned location the chain starts
        again from (``_Node.stay``)."""
        return bool(block.serves) or any(_return(s, block) for s in self.outings.starts)

    def busy(self, data: PlanningInput) -> list[Interval]:
        """The time of the commitments (a waiting session: ``TravelNetwork.owner``), the
        uncertain periods, the held slots and the changes of base outside the chain."""
        changes = [
            Interval(b.start, b.end)
            for b in self.outings.travel
            if not self.fixed(b) and utc(b.end) > utc(b.start)
        ]
        return (
            [Interval(c.start, c.end) for c in self.items if c.ref not in self.waiting]
            + self.outings.uncertain
            + list(data.reserved)
            + changes
        )


def _circuit(
    data: PlanningInput,
    legs: _Legs,
    items: list[Commitment],
    requests: list[ActivityRequest],
    chain: Callable[..., Outings],
    waiting: set[str],
) -> _Circuit:
    outings = chain(items)
    official = chain(items, tolerance=False, starts=outings.starts)
    on_time = replace(data, class_tolerance=timedelta(0))
    nodes: list[_Node] = []
    for commitment in items:
        attended = _events(data, [commitment])
        if attended:
            own = commitment.ref.removeprefix("activity:") if commitment.ref in waiting else ""
            nodes.append(_Node(_events(on_time, [commitment])[0], attended[0], own))
    for stay in outings.starts:
        end = LocatedEvent(stay.end - MINUTE, stay.end, stay.place)
        nodes.append(_Node(end, end, stay=stay))
    nodes.sort(key=lambda n: utc(n.official.start))
    avoid = [
        Interval(e.start, e.end)
        for e in (_presence(c, data.class_tolerance) for c in items if c.ref not in waiting)
    ] + [*outings.uncertain, *data.reserved]
    ways = _gap_ways(nodes, official, outings)
    network = _Network(data, legs, nodes, requests, ways, avoid)
    return _Circuit(items, outings, official, network, waiting)


def plan(data: PlanningInput, routing: Routing) -> PlanningOutcome:
    """Plan with the journeys inside the model (module docstring)."""
    began = clock.perf_counter()
    tz, now = data.timezone, utc(data.now)
    tables = Tables(data, routing, failure=_probe(routing))
    legs = _Legs(data, tables)
    fixed = _current(data)
    issues, questions, due = _unknown_places(fixed)
    conflicts = find_conflicts(fixed, data.fixed_blocks, data.now)
    by_id = {r.activity_id: r for r in data.activities}
    on_time = replace(data, class_tolerance=timedelta(0))

    def chain(
        items: list[Commitment], *, tolerance: bool = True, starts: list[DeclaredStay] | None = None
    ) -> Outings:
        events = _events(data if tolerance else on_time, items)
        return route_outings(events, data, legs=legs, starts=starts)

    fixed, displaced, _ = _settle(fixed, chain)
    requests = _requests(data, fixed, displaced)
    circuit = _circuit(data, legs, fixed, requests, chain, set())
    moves = _moves(circuit, requests, {c.ref for c in displaced})
    # D2: a session waiting for approval keeps its journeys at its current slot.
    pending = [replace(c, kind=CommitmentKind.OTHER) for c in displaced] + [
        _waiting(by_id[a]) for a in sorted(moves)
    ]
    waiting = {c.ref for c in pending}
    if pending:
        requests = [
            replace(r, previous_start=None) if r.activity_id in moves else r for r in requests
        ]
        circuit = _circuit(data, legs, fixed + pending, requests, chain, waiting)
    items, outings, network = circuit.items, circuit.outings, circuit.network
    held = outings.uncertain + list(data.reserved)
    # The pinned blocks, against the chain on time (the class tolerance is the model's
    # decision; an unknown way back is not yet decided).
    kept_blocks, displaced_blocks = _pinned_blocks(
        data,
        [Interval(c.start, c.end) for c in items]
        + [
            Interval(b.start, b.end)
            for b in circuit.official.travel
            if utc(b.end) > utc(b.start) and not (b.returning and b.status is TravelStatus.UNKNOWN)
        ]
        + held,
    )
    problem = PlanningProblem(
        horizon=Interval(now, utc(data.horizon_end)),
        timezone=tz,
        availability=_study_windows(data),
        busy=circuit.busy(data),
        demands=list(data.demands),
        activities=[
            _flexible(r, outings, deadline=r.deadline is not None or r.task_id is None)
            for r in requests
        ],
        fixed_blocks=[b for b in data.fixed_blocks if utc(b.end) > now] + kept_blocks,
        preferences=data.preferences,
        previous_blocks=[b for b in data.previous_blocks if utc(b.start) >= now],
        training=data.training_preferences,
        temporary=data.temporary,
        activity_hours=data.activity_hours,
        classes=[ClassSlot(c.start, c.end, c.title) for c in fixed if c.kind in UNIVERSITY],
        sun=_daylight(data.alternation.residences[0]),
        travel=network,
    )
    result = solve(problem, time_limit_seconds=data.solver_seconds, started=began)
    if result.status is PlanStatus.NO_SOLUTION:
        issues.append(
            Issue(
                "no_answer",
                "",
                f"no answer within the solver time limit ({result.solver_status}): "
                "inconclusive, not a proof of impossibility; the previous plan is kept",
            )
        )
        return PlanningOutcome(
            OutcomeStatus.NO_SOLUTION,
            None,
            issues=issues,
            conflicts=conflicts,
            questions=questions + outings.questions,
            question_due={**due, **outings.question_due},
        )

    def publish(kept: set[str], final: PlanResult) -> Outings:
        """The journeys of the final plan: those the model reserved for the published chain
        (D1 aside), the sessions waiting for approval with theirs at their current slot."""
        chosen = {_key(b): b for _, _, passage in final.passages for b in passage.blocks}
        placed = [p for p in final.activities if p.activity_id in kept]
        events = _events(data, items) + [
            event
            for p in placed
            if (event := activity_event(data, by_id[p.activity_id], p.start)) is not None
        ]
        avoid = tuple(b.interval for b in final.blocks) + tuple(
            Interval(p.start, p.end) for p in placed
        )
        return route_outings(
            events, data, avoid=avoid, legs=_Legs(data, tables, chosen), starts=outings.starts
        )

    def conclude(placed: PlanResult, removed: set[str], moved: set[str]) -> PlanningOutcome:
        reported = [*issues]
        undetermined = {requests[i].activity_id for i in network.undetermined}
        for activity_id in sorted(undetermined & set(placed.unplaced)):
            title = by_id[activity_id].title
            reported.append(
                Issue(
                    "travel_clash", title, f"« {title} » : routage indéterminé ; séance non placée"
                )
            )
        return _conclude(
            data,
            problem,
            placed,
            items,
            by_id,
            publish,
            issues=reported,
            questions=[*questions],
            due=dict(due),
            conflicts=conflicts,
            displaced=displaced,
            moves=moved,
            removed=removed,
            displaced_blocks=displaced_blocks,
            kept_blocks=kept_blocks,
            fixed_travel=[
                Interval(b.start, b.end)
                for b in outings.travel
                if utc(b.end) > utc(b.start)
                and circuit.fixed(b)
                and not (b.returning and b.status is TravelStatus.UNKNOWN)
            ],
            waiting=waiting,
        )

    outcome = conclude(result, set(), moves)
    if not outcome.violations:
        return outcome
    # The validator decides last: the placed activities it names get one more resolution
    # within the remaining budget, their slots excluded, the solution as a hint.
    faulty = _faulty(outcome, result, by_id)
    if faulty and clock.perf_counter() - began < data.solver_seconds:
        slots = {p.activity_id: Interval(p.start, p.end) for p in result.activities}
        again = solve(
            replace(
                problem,
                activities=[
                    _excluded(a, slots[a.activity_id]) if a.activity_id in faulty else a
                    for a in problem.activities
                ],
            ),
            time_limit_seconds=data.solver_seconds,
            started=began,
            hint=result,
        )
        if again.status is not PlanStatus.NO_SOLUTION:
            repaired = conclude(again, set(), moves)
            if not repaired.violations:
                return repaired
            result, faulty = again, _faulty(repaired, again, by_id) or faulty
    # Faulty activities leave the plan: proposed without alternative when already planned.
    proposed = {a for a in faulty if by_id[a].previous_start is not None}
    stripped = replace(
        result,
        activities=[p for p in result.activities if p.activity_id not in proposed],
        unplaced=[*result.unplaced, *sorted(proposed)],
    )
    return conclude(stripped, faulty - proposed, moves | proposed)


def _waiting(request: ActivityRequest) -> Commitment:
    """A planned session whose slot can no longer be reached, at that slot (D2)."""
    start = request.previous_start
    assert start is not None  # noqa: S101 - a move of a planned session
    return Commitment(
        f"activity:{request.activity_id}",
        request.title,
        start,
        start + request.duration,
        CommitmentKind.OTHER,
        request.place,
        pinned=True,
        at_home=request.at_home,
    )


def _excluded(activity: FlexibleActivity, slot: Interval) -> FlexibleActivity:
    """The activity without the slot the validator refused."""
    windows = activity.allowed or (Interval(activity.earliest_start, activity.latest_end),)
    hole = Interval(slot.start, slot.start + timedelta(minutes=GRID_MINUTES))
    return replace(activity, allowed=tuple(p for w in windows for p in subtract(w, [hole])))


def _moves(circuit: _Circuit, requests: list[ActivityRequest], displaced: set[str]) -> set[str]:
    """Activities whose planned slot is free but can no longer be reached or left in time, by
    the travel tables, from its fixed neighbours or the planned activities around it in its
    gap: proposed (reason ``itinerary``)."""
    network = circuit.network
    busy = circuit.busy(network.data)
    nodes = network.fixed_nodes
    planned: dict[int, tuple[Interval, int]] = {}
    for index, request in enumerate(requests):
        start = request.previous_start
        if (
            start is None
            or f"activity:{request.activity_id}" in displaced
            or not network.located(index)
            or utc(start) < utc(network.data.now)
        ):
            continue
        slot = Interval(start, start + request.duration)
        if any(slot.overlaps(b) for b in busy):
            continue  # the slot itself is taken: an ordinary move
        gap = sum(1 for n in nodes if utc(n.official.end) <= utc(start))
        if gap < len(nodes) and utc(slot.end) > utc(nodes[gap].official.start):
            continue
        planned[index] = (slot, gap)

    def linked(before: int, after: int) -> bool:
        (left, gap), (slot, other) = planned[before], planned[after]
        if gap != other or utc(left.end) > utc(slot.start):
            return False
        way = network.link(before, after, slot.start)
        return way is not None and all(utc(s.start) >= utc(left.end) for s in way.spans[:1])

    return {
        requests[index].activity_id
        for index, (slot, gap) in planned.items()
        if not (network.arrive(gap, index, slot.start) or any(linked(j, index) for j in planned))
        or not (network.leave(index, slot.start, gap) or any(linked(index, j) for j in planned))
    }


def _faulty(
    outcome: PlanningOutcome, result: PlanResult, by_id: dict[str, ActivityRequest]
) -> set[str]:
    """Placed activities a violation names, by their identifiers (ref, or the validator's
    label: title and start)."""
    found: set[str] = set()
    for placed in result.activities:
        names = (
            f"activity:{placed.activity_id}",
            f"{by_id[placed.activity_id].title} {placed.start.isoformat()}",
        )
        if any(name in violation for violation in outcome.violations for name in names):
            found.add(placed.activity_id)
    return found


__all__ = ["Tables", "plan"]
