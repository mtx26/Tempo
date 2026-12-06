"""Integration tests against a REAL running MOTIS instance.

Requires ``TEMPO_TEST_MOTIS_URL`` (e.g. http://127.0.0.1:18080, see README.md "MOTIS local") serving
the Brussels test region (STIB + SNCB GTFS, SNCB GTFS-RT, BBBike Brussels OSM). Without it every
test here is SKIPPED with an explicit reason.

Assertions are deliberately about invariants (arrival before the deadline, walking legs, STIB
without realtime...), not exact departure times, because real timetables change daily.
"""

import json
import os
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx2
import pytest

from tempo.const import MAX_JOURNEY
from tempo.planning.profiles import day_query
from tempo.transport.access import ACCESS_MODE, Access, AccessRouting
from tempo.transport.itinerary import (
    Objective,
    TravelProfile,
    TripQuery,
    answer_from_payload,
    answer_payload,
    find_trips,
    search,
)
from tempo.transport.location import LocatedEvent
from tempo.transport.motis import MotisClient
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, PlanRequest, RoutingUnavailableError
from tempo.transport.travel import TravelStatus
from tests.test_travel import day_travel

MOTIS_URL = os.environ.get("TEMPO_TEST_MOTIS_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not MOTIS_URL, reason="TEMPO_TEST_MOTIS_URL not set: real MOTIS not tested"),
]

TZ = ZoneInfo("Europe/Brussels")
CENTRAL = Place("central", "Bruxelles-Central", Coordinates(50.8455, 4.3571))
ULB = Place("ulb", "ULB Solbosch", Coordinates(50.8126, 4.3817))
SCHAERBEEK = Place("schaerbeek", "Gare de Schaerbeek", Coordinates(50.8784, 4.3786))


def tomorrow_at(hour: int, minute: int = 0) -> datetime:
    day = datetime.now(TZ).date() + timedelta(days=1)
    return datetime.combine(day, time(hour, minute), tzinfo=TZ)


@pytest.fixture(scope="module")
def motis() -> MotisClient:
    assert MOTIS_URL is not None
    return MotisClient(MOTIS_URL, timeout_seconds=60)


def test_health_endpoint_is_up() -> None:
    assert httpx2.get(f"{MOTIS_URL}/api/v1/health", timeout=10).status_code == 200


def test_arrive_by_journeys_respect_the_deadline(motis: MotisClient) -> None:
    deadline = tomorrow_at(9)
    journeys = motis.plan(
        PlanRequest(CENTRAL.coordinates, ULB.coordinates, deadline, arrive_by=True)
    ).journeys
    assert journeys, "no journey Bruxelles-Central -> ULB on a weekday morning"
    for journey in journeys:
        assert journey.arrival.astimezone(UTC) <= deadline.astimezone(UTC)
        assert journey.legs[0].mode == "WALK"
        assert journey.legs[-1].mode == "WALK"
        assert journey.duration < timedelta(hours=2)


def test_depart_at_journeys_do_not_leave_before_the_query(motis: MotisClient) -> None:
    start = tomorrow_at(14)
    journeys = motis.plan(
        PlanRequest(CENTRAL.coordinates, SCHAERBEEK.coordinates, start, arrive_by=False)
    ).journeys
    assert journeys
    assert all(j.departure.astimezone(UTC) >= start.astimezone(UTC) for j in journeys)


def test_stib_legs_are_never_reported_as_realtime(motis: MotisClient) -> None:
    journeys = motis.plan(
        PlanRequest(CENTRAL.coordinates, ULB.coordinates, tomorrow_at(9), arrive_by=True)
    ).journeys
    stib = [leg for j in journeys for leg in j.legs if leg.agency == "STIB"]
    assert stib, "expected STIB legs in Brussels"
    assert all(not leg.realtime for leg in stib)


def test_destination_outside_the_region_yields_no_journey(motis: MotisClient) -> None:
    paris = Coordinates(48.8566, 2.3522)
    assert (
        motis.plan(PlanRequest(CENTRAL.coordinates, paris, tomorrow_at(9), arrive_by=True)).journeys
        == ()
    )


def test_query_outside_loaded_timetable_raises_with_reason(motis: MotisClient) -> None:
    far = datetime.now(UTC) + timedelta(days=400)
    with pytest.raises(RoutingUnavailableError, match="timetable"):
        motis.plan(PlanRequest(CENTRAL.coordinates, ULB.coordinates, far, arrive_by=True))


def test_day_travel_is_routed_end_to_end_with_real_motis(motis: MotisClient) -> None:
    events = [
        LocatedEvent(tomorrow_at(9), tomorrow_at(11), ULB),
        LocatedEvent(tomorrow_at(14), tomorrow_at(16), SCHAERBEEK),
    ]
    plan = day_travel(events, motis, start_place=CENTRAL, end_place=CENTRAL)
    assert [b.status for b in plan.blocks] == [TravelStatus.ROUTED] * 3
    assert not plan.issues
    outbound = plan.blocks[0]
    assert outbound.journey is not None
    assert outbound.journey.arrival.astimezone(UTC) <= (tomorrow_at(9) - timedelta(minutes=10))


def test_assistant_journey_search_on_real_motis(session: object, motis: MotisClient) -> None:
    """B09 on the REAL MOTIS through the operation catalogue: arrive before, depart after,
    a range, and an explicit no-candidate answer for an impossible range."""
    from sqlalchemy.orm import Session

    from tempo.assistant.catalog import OpContext, run_operation
    from tempo.db.models import PlaceRow

    assert isinstance(session, Session)
    for place in (CENTRAL, ULB):
        session.add(
            PlaceRow(
                id=place.id,
                name=place.name,
                latitude=place.coordinates.lat,
                longitude=place.coordinates.lon,
            )
        )
    session.flush()
    ctx = OpContext(session=session, now=datetime.now(UTC), tz=TZ, actor="test", routing=motis)
    common = {"origin": "place:central", "destination": "place:ulb"}

    arrive = run_operation(
        ctx, "search_journey", {**common, "arrive_before": tomorrow_at(9).isoformat()}
    )
    assert arrive["ok"] and arrive["result"]["status"] == "ok", arrive
    best = arrive["result"]["best"]
    assert datetime.fromisoformat(best["arrival"]) <= tomorrow_at(9)
    assert best["legs"] and best["duration_minutes"] < 120
    walk, first, *_ = best["legs"]
    assert walk["mode"] == "WALK" and best["departure"] == walk["start"]
    assert walk["end"] == first["start"]

    depart = run_operation(
        ctx,
        "search_journey",
        {**common, "depart_after": tomorrow_at(14).isoformat(), "objective": "earliest_arrival"},
    )
    assert depart["result"]["status"] == "ok"
    best = depart["result"]["best"]
    assert datetime.fromisoformat(best["departure"]) >= tomorrow_at(14)
    walk, first, *_ = best["legs"]
    assert walk["mode"] == "WALK" and best["departure"] == walk["start"]
    assert walk["end"] == first["start"]

    window = run_operation(
        ctx,
        "search_journey",
        {
            **common,
            "depart_after": tomorrow_at(8).isoformat(),
            "arrive_before": tomorrow_at(9, 30).isoformat(),
        },
    )
    assert window["result"]["status"] == "ok"
    best = window["result"]["best"]
    assert datetime.fromisoformat(best["departure"]) >= tomorrow_at(8)
    assert datetime.fromisoformat(best["arrival"]) <= tomorrow_at(9, 30)

    tight = run_operation(
        ctx,
        "search_journey",
        {
            **common,
            "depart_after": tomorrow_at(8).isoformat(),
            "arrive_before": tomorrow_at(8, 2).isoformat(),
        },
    )
    assert tight["result"]["status"] == "no_candidate"


def test_access_to_a_station_with_a_stop_id_boards_there_without_a_walk(
    motis: MotisClient,
) -> None:
    """Dropped at a station known by its MOTIS stop id: transit starts at its platforms right
    after the access leg (``fromOffsets``), without the walk from the station's position that
    routing from its coordinates adds, and ends there on the way back (``toOffsets``)."""
    station = next(m for m in motis.geocode("Etterbeek") if m.coordinates.stop_id)
    home = Place("home", "Maison", Coordinates(50.8300, 4.4000))

    def journeys(point: Coordinates) -> tuple[list[Journey], list[Journey]]:
        access = Access(home, Place("station", "Etterbeek", point), timedelta(minutes=10))
        routing = AccessRouting(motis, [access])
        leaving = TripQuery(
            home.coordinates,
            SCHAERBEEK.coordinates,
            depart_after=tomorrow_at(8),
            objective=Objective.EARLIEST_ARRIVAL,
        )
        coming_back = TripQuery(
            SCHAERBEEK.coordinates,
            home.coordinates,
            arrive_before=tomorrow_at(10),
            objective=Objective.LATEST_DEPARTURE,
        )
        out, back = (
            [j for j in find_trips(routing, q).journeys if any(leg.is_transit for leg in j.legs)]
            for q in (leaving, coming_back)
        )
        assert out and back
        for leg in [j.legs[0] for j in out] + [j.legs[-1] for j in back]:
            assert leg.mode == ACCESS_MODE and leg.end - leg.start == timedelta(minutes=10)
        return out, back

    out, back = journeys(station.coordinates)
    name = station.label.split(",")[0]
    for access, first in [j.legs[:2] for j in out]:
        assert first.is_transit and first.origin_name == name and first.start == access.end
    for last, access in [j.legs[-2:] for j in back]:
        assert last.is_transit and last.destination_name == name and last.end == access.start
    walked_out, walked_back = journeys(
        Coordinates(station.coordinates.lat, station.coordinates.lon)
    )
    assert all(j.legs[1].mode == "WALK" for j in walked_out)
    assert all(j.legs[-2].mode == "WALK" for j in walked_back)


def test_a_stored_day_profile_chooses_what_a_direct_search_chooses(motis: MotisClient) -> None:
    """Refonte E, step 4: one whole-day search on the static timetable, stored as JSON and read
    back, gives for several bounds the journey a direct search of the real MOTIS chooses: same
    departure, arrival and transfers, and the direct choice is among the profile's journeys
    with its itinerary identifier (refreshable). Ties of the ranking may be ordered otherwise
    (measured: 11 of 280 cases, an equivalent itinerary)."""
    served = motis.timetable()
    assert served == motis.timetable()  # stable while the same graph is served
    day = tomorrow_at(0).date()
    assert served.last_day > day
    routing = AccessRouting(motis, [], MAX_JOURNEY)
    query = day_query(CENTRAL, ULB, day, TZ)
    answers = search(routing, query)
    assert len(answers) == 1 and len(answers[0].itineraries) > 50
    stored = json.loads(json.dumps([answer_payload(a) for a in answers]))
    profile = TravelProfile(
        CENTRAL.coordinates,
        ULB.coordinates,
        tuple(answer_from_payload(a) for a in stored),
        MAX_JOURNEY,
    )

    def identity(journey: Journey) -> tuple[object, ...]:
        legs = tuple((leg.mode, leg.trip_id) for leg in journey.legs)
        return journey.departure, journey.arrival, journey.transfers, legs, journey.itinerary_id

    start = datetime.combine(day, time(0), tzinfo=TZ)
    for hour, minute in ((7, 30), (9, 0), (12, 15), (17, 45), (21, 0)):
        bound = datetime.combine(day, time(hour, minute), tzinfo=TZ)
        for direct in (
            TripQuery(
                CENTRAL.coordinates,
                ULB.coordinates,
                depart_after=start,
                arrive_before=bound,
                objective=Objective.LATEST_DEPARTURE,
            ),
            TripQuery(
                CENTRAL.coordinates,
                ULB.coordinates,
                depart_after=bound,
                arrive_before=bound + timedelta(hours=2),
                objective=Objective.EARLIEST_ARRIVAL,
            ),
        ):
            live, read = find_trips(routing, direct).best, profile.trips(direct)
            assert live is not None and read.best is not None, (bound, direct.objective)
            assert identity(read.best)[:3] == identity(live)[:3], (bound, direct.objective)
            assert identity(live) in {identity(j) for j in read.journeys}
