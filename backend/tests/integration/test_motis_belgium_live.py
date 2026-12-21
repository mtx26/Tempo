"""Integration tests against a REAL nationwide MOTIS (STIB, SNCB, TEC, De Lijn + OSM Belgium).

Requires ``TEMPO_TEST_MOTIS_BE_URL`` (see docs/local-stack.md). Without it every test
is SKIPPED. Invariants only (operator coverage, deadlines, parsing), never exact times.
"""

import os
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.const import ON_BOARD_RADIUS_M, VEHICLE_SLACK
from tempo.transport.itinerary import TripQuery, find_trips
from tempo.transport.motis import MotisClient
from tempo.transport.places import Coordinates
from tempo.transport.routing import PlanRequest

URL = os.environ.get("TEMPO_TEST_MOTIS_BE_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URL, reason="TEMPO_TEST_MOTIS_BE_URL not set: nationwide MOTIS not run"),
]
TZ = ZoneInfo("Europe/Brussels")
LIEGE = Coordinates(50.6245, 5.5668)
GENT = Coordinates(51.0357, 3.7106)
BASTOGNE = Coordinates(50.0003, 5.7155)
LEUVEN_STATION = Coordinates(50.8812, 4.7157)
HEVERLEE = Coordinates(50.8510, 4.7330)
LLN = Coordinates(50.6693, 4.6155)
WAVRE = Coordinates(50.7166, 4.6013)
CENTRAL = Coordinates(50.8455, 4.3570)


def tomorrow_at(hour: int) -> datetime:
    day = datetime.now(TZ).date() + timedelta(days=1)
    return datetime.combine(day, time(hour), tzinfo=TZ)


@pytest.fixture(scope="module")
def motis() -> MotisClient:
    assert URL is not None
    return MotisClient(URL, timeout_seconds=60)


@pytest.mark.parametrize(
    ("origin", "destination", "agency"),
    [
        (LIEGE, GENT, "NMBS/SNCB"),
        (BASTOGNE, LIEGE, "LETEC"),
        (LEUVEN_STATION, HEVERLEE, "De Lijn"),
        (LLN, WAVRE, "LETEC"),
    ],
)
def test_each_regional_operator_is_routed(
    motis: MotisClient, origin: Coordinates, destination: Coordinates, agency: str
) -> None:
    start = tomorrow_at(8)
    # The local TEC line between Louvain-la-Neuve and Wavre has no Sunday service.
    if start.weekday() >= 5:
        start += timedelta(days=7 - start.weekday())
    journeys = motis.plan(PlanRequest(origin, destination, start, arrive_by=False)).journeys
    agencies = {leg.agency for j in journeys for leg in j.legs if leg.is_transit}
    assert agency in agencies


def test_cross_country_arrive_by_respects_the_deadline(motis: MotisClient) -> None:
    deadline = tomorrow_at(10)
    journeys = motis.plan(PlanRequest(BASTOGNE, GENT, deadline, arrive_by=True)).journeys
    assert journeys
    assert all(j.arrival <= deadline for j in journeys)


def test_zero_transfers_can_exhaust_a_window_without_a_candidate(motis: MotisClient) -> None:
    # MOTIS's default PONG search can stop at an empty look-ahead without covering the window.
    start = tomorrow_at(14)
    result = find_trips(motis, TripQuery(BASTOGNE, GENT, arrive_before=start, max_transfers=0))
    assert not result.journeys


def test_stib_legs_have_no_realtime(motis: MotisClient) -> None:
    journeys = motis.plan(PlanRequest(CENTRAL, LLN, tomorrow_at(8), arrive_by=False)).journeys
    stib = [leg for j in journeys for leg in j.legs if leg.agency == "STIB"]
    assert all(not leg.realtime for leg in stib)


def test_alerts_are_parsed_when_realtime_alerts_are_loaded(motis: MotisClient) -> None:
    journeys = motis.plan(PlanRequest(LIEGE, GENT, tomorrow_at(8), arrive_by=False)).journeys
    for journey in journeys:
        for alert in journey.disruptions:
            assert alert.header


def test_national_geocoder_returns_a_routable_stop_id(motis: MotisClient) -> None:
    stops = [item for item in motis.geocode("Bruxelles-Central") if item.coordinates.stop_id]
    assert stops
    gare = next(stop for stop in stops if stop.label.startswith("Bruxelles-Central"))
    page = motis.plan(PlanRequest(gare.coordinates, GENT, tomorrow_at(8)))
    assert page.itineraries
    assert any(leg.origin_name == "Bruxelles-Central" for j in page.itineraries for leg in j.legs)


def test_native_refresh_keeps_the_transit_legs(motis: MotisClient) -> None:
    page = motis.plan(PlanRequest(LEUVEN_STATION, CENTRAL, tomorrow_at(8)))
    planned = next(j for j in page.itineraries if j.itinerary_id)
    assert planned.itinerary_id is not None
    refreshed = motis.refresh_itinerary(planned.itinerary_id)
    assert [leg.trip_id for leg in refreshed.legs if leg.is_transit] == [
        leg.trip_id for leg in planned.legs if leg.is_transit
    ]


@pytest.mark.parametrize(
    ("origin", "destination", "mode"), [(LIEGE, GENT, "RAIL"), (LLN, WAVRE, "BUS")]
)
def test_the_vehicle_of_a_planned_ride_is_found_on_the_map(
    motis: MotisClient, origin: Coordinates, destination: Coordinates, mode: str
) -> None:
    """The departure check finds the bus or train the phone is in by ``map/trips``
    (``MotisClient.vehicles``) and compares it with the planned journey's ride by ``trip_id``
    (issues #4 and #10): the same identifier on both sides, and the departure from the
    boarding stop read on the map (``Vehicle.departure``, 0.23.0) is the ride's."""
    start = tomorrow_at(8)
    if start.weekday() >= 5:  # the local TEC line has no Sunday service
        start += timedelta(days=7 - start.weekday())
    journeys = motis.plan(PlanRequest(origin, destination, start, arrive_by=False)).journeys
    ride = next(
        (
            leg
            for journey in journeys
            for leg in journey.legs
            if leg.is_transit and leg.trip_id and leg.origin_point is not None and mode in leg.mode
        ),
        None,
    )
    assert ride is not None and ride.origin_point is not None, (start, mode, journeys)
    left = ride.start + timedelta(minutes=1)
    found = motis.vehicles(ride.origin_point, left, ON_BOARD_RADIUS_M, VEHICLE_SLACK)
    mine = [v for v in found if v.trip_id == ride.trip_id]
    assert mine, (ride.trip_id, sorted({v.trip_id for v in found}))
    assert ride.start in {v.departure for v in mine}, [(v.departure, v.arrival) for v in mine]
