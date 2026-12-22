"""HTTP client for a private MOTIS instance (``POST /api/v6/plan``).

Built from the MOTIS OpenAPI contract read on 2026-11-23 (ARCHITECTURE.md §3) and verified
against a REAL MOTIS v2.11.4 (Brussels and nationwide data, recorded fixtures, live tests). One
classification for every call (``MotisClient._call``): the service unavailable (connection,
timeout, HTTP 5xx) raises ``RoutingUnavailableError``; a request it refuses (HTTP 4xx, malformed
answer) raises ``RoutingRefusedError``, and a journey request so refused is an empty page with its
cause (``PlanPage.refused``) — never partial data. A failed probe (health, timetable gauges) is
an outage.
"""

import hashlib
import itertools
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

import httpx2

from tempo.timeutil import utc
from tempo.transport.places import EARTH_RADIUS_M, Coordinates
from tempo.transport.routing import (
    STREET_MODES,
    BrokenChangeError,
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingRefusedError,
    RoutingUnavailableError,
    ServiceAlert,
)

PLAN_PATH = "/api/v6/plan"
REFRESH_PATH = "/api/v6/refresh-itinerary"
MAP_TRIPS_PATH = "/api/v6/map/trips"
POLYLINE_PRECISION = 6
GEOCODE_PATH = "/api/v1/geocode"
HEALTH_PATH = "/api/v1/health"
METRICS_PATH = "/metrics"
TIMETABLE_METRICS = "nigiri_timetable_"
"""Gauges MOTIS v2.11.4 computes once from the loaded static timetable, per dataset
(``src/endpoints/metrics.cc``): first and last day, locations, trips, transports x days."""
MAX_ADDRESS_MATCHES = 5
MAX_SEARCH_WINDOW = timedelta(minutes=5759)
"""MOTIS rejects a ``searchWindow`` of ``plan_max_search_window_minutes`` (5760) or more."""
DIRECT_SECONDS = 1800
"""MOTIS's native default of ``maxDirectTime``: sent only for a tighter journey limit."""
TIMEOUT_SECONDS = 30.0
"""Wait for one answer of MOTIS (API and worker)."""
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AddressMatch:
    """One result of MOTIS's local geocoder (OpenStreetMap data of the routing graph)."""

    label: str
    coordinates: Coordinates
    kind: str
    """ADDRESS, PLACE or STOP."""


@dataclass(frozen=True, slots=True)
class ServedTimetable:
    """The static timetable MOTIS serves now."""

    version: str
    """Digest of its timetable gauges: changes with every imported graph."""
    last_day: date
    """Last service day of its datasets (UTC): later days cannot be routed."""


@dataclass(frozen=True, slots=True)
class Vehicle:
    """A vehicle running between two of its stops at a given time (``MotisClient.vehicles``)."""

    trip_id: str
    mode: str
    line: str | None
    path: tuple[Coordinates, ...]
    """Where it may be then along its line's shape, by its times at both stops (as MOTIS's
    map) give or take the slack asked: buses run late or early."""
    departure: datetime
    """When it leaves the stop it runs from (real time when MOTIS has it)."""
    next_stop: Coordinates
    """The stop it runs to (with its MOTIS stop id)."""
    arrival: datetime
    """When it reaches ``next_stop`` (real time when MOTIS has it)."""


def _decode(polyline: str) -> list[Coordinates]:
    """A Google encoded polyline of precision 6 (``POLYLINE_PRECISION``)."""
    values: list[int] = []
    number = shift = 0
    for char in polyline:
        chunk = ord(char) - 63
        number |= (chunk & 0x1F) << shift
        shift += 5
        if chunk < 0x20:
            values.append(~(number >> 1) if number & 1 else number >> 1)
            number = shift = 0
    lat = lon = 0
    points = []
    for d_lat, d_lon in zip(values[::2], values[1::2], strict=True):
        lat, lon = lat + d_lat, lon + d_lon
        points.append(Coordinates(lat / 10**POLYLINE_PRECISION, lon / 10**POLYLINE_PRECISION))
    return points


def _stretch(points: list[Coordinates], start: float, end: float) -> tuple[Coordinates, ...]:
    """The part of the line ``points`` from ``start`` to ``end`` of the way along (0 to 1)."""
    lengths = [a.distance_m(b) for a, b in itertools.pairwise(points)]
    total = sum(lengths) or 1.0
    stretch, done = [], 0.0
    for (a, b), length in zip(itertools.pairwise(points), lengths, strict=True):
        for share in (start, end):
            if done <= share * total <= done + length and length > 0:
                t = (share * total - done) / length
                stretch.append(
                    Coordinates(a.lat + t * (b.lat - a.lat), a.lon + t * (b.lon - a.lon))
                )
        if start * total < done + length and done + length < end * total:
            stretch.append(b)
        done += length
    return tuple(stretch) or (points[-1],)  # ``points`` is never empty (``_vehicles``)


def _vehicles(
    segments: list[dict[str, Any]], at: datetime, slack: timedelta
) -> tuple[Vehicle, ...]:
    """The vehicles of the ``map/trips`` segments they may run within ``slack`` of ``at``
    (between their two stops), one per trip a segment serves."""
    found = []
    for segment in segments:
        departure, arrival = _time(segment["departure"]), _time(segment["arrival"])
        points = _decode(segment["polyline"])
        if not points or not (departure < at + slack and at - slack < arrival):
            continue
        span = (arrival - departure) or timedelta(seconds=1)
        start, end = (min(max((t - departure) / span, 0.0), 1.0) for t in (at - slack, at + slack))
        path = _stretch(points, start, end)
        stop = segment["to"]
        next_stop = Coordinates(float(stop["lat"]), float(stop["lon"]), stop.get("stopId"))
        found += [
            Vehicle(
                str(trip["tripId"]),
                str(segment["mode"]),
                trip.get("displayName"),
                path,
                departure,
                next_stop,
                arrival,
            )
            for trip in segment["trips"]
        ]
    return tuple(found)


def _time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise TypeError("timestamp must be a string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp without UTC offset")
    return parsed


UNSET_BEFORE = datetime(1970, 1, 2, tzinfo=UTC)


def _optional_time(value: Any) -> datetime | None:
    """Missing bound, or an epoch-0 placeholder for "no bound", means unbounded."""
    if value is None:
        return None
    parsed = _time(value)
    return None if parsed < UNSET_BEFORE else parsed


def _alert(raw: dict[str, Any]) -> ServiceAlert:
    header = str(raw.get("headerText") or "").strip()
    description = str(raw.get("descriptionText") or "").strip()
    effect = str(raw.get("effect") or "UNKNOWN_EFFECT")
    periods = tuple(
        (_optional_time(p.get("start")), _optional_time(p.get("end")))
        for p in raw.get("impactPeriod") or ()
    )
    return ServiceAlert(
        header=header or description[:120] or effect,
        description=description,
        effect=effect,
        impact_periods=periods,
    )


def _leg(raw: dict[str, Any]) -> Leg:
    origin, destination = raw["from"], raw["to"]
    return Leg(
        mode=str(raw["mode"]),
        origin_name=str(origin["name"]),
        destination_name=str(destination["name"]),
        start=_time(raw["startTime"]),
        end=_time(raw["endTime"]),
        scheduled_start=_time(raw["scheduledStartTime"]),
        scheduled_end=_time(raw["scheduledEndTime"]),
        realtime=bool(raw["realTime"]),
        cancelled=bool(
            raw.get("cancelled") or origin.get("cancelled") or destination.get("cancelled")
        ),
        line=raw.get("displayName") or raw.get("routeShortName") or raw.get("tripShortName"),
        agency=raw.get("agencyName"),
        departure_track=origin.get("track"),
        arrival_track=destination.get("track"),
        scheduled_departure_track=origin.get("scheduledTrack"),
        scheduled_arrival_track=destination.get("scheduledTrack"),
        departure_time_reason=origin.get("departureTimestampReason"),
        arrival_time_reason=destination.get("arrivalTimestampReason"),
        skipped_stops=tuple(
            stop["name"]
            for stop in raw.get("intermediateStops") or ()
            if stop.get("cancelled") and stop.get("name")
        ),
        alerts=tuple(_alert(alert) for alert in raw.get("alerts") or ()),
        trip_id=raw.get("tripId"),
        origin_stop_id=origin.get("stopId"),
        destination_stop_id=destination.get("stopId"),
        headsign=raw.get("headsign"),
        intermediate_stops=tuple(
            stop["name"] for stop in raw.get("intermediateStops") or () if stop.get("name")
        ),
        # A boarding stop only: the start of a walk may be the phone's position (it stays in
        # Tempo, never in a journey given out).
        origin_point=None
        if raw["mode"] in STREET_MODES
        else Coordinates(float(origin["lat"]), float(origin["lon"])),
    )


def _journey(raw: dict[str, Any]) -> Journey:
    return Journey(
        legs=tuple(_leg(leg) for leg in raw["legs"]),
        departure=_time(raw["startTime"]),
        arrival=_time(raw["endTime"]),
        transfers=int(raw["transfers"]),
        source="motis",
        itinerary_id=raw.get("id"),
    )


MAX_ERROR_TEXT = 300


def _error_text(response: httpx2.Response) -> str:
    """MOTIS error message (e.g. query outside the loaded timetable window), truncated."""
    try:
        text = str(response.json().get("error", ""))
    except (ValueError, AttributeError):
        text = response.text
    return " ".join(text.split())[:MAX_ERROR_TEXT] or "no error message"


def _reached(body: dict[str, Any], arrive_by: bool) -> datetime | None:
    """End of the searched interval in the search direction, read from the page cursor
    (``EARLIER|<from>`` or ``LATER|<to>``, in seconds). No cursor: no transit search ran."""
    cursor = body.get("previousPageCursor" if arrive_by else "nextPageCursor")
    if not cursor:
        return None
    direction, _, stamp = str(cursor).partition("|")
    if direction != ("EARLIER" if arrive_by else "LATER"):
        raise ValueError(f"unexpected page cursor {cursor!r}")
    return datetime.fromtimestamp(int(stamp), UTC)


def _page(body: dict[str, Any], request: PlanRequest, native: bool) -> PlanPage:
    """A plan answer; an itinerary with a cancelled leg (REALTIME) is left out, the others
    stay."""
    page = PlanPage(
        tuple(
            journey
            for journey in (_journey(item) for item in body["itineraries"])
            if not any(leg.cancelled for leg in journey.legs)
        ),
        tuple(_journey(item) for item in body.get("direct", ())),
        _reached(body, request.arrive_by) if native else None,
    )
    if any(leg.is_transit for journey in page.direct for leg in journey.legs):
        raise ValueError("transit leg in a direct route")
    return page


def _matches(items: list[dict[str, Any]]) -> list[AddressMatch]:
    seen = set()
    unique = []
    for item in items:
        match = _match(item)
        if (stop_id := match.coordinates.stop_id) is not None:
            if stop_id in seen:
                continue
            seen.add(stop_id)
        unique.append(match)
    return unique[:MAX_ADDRESS_MATCHES]


def _match(item: dict[str, Any]) -> AddressMatch:
    street = " ".join(p for p in (item.get("street"), item.get("houseNumber")) if p)
    areas = [a["name"] for a in item.get("areas", []) if a.get("default") or a.get("matched")]
    locality = " ".join(p for p in (item.get("zip"), areas[0] if areas else None) if p)
    parts = [item["name"], street if street and street != item["name"] else None, locality]
    label = ", ".join(dict.fromkeys(p for p in parts if p))
    kind = item["type"]
    stop_id = (item.get("id") or None) if kind == "STOP" else None
    return AddressMatch(label, Coordinates(float(item["lat"]), float(item["lon"]), stop_id), kind)


class MotisClient:
    def __init__(
        self,
        base_url: str,
        *,
        http_client: httpx2.Client | None = None,
        timeout_seconds: float = TIMEOUT_SECONDS,
    ) -> None:
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("MOTIS base URL must be an absolute http(s) URL")
        self._base_url = base_url.rstrip("/")
        self._http = http_client or httpx2.Client(timeout=timeout_seconds)

    def _call[T](
        self,
        path: str,
        params: dict[str, str],
        read: Callable[[httpx2.Response], T],
        body: dict[str, Any] | None = None,
    ) -> T:
        """GET, or POST with a JSON body (the parameters stay in the query string), its answer
        read by ``read``. The one classification of a failure, for every call: the service
        unavailable (connection, timeout, HTTP 5xx: ``RoutingUnavailableError``, an outage) or
        this request refused (HTTP 4xx, answer ``read`` cannot read: ``RoutingRefusedError``)."""
        started = monotonic()
        try:
            response = self._http.request(
                "GET" if body is None else "POST", self._base_url + path, params=params, json=body
            )
        except httpx2.HTTPError as exc:
            logger.warning(
                "motis path=%s error=%s elapsed_ms=%.2f",
                path,
                type(exc).__name__,
                (monotonic() - started) * 1000,
            )
            raise RoutingUnavailableError(f"MOTIS request failed: {type(exc).__name__}") from exc
        logger.log(
            logging.INFO if response.status_code == 200 else logging.WARNING,
            "motis path=%s status=%d elapsed_ms=%.2f",
            path,
            response.status_code,
            (monotonic() - started) * 1000,
        )
        if response.status_code >= 500:
            raise RoutingUnavailableError(
                f"MOTIS returned HTTP {response.status_code}: {_error_text(response)}"
            )
        if response.status_code != 200:
            raise RoutingRefusedError(
                f"MOTIS returned HTTP {response.status_code}: {_error_text(response)}",
                response.status_code,
            )
        try:
            return read(response)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError) as exc:
            raise RoutingRefusedError(f"malformed MOTIS response: {exc}") from exc

    def geocode(self, text: str, *, near: Coordinates | None = None) -> list[AddressMatch]:
        """Addresses, places or stops matching ``text`` (best first), from the local geocoder.

        Needs ``geocoding: true`` in the MOTIS configuration; nothing is sent elsewhere."""
        params = {"text": text, "language": "fr", "numResults": str(MAX_ADDRESS_MATCHES)}
        if near is not None:
            params["place"] = near.as_motis()
        return self._call(GEOCODE_PATH, params, lambda response: _matches(response.json()))

    def plan(self, request: PlanRequest) -> PlanPage:
        params = {
            **dict(request.options),
            "fromPlace": request.origin.stop_id or request.origin.as_motis(),
            "toPlace": request.destination.stop_id or request.destination.as_motis(),
            "arriveBy": str(request.arrive_by).lower(),
            "detailedLegs": "false",
            "realtimeMode": "REALTIME" if request.realtime else "OFF",
            "time": utc(request.time, "query time").strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        # PONG may stop at its first empty look-ahead, before covering the window. RAPTOR with
        # no minimum count searches exactly the whole window in one answer. For the first N
        # journeys, nigiri (pinned by v2.11.4) widens the window by N + 1 hours before
        # searching, then extends it natively until it has N: a range no wider than that costs
        # less searched whole.
        native = False
        if request.window is not None:
            native = request.first is not None and request.window > timedelta(
                hours=request.first + 1
            )
            whole = str(int(request.window.total_seconds()))
            params["algorithm"] = "RAPTOR"
            params["numItineraries"], params["searchWindow"] = (
                (str(request.first), "0") if native else ("0", whole)
            )
        # A personal access point with a stop id: transit starts or ends at its platforms
        # rather than after a walk from its position. The offset lasts 0 s because Tempo adds
        # the access leg of the declared duration (``AccessRouting.door_to_door``).
        offsets = {
            name: [{"stopId": place.stop_id, "duration": 0}]
            for name, place, access in (
                ("fromOffsets", request.origin, request.origin_access),
                ("toOffsets", request.destination, request.destination_access),
            )
            if access and place.stop_id
        }
        if request.max_transfers is not None:
            params["maxTransfers"] = str(request.max_transfers)
        if request.max_travel is not None:
            seconds = int(request.max_travel.total_seconds())
            params["maxTravelTime"] = str(seconds // 60)
            # The direct journey is never longer either (MOTIS's limit: asked, else its own).
            if seconds < int(params.get("maxDirectTime", DIRECT_SECONDS)):
                params["maxDirectTime"] = str(seconds)
        # A refused request (``_call``): no journey for it, with its cause.
        try:
            return self._call(
                PLAN_PATH, params, lambda response: _page(response.json(), request, native), offsets
            )
        except RoutingRefusedError as exc:
            if exc.status == 404 and (request.origin.stop_id or request.destination.stop_id):
                return PlanPage(refused="arrêt MOTIS introuvable, sélectionnez à nouveau l'arrêt")
            return PlanPage(refused=str(exc))

    def check(self) -> None:
        """The routing service answers its health probe (``/api/v1/health``); else
        ``RoutingUnavailableError`` says why (a probe refused is an outage too)."""
        try:
            self._call(HEALTH_PATH, {}, lambda _: None)
        except RoutingRefusedError as exc:
            raise RoutingUnavailableError(f"MOTIS health: {exc}") from exc

    def timetable(self) -> ServedTimetable:
        """Identity of the graph being served, read from its timetable gauges: the import
        marker of the routing service is not visible from here, and a new ``READY`` is not
        served before its import succeeded. Unreadable, the probe failed: an outage."""
        try:
            return self._call(METRICS_PATH, {}, lambda response: _served(response.text))
        except RoutingRefusedError as exc:
            raise RoutingUnavailableError(f"MOTIS timetable: {exc}") from exc

    def vehicles(
        self, near: Coordinates, at: datetime, radius_m: float, slack: timedelta
    ) -> tuple[Vehicle, ...]:
        """The vehicles MOTIS has running within ``slack`` of ``at`` on lines crossing the
        ``radius_m`` box around ``near`` (``map/trips``, the search of MOTIS's map: timetable
        and real time), each with where it may be then (``Vehicle.path``): the user's request
        of 11/12, which vehicle the phone is on."""
        lat = radius_m / (math.pi / 180 * EARTH_RADIUS_M)
        lon = lat / math.cos(math.radians(near.lat))
        at = utc(at, "vehicle time")
        params = {
            "min": f"{near.lat - lat:.6f},{near.lon - lon:.6f}",
            "max": f"{near.lat + lat:.6f},{near.lon + lon:.6f}",
            "startTime": (at - slack).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endTime": (at + slack).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "zoom": "20",
            "precision": str(POLYLINE_PRECISION),
        }
        return self._call(
            MAP_TRIPS_PATH, params, lambda response: _vehicles(response.json(), at, slack)
        )

    def refresh_itinerary(self, itinerary_id: str) -> Journey:
        """MOTIS's current view of a published itinerary (``RoutingRefusedError`` when it
        refuses that one)."""
        return self._call(
            REFRESH_PATH,
            {"itineraryId": itinerary_id, "detailedLegs": "false"},
            lambda response: _refreshed(response.json()),
        )


def _refreshed(raw: dict[str, Any]) -> Journey:
    """A refreshed itinerary (``refresh_itinerary``); ``BrokenChangeError`` when a leg starts
    before the previous one ends: a change no longer possible, never a malformed answer."""
    legs = raw["legs"]
    if any(_time(b["startTime"]) < _time(a["endTime"]) for a, b in itertools.pairwise(legs)):
        raise BrokenChangeError(cancelled=any(leg.get("cancelled") for leg in legs))
    return _journey(raw)


def _served(text: str) -> ServedTimetable:
    gauges = sorted(
        line.strip() for line in text.splitlines() if line.startswith(TIMETABLE_METRICS)
    )
    last = max(
        float(line.rpartition(" ")[2])
        for line in gauges
        if line.startswith(f"{TIMETABLE_METRICS}last_day_timestamp_seconds")
    )
    version = hashlib.sha256("\n".join(gauges).encode()).hexdigest()[:24]
    return ServedTimetable(version, datetime.fromtimestamp(last, UTC).date())
