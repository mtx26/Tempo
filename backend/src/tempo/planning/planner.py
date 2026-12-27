"""The planner, with the journeys inside the single CP-SAT model (ARCHITECTURE.md §8): ``plan``
takes an ``engine.PlanningInput`` and gives an ``engine.PlanningOutcome``
(``planning.service.replan``).

1. Travel tables (``Tables``): for each pair of places and local date the calculation reads,
   the stored travel profile (``PlanningInput.profiles``), else one direct search of that day
   (realtime, through the access points); from the phone position, one direct search up to
   the departure look-ahead. Each is read or searched once. MOTIS unavailable (its probe at
   the start, or a search without answer): ``RoutingUnavailableError``, no plan (the published
   plan stays, ``planning.service.replan``). A request MOTIS refuses (``Answer.refused``) has
   no journey: impossible, its cause in the issue (``Tables.issue``).
2. One implementation of a journey (``_Legs``): the routing's choice read in the tables, the
   latest departure arriving ``buffer`` before an event, the earliest arrival at a stop, always
   on time (official times). The fixed chain (``engine.route_outings`` on the commitments,
   once the changes of base the user cannot make on time are made with the next commitment or
   change: ``engine.joined``, the input of the whole calculation) gives, for each gap between
   two fixed nodes, its journeys; the circuit (``_Network``) gives
   those of a located activity at each start, by the chain rules of ``route_outings``
   (``engine.leaving``, ``engine._start``, ``engine._since``). The end of a planned location
   the user is at then is a fixed node where the chain starts again (``_Node.stay``): an
   activity inserted before it leaves the user there by then (``engine._at_end``).
3. One CP-SAT model, its goals one after the other (``scheduler.solver``, budget
   ``PlanningInput.solver_seconds`` from the building of the model: the journeys sought
   before it take nothing from it).
4. Publication from the model's choices: ``route_outings`` on the final events gives the
   anchors, issues and questions, each journey being the one the model reserved
   (``PlanResult.passages``), never routed again. One exception, the tolerance: on an arc to or
   from a commitment whose lateness is tolerated, the journey may be exchanged, by the rule of
   ``travel.class_trip`` (a tolerance minute against ``TOLERANCE_PER_MINUTE`` minutes of travel
   and waiting), for one arriving up to the tolerance late or leaving that early, in the time
   the model kept for it and the commitment, crossing neither the study nor the placed
   activities; an arc impossible on time may so become feasible (``_Legs._publish``).
5. The independent validator decides last: a plan with violations is ``invalid``, nothing is
   published and the published plan stays (``planning.service.replan``). One resolution.
"""

import time as clock
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, TypeGuard

from tempo.const import DEPARTURE_LOOKAHEAD, JOURNEY_ALTERNATIVES, MAX_TRAVEL
from tempo.planning.engine import (
    MINUTE,
    ActivityRequest,
    Commitment,
    Exit,
    OutcomeStatus,
    Outings,
    PlanningInput,
    PlanningOutcome,
    _activity_place,
    _arrival_at,
    _at_end,
    _back_to,
    _base,
    _changes,
    _conclude,
    _current,
    _demand,
    _departure,
    _events,
    _last_change,
    _late,
    _leaves_from,
    _move,
    _origin,
    _since,
    _start,
    _taken,
    activity_event,
    evening,
    find_conflicts,
    home_tonight,
    joined,
    joins,
    leaving,
    route_outings,
    unreachable,
)
from tempo.planning.profiles import day_query
from tempo.scheduler.model import (
    Chain,
    Passage,
    Piece,
    PlanningProblem,
    PlanStatus,
    pieces,
)
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, end_of_day, utc
from tempo.transport.access import AccessRouting, Routing
from tempo.transport.itinerary import (
    Answer,
    Scorer,
    TravelProfile,
    TripQuery,
    TripResult,
    _move_direct,
    search,
)
from tempo.transport.location import DeclaredStay, LocatedEvent
from tempo.transport.places import Place
from tempo.transport.routing import Journey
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

type Key = tuple[str, str, date]
type Ranked = tuple[tuple[Any, ...], Journey]
type LegKey = tuple[bool, str, tuple[str, ...], str, str]
"""A journey's identity in the chain: returning?, anchor, what it serves, origin, destination."""


@dataclass(slots=True)
class _Level:
    """The journeys missing the same weight of soft trip conditions, by arrival and departure."""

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
    ranking): the latest departure arriving by an instant (``TravelProfile.trips`` from the
    later of the journey limit and the earliest departure) and the earliest arrival leaving
    after one. The trip conditions (``score``, one per route, ``Tables.scorer``): the weight of
    the soft ones missed ranks first, a strict one missed removes the journey."""

    def __init__(self, profile: TravelProfile, score: Scorer | None) -> None:
        self.profile = profile
        self.score = score
        found: dict[int, list[Journey]] = {}
        self.directs: list[tuple[Answer, Journey]] = []
        for answer in profile.answers:
            d1, d2, a1, a2 = answer.bounds
            for journey in answer.itineraries:
                departure, arrival = utc(journey.departure), utc(journey.arrival)
                if d1 <= departure <= d2 and a1 <= arrival <= a2:
                    missed = self._missed(answer, journey)
                    if missed is not None:
                        found.setdefault(missed, []).append(journey)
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

    def _missed(self, answer: Answer, journey: Journey) -> int | None:
        """The weight of the soft conditions it misses; None: not accepted (too long, or a
        strict condition missed)."""
        if answer.max_travel is not None and journey.duration > answer.max_travel:
            return None
        if self.score is None:
            return 0
        strict, missed = self.score(journey)
        return None if strict else missed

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
                missed = self._missed(answer, moved)
                if missed is None:
                    continue
                order = (
                    (-departure.timestamp(), moved.transfers, moved.duration)
                    if late
                    else (departure + walk.duration, moved.transfers, moved.duration)
                )
                key = (missed, *order)
                if best is None or key < best[0]:
                    best = (key, moved)
        return best

    def latest(self, deadline: datetime, not_before: datetime | None = None) -> Ranked | None:
        """The latest departure arriving by ``deadline`` within the door-to-door limit, not
        before ``not_before``, with its ranking key."""
        deadline = utc(deadline)
        low = deadline - self.profile.max_journey
        if not_before is not None:
            low = max(low, utc(not_before))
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
    """The journeys one calculation reads, per pair of places and local date (the profile,
    ``profile``), and their choices (``_Day``) per score of the trip conditions (``scorer``:
    the journeys of the activities with conditions of their own have theirs)."""

    def __init__(self, data: PlanningInput, routing: Routing) -> None:
        self.data = data
        self.routing = (
            routing
            if isinstance(routing, AccessRouting)
            else AccessRouting(routing, [], data.max_journey)
        )
        self.profiles: dict[Key, TravelProfile] = {}
        self.days: dict[tuple[Any, ...], _Day] = {}
        self.scores: dict[tuple[Any, ...], Scorer | None] = {}
        self.found: dict[tuple[Any, ...], Journey | None] = {}
        """The answers of ``latest`` and ``earliest``, read once."""

    def scorer(
        self, origin: Place, destination: Place, serves: Sequence[str], *, strict: bool = True
    ) -> Scorer | None:
        """The one score of the trip conditions of the journeys from ``origin`` to
        ``destination`` serving ``serves`` (``itinerary.TripConditions.scorer``), read by the
        model's tables and by the publication (``travel.class_trip``)."""
        scope = self.data.trips.scope(serves)
        key = (origin.id, destination.id, scope, strict)
        if key not in self.scores:
            self.scores[key] = self.data.trips.scorer(
                origin.id, destination.id, scope, strict=strict
            )
        return self.scores[key]

    def day(
        self,
        origin: Place,
        destination: Place,
        day: date,
        serves: Sequence[str] = (),
        *,
        strict: bool = True,
    ) -> _Day:
        """The choices of ``day`` for the journeys serving ``serves`` (``strict`` False: the
        strict trip conditions ignored, ``issue``)."""
        key = (origin.id, destination.id, day, self.data.trips.scope(serves), strict)
        if key not in self.days:
            self.days[key] = _Day(
                self.profile(origin, destination, day),
                self.scorer(origin, destination, serves, strict=strict),
            )
        return self.days[key]

    def profile(self, origin: Place, destination: Place, day: date) -> TravelProfile:
        """The journeys of ``day``: its profile, else one search (``RoutingUnavailableError``
        when MOTIS is unavailable)."""
        key = (origin.id, destination.id, day)
        if key in self.profiles:
            return self.profiles[key]
        stored = (
            self.data.profiles(self.routing, origin, destination, day)
            if self.data.profiles is not None and origin.id != GPS
            else None
        )
        if stored is None:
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
            stored = TravelProfile(
                origin.coordinates,
                destination.coordinates,
                tuple(search(self.routing, query)),
                self.routing.max_journey,
            )
        self.profiles[key] = stored
        return stored

    def _day_of(self, origin: Place, instant: datetime) -> date:
        if origin.id == GPS:
            return utc(self.data.now).astimezone(self.data.timezone).date()
        return utc(instant).astimezone(self.data.timezone).date()

    def _dates(self, origin: Place, first: datetime, last: datetime) -> list[date]:
        """The days of the tables of the departures from ``first`` to ``last``: one, or two
        across midnight (a window never reaches 24 h: the journey limit, or a stop the same
        day)."""
        day = self._day_of(origin, first)
        days = (self._day_of(origin, last) - day).days
        return [day + timedelta(days=n) for n in range(days + 1)]

    def _tables(
        self,
        origin: Place,
        destination: Place,
        first: datetime,
        last: datetime,
        serves: Sequence[str],
        strict: bool,
    ) -> list[_Day]:
        """The tables of the departures from ``first`` to ``last`` (``_dates``)."""
        return [
            self.day(origin, destination, d, serves, strict=strict)
            for d in self._dates(origin, first, last)
        ]

    def latest(
        self,
        origin: Place,
        destination: Place,
        deadline: datetime,
        not_before: datetime | None,
        serves: Sequence[str],
        *,
        strict: bool = True,
    ) -> Journey | None:
        scope = self.data.trips.scope(serves)
        key = (origin.id, destination.id, deadline, not_before, scope, strict)
        if key not in self.found:
            low = deadline - self.routing.max_journey
            tables = self._tables(origin, destination, low, deadline - MINUTE, scope, strict)
            self.found[key] = _best(t.latest(deadline, not_before) for t in tables)
        return self.found[key]

    def earliest(
        self,
        origin: Place,
        destination: Place,
        after: datetime,
        until: datetime,
        serves: Sequence[str],
        *,
        strict: bool = True,
    ) -> Journey | None:
        scope = self.data.trips.scope(serves)
        key = (origin.id, destination.id, after, until, scope, strict)
        if key not in self.found:
            tables = self._tables(origin, destination, after, until, scope, strict)
            self.found[key] = _best(t.earliest(after, until) for t in tables)
        return self.found[key]

    def issue(
        self,
        code: str,
        when: datetime,
        origin: Place,
        destination: Place,
        what: str,
        departures: tuple[datetime, datetime],
        serves: Sequence[str],
        relaxed: Callable[[], Journey | None],
    ) -> Issue:
        """An impossible journey of this pair at ``when``, its subject the journey label (UTC,
        the stable identity of the issue), its text in French and local time; with why the
        routing refused one of the searches of its tables (the days of ``departures``,
        ``_dates``) if it did (``Answer.refused``: no journey, not an outage), and the strict
        trip conditions that removed the journey found without them (``relaxed``: the same
        choice with ``strict=False``, made only then)."""
        profiles = (
            self.profiles.get((origin.id, destination.id, day))
            for day in self._dates(origin, *departures)
        )
        refused = next(
            (a.refused for p in profiles if p is not None for a in p.answers if a.refused),
            None,
        )
        tz = self.data.timezone
        text = self.point(what, origin, destination, when)
        text += "" if refused is None else f" ({refused})"
        strict = [
            c for c in self.data.trips.of(origin.id, destination.id, serves) if c.weight is None
        ]
        if strict and (found := relaxed()) is not None:
            names = [c.label for c in strict if c.missed(found, tz)]
            text += f" ; exclu par la condition de trajet stricte {', '.join(names)}"
        return Issue(code, journey_label(origin, destination, when), text, when)

    def point(self, what: str, origin: Place, destination: Place, when: datetime) -> str:
        """The text of a point about the journey of this pair at ``when``: in French, local
        time."""
        local = when.astimezone(self.data.timezone)
        return f"{what} : {origin.name} → {destination.name}, le {local:%d/%m} à {local:%H:%M}"

    def trips(
        self,
        origin: Place,
        destination: Place,
        query: TripQuery,
        rank: Callable[[Journey], Any] | None,
    ) -> TripResult:
        """The journeys of ``query`` in the tables of the days its departures span (one, or
        two across midnight), ranked as ``find_trips`` ranks them."""
        d1, d2, _, _ = query.bounds(self.routing.max_journey)
        days = self._dates(origin, d1, d2)
        answers = tuple(a for d in days for a in self.profile(origin, destination, d).answers)
        profile = TravelProfile(
            origin.coordinates, destination.coordinates, answers, self.routing.max_journey
        )
        return profile.trips(query, rank=rank)


def _serves(event: LocatedEvent) -> tuple[str, ...]:
    """What the way back from ``event`` serves."""
    return (event.ref,) if event.ref else ()


def _toward(after: str, target: LocatedEvent) -> tuple[str, ...]:
    """What the journey to ``target`` serves, leaving the event ``after`` (its ref, or "")."""
    return tuple(r for r in (after, target.ref) if r)


def _best(found: Iterable[Ranked | None]) -> Journey | None:
    """The best-ranked of the journeys found in each table."""
    ranked = [r for r in found if r is not None]
    return min(ranked, key=lambda r: r[0])[1] if ranked else None


def _left(events: Iterable[LocatedEvent]) -> datetime:
    """When the user may leave ``events``: once the attended part of each is over (its end less
    its tolerance)."""
    return max((e.end - e.tolerance for e in events), key=utc)


def _unsought(not_before: datetime | None, deadline: datetime) -> TypeGuard[datetime]:
    """Whether no journey is sought (``_Legs.outbound``): the user may leave no earlier than
    the time to leave by (``not_before``), so none arrives on time."""
    return not_before is not None and utc(not_before) >= utc(deadline)


def _held(not_before: datetime | None, deadline: datetime, now: datetime) -> TypeGuard[datetime]:
    """Whether no journey is sought because the user is held where they leave from until a
    time after now: its point says until when (decision 2 of the user on issue #21, 19/12).
    Free from now, the user is only late and the point says « Correspondance impossible »."""
    return _unsought(not_before, deadline) and utc(not_before) > utc(now)


def _reached(events: Iterable[LocatedEvent]) -> datetime:
    """When the user must be at ``events``: before the attended part of each begins (its start
    and its tolerance)."""
    return min((e.start + e.tolerance for e in events), key=utc)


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
        anchor: str = "",
    ) -> TravelBlock:
        """To ``target`` (``after``: the ref of the event it leaves): the latest departure
        arriving ``buffer`` (by default ``PlanningInput.buffer``) before its start, not before
        ``not_before``. Impossible, the block keeps the time it may take."""
        place = target.place
        assert place is not None  # noqa: S101 - unknown places are never routed
        buffer = self.data.buffer if buffer is None else buffer
        deadline = target.start - buffer
        serves = _toward(after, target)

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
                serves=serves,
                event_title=target.title,
                event_start=target.start,
                anchor=f"to:{target.ref}" if target.ref else anchor,
            )

        worst = deadline - self.data.max_journey
        gap_start = worst if not_before is None else max(not_before, worst, key=utc)
        if _unsought(not_before, deadline):
            return block(not_before, target.start, TravelStatus.IMPOSSIBLE)
        journey = self.tables.latest(origin, place, deadline, not_before, serves)
        if journey is None:
            return block(gap_start, target.start, TravelStatus.IMPOSSIBLE)
        return block(
            journey.departure,
            arrival_end(journey, target.start, buffer),
            TravelStatus.ROUTED,
            journey,
        )

    def back(
        self,
        last: LocatedEvent,
        where: Place,
        by: datetime,
        anchor: str,
    ) -> TravelBlock:
        """From ``last`` to its stop ``where``: the earliest arrival by ``by`` leaving after its
        end. Impossible, the block keeps the time it may take (none: no time left)."""
        origin = last.place
        assert origin is not None  # noqa: S101 - unknown places are never routed
        start = last.end
        journey = None
        status = TravelStatus.IMPOSSIBLE
        end = start
        if utc(by) > utc(start):
            journey = self.tables.earliest(origin, where, start, by, _serves(last))
            if journey is not None:
                start, end, status = journey.departure, journey.arrival, TravelStatus.ROUTED
            else:
                end = min(by, last.end + self.data.max_journey, key=utc)
        return TravelBlock(
            start,
            end,
            origin,
            where,
            status,
            journey,
            returning=True,
            serves=_serves(last),
            event_end=last.end,
            anchor=anchor,
        )

    def __call__(
        self,
        events: Iterable[LocatedEvent],
        *,
        buffer: timedelta | None = None,
        start_place: Place | None = None,
        end_place: Place | None = None,
        return_by: datetime | None = None,
        avoid: tuple[Interval, ...] = (),
        earliest_departure: datetime | None = None,
        anchor: str = "",
        on_time: bool = False,
    ) -> TravelPlan:
        """The journeys of one part of the chain (``engine.Legs``): from ``start_place`` through
        ``events`` to ``end_place``, by ``return_by``, arriving ``buffer`` (by default
        ``PlanningInput.buffer``) before each event; read in the tables, nothing published
        before is kept. ``on_time``: as the model has them, never exchanged within the
        tolerance at the publication (``_publish``), for a rule judged on them
        (``engine._back_to``)."""
        chosen = self.chosen is not None and not on_time
        buffer = self.data.buffer if buffer is None else buffer
        max_journey = self.data.max_journey
        plan = TravelPlan()
        ordered = sorted((e for e in events if e.place is not None), key=lambda e: utc(e.start))
        if not ordered:
            return plan

        def reach(origin: Place, target: LocatedEvent, before: LocatedEvent | None) -> None:
            assert target.place is not None  # noqa: S101 - filtered above
            after = "" if before is None else before.ref
            not_before = earliest_departure if before is None else before.end
            serves = _toward(after, target)
            way = f"to:{target.ref}" if target.ref else anchor
            block = self._taken((False, way, serves, origin.id, target.place.id))
            if block is None:
                block = self.outbound(
                    origin,
                    target,
                    not_before,
                    after=after,
                    buffer=buffer,
                    anchor=anchor,
                )
            label = journey_label(origin, target.place, target.start - buffer)
            if chosen:
                # With the tolerance: leaving ``before`` that early, arriving that late, never
                # within the attended part of another event of the part (commitments at once).
                index = ordered.index(target)
                left = None if before is None else _left(ordered[:index])
                worst = target.start - buffer - max_journey
                lowest = worst if not_before is None else max(left or not_before, worst, key=utc)
                latest = _reached(ordered[index:]) - buffer
                found = class_trip(
                    origin,
                    target.place,
                    depart_after=lowest,
                    arrive_before=latest,
                    official_end=None if before is None else before.end,
                    official_start=target.start,
                    buffer=buffer,
                    avoid=avoid,
                    preference=self.tables.scorer(origin, target.place, serves),
                )
                # No earlier than the model's departure, or the tolerance of ``before`` when
                # the model leaves it at its end.
                leaves = before is not None and utc(block.start) <= utc(before.end)
                early = before is not None and left is not None and utc(left) < utc(before.end)
                late = utc(latest) > utc(target.start - buffer)
                block = self._publish(
                    plan,
                    block,
                    label,
                    found,
                    window=(lowest if leaves else block.start, latest) if early or late else None,
                    ends=lambda j: arrival_end(j, target.start, buffer),
                    avoid=avoid,
                )
            plan.blocks.append(block)
            if block.status is not TravelStatus.IMPOSSIBLE:
                return
            place, deadline = target.place, target.start - buffer
            if _held(not_before, deadline, self.data.now):  # held: none sought on time
                free = not_before.astimezone(self.data.timezone)
                text = self.tables.point(
                    f"Pas libre avant le {free:%d/%m} à {free:%H:%M}", origin, place, deadline
                )
                plan.issues.append(Issue("impossible_connection", label, text, deadline))
            else:
                plan.issues.append(
                    self.tables.issue(
                        "impossible_connection",
                        deadline,
                        origin,
                        place,
                        "Correspondance impossible",
                        (deadline - max_journey, deadline - MINUTE),
                        serves,
                        lambda: self.tables.latest(
                            origin, place, deadline, not_before, serves, strict=False
                        ),
                    )
                )

        first = ordered[0]
        if start_place is not None and start_place != first.place:
            reach(start_place, first, None)
        before = first  # the event ending last so far (commitments at once: the longest)
        for current in ordered[1:]:
            if before.place != current.place:
                assert before.place is not None  # noqa: S101 - filtered above
                reach(before.place, current, before)
            before = max(before, current, key=lambda e: utc(e.end))
        last = max(ordered, key=lambda e: utc(e.end))
        if end_place is None or end_place == last.place:
            return plan
        assert last.place is not None  # noqa: S101 - filtered above
        until = return_by or last.end + MAX_TRAVEL
        origin, serves = last.place, _serves(last)
        key = (True, anchor, serves, origin.id, end_place.id)
        block = self._taken(key) or self.back(last, end_place, until, anchor)
        label = journey_label(last.place, end_place, last.end)
        if chosen:
            # With the tolerance: leaving ``last`` that early, arriving no later than the model.
            lowest = utc(_left(ordered))
            found = class_trip(
                last.place,
                end_place,
                depart_after=lowest,
                arrive_before=until,
                official_end=utc(last.end),
                official_start=None,
                buffer=buffer,
                avoid=avoid,
                preference=self.tables.scorer(origin, end_place, serves),
            )
            block = self._publish(
                plan,
                block,
                label,
                found,
                window=(lowest, block.end) if lowest < utc(last.end) else None,
                ends=lambda j: j.arrival,
                avoid=avoid,
            )
        routed = block.status is TravelStatus.ROUTED
        if not routed:
            plan.issues.append(
                self.tables.issue(
                    "no_return",
                    last.end,
                    origin,
                    end_place,
                    "Aucun trajet de retour",
                    (last.end, until),
                    serves,
                    lambda: self.tables.earliest(
                        origin, end_place, last.end, until, serves, strict=False
                    ),
                )
            )
        plan.blocks.append(block)  # impossible, even with no time: the user's place unknown
        return plan

    def _taken(self, key: LegKey) -> TravelBlock | None:
        return None if self.chosen is None else self.chosen.get(key)

    def _publish(
        self,
        plan: TravelPlan,
        block: TravelBlock,
        label: str,
        found: tuple[TripQuery, Callable[[Journey], Any] | None] | None,
        *,
        window: tuple[datetime, datetime] | None,
        ends: Callable[[Journey], datetime],
        avoid: tuple[Interval, ...],
    ) -> TravelBlock:
        """The journey the model reserved (``block``) as published, with its alternatives
        (``found``: the search of the arc within its tolerated bounds and its ranking,
        ``travel.class_trip``; None: those bounds are empty) and its live notices. On an arc to
        or from a commitment whose lateness is tolerated, ``window``: the time the model kept for
        it and that commitment (leaving no earlier than the model, or the tolerance of the event
        it leaves at its end; arriving no later than the model, or the tolerance of the event it
        reaches). The best journey leaving and arriving within it whose block (``ends``: when it
        ends) crosses nothing of ``avoid`` (the study and the placed activities) replaces it; an
        arc impossible on time may so become feasible. Still impossible: unchanged."""
        if found is None or (block.status is TravelStatus.IMPOSSIBLE and window is None):
            return block  # impossible on time, and nothing tolerated (empty bounds: only then)
        journeys = self.tables.trips(block.origin, block.destination, *found).journeys
        if window is not None:
            first, last = window
            free = next(
                (
                    j
                    for j in journeys
                    if utc(first) <= utc(j.departure)
                    and utc(j.arrival) <= utc(last)
                    and not any(
                        utc(j.departure) < utc(w.end) and utc(w.start) < utc(ends(j)) for w in avoid
                    )
                ),
                None,
            )
            if free is not None and free != block.journey:
                block = replace(
                    block,
                    start=free.departure,
                    end=ends(free),
                    journey=free,
                    status=TravelStatus.ROUTED,
                )
        journey = block.journey
        if journey is None:
            return block
        journey_warnings(plan, journey, label)
        return replace(
            block,
            alternatives=tuple(j for j in journeys if j != journey)[:JOURNEY_ALTERNATIVES],
        )


@dataclass(frozen=True, slots=True)
class _Node:
    """A fixed located node of the circuit."""

    event: LocatedEvent
    stay: DeclaredStay | None = None
    """The planned location whose end it is (``Outings.starts``): no journey into it, the
    chain starts again there."""

    @property
    def place(self) -> Place | None:
        return self.event.place


class _Network:
    """The open circuit of one calculation (``scheduler.model.TravelNetwork``): every journey
    is a block of ``_Legs``. Its activities are the sessions placed at enumerated starts
    (``scheduler.model.pieces``), each with the request of its activity."""

    def __init__(
        self,
        data: PlanningInput,
        legs: _Legs,
        nodes: list[_Node],
        items: list[tuple[ActivityRequest, Piece]],
        ways: list[Passage],
        avoid: list[Interval],
        moves: frozenset[str],
    ) -> None:
        self.data = data
        self.legs = legs
        self.fixed_nodes = nodes
        self.items = items
        self.ways = ways
        self._avoid = avoid
        self.moves = moves
        """The anchors of the changes of base outside the fixed chain (busy time,
        ``_Circuit.busy``)."""
        self._segments: dict[datetime, int] = {}
        self._chains: dict[tuple[int, datetime], Chain | None] = {}
        self._events: dict[tuple[int, datetime], LocatedEvent | None] = {}
        self._backs: dict[tuple[int, datetime], tuple[Place | None, datetime]] = {}
        """Where the user goes back after an activity by start (``_returns``)."""
        self._returned: dict[tuple[int, datetime], tuple[datetime, datetime | None] | None] = {}
        """The way back by activity and start (``returns``), read by the rule of the way back
        and for the night (``solver._backs``, ``solver._later``): its arrival computed once."""
        self._resumed: dict[tuple[int, datetime], Passage | None] = {}
        """Ways from the base by activity and start (``resume``)."""
        self._links: dict[tuple[str, int, datetime, tuple[str, ...]], Passage | None] = {}
        """Direct ways by place left, activity, start and the trip conditions of the activity
        left (``link``)."""

    @property
    def nodes(self) -> Sequence[tuple[datetime, datetime]]:
        now = self.data.now
        return [(now, now), *((n.event.start, n.event.end) for n in self.fixed_nodes)]

    @property
    def avoid(self) -> Sequence[Interval]:
        return self._avoid

    def located(self, activity: int) -> bool:
        return self.items[activity][0].located

    def fixed(self, gap: int) -> Passage:
        return self.ways[gap]

    def _event(self, activity: int, start: datetime) -> LocatedEvent | None:
        key = (activity, start)
        if key not in self._events:
            request, piece = self.items[activity]
            self._events[key] = activity_event(self.data, request, piece.ref, start, piece.duration)
        return self._events[key]

    def _reach(
        self, origin: Place, target: LocatedEvent, not_before: datetime | None, after: str = ""
    ) -> list[TravelBlock] | None:
        """The way from ``origin`` to ``target``, leaving no earlier than ``not_before``: none
        already there, if there by its start. None: impossible."""
        if origin == target.place:
            return [] if not_before is None or utc(not_before) <= utc(target.start) else None
        return _routed(self.legs.outbound(origin, target, not_before, after=after))

    def _into(
        self,
        target: LocatedEvent,
        not_before: datetime | None,
        origin: Place | None = None,
        after: str = "",
    ) -> list[TravelBlock] | None:
        """The way into ``target``, its own way first (``route_outings``): none when the user
        goes there by their own means, from its departure place when it has one, else from
        ``origin`` (``after``: the event it leaves), by default from the declared base before it
        (``engine._origin``); from the base and from its departure place once the user is at
        that base (``engine._since``). None: impossible."""
        if not target.travel_to:
            return []
        if target.depart_from is not None or origin is None:
            origin = target.depart_from or _origin(self.data, target.start, not_before)
            not_before = _since(self.data, target.start, not_before, self.legs)
            after = ""
        return None if origin is None else self._reach(origin, target, not_before, after)

    def _back(self, last: LocatedEvent, stop: Exit) -> tuple[list[TravelBlock], datetime] | None:
        """The way from ``last`` to its stop and when the user is free there, as the chain
        has it (the end of a part, ``route_outings``): once that base is theirs when the rule
        of the way back passed the one at its end (``engine._late``). None: impossible."""
        where, by, anchor = stop
        free = by or last.end
        if where is None or where == last.place:
            late = None if by is not None else _late(self.data, where, free)
            return [], late or free
        block = self.legs.back(last, where, by or last.end + MAX_TRAVEL, anchor)
        way = _routed(block)
        if way is None:
            return None
        late = None if by is not None else _late(self.data, where, block.end)
        return way, max(free, block.end, late or block.end, key=utc)

    def _joined(
        self,
        last: LocatedEvent,
        following: datetime | None,
        stop: Exit | None,
        way: tuple[list[TravelBlock], datetime],
    ) -> tuple[list[TravelBlock], datetime] | None:
        """``way`` (the way to ``stop``, ``engine.leaving``, and when the user is free there)
        and, when the user goes back to the base before a planned location beginning next
        (``stay-in:``, the next event starting at ``following``), the journey of that change of
        base when the fixed chain has none (``moves``). None: impossible."""
        if stop is None or stop[2] != f"home:{last.ref}":
            return way
        tz = self.data.timezone
        day_end = end_of_day(evening(last.end, tz), tz)
        limit = min(following or day_end, day_end, key=utc)
        stay = min(
            (
                s
                for s in self.data.stays
                if utc(last.end) <= utc(s.start) < utc(limit) and s.start in _changes(self.data)
            ),
            key=lambda s: utc(s.start),
            default=None,
        )
        if stay is None or f"stay-in:{stay.ref}" in self.moves or _taken(self.data, stay.start):
            return way
        blocks, free = way
        move = _move(self.data, stay.start, self.legs, free).blocks
        if not move or any(b.status is not TravelStatus.ROUTED for b in move):
            return None
        return blocks + list(move), max(free, move[-1].end, key=utc)

    def _impossible(self, gap: int, returning: bool) -> list[TravelBlock]:
        """The journeys of the fixed chain along ``gap`` that are impossible whatever is
        inserted (reported as they are): they forbid nothing placed around them (#63)."""
        return [
            b
            for b in self.fixed(gap).blocks
            if b.status is not TravelStatus.ROUTED and b.returning == returning
        ]

    def arrive(self, gap: int, activity: int, start: datetime) -> Passage | None:
        event = self._event(activity, start)
        if event is None:
            return None
        if gap == 0:  # the first journey of the plan, as the chain's first part
            origin, known, after = _start(self.data, event, [], None, self.legs)
            if not known:
                return Passage()
            legs = None if origin is None else self._reach(origin, event, after)
            return None if legs is None else Passage.of(legs)
        # The chain goes on from the node ending last (commitments at once: the longest).
        node = max(self.fixed_nodes[:gap], key=lambda n: utc(n.event.end))
        if utc(start) < utc(node.event.end):
            return None
        if node.stay is None:
            stop = leaving(self.data, node.event, event, self.legs)
        elif _leaves_from(self.data, event, None, [node.stay], self.legs):
            stop = None  # directly from there, instead of its return
        else:  # its return (``engine._base_changes``), then from the base
            stop = (_base(self.data, node.stay.end), None, f"stay-out:{node.stay.ref}")
        kept = self._impossible(gap, True)
        if stop is None:
            legs = self._into(event, node.event.end, node.place, node.event.ref)
            if legs is None and all(b.destination == event.place for b in kept):
                legs = kept or None  # that very journey: the way back, to where it is held
            return None if legs is None else Passage.of(legs)
        back = self._back(node.event, stop)
        if back is None and kept:
            back = kept, max((b.end for b in kept), key=utc)
        out = None if back is None else self._into(event, back[1])
        return None if back is None or out is None else Passage.of(back[0] + out)

    def leave(self, activity: int, start: datetime, gap: int) -> Passage | None:
        event = self._event(activity, start)
        if event is None or event.place is None:
            return None
        following = self.fixed_nodes[gap] if gap < len(self.fixed_nodes) else None
        if following is not None and utc(event.end) > utc(following.event.start):
            return None
        stay = None if following is None else following.stay
        if stay is not None:
            following = None  # the end of a planned location: the chain stops before it
        after = None if following is None else following.event
        stop = leaving(self.data, event, after, self.legs)
        back = ([], event.end) if stop is None else self._back(event, stop)
        way = (
            None
            if back is None
            else self._joined(event, None if after is None else after.start, stop, back)
        )
        if way is None:
            return None
        before, free = way
        if stay is not None:  # the user is there when it ends (the node), or not inserted here
            ended = (event, before[-1] if before else None, free)
            return Passage.of(before) if _at_end(self.data, stay, ended) else None
        if following is None:
            return Passage.of(before)
        if stop is None:
            into = self._into(following.event, event.end, event.place, event.ref)
        else:
            into = self._into(following.event, free)
        into = into if into is not None else self._impossible(gap, False) or None
        return None if into is None else Passage.of(before + into)

    def link(self, before: int, after: int, start: datetime) -> Passage | None:
        request, piece = self.items[before]
        origin = _activity_place(self.data, request, start)
        event = self._event(after, start)
        if origin is None or event is None:
            return None
        if not (request.travel_back and event.travel_to and event.depart_from is None):
            # Not from ``before``: from its base once it ends (back by the user's own means),
            # none, or from the departure place of ``after``: the same way from every activity.
            return self.resume(after, start)
        ref = piece.ref
        own = self.data.trips.scope((ref,))  # its own trip conditions: its way only
        key = (origin.id, after, start, own)
        if key not in self._links:  # else the same way from every activity at that place
            legs = self._reach(origin, event, None, ref)
            self._links[key] = None if legs is None else Passage.of(legs)
        way = self._links[key]
        if way is None or own:
            return way
        return Passage(
            way.spans,
            tuple(replace(b, serves=(ref, *b.serves[1:])) for b in way.blocks),
        )

    def pause(self, activity: int, start: datetime, stay: bool) -> Passage | None:
        event, chain = self._event(activity, start), self.chain(activity, start)
        if event is None or chain is None:
            return None
        following = (
            None
            if not stay or chain.stay is None
            else LocatedEvent(chain.stay + MINUTE, chain.stay + 2 * MINUTE, None)
        )
        stop = leaving(self.data, event, following, self.legs)
        if not stay and not chain.straddle and event.travel_back:
            # Back to a base, whatever later (``engine._back_to``): the model decides when
            # (``Chain.home_tonight`` for the night, ``returns`` within the day and for the
            # period of that base at night).
            day = evening(event.end, self.data.timezone).isoformat()
            place, since = self._returns(activity, start)
            by = since if joins(self.data, event.end, since) else None  # as ``leaving``
            stop = (place, by, f"home:{day}")
        taken = stop is not None and stop[0] is None and stop[1] is not None
        if taken and event.travel_back:  # to the new base with no journey (``engine._taken``)
            return Passage()
        if stop is None or stop[0] is None:
            return None
        if stay != stop[2].startswith("stay-in:") and stop[2] != f"home:{event.ref}":
            return None
        back = self._back(event, stop)
        way = (
            None
            if back is None
            else self._joined(event, None if following is None else following.start, stop, back)
        )
        return None if way is None else Passage.of(way[0])

    def _returns(self, activity: int, start: datetime) -> tuple[Place | None, datetime]:
        """The base the user goes back to after the activity starting at ``start`` whatever
        later (``engine._back_to`` with no following event, unlike the chain: never a later
        base for want of transport to that of the evening, issue #21), and when it is in
        force. The bases before the last change preceding the next activity are those the chain
        decides; that last one the model judges itself, its period and arrival against the
        departure of that activity (``returns``, ``departs``, ``solver._rule``).

        At night the chain stops at the next event and keeps the last base before it even with
        no transport (``engine.leaving``, issue #21); this way back is shared by every activity
        that may follow (one ``home`` stop per activity, ``solver._stop``) and never knows
        which one: the solver keeps it only before an activity beginning after its change
        (``solver._later``), where both are one; never to a later base the chain would not
        take."""
        key = (activity, start)
        if key not in self._backs:
            event = self._event(activity, start)
            assert event is not None  # noqa: S101 - located
            self._backs[key] = _back_to(self.data, event, None, self.legs)
        return self._backs[key]

    def returns(self, activity: int, start: datetime) -> tuple[datetime, datetime | None] | None:
        key = (activity, start)
        if key not in self._returned:
            event = self._event(activity, start)
            found = None
            if event is not None and event.travel_back:
                place, since = self._returns(activity, start)
                if place is not None:
                    arrival = _arrival_at(self.data, event, place, self.legs)
                    found = _last_change(self.data, since), arrival
            self._returned[key] = found
        return self._returned[key]

    def departs(self, activity: int, start: datetime) -> tuple[datetime, datetime | None]:
        event = self._event(activity, start)
        moment = _last_change(self.data, start - MINUTE)
        return moment, None if event is None else _departure(self.data, event, self.legs)

    def resume(self, activity: int, start: datetime) -> Passage | None:
        key = (activity, start)
        if key not in self._resumed:
            event = self._event(activity, start)
            legs = None if event is None else self._into(event, None)
            self._resumed[key] = None if legs is None else Passage.of(legs)
        return self._resumed[key]

    def chain(self, activity: int, start: datetime) -> Chain | None:
        key = (activity, start)
        if key not in self._chains:
            self._chains[key] = self._chain(activity, start)
        return self._chains[key]

    def _chain(self, activity: int, start: datetime) -> Chain | None:
        data, tz = self.data, self.data.timezone
        request, piece = self.items[activity]
        end = start + piece.duration
        base, after = _base(data, start), _base(data, end)
        if base is None or after is None:
            return None

        def segment(at: datetime) -> int:
            moment = _last_change(data, at)
            return self._segments.setdefault(utc(moment), len(self._segments))

        if not request.travel_back:  # nothing after it but its base (``engine.leaving``)
            return Chain(segment(start), segment(end), False, False, None, request.at_home)
        day_end = end_of_day(evening(end, tz), tz)
        return Chain(
            segment(start),
            segment(end),
            after != base,
            home_tonight(data, end),
            min(
                (s.start for s in data.stays if utc(end) <= utc(s.start) < utc(day_end)),
                key=utc,
                default=None,
            ),
            request.at_home,
        )


def _routed(block: TravelBlock) -> list[TravelBlock] | None:
    """The journey when it is routed; None otherwise (impossible)."""
    return [block] if block.status is TravelStatus.ROUTED else None


def _gap_ways(nodes: list[_Node], outings: Outings) -> list[Passage]:
    """The way along each gap when nothing is inserted: the journeys of the fixed chain. An
    impossible journey keeps the time it blocks."""
    refs = ["", *(n.event.ref for n in nodes)]

    def legs(gap: int) -> list[TravelBlock]:
        start, end = refs[gap], refs[gap + 1] if gap + 1 < len(refs) else None
        stay = nodes[gap - 1].stay if gap > 0 else None
        return sorted(
            (
                b
                for b in outings.travel
                if (b.returning and start and b.serves[:1] == (start,))
                or (stay is not None and b.anchor == f"stay-out:{stay.ref}")
                or (end and not b.returning and b.anchor == f"to:{end}")
            ),
            key=lambda b: utc(b.start),
        )

    return [Passage.of(legs(gap)) for gap in range(len(refs))]


@dataclass(slots=True)
class _Circuit:
    """The fixed chain of one calculation, the frame of its circuit."""

    data: PlanningInput
    """The input with the changes of base made when the user can make them (``engine.joined``):
    the whole calculation plans with it."""
    items: list[Commitment]
    outings: Outings
    """Its journeys, and where it starts again (``Outings.starts``, the nodes
    ``_Node.stay``)."""
    nodes: list[_Node]
    ways: list[Passage]
    avoid: list[Interval]

    def fixed(self, block: TravelBlock) -> bool:
        """Whether ``block`` is a journey of the circuit's gaps, not a change of base outside
        the chain: it serves an event, or returns from a planned location the chain starts
        again from (``_Node.stay``)."""
        return bool(block.serves) or any(
            block.anchor == f"stay-out:{s.ref}" for s in self.outings.starts
        )

    def busy(self) -> list[Interval]:
        """The time of the commitments, the uncertain periods and the changes of base outside
        the chain."""
        changes = [
            Interval(b.start, b.end)
            for b in self.outings.travel
            if not self.fixed(b) and utc(b.end) > utc(b.start)
        ]
        return [Interval(c.start, c.end) for c in self.items] + self.outings.uncertain + changes

    def network(
        self, data: PlanningInput, legs: _Legs, items: list[tuple[ActivityRequest, Piece]]
    ) -> _Network:
        """The circuit through these fixed nodes of the sessions ``items``."""
        moves = frozenset(b.anchor for b in self.outings.travel if not self.fixed(b))
        return _Network(data, legs, self.nodes, items, self.ways, self.avoid, moves)


def _circuit(data: PlanningInput, legs: _Legs, items: list[Commitment]) -> _Circuit:
    """The fixed chain of ``items``, once the changes of base the user cannot make on time are
    made when they can (``Outings.later``). Each one moved changes what the chain reads of the
    bases (``leaving``, ``_start``), so the chain is routed again with it; each is made later,
    at the end of a commitment or with the next change, so this ends."""
    while (outings := route_outings(events := _events(data, items), data, legs=legs)).later:
        data = joined(data, outings.later)
    nodes = [_Node(e) for e in events] + [
        _Node(LocatedEvent(s.end - MINUTE, s.end, s.place), stay=s) for s in outings.starts
    ]
    nodes.sort(key=lambda n: utc(n.event.start))
    avoid = [Interval(c.start, c.end) for c in items] + outings.uncertain
    return _Circuit(data, items, outings, nodes, _gap_ways(nodes, outings), avoid)


def plan(data: PlanningInput, routing: Routing) -> PlanningOutcome:
    """Plan with the journeys inside the model (module docstring). MOTIS unavailable:
    ``RoutingUnavailableError``."""
    began = clock.perf_counter()
    tz, now = data.timezone, utc(data.now)
    # The routing service's own probe, when it has one: ``RoutingUnavailableError``.
    check = getattr(routing.inner if isinstance(routing, AccessRouting) else routing, "check", None)
    if callable(check):
        check()
    tables = Tables(data, routing)
    legs = _Legs(data, tables)
    declared = data.stays
    fixed = _current(data)
    kept = [k for k in data.kept if utc(k.end) > now]
    conflicts = find_conflicts(fixed, kept, data.now)
    requests = data.activities
    by_id = {r.activity_id: r for r in requests}
    circuit = _circuit(data, legs, fixed)
    data, items, outings = circuit.data, circuit.items, circuit.outings
    demands = [_demand(data, r, outings) for r in requests]
    network = circuit.network(
        data, legs, [(by_id[p.demand.id], p) for p in pieces(demands, data.preferences)]
    )
    problem = PlanningProblem(
        horizon=Interval(now, utc(data.horizon_end)),
        timezone=tz,
        busy=circuit.busy(),
        demands=demands,
        fixed=kept,
        preferences=data.preferences,
        travel=network,
    )
    # Its time counts from here, the building of the model included: the journeys sought above
    # (slow until the worker has their profiles) take nothing from it, or the first plans after
    # a new place would all stop without an answer (#60).
    ready = clock.perf_counter()
    result = solve(problem, time_limit_seconds=data.solver_seconds, started=ready)
    if result.prepared_seconds is not None:  # measured from the start, journeys included (#9)
        result = replace(result, prepared_seconds=result.prepared_seconds + ready - began)
    if result.status is PlanStatus.NO_SOLUTION:
        # Every item is optional: any other status than the time over is a defect of the model.
        answer = Issue(
            "no_answer",
            "",
            "calcul arrêté par le temps imparti, sans conclusion (ce n'est pas une impossibilité)"
            if result.solver_status == "UNKNOWN"
            else f"erreur de Tempo pendant le calcul ({result.solver_status})",
        )
        return PlanningOutcome(
            OutcomeStatus.NO_SOLUTION,
            None,
            issues=[answer],
            conflicts=conflicts,
            questions=outings.questions,
            question_due=outings.question_due,
            measures=result.measures,
        )

    # The journeys of the plan: those the model reserved (the tolerance aside).
    chosen = {_key(b): b for _, _, passage in result.passages for b in passage.blocks}
    events = _events(data, items) + [
        event
        for s in result.sessions
        if s.ref is not None
        and not s.held
        and (event := activity_event(data, by_id[s.demand], s.ref, s.start, s.end - s.start))
        is not None
    ]
    avoid = tuple(s.interval for s in result.sessions)
    final = route_outings(
        events, data, avoid=avoid, legs=_Legs(data, tables, chosen), starts=outings.starts
    )
    # The planned locations the user is never at, those the changes made later leave with no
    # time among them: reported with their declared hours.
    planned = {s.ref for s in data.stays}
    final.issues += unreachable(
        data, [s for s in declared if s.ref not in planned or s.ref in final.unreachable]
    )
    # The validator decides last: with violations the outcome is ``invalid`` and the published
    # plan stays (``planning.service.replan``).
    return _conclude(
        data,
        problem,
        result,
        items,
        by_id,
        final,
        conflicts=conflicts,
        fixed_travel=[
            Interval(b.start, b.end)
            for b in outings.travel
            if utc(b.end) > utc(b.start) and circuit.fixed(b)
        ],
    )


__all__ = ["Tables", "plan"]
