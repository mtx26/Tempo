"""Mandatory travel of an outing (base -> commitments -> base), as the planner publishes it
(``planner._Legs`` on the travel tables)."""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from tempo.const import JOURNEY_ALTERNATIVES
from tempo.planning.engine import PlanningInput
from tempo.planning.planner import Tables, _Legs, _probe
from tempo.timeutil import Interval
from tempo.transport.location import Alternation, LocatedEvent
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest, RoutingUnavailableError
from tempo.transport.travel import TravelPlan, TravelStatus

HOME = Place("home", "Kot", Coordinates(50.668, 4.612))
CAMPUS = Place("campus", "Campus", Coordinates(50.669, 4.615))
POOL = Place("pool", "Piscine", Coordinates(50.85, 4.35))
BUFFER = timedelta(minutes=10)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC)


def day_travel(events: list[LocatedEvent], routing: Any, **options: Any) -> TravelPlan:
    """The journeys of ``events`` (``start_place``, ``end_place``, ``return_by``, ``buffer``,
    ``max_journey``, ``avoid``) as the planner publishes them, the model having kept the
    routing's own choice: its single implementation of a journey (``planner._Legs``) on the
    travel tables of ``routing`` read in one calculation. It relies on the planner's private
    ``_Legs`` and ``_probe``; ``max_journey`` only bounds the block (the time an impossible or
    unknown journey keeps), not the search of the tables."""
    tz = ZoneInfo("Europe/Brussels")
    data = PlanningInput(
        now=datetime(2026, 11, 30, tzinfo=UTC),
        horizon_end=datetime(2026, 12, 3, tzinfo=UTC),
        timezone=tz,
        alternation=Alternation(
            (Place("base", "Base", Coordinates(50.0, 4.0)),), date(2026, 11, 30), 7, tz, switches={}
        ),
        commitments=[],
        activities=[],
        availability=[],
        demands=[],
    )
    return _Legs(data, Tables(data, routing, failure=_probe(routing)), {})(events, **options)


@dataclass
class FakeRouting:
    """Deterministic provider: door-to-door minutes per place pair, departures every 15 min
    (every one of the window asked)."""

    minutes: dict[tuple[str, str], int]
    fail: bool = False
    calls: list[tuple[Coordinates, Coordinates, datetime, bool]] = field(default_factory=list)

    def _id(self, coords: Coordinates) -> str:
        return next(p.id for p in (HOME, CAMPUS, POOL) if p.coordinates == coords)

    def plan(self, request: PlanRequest) -> PlanPage:
        origin = request.origin
        destination = request.destination
        time = request.time
        arrive_by = request.arrive_by
        self.calls.append((origin, destination, time, arrive_by))
        if self.fail:
            raise RoutingUnavailableError("down")
        duration = timedelta(minutes=self.minutes[(self._id(origin), self._id(destination))])
        window = request.window or timedelta(0)
        first = (time - window if arrive_by else time).replace(second=0, microsecond=0)
        first += timedelta(minutes=-first.minute % 15)
        journeys = []
        while first <= time + (timedelta(0) if arrive_by else window):
            departure, arrival = (
                (first - duration, first) if arrive_by else (first, first + duration)
            )
            leg = Leg("BUS", "a", "b", departure, arrival, departure, arrival, realtime=False)
            journeys.append(Journey((leg,), departure, arrival, transfers=0, source="fake"))
            first += timedelta(minutes=15)
        return PlanPage(tuple(journeys))


TIMES = {
    ("home", "campus"): 20,
    ("campus", "home"): 20,
    ("campus", "pool"): 50,
    ("pool", "campus"): 50,
    ("home", "pool"): 60,
    ("pool", "home"): 60,
}


def located(place: Place, start: datetime, end: datetime) -> LocatedEvent:
    return LocatedEvent(start=start, end=end, place=place)


# --- travel between commitments --------------------------------------------------------------


def test_travel_block_is_inserted_between_events_at_different_places() -> None:
    events = [located(CAMPUS, at(8), at(10)), located(POOL, at(12), at(13))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER, start_place=CAMPUS)
    (block,) = plan.blocks
    assert block.status is TravelStatus.ROUTED
    assert block.origin == CAMPUS
    assert block.destination == POOL
    assert block.end == at(12)  # travel + safety margin up to the event start
    assert block.journey is not None
    assert block.journey.arrival <= at(11, 50)
    assert plan.issues == []


def test_no_travel_between_events_at_the_same_place() -> None:
    events = [located(CAMPUS, at(8), at(10)), located(CAMPUS, at(11), at(12))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER)
    assert plan.blocks == []


def test_impossible_connection_is_reported_and_gap_blocked() -> None:
    events = [located(CAMPUS, at(8), at(10)), located(POOL, at(10, 30), at(12))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER)
    (block,) = plan.blocks
    assert block.status is TravelStatus.IMPOSSIBLE
    assert (block.start, block.end) == (at(10), at(10, 30))
    assert block.journey is None
    assert any("impossible" in issue.text for issue in plan.issues)


def test_routing_outage_is_reported_never_invented() -> None:
    events = [located(CAMPUS, at(8), at(10)), located(POOL, at(12), at(13))]
    plan = day_travel(events, FakeRouting(TIMES, fail=True), buffer=BUFFER)
    (block,) = plan.blocks
    assert block.status is TravelStatus.UNKNOWN
    assert block.journey is None
    assert (block.start, block.end) == (at(10), at(12))
    assert any("unavailable" in issue.text for issue in plan.issues)


def test_return_journey_to_end_place_is_planned() -> None:
    events = [located(POOL, at(18), at(19))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER, end_place=HOME)
    (block,) = plan.blocks
    assert block.origin == POOL
    assert block.destination == HOME
    assert block.start == at(19)
    assert block.end == at(20)


def test_outbound_journey_from_start_place_is_planned() -> None:
    events = [located(CAMPUS, at(8), at(10))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER, start_place=HOME)
    (block,) = plan.blocks
    assert block.origin == HOME
    assert block.end == at(8)
    assert block.start <= at(7, 30)


def test_travel_blocks_become_busy_intervals() -> None:
    events = [located(CAMPUS, at(8), at(10)), located(POOL, at(12), at(13))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER)
    (busy,) = [Interval(b.start, b.end) for b in plan.blocks]
    assert isinstance(busy, Interval)
    assert busy.end == at(12)


def test_events_are_processed_in_chronological_order() -> None:
    events = [located(POOL, at(12), at(13)), located(CAMPUS, at(8), at(10))]
    plan = day_travel(events, FakeRouting(TIMES), buffer=BUFFER)
    assert [b.destination for b in plan.blocks] == [POOL]


def test_outage_without_previous_itinerary_blocks_up_to_the_longest_journey() -> None:
    events = [located(CAMPUS, at(12), at(13))]
    plan = day_travel(
        events,
        FakeRouting(TIMES, fail=True),
        buffer=BUFFER,
        start_place=HOME,
        max_journey=timedelta(minutes=60),
    )
    (block,) = plan.blocks
    assert block.status is TravelStatus.UNKNOWN and not block.status.feasible
    assert (block.start, block.end) == (at(10, 50), at(12))


def test_way_back_has_a_deadline_and_is_reported_when_it_cannot_be_kept() -> None:
    """The return trip is not unbounded: it must reach the base before ``return_by``."""
    routing = FakeRouting(TIMES)
    events = [located(POOL, at(9), at(10))]
    ok = day_travel(events, routing, start_place=CAMPUS, end_place=CAMPUS, return_by=at(11))
    back = ok.blocks[-1]
    assert back.status is TravelStatus.ROUTED and back.end <= at(11)
    late = day_travel(events, routing, start_place=CAMPUS, end_place=CAMPUS, return_by=at(10, 30))
    assert late.blocks[-1].status is TravelStatus.IMPOSSIBLE
    assert any("no return journey" in issue.text for issue in late.issues)


def test_no_journey_arriving_in_time_is_impossible_whatever_the_provider_returns() -> None:
    """Nothing at all, or only journeys arriving after the event starts: ``impossible`` (the
    provider answered, so it is not an outage), with the gap blocked and no itinerary invented."""

    class Empty:
        def plan(self, request: PlanRequest) -> PlanPage:
            return PlanPage()

    class TooLate:
        def plan(self, request: PlanRequest) -> PlanPage:
            start = at(12, 30)  # the event starts at 12:00
            leg = Leg("BUS", "a", "b", start, at(13), start, at(13), realtime=False)
            return PlanPage((Journey((leg,), start, at(13), 0, "fake"),))

    events = [located(CAMPUS, at(8), at(10)), located(POOL, at(12), at(13))]
    for provider in (Empty(), TooLate()):
        plan = day_travel(events, provider, buffer=BUFFER)
        (block,) = plan.blocks
        assert block.status is TravelStatus.IMPOSSIBLE and not block.status.feasible
        assert block.journey is None and (block.start, block.end) == (at(10), at(12))
        assert any("impossible" in issue.text for issue in plan.issues)


def test_a_planned_trip_keeps_only_the_first_alternatives() -> None:
    """MOTIS may answer many journeys for the window; the published trip keeps the best and
    the next ``JOURNEY_ALTERNATIVES`` (the lines shown as "Itinéraire de secours")."""

    class Every5Minutes:
        def plan(self, request: PlanRequest) -> PlanPage:
            journeys = []
            for i in range(24):
                start = at(9) + timedelta(minutes=5 * i)
                end = start + timedelta(minutes=30)
                leg = Leg("BUS", "a", "b", start, end, start, end, realtime=False)
                journeys.append(Journey((leg,), start, end, 0, "fake"))
            return PlanPage(tuple(journeys))

    plan = day_travel(
        [located(CAMPUS, at(8), at(10)), located(POOL, at(12), at(13))],
        Every5Minutes(),
        buffer=BUFFER,
        start_place=CAMPUS,
    )
    (block,) = plan.blocks
    assert block.journey is not None and block.journey.departure == at(10, 55)  # latest
    assert [j.departure for j in block.alternatives] == [
        at(10, 55) - timedelta(minutes=5 * i) for i in range(1, JOURNEY_ALTERNATIVES + 1)
    ]
