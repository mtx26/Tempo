"""MOTIS client contract tests with a mocked HTTP transport.

These tests prove the client builds requests and parses responses according to the OpenAPI
contract as read on 2026-11-23. They do NOT prove compatibility with a running MOTIS server.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
import pytest

from tempo.transport.motis import MotisClient
from tempo.transport.places import Coordinates
from tempo.transport.routing import PlanRequest, RoutingUnavailableError

FIXTURE: dict[str, Any] = json.loads(
    (Path(__file__).parent / "fixtures" / "motis_plan_v6.json").read_text(encoding="utf-8")
)
AVAILABLE = {
    **FIXTURE,
    "itineraries": [
        j for j in FIXTURE["itineraries"] if not any(leg.get("cancelled") for leg in j["legs"])
    ],
}
ORIGIN = Coordinates(50.668, 4.612)
DESTINATION = Coordinates(50.85, 4.35)
ARRIVE_BY = datetime(2026, 12, 1, 8, 30, tzinfo=UTC)


def client(handler: Any) -> MotisClient:
    http = httpx2.Client(transport=httpx2.MockTransport(handler))
    return MotisClient("http://tempo-routing:8080", http_client=http)


def ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=AVAILABLE)


def test_request_uses_v6_plan_with_arrive_by_and_coordinates() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok(request)

    client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    (request,) = seen
    assert request.url.path == "/api/v6/plan"
    params = request.url.params
    assert params["fromPlace"] == "50.668000,4.612000"
    assert params["toPlace"] == "50.850000,4.350000"
    assert params["arriveBy"] == "true"
    assert params["time"] == "2026-12-01T08:30:00Z"


def test_itineraries_are_parsed_with_realtime_flags() -> None:
    journeys = client(ok).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)).journeys
    transit = next(j for j in journeys if j.transfers == 1)
    assert transit.departure == datetime(2026, 12, 1, 6, 40, tzinfo=UTC)
    assert transit.arrival == datetime(2026, 12, 1, 7, 25, tzinfo=UTC)
    assert [leg.mode for leg in transit.legs] == ["WALK", "REGIONAL_RAIL", "WALK"]
    rail = transit.legs[1]
    assert rail.realtime is True
    assert rail.line == "S8"
    assert rail.agency == "SNCB"
    assert rail.delay == timedelta(minutes=2)
    assert transit.uses_realtime is True


def test_native_cursor_controls_the_continuation_window() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        params = request.url.params
        assert params["pageCursor"] == "EARLIER|1796113800"
        assert params["algorithm"] == "RAPTOR"
        assert params["numItineraries"] == "0"
        assert "time" not in params and "searchWindow" not in params
        return ok(request)

    client(handler).plan(
        PlanRequest(
            ORIGIN,
            DESTINATION,
            ARRIVE_BY,
            arrive_by=True,
            window=timedelta(hours=1),
            cursor="EARLIER|1796113800",
        )
    )


def test_reported_platform_change_and_missing_arrival_track() -> None:
    response = json.loads(json.dumps(AVAILABLE))
    rail = response["itineraries"][0]["legs"][1]
    rail["from"].update(track="4", scheduledTrack="2", departureTimestampReason="OBSERVED")
    rail["to"]["scheduledTrack"] = "8"
    rail["to"]["arrivalTimestampReason"] = "PREDICTED"
    rail["intermediateStops"] = [{"name": "Halte supprimée", "cancelled": True}]

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=response)

    journeys = (
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)).journeys
    )
    parsed = next(j for j in journeys if j.transfers == 1).legs[1]
    assert parsed.departure_track == "4"
    assert parsed.scheduled_departure_track == "2"
    assert parsed.arrival_track is None
    assert parsed.scheduled_arrival_track == "8"
    assert parsed.departure_time_reason == "OBSERVED"
    assert parsed.arrival_time_reason == "PREDICTED"
    assert parsed.skipped_stops == ("Halte supprimée",)


def test_direct_walking_route_is_kept_as_a_valid_option() -> None:
    journeys = client(ok).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)).journeys
    walk = next(j for j in journeys if all(leg.mode == "WALK" for leg in j.legs))
    assert walk.duration == timedelta(minutes=90)
    assert walk.uses_realtime is False


def test_cancelled_leg_in_a_realtime_plan_is_a_routing_error() -> None:
    with pytest.raises(RoutingUnavailableError, match="cancelled leg"):
        client(lambda _: httpx2.Response(200, json=FIXTURE)).plan(
            PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)
        )


@pytest.mark.parametrize("status", [400, 404, 500, 503])
def test_http_errors_raise_routing_unavailable(status: int) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": "boom"})

    with pytest.raises(RoutingUnavailableError):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


def test_timeout_raises_routing_unavailable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    with pytest.raises(RoutingUnavailableError):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


@pytest.mark.parametrize(
    "body",
    [b"not json", b'{"itineraries": "nope"}', b'{"itineraries": [{"legs": []}]}'],
)
def test_malformed_response_raises_instead_of_partial_data(body: bytes) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    with pytest.raises(RoutingUnavailableError):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


def test_naive_query_time_is_rejected() -> None:
    with pytest.raises(ValueError):
        client(ok).plan(PlanRequest(ORIGIN, DESTINATION, datetime(2026, 12, 1, 8), arrive_by=True))


@pytest.mark.parametrize("url", ["ftp://x", "tempo-routing:8080", ""])
def test_invalid_base_url_is_rejected(url: str) -> None:
    with pytest.raises(ValueError):
        MotisClient(url)


# --- recorded from a REAL MOTIS v2.11.4 (Brussels test region) ------------------------------

REAL = json.loads(
    (Path(__file__).parent / "fixtures" / "motis_plan_v6_real_brussels.json").read_text(
        encoding="utf-8"
    )
)


def test_recorded_real_response_parses_into_consistent_journeys() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=REAL)

    journeys = (
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)).journeys
    )
    assert len(journeys) == len(REAL["itineraries"]) + len(REAL["direct"])
    agencies = {leg.agency for j in journeys for leg in j.legs if leg.is_transit}
    assert "STIB" in agencies
    stib_legs = [leg for j in journeys for leg in j.legs if leg.agency == "STIB"]
    assert all(not leg.realtime for leg in stib_legs)  # STIB publishes no realtime feed


def test_server_error_message_is_kept_in_the_exception() -> None:
    message = "query time 2027-01-22 09:56 is outside of loaded timetable window"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": message})

    with pytest.raises(RoutingUnavailableError, match="outside of loaded timetable window"):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


def test_max_travel_is_sent_as_motis_max_travel_time() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok(request)

    motis = client(handler)
    motis.plan(
        PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True, max_travel=timedelta(hours=3))
    )
    motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, max_travel=timedelta(minutes=20)))
    motis.plan(
        PlanRequest(
            ORIGIN,
            DESTINATION,
            ARRIVE_BY,
            max_travel=timedelta(minutes=40),
            options=(("maxDirectTime", "3600"),),
        )
    )
    assert seen[0].url.params["maxTravelTime"] == "180"
    assert "maxDirectTime" not in seen[0].url.params
    assert "maxTravelTime" not in seen[1].url.params
    assert seen[2].url.params["maxDirectTime"] == "1200"
    assert seen[3].url.params["maxDirectTime"] == "2400"


GEOCODE = [
    {
        "type": "ADDRESS",
        "name": "Rue de la Station 12",
        "id": "a1",
        "lat": 50.4,
        "lon": 4.2,
        "street": "Rue de la Station",
        "houseNumber": "12",
        "zip": "6500",
        "tokens": [],
        "score": 1.0,
        "areas": [{"name": "Exempleville", "adminLevel": 8, "matched": True, "default": True}],
    },
    {
        "type": "STOP",
        "name": "Exempleville Gare",
        "id": "s1",
        "lat": 50.41,
        "lon": 4.21,
        "tokens": [],
        "score": 0.8,
        "areas": [],
    },
]


def test_geocode_asks_the_local_motis_geocoder_and_labels_matches() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200, json=GEOCODE)

    matches = client(handler).geocode("rue de la station 12", near=ORIGIN)
    (request,) = seen
    assert request.url.path == "/api/v1/geocode"
    assert request.url.params["text"] == "rue de la station 12"
    assert request.url.params["place"] == "50.668000,4.612000"
    assert [m.kind for m in matches] == ["ADDRESS", "STOP"]
    assert matches[0].label == "Rue de la Station 12, 6500 Exempleville"
    assert (matches[0].coordinates.lat, matches[0].coordinates.lon) == (50.4, 4.2)
    assert matches[1].label == "Exempleville Gare"


def test_geocode_errors_are_routing_unavailable() -> None:
    def disabled(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, text="geocoding not enabled")

    with pytest.raises(RoutingUnavailableError, match="404"):
        client(disabled).geocode("x y z")
