"""Travel profiles without a database: a whole-day search stored as answered and read with the
routing's own acceptance and ranking gives what a direct search of the same timetable gives."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.transport.access import ACCESS_MODE, Access, AccessRouting
from tempo.transport.itinerary import (
    STATIC_LEG,
    Objective,
    Scorer,
    TravelProfile,
    TripQuery,
    answer_from_payload,
    answer_payload,
    find_trips,
    journey_from_payload,
    journey_payload,
    search,
)
from tempo.transport.location import Alternation, rotation
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest
from tests.test_itinerary import condition, conditions

TZ = ZoneInfo("Europe/Brussels")
DAY = date(2026, 12, 8)
HOME = Place("home", "Maison", Coordinates(50.85, 4.35))
STOP = Place("stop", "Arrêt", Coordinates(50.851, 4.351, "stib_1"))
CAMPUS = Place("campus", "Campus", Coordinates(50.67, 4.61))
LIMIT = timedelta(minutes=180)


def at(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=TZ)


def latest(
    profile: TravelProfile, arrive_before: datetime, preference: Scorer | None = None
) -> Journey | None:
    """The journey the routing takes from ``profile`` to arrive by ``arrive_before`` whatever
    ends before: latest departure within the door-to-door limit, trip conditions applied (what
    the planner's tables choose, ``planner._Day.latest``)."""
    query = TripQuery(
        profile.origin,
        profile.destination,
        depart_after=arrive_before - profile.max_journey,
        arrive_before=arrive_before,
        objective=Objective.LATEST_DEPARTURE,
        preference=preference,
    )
    return profile.trips(query).best


def leg(mode: str, line: str | None, start: datetime, end: datetime, **kw: object) -> Leg:
    return Leg(mode, "a", "b", start, end, start, end, realtime=False, line=line, **kw)  # type: ignore[arg-type]


class Network:
    """Bus 1 every 20 min (40 min, direct), train 2 at :10 every hour then bus 3 (35 min,
    one transfer), and a 55 min walk. Answers exactly the requested window in both
    directions, like a whole-window MOTIS search."""

    def __init__(self) -> None:
        self.calls: list[PlanRequest] = []
        first = at(5) - timedelta(days=1)
        self.trips: list[Journey] = []
        for n in range(3 * 24 * 3):
            start = first + timedelta(minutes=20 * n)
            end = start + timedelta(minutes=40)
            self.trips.append(Journey((leg("BUS", "1", start, end),), start, end, 0, "fake"))
        for n in range(3 * 24):
            start = first + timedelta(hours=n, minutes=10)
            change = start + timedelta(minutes=20)
            end = start + timedelta(minutes=35)
            legs = (leg("RAIL", "2", start, change), leg("BUS", "3", change, end))
            self.trips.append(Journey(legs, start, end, 1, "fake"))

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        window = request.window or timedelta(hours=2)
        if request.arrive_by:
            found = [j for j in self.trips if request.time - window <= j.arrival <= request.time]
            walk_end = request.time
            walk_start = walk_end - timedelta(minutes=55)
        else:
            found = [j for j in self.trips if request.time <= j.departure < request.time + window]
            walk_start = request.time
            walk_end = walk_start + timedelta(minutes=55)
        if request.max_transfers is not None:
            found = [j for j in found if j.transfers <= request.max_transfers]
        walk = Journey((leg("WALK", None, walk_start, walk_end),), walk_start, walk_end, 0, "fake")
        return PlanPage(tuple(found), (walk,))


def day_profile(routing: AccessRouting) -> TravelProfile:
    start = at(0)
    query = TripQuery(
        HOME.coordinates,
        CAMPUS.coordinates,
        depart_after=start,
        span=at(0, day=DAY + timedelta(days=1)) - start,
        realtime=False,
    )
    return TravelProfile(
        HOME.coordinates, CAMPUS.coordinates, tuple(search(routing, query)), routing.max_journey
    )


PREFERENCES = conditions(condition({"line": "2"})).scorer(HOME.id, CAMPUS.id)
STRICT = conditions(condition({"max_transfers": 0}, weight=None)).scorer(HOME.id, CAMPUS.id)


def queries() -> list[TripQuery]:
    found = []
    for hour, minute in ((7, 0), (9, 5), (12, 0), (18, 30), (23, 55)):
        found.append(
            TripQuery(
                HOME.coordinates,
                CAMPUS.coordinates,
                depart_after=at(0),
                arrive_before=at(hour, minute),
                objective=Objective.LATEST_DEPARTURE,
            )
        )
        found.append(
            TripQuery(
                HOME.coordinates,
                CAMPUS.coordinates,
                depart_after=at(hour - 2, minute),
                arrive_before=at(hour, minute),
                objective=Objective.EARLIEST_ARRIVAL,
            )
        )
        found.append(
            TripQuery(
                HOME.coordinates,
                CAMPUS.coordinates,
                depart_after=at(hour - 3),
                arrive_before=at(hour, minute),
            )
        )
    found.append(TripQuery(HOME.coordinates, CAMPUS.coordinates, depart_after=at(14)))
    found.append(
        TripQuery(
            HOME.coordinates,
            CAMPUS.coordinates,
            depart_after=at(6),
            arrive_before=at(10),
            objective=Objective.LATEST_DEPARTURE,
            preferred_arrival=at(9),
        )
    )
    return [
        replace(query, preference=preference)
        for query in found
        for preference in (None, PREFERENCES, STRICT)
    ]


ACCESSES = [
    Access(HOME, STOP, timedelta(minutes=10)),
    Access(CAMPUS, STOP, timedelta(minutes=5), at(10), at(14)),
]


@pytest.mark.parametrize("accesses", [[], ACCESSES], ids=["no access", "with access"])
def test_a_day_profile_chooses_what_a_direct_search_chooses(accesses: list[Access]) -> None:
    routing = AccessRouting(Network(), accesses, LIMIT)
    profile = day_profile(routing)
    for query in queries():
        direct = find_trips(routing, query)
        assert direct.best is not None
        assert profile.trips(query).journeys == direct.journeys, query


def test_one_whole_window_request_per_access_regime_and_way() -> None:
    network = Network()
    day_profile(AccessRouting(network, ACCESSES, LIMIT))
    # departures from home through its stop or not; arrivals at the campus: before, during
    # (through its stop or not) and after its temporary access
    assert len(network.calls) == 2 * (1 + 2 + 1)
    assert all(r.first is None and not r.realtime and not r.arrive_by for r in network.calls)
    assert {r.time for r in network.calls} == {at(0), at(0) + timedelta(minutes=10)}


def test_the_latest_departure_follows_the_routing_order_with_preferences() -> None:
    profile = day_profile(AccessRouting(Network(), [], LIMIT))
    deadline = at(9)
    plain = latest(profile, deadline)
    assert plain is not None and plain.departure == at(8, 20) and plain.legs[0].line == "1"
    soft = latest(profile, deadline, PREFERENCES)
    # the soft rule wins over a later departure: the latest train arriving by 9:00
    assert soft is not None and soft.departure == at(8, 10) and soft.legs[0].line == "2"
    strict = conditions(condition({"line": "2"}, weight=None)).scorer(HOME.id, CAMPUS.id)
    only = latest(profile, at(8, 40), strict)
    assert only is not None and only.legs[0].line == "2" and only.departure == at(7, 10)
    assert latest(profile, at(0, 30)) is None  # nothing arrives this early in the day


def test_a_direct_walk_is_placed_by_the_reading_query() -> None:
    profile = day_profile(AccessRouting(Network(), [], LIMIT))
    query = TripQuery(
        HOME.coordinates,
        CAMPUS.coordinates,
        depart_after=at(9),
        arrive_before=at(10, 18),
        objective=Objective.LATEST_DEPARTURE,
    )
    # the bus of 9:20 and the train of 9:10 leave earlier than the walk arriving at 10:18
    best = profile.trips(query).best
    assert best is not None and best.legs[0].mode == "WALK"
    assert best.arrival == at(10, 18) and best.departure == at(9, 23)


def test_access_legs_are_part_of_the_stored_journeys() -> None:
    profile = day_profile(AccessRouting(Network(), ACCESSES, LIMIT))
    query = TripQuery(
        HOME.coordinates,
        CAMPUS.coordinates,
        depart_after=at(12) - LIMIT,
        arrive_before=at(12),
        objective=Objective.LATEST_DEPARTURE,
    )
    assert any(  # the temporary one at the campus
        j.legs[0].mode == j.legs[-1].mode == ACCESS_MODE for j in profile.trips(query).journeys
    )


def static_journey() -> Journey:
    """A journey as MOTIS answers it on the static timetable (``realtimeMode=OFF``)."""
    start, end = at(8), at(8, 40)
    rail = Leg(
        "RAIL",
        "Gare",
        "Campus",
        start,
        end,
        start,
        end,
        realtime=False,
        line="S8",
        agency="SNCB",
        departure_track="3",
        arrival_track="1",
        scheduled_departure_track="3",
        scheduled_arrival_track="1",
        departure_time_reason="NO_RT_DATA",
        trip_id="sncb_42",
        origin_stop_id="sncb_a",
        destination_stop_id="sncb_b",
        headsign="Louvain",
        intermediate_stops=("Halte", "Village"),
    )
    walk = Leg("WALK", "START", "Gare", at(7, 50), start, at(7, 50), start, realtime=False)
    return Journey((walk, rail), at(7, 50), end, 0, "motis", "itinerary-1")


def test_complete_payload_rebuilds_a_static_journey_and_its_publication() -> None:
    journey = static_journey()
    payload = json.loads(json.dumps(journey_payload(journey, operator_key="agency", complete=True)))
    rebuilt = journey_from_payload(payload)
    assert rebuilt == journey
    # what a plan publishes from a stored journey is what it publishes from the search
    assert journey_payload(rebuilt, operator_key="agency") == journey_payload(
        journey, operator_key="agency"
    )
    assert set(payload) == {"departure", "arrival", "transfers", "source", "itinerary_id", "legs"}
    assert all(set(leg) == STATIC_LEG | {"intermediate_stops"} for leg in payload["legs"])
    answer = search(AccessRouting(Network(), [], LIMIT), queries()[0])[0]
    assert answer_from_payload(json.loads(json.dumps(answer_payload(answer)))) == answer


def test_the_passenger_payload_is_unchanged_without_complete() -> None:
    payload = journey_payload(static_journey(), operator_key="agency")
    assert {"itinerary_id", "transfers", "source"}.isdisjoint(payload)
    assert all("intermediate_stops" not in leg for leg in payload["legs"])
    assert {"connections", "warnings"} <= set(payload)


def test_residences_of_a_day_include_both_on_a_change_day() -> None:
    dad = Place("dad", "Papa", Coordinates(50.5, 4.5))
    alternation = Alternation(rotation((HOME, dad), date(2026, 12, 4), 7), TZ)
    assert alternation.residences_on(date(2026, 12, 8)) == (HOME,)
    assert alternation.residences_on(date(2026, 12, 11)) == (HOME, dad)
    assert alternation.residences_on(date(2026, 12, 12)) == (dad,)
    alone = Alternation(rotation((HOME,), date(2026, 12, 4), 7), TZ)
    assert alone.residences_on(date(2026, 12, 11)) == (HOME,)
