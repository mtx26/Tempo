"""Mandatory travel of an outing (base -> commitments -> base), as the planner publishes it
(``planner._Legs`` on the travel tables)."""

from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tempo.const import JOURNEY_ALTERNATIVES
from tempo.planning.engine import PlanningInput
from tempo.planning.planner import Tables, _Legs
from tempo.timeutil import Interval
from tempo.transport.itinerary import TripConditions
from tempo.transport.location import Alternation, LocatedEvent
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest
from tempo.transport.travel import TravelPlan, TravelStatus
from tests.test_itinerary import condition, conditions

HOME = Place("home", "Kot", Coordinates(50.668, 4.612))
CAMPUS = Place("campus", "Campus", Coordinates(50.669, 4.615))
POOL = Place("pool", "Piscine", Coordinates(50.85, 4.35))
BUFFER = timedelta(minutes=10)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC)


def day_travel(
    events: list[LocatedEvent],
    routing: Any,
    *,
    trips: TripConditions | None = None,
    **options: Any,
) -> TravelPlan:
    """The journeys of ``events`` (``start_place``, ``end_place``, ``return_by``, ``buffer``,
    ``max_journey``, ``avoid``) as the planner publishes them, the model having kept the
    routing's own choice: its single implementation of a journey (``planner._Legs``) on the
    travel tables of ``routing`` read in one calculation. It relies on the planner's private
    ``_Legs``; ``max_journey`` only bounds the block (the time an impossible journey keeps), not
    the search of the tables."""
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
        trips=trips or TripConditions(),
    )
    return _Legs(data, Tables(data, routing), {})(events, **options)


@dataclass
class FakeRouting:
    """Deterministic provider: door-to-door minutes per place pair, departures every 15 min
    (every one of the window asked)."""

    minutes: dict[tuple[str, str], int]
    calls: list[tuple[Coordinates, Coordinates, datetime, bool]] = field(default_factory=list)

    def _id(self, coords: Coordinates) -> str:
        return next(p.id for p in (HOME, CAMPUS, POOL) if p.coordinates == coords)

    def plan(self, request: PlanRequest) -> PlanPage:
        origin = request.origin
        destination = request.destination
        time = request.time
        arrive_by = request.arrive_by
        self.calls.append((origin, destination, time, arrive_by))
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
        assert block.status is TravelStatus.IMPOSSIBLE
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


class Menu:
    """Exactly these journeys, whatever the request."""

    def __init__(self, *journeys: Journey) -> None:
        self.journeys = journeys

    def plan(self, request: PlanRequest) -> PlanPage:
        return PlanPage(self.journeys)


def ride(start: datetime, minutes: int, line: str) -> Journey:
    end = start + timedelta(minutes=minutes)
    leg = Leg("BUS", "a", "b", start, end, start, end, realtime=False, line=line)
    return Journey((leg,), start, end, transfers=0, source="fake")


def test_a_soft_condition_never_loses_the_journey_leaving_after_the_previous_event() -> None:
    """The preferred bus (line 71) leaves before the previous event ends; the other one leaves
    after it and arrives in time: it is taken (the table honours ``not_before``)."""
    preferred, other = ride(at(6), 50, "71"), ride(at(6, 30), 25, "12")
    events = [located(CAMPUS, at(5), at(6, 20)), located(POOL, at(7, 10), at(8))]
    plain = day_travel(events, Menu(preferred, other), buffer=BUFFER)
    trips = conditions(condition({"line": "71"}))
    soft = day_travel(events, Menu(preferred, other), buffer=BUFFER, trips=trips)
    for plan in (plain, soft):
        (block,) = plan.blocks
        assert block.status is TravelStatus.ROUTED and block.journey == other
        assert plan.issues == []


@pytest.mark.parametrize("returning", [False, True], ids=["to it", "from it"])
@pytest.mark.parametrize("scope", ["a1", "a2", None], ids=["its own", "another's", "every"])
def test_the_conditions_of_an_activity_concern_its_journeys_to_and_from_it(
    returning: bool, scope: str | None
) -> None:
    """Soft line 71 for the journeys of activity a1: the journey to a1 and the journey from it
    take the 71; another activity's condition leaves them to the routing (the latest, 12)."""
    preferred, other = ride(at(6, 10), 40, "71"), ride(at(6, 30), 25, "12")
    first = LocatedEvent(
        at(5), at(6), POOL if returning else CAMPUS, "activity:a1" if returning else "event:x"
    )
    second = LocatedEvent(
        at(7, 10), at(8), CAMPUS if returning else POOL, "event:y" if returning else "activity:a1"
    )
    trips = conditions(condition({"line": "71"}, activity=scope))
    plan = day_travel([first, second], Menu(preferred, other), buffer=BUFFER, trips=trips)
    (block,) = plan.blocks
    assert block.journey == (other if scope == "a2" else preferred)


def test_a_class_made_unreachable_by_a_strict_condition_is_reported_naming_it() -> None:
    """« Jamais la ligne 12 » (strict) leaves no journey to the class: the journey is impossible
    (its time kept, the plan stays valid) and the alert names the condition; without a strict
    condition to blame, the alert says nothing more."""
    events = [located(CAMPUS, at(5), at(6, 20)), LocatedEvent(at(7, 10), at(8), POOL, "event:y")]
    never = replace(condition({"line": "12"}, wanted=False, weight=None), id="never-12")
    plan = day_travel(
        events, Menu(ride(at(6, 30), 25, "12")), buffer=BUFFER, trips=conditions(never)
    )
    (block,) = plan.blocks
    assert block.status is TravelStatus.IMPOSSIBLE
    (issue,) = plan.issues
    assert issue.code == "impossible_connection"
    assert "condition de trajet stricte « jamais ligne 12 » (never-12)" in issue.text
    plain = day_travel(events, Menu(ride(at(6), 25, "12")), buffer=BUFFER, trips=conditions(never))
    assert "condition" not in plain.issues[0].text  # leaves before the previous event ends


def test_a_way_back_made_impossible_by_a_strict_condition_is_reported_naming_it() -> None:
    """The same for the way back: no return home but the 12, « jamais la ligne 12 » (strict):
    ``no_return`` names the condition."""
    never = replace(condition({"line": "12"}, wanted=False, weight=None), id="never-12")
    plan = day_travel(
        [located(CAMPUS, at(5), at(6))],
        Menu(ride(at(6, 30), 25, "12")),
        buffer=BUFFER,
        end_place=POOL,
        return_by=at(9),
        trips=conditions(never),
    )
    (issue,) = plan.issues
    assert issue.code == "no_return"
    assert "condition de trajet stricte « jamais ligne 12 » (never-12)" in issue.text
