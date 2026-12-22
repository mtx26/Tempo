"""Routing abstraction: journeys, legs and the provider protocol.

Providers must raise ``RoutingUnavailableError`` when the service is unavailable rather than return
partial or invented journeys; a request they refuse is an empty ``PlanPage`` with its cause.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

from tempo.timeutil import utc
from tempo.transport.places import Coordinates


class RoutingUnavailableError(RuntimeError):
    """The routing service is unavailable (failed probe, connection error, timeout, HTTP 5xx):
    an outage. A request it refuses is not one (``RoutingRefusedError``, ``PlanPage.refused``)."""


class BrokenChangeError(RuntimeError):
    """MOTIS's current view of an itinerary misses one of its changes: a leg starts before the
    previous one ends. MOTIS says no more: its reconstruction keeps each ride at its real time
    and starts a walk when the leg before it arrives (issue #18). Neither an outage nor a
    refused request. ``cancelled``: a ride of it is cancelled too (MOTIS leaves a ride it no
    longer finds at its scheduled times, which can overlap the leg before)."""

    def __init__(self, *, cancelled: bool) -> None:
        super().__init__("change no longer possible")
        self.cancelled = cancelled


class RoutingRefusedError(ValueError):
    """The routing service refused one request (HTTP 4xx, malformed answer): no answer for this
    request only, never an outage. ``status``: its HTTP status (None: malformed answer)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


STREET_MODES = frozenset(
    {
        "WALK",
        "BIKE",
        "RENTAL",
        "CAR",
        "HGV",
        "CAR_PARKING",
        "CAR_DROPOFF",
        "ODM",
        "RIDE_SHARING",
        "ACCESS",  # fixed user-given access to transport (``transport.access``)
    }
)


@dataclass(frozen=True, slots=True)
class ServiceAlert:
    """Operator notice attached to a leg by MOTIS (GTFS-RT Service Alerts).

    MOTIS attaches network-wide notices (e.g. every SNCB alert on every SNCB leg) and notices
    outside their impact period, so an alert is NOT proof that the leg is affected: Tempo
    reports alerts relevant in time as warnings and never drops a journey because of them.
    Cancellations and delays come from trip updates (``Leg.cancelled``, ``Leg.delay``).
    """

    header: str
    description: str = ""
    effect: str = "UNKNOWN_EFFECT"
    impact_periods: tuple[tuple[datetime | None, datetime | None], ...] = ()
    """Empty: no period published (unbounded)."""

    def active_during(self, start: datetime, end: datetime) -> bool:
        if not self.impact_periods:
            return True
        s, e = utc(start, "start"), utc(end, "end")
        return any(
            (p_start is None or utc(p_start, "period start") < e)
            and (p_end is None or utc(p_end, "period end") > s)
            for p_start, p_end in self.impact_periods
        )


@dataclass(frozen=True, slots=True)
class Leg:
    mode: str
    origin_name: str
    destination_name: str
    start: datetime
    end: datetime
    scheduled_start: datetime
    scheduled_end: datetime
    realtime: bool
    """True when times include live data from the operator (GTFS-RT/SIRI via MOTIS)."""
    cancelled: bool = False
    line: str | None = None
    agency: str | None = None
    alerts: tuple[ServiceAlert, ...] = ()
    departure_track: str | None = None
    arrival_track: str | None = None
    scheduled_departure_track: str | None = None
    scheduled_arrival_track: str | None = None
    departure_time_reason: str | None = None
    arrival_time_reason: str | None = None
    skipped_stops: tuple[str, ...] = ()
    trip_id: str | None = None
    origin_stop_id: str | None = None
    destination_stop_id: str | None = None
    headsign: str | None = None
    intermediate_stops: tuple[str, ...] = ()
    origin_point: Coordinates | None = None
    """Where the leg starts (a ride: its boarding stop), when the provider gives it."""

    def __post_init__(self) -> None:
        start, end = utc(self.start, "leg start"), utc(self.end, "leg end")
        utc(self.scheduled_start, "leg scheduled start")
        utc(self.scheduled_end, "leg scheduled end")
        if end < start:
            raise ValueError("leg ends before it starts")

    @property
    def is_transit(self) -> bool:
        return self.mode not in STREET_MODES

    @property
    def delay(self) -> timedelta:
        return self.start.astimezone(UTC) - self.scheduled_start.astimezone(UTC)

    @property
    def arrival_delay(self) -> timedelta:
        return self.end.astimezone(UTC) - self.scheduled_end.astimezone(UTC)

    @property
    def relevant_alerts(self) -> tuple[ServiceAlert, ...]:
        return tuple(a for a in self.alerts if a.active_during(self.start, self.end))


@dataclass(frozen=True, slots=True)
class Journey:
    legs: tuple[Leg, ...]
    departure: datetime
    arrival: datetime
    transfers: int
    source: str
    itinerary_id: str | None = None

    def __post_init__(self) -> None:
        """Reject inconsistent itineraries: they could hide a mandatory trip."""
        departure = utc(self.departure, "departure")
        arrival = utc(self.arrival, "arrival")
        if not self.legs:
            raise ValueError("journey without legs")
        if arrival < departure:
            raise ValueError("journey arrives before it departs")
        cursor = departure
        for leg in self.legs:
            if leg.start.astimezone(UTC) < cursor:
                raise ValueError("journey legs overlap or start before the departure")
            cursor = leg.end.astimezone(UTC)
        if cursor > arrival:
            raise ValueError("journey legs end after the arrival")

    @property
    def duration(self) -> timedelta:
        return self.arrival.astimezone(UTC) - self.departure.astimezone(UTC)

    @property
    def uses_realtime(self) -> bool:
        return any(leg.realtime for leg in self.legs)

    @property
    def disruptions(self) -> tuple[ServiceAlert, ...]:
        """Distinct alerts relevant in time to at least one leg (network-wide ones included)."""
        return tuple(dict.fromkeys(alert for leg in self.legs for alert in leg.relevant_alerts))


@dataclass(frozen=True, slots=True)
class PlanRequest:
    origin: Coordinates
    destination: Coordinates
    time: datetime
    arrive_by: bool = False
    window: timedelta | None = None
    max_travel: timedelta | None = None
    max_transfers: int | None = None
    options: tuple[tuple[str, str], ...] = ()
    first: int | None = None
    """Only this many journeys from ``time`` onwards in the search direction are needed (the
    objective follows that direction): the provider may search less than ``window``, or beyond
    it until it has them. None: every journey of ``window``."""
    origin_access: bool = False
    """``origin`` is a personal access point (``transport.access``): with a stop id, transit
    starts at that stop, without a first mile; the access leg itself is added by Tempo."""
    destination_access: bool = False
    """The same for ``destination``: transit ends at its stop, without a last mile."""
    realtime: bool = True
    """False: route on the static timetable, without live data."""


@dataclass(frozen=True, slots=True)
class PlanPage:
    """The complete answer to one ``PlanRequest``."""

    itineraries: tuple[Journey, ...] = ()
    direct: tuple[Journey, ...] = ()
    reached: datetime | None = None
    """For ``PlanRequest.first``: how far the search went from ``time`` in the request direction
    (MOTIS reports it in its page cursor). None: the whole window was searched."""
    refused: str | None = None
    """Why the service refused this request or garbled its answer (HTTP 4xx, malformed body):
    no journey for this request only, never an outage."""

    @property
    def journeys(self) -> tuple[Journey, ...]:
        return self.direct + self.itineraries


class RoutingProvider(Protocol):
    def plan(self, request: PlanRequest) -> PlanPage: ...
