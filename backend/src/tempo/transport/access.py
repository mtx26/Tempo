"""Transport access points and realistic journeys, around any routing provider (MOTIS).

A place may be reached from public transport through another place after a fixed, user-given
duration ("from this house I am driven to that bus stop in 10 minutes"). A saved access point is
one way among others: the search also routes the place itself and keeps the better journey
(``itinerary._ways``; 10/12: the bus stopping closer to the campus before the station). The wrapper
routes the journeys through an access point with MOTIS from/to it (from or to its platforms when it
has a MOTIS stop id, see ``PlanRequest.origin_access``) and adds one ``ACCESS`` leg of that
exact duration, so every caller (planning, day journeys, departure checks, conversation
searches) gets complete door-to-door journeys without knowing about access points. A query
point within ``ACCESS_SNAP_RADIUS_M`` of such a place (e.g. the phone's GPS at home) uses it too.

MOTIS receives the time budget left after personal access. Tempo checks the final duration
when it assembles access legs. Temporary access applies at the actual departure or arrival.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any, NamedTuple

from tempo.const import ACCESS_SNAP_RADIUS_M, MAX_JOURNEY
from tempo.timeutil import utc
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, RoutingProvider

ACCESS_MODE = "ACCESS"


@dataclass(frozen=True, slots=True)
class Access:
    place: Place
    """The place the user lives at or goes to."""
    point: Place
    """Where public transport is reached from ``place``."""
    duration: timedelta
    start: datetime | None = None
    end: datetime | None = None
    """Temporary access (stated for a period): applies to journeys at ``[start, end)`` and
    wins over the default access of the same place; both None = the persistent default."""
    one_off: bool = False
    """Stated for a single search, never saved: wins over every saved access, dated included."""

    def applies(self, at: datetime) -> bool:
        return self.start is None or utc(self.start) <= utc(at) < utc(self.end or self.start)


def _leg(origin: str, destination: str, start: datetime, end: datetime) -> Leg:
    return Leg(ACCESS_MODE, origin, destination, start, end, start, end, realtime=False)


@dataclass(frozen=True, slots=True)
class AccessRouting:
    """The declared ways to reach transport and the user's door-to-door duration limit."""

    inner: RoutingProvider
    accesses: list[Access]
    max_journey: timedelta = MAX_JOURNEY

    def regimes(
        self, point: Coordinates, start: datetime, end: datetime
    ) -> list[tuple[Access | None, datetime, datetime]]:
        nearby = sorted(
            (
                a
                for a in self.accesses
                if a.place.coordinates.distance_m(point) <= ACCESS_SNAP_RADIUS_M
            ),
            key=lambda a: (not a.one_off, a.start is None, a.place.coordinates.distance_m(point)),
        )
        bounds = {
            utc(bound)
            for a in nearby
            for bound in (a.start, a.end)
            if bound is not None and start < utc(bound) <= end
        }
        regimes: list[tuple[Access | None, datetime, datetime]] = []
        for lower, upper in pairwise((start, *sorted(bounds), end + timedelta.resolution)):
            access = next((a for a in nearby if a.applies(lower)), None)
            last = upper - timedelta.resolution
            if regimes and regimes[-1][0] == access:
                regimes[-1] = (access, regimes[-1][1], last)
            else:
                regimes.append((access, lower, last))
        return regimes

    @staticmethod
    def door_to_door(journey: Journey, start: Access | None, end: Access | None) -> Journey:
        return around(
            journey,
            None
            if start is None
            else AccessStep(start.place.name, start.point.name, start.duration),
            None if end is None else AccessStep(end.point.name, end.place.name, end.duration),
        )


class AccessStep(NamedTuple):
    """An access leg of a journey."""

    origin: str
    destination: str
    duration: timedelta


def around(journey: Journey, before: AccessStep | None, after: AccessStep | None) -> Journey:
    """``journey`` (MOTIS's, between transport points) with its access legs, door to door; its
    MOTIS itinerary id is kept, so the journey is refreshed live (issue #18)."""
    if before is None and after is None:
        return journey
    legs = list(journey.legs)
    departure, arrival = journey.departure, journey.arrival
    if before is not None:
        departure = journey.departure - before.duration
        legs.insert(0, _leg(before.origin, before.destination, departure, journey.departure))
    if after is not None:
        arrival = journey.arrival + after.duration
        legs.append(_leg(after.origin, after.destination, journey.arrival, arrival))
    return replace(journey, legs=tuple(legs), departure=departure, arrival=arrival)


def published_access(legs: list[dict[str, Any]]) -> tuple[AccessStep | None, AccessStep | None]:
    """The access legs of a published journey (``journey_payload`` legs), first and last."""

    def step(leg: dict[str, Any]) -> AccessStep | None:
        if leg.get("mode") != ACCESS_MODE:
            return None
        start, end = datetime.fromisoformat(leg["start"]), datetime.fromisoformat(leg["end"])
        return AccessStep(leg["from"], leg["to"], end - start)

    return (step(legs[0]), step(legs[-1]) if len(legs) > 1 else None) if legs else (None, None)


Routing = RoutingProvider | AccessRouting
