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
from tempo.transport.routing import (
    BrokenChangeError,
    PlanRequest,
    RoutingRefusedError,
    RoutingUnavailableError,
)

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
    # Where it is boarded (issue #4: whether the planned ride may still be caught).
    assert rail.origin_point == Coordinates(50.669, 4.615)
    assert transit.legs[0].origin_point is None  # a walk may start at the phone: never given


def test_one_posted_request_covers_the_whole_window() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok(request)

    client(handler).plan(
        PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True, window=timedelta(hours=24))
    )
    (request,) = seen
    assert request.method == "POST" and json.loads(request.content) == {}
    params = request.url.params
    assert params["time"] == "2026-12-01T08:30:00Z"
    assert params["searchWindow"] == str(24 * 3600)
    assert (params["algorithm"], params["numItineraries"]) == ("RAPTOR", "0")
    assert "pageCursor" not in params


def test_first_journeys_use_the_native_extension_beyond_its_initial_span() -> None:
    """For N journeys nigiri first searches N + 1 hours: a narrower range is searched whole."""
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok(request)

    motis = client(handler)
    for window in (timedelta(hours=24), timedelta(hours=5)):
        motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, window=window, first=4))
    wide, narrow = (request.url.params for request in seen)
    assert (wide["numItineraries"], wide["searchWindow"], wide["algorithm"]) == ("4", "0", "RAPTOR")
    assert (narrow["numItineraries"], narrow["searchWindow"]) == ("0", str(5 * 3600))


@pytest.mark.parametrize(
    ("arrive_by", "cursors", "reached"),
    [
        (False, {"nextPageCursor": "LATER|1796144400"}, datetime(2026, 12, 1, 17, tzinfo=UTC)),
        (True, {"previousPageCursor": "EARLIER|1796144400"}, datetime(2026, 12, 1, 17, tzinfo=UTC)),
        (False, {"nextPageCursor": ""}, None),
    ],
    ids=["forward", "backward", "no transit search"],
)
def test_a_native_search_reports_how_far_it_went(
    arrive_by: bool, cursors: dict[str, str], reached: datetime | None
) -> None:
    answer = {**AVAILABLE, "previousPageCursor": "", "nextPageCursor": "", **cursors}
    motis = client(lambda _: httpx2.Response(200, json=answer))
    native = PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by, timedelta(hours=24), first=4)
    assert motis.plan(native).reached == reached
    whole = PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by, timedelta(hours=24))
    assert motis.plan(whole).reached is None


@pytest.mark.parametrize("cursor", ["EARLIER|1796144400", "LATER|soon"])
def test_a_malformed_native_cursor_refuses_the_request(cursor: str) -> None:
    answer = {**AVAILABLE, "nextPageCursor": cursor}
    motis = client(lambda _: httpx2.Response(200, json=answer))
    native = PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, window=timedelta(hours=24), first=4)
    page = motis.plan(native)
    assert page.journeys == () and "malformed" in (page.refused or "")


def test_access_point_stops_are_sent_as_offsets_without_duration() -> None:
    """Transit starts or ends at the stop of an access point; Tempo adds the access leg."""
    bodies: list[Any] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append((request.url.params["fromPlace"], json.loads(request.content)))
        return ok(request)

    station = Coordinates(50.7, 4.6, "sncb:S1")
    motis = client(handler)
    motis.plan(PlanRequest(station, DESTINATION, ARRIVE_BY, origin_access=True))
    motis.plan(PlanRequest(ORIGIN, station, ARRIVE_BY, arrive_by=True, destination_access=True))
    motis.plan(PlanRequest(station, DESTINATION, ARRIVE_BY))  # a place at a stop, no access
    motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, origin_access=True))  # no stop id
    assert bodies == [
        ("sncb:S1", {"fromOffsets": [{"stopId": "sncb:S1", "duration": 0}]}),
        ("50.668000,4.612000", {"toOffsets": [{"stopId": "sncb:S1", "duration": 0}]}),
        ("sncb:S1", {}),
        ("50.668000,4.612000", {}),
    ]


def test_unknown_access_stop_is_reported_like_an_unknown_stop() -> None:
    """MOTIS answers 404 ("unknown feed id", "Could not find timetable location")."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(404, json={"error": 'unknown feed id "nofeed"'})

    station = Coordinates(50.7, 4.6, "nofeed_X")
    page = client(handler).plan(PlanRequest(station, DESTINATION, ARRIVE_BY, origin_access=True))
    assert page.journeys == ()
    assert page.refused == "arrêt MOTIS introuvable, sélectionnez à nouveau l'arrêt"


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


def test_a_cancelled_leg_in_a_realtime_plan_drops_only_its_journey() -> None:
    """Review of R5 (M1): the itineraries with a cancelled leg are left out, the others of the
    page stay (never the whole page refused)."""
    request = PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True)
    page = client(lambda _: httpx2.Response(200, json=FIXTURE)).plan(request)
    assert len(AVAILABLE["itineraries"]) < len(FIXTURE["itineraries"])
    assert page.refused is None and page.journeys
    assert page == client(ok).plan(request)


@pytest.mark.parametrize("status", [500, 503])
def test_server_errors_raise_routing_unavailable(status: int) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": "boom"})

    with pytest.raises(RoutingUnavailableError):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


@pytest.mark.parametrize("status", [400, 404])
def test_a_client_error_refuses_only_that_request(status: int) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"error": "boom"})

    page = client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    assert page.journeys == () and page.refused == f"MOTIS returned HTTP {status}: boom"


def test_timeout_raises_routing_unavailable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("slow", request=request)

    with pytest.raises(RoutingUnavailableError):
        client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))


@pytest.mark.parametrize(
    "body",
    [b"not json", b'{"itineraries": "nope"}', b'{"itineraries": [{"legs": []}]}'],
)
def test_a_malformed_response_refuses_the_request_without_partial_data(body: bytes) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=body)

    page = client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    assert page.journeys == () and "malformed" in (page.refused or "")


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


def test_server_error_message_is_kept_as_the_cause() -> None:
    message = "query time 2027-01-22 09:56 is outside of loaded timetable window"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(400, json={"error": message})

    page = client(handler).plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    assert page.refused == f"MOTIS returned HTTP 400: {message}"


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


@pytest.mark.parametrize(
    ("status", "body", "error"),
    [
        (404, b"geocoding not enabled", RoutingRefusedError),
        (200, b"not json", RoutingRefusedError),
        (503, b"", RoutingUnavailableError),
    ],
)
def test_geocoding_is_classified_like_every_call(
    status: int, body: bytes, error: type[Exception]
) -> None:
    """Review of R5 (M5): one classification for every MOTIS call (``_call``): a 4xx or a
    malformed answer refuses the request, a 5xx is an outage."""
    motis = client(lambda request: httpx2.Response(status, content=body))
    with pytest.raises(error):
        motis.geocode("x y z")


@pytest.mark.parametrize(
    ("status", "error"), [(404, RoutingRefusedError), (502, RoutingUnavailableError)]
)
def test_refreshing_an_itinerary_is_classified_like_every_call(
    status: int, error: type[Exception]
) -> None:
    motis = client(lambda request: httpx2.Response(status, json={"error": "unknown itinerary"}))
    with pytest.raises(error):
        motis.refresh_itinerary("abc")


def late(raw: dict[str, Any], minutes: int, legs: int) -> dict[str, Any]:
    """``raw`` as MOTIS reconstructs it with its first ``legs`` legs ``minutes`` late: each ride
    at its real time, a walk leaving when the leg before it arrives (``reconstruct_itinerary``
    of MOTIS v2.11.4), the rides after it untouched."""
    shift = timedelta(minutes=minutes)

    def moved(stamp: str) -> str:
        return (datetime.fromisoformat(stamp) + shift).strftime("%Y-%m-%dT%H:%M:%SZ")

    return {
        **raw,
        "legs": [
            {**leg, "startTime": moved(leg["startTime"]), "endTime": moved(leg["endTime"])}
            if i < legs
            else leg
            for i, leg in enumerate(raw["legs"])
        ],
    }


def test_a_refreshed_itinerary_with_a_change_no_longer_possible_is_a_broken_change() -> None:
    """Issue #18: MOTIS says nothing of a change no longer possible. Its bus, then the walk to
    the train, 2 min late: the train leaves before the walk ends. The refresh says the change
    is broken (``BrokenChangeError``), never a malformed answer, and whether a ride is cancelled
    too; on time, the walk ends as the train leaves and the journey is read."""
    itinerary = REAL["itineraries"][2]  # bus 7:21-7:29, walk 7:29-7:31, train 7:31

    def answer(raw: dict[str, Any]) -> MotisClient:
        return client(lambda request: httpx2.Response(200, json=raw))

    with pytest.raises(BrokenChangeError) as missed:
        answer(late(itinerary, 2, legs=3)).refresh_itinerary("abc")
    assert not missed.value.cancelled
    gone = late(itinerary, 2, legs=3)
    gone["legs"][3] = {**gone["legs"][3], "cancelled": True}
    with pytest.raises(BrokenChangeError) as cancelled:
        answer(gone).refresh_itinerary("abc")
    assert cancelled.value.cancelled
    still = answer(late(itinerary, 0, legs=3)).refresh_itinerary("abc")
    assert still.itinerary_id == itinerary["id"] and still.transfers == 2


def test_a_refused_probe_is_an_outage() -> None:
    """The health probe or the timetable gauges refused: the probe failed, an outage."""
    motis = client(lambda request: httpx2.Response(404))
    with pytest.raises(RoutingUnavailableError, match="HTTP 404"):
        motis.check()
    with pytest.raises(RoutingUnavailableError, match="HTTP 404"):
        motis.timetable()


def test_a_static_request_asks_motis_for_the_timetable_without_real_time() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok(request)

    motis = client(handler)
    motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True))
    motis.plan(PlanRequest(ORIGIN, DESTINATION, ARRIVE_BY, arrive_by=True, realtime=False))
    assert [r.url.params["realtimeMode"] for r in seen] == ["REALTIME", "OFF"]


METRICS = """# TYPE nigiri_timetable_first_day_timestamp_seconds gauge
nigiri_timetable_first_day_timestamp_seconds{tag="stib"} 1795737600
nigiri_timetable_first_day_timestamp_seconds{tag="sncb"} 1795737600
nigiri_timetable_last_day_timestamp_seconds{tag="stib"} 1797897599
nigiri_timetable_last_day_timestamp_seconds{tag="sncb"} 1798502399
nigiri_timetable_trips_count{tag="stib"} 68791
nigiri_timetable_trips_count{tag="sncb"} 44897
current_trips_running_scheduled_count{agency_id="STIB/MIVB",tag="stib"} 443
nigiri_last_update{feed="rt"} 1796016237
"""


def test_the_served_timetable_is_identified_by_its_static_gauges() -> None:
    """Recorded from MOTIS v2.11.4 (Brussels): the counters of running trips and real time
    change all the time and never change the version; the timetable gauges do."""
    seen: list[httpx2.Request] = []

    def handler(text: str) -> Any:
        def answer(request: httpx2.Request) -> httpx2.Response:
            seen.append(request)
            return httpx2.Response(200, text=text)

        return answer

    served = client(handler(METRICS)).timetable()
    assert seen[0].method == "GET" and seen[0].url.path == "/metrics"
    assert served.last_day == datetime(2026, 12, 28, tzinfo=UTC).date()  # latest dataset (SNCB)
    live = METRICS.replace("} 443", "} 512").replace("1796016237", "1796016299")
    assert client(handler(live)).timetable() == served
    reimported = METRICS.replace("68791", "68790")
    assert client(handler(reimported)).timetable().version != served.version


@pytest.mark.parametrize(("status", "text"), [(503, ""), (200, "motis_routing_requests_total 0\n")])
def test_an_unreadable_timetable_is_a_routing_error(status: int, text: str) -> None:
    motis = client(lambda request: httpx2.Response(status, text=text))
    with pytest.raises(RoutingUnavailableError):
        motis.timetable()


def test_vehicles_near_a_point_at_a_time() -> None:
    """``map/trips`` around the point, within the slack of that instant (user's request of
    11/12; recorded answer of the production MOTIS, 11/12 07:33 local): the vehicles between
    two stops then, each with the stretch of its line's shape it may be on, by its times at
    both stops give or take the slack, when it leaves the stop it runs from and the stop it runs
    to. The phone in that bus (1 min
    behind its timetable) is on that stretch with 2 min of slack, 650 m away without."""
    at = datetime(2026, 12, 11, 6, 33, 55, tzinfo=UTC)
    phone = Coordinates(50.3287, 4.1064)
    segments = json.loads(
        (Path(__file__).parent / "fixtures" / "motis_map_trips_e110.json").read_text(
            encoding="utf-8"
        )
    )
    later = {**segments[0], "departure": "2026-12-11T06:40:00Z", "arrival": "2026-12-11T06:43:00Z"}

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.url.path == "/api/v6/map/trips"
        params = request.url.params
        assert (params["startTime"], params["endTime"]) == (
            "2026-12-11T06:31:55Z",
            "2026-12-11T06:35:55Z",
        )
        assert params["precision"] == "6"
        low, high = (tuple(map(float, params[k].split(","))) for k in ("min", "max"))
        assert 50.3259 < low[0] < 50.3261 and 50.3313 < high[0] < 50.3315
        return httpx2.Response(200, json=[*segments, later])

    slack = timedelta(minutes=2)
    (bus,) = client(handler).vehicles(phone, at, 300.0, slack)
    assert (bus.mode, bus.line) == ("BUS", "E110")
    assert bus.trip_id.startswith("20261211_07:14_tec")
    assert bus.departure == datetime(2026, 12, 11, 6, 31, tzinfo=UTC)
    assert bus.next_stop == Coordinates(50.333169, 4.098633, "tec_gs:tec:Ceqrave2")
    assert bus.arrival == datetime(2026, 12, 11, 6, 34, tzinfo=UTC)
    assert phone.distance_to_path_m(bus.path) < 50
    (on_time,) = client(lambda _: httpx2.Response(200, json=segments)).vehicles(
        phone, at, 300.0, timedelta(0)
    )
    assert 600 < phone.distance_to_path_m(on_time.path) < 700
