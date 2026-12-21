"""Departure re-check from the user's CURRENT position (HA phone tracker) with live routing.

Used shortly before a mandatory trip (worker): "can I still make it, and when must I leave?".
Rules (ARCHITECTURE.md "Departure re-check"):
- Only a FRESH and accurate phone position is used; otherwise UNKNOWN_POSITION (never stale GPS,
  never a guessed home).
- The answer comes from the routing provider at check time, so MOTIS live delays and
  cancellations are included; no journey is invented. Routing outage, or a search the routing
  refused (HTTP 4xx, malformed answer: its cause given) ⇒ UNKNOWN_ROUTING: the reminder of the
  planned departure stays and nothing is planned again for that alone.
- The trip conditions of the journey (``preference``) apply as in the plan: strict ones filter,
  soft ones rank.
- Target: arrive ``buffer`` before the event. If no journey keeps the buffer, the earliest arrival
  still before the event start ⇒ AT_RISK; arriving after the start ⇒ LATE (with minutes); no
  journey at all ⇒ IMPOSSIBLE. Each status is returned; the worker decides what it notifies.
- Within ``ARRIVED_RADIUS_M`` of the event place ⇒ ALREADY_THERE (no trip needed).
- ``reason`` is in the user's words (French), kept in the check state; a routing outage or
  refusal gives the cause the routing client reports.
- The planned ride is missed only once it has left (issue #4): ``planned_ride`` gives the
  journey by it while it may still be caught; when it still gets there in time, the worker
  tells the user to leave now for it, never lateness.
- At the origin of the journey and no nearer its boarding stop (when one is known), the check
  leaves from the place, as the plan does (``checked_position``, issue #6).
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from tempo.const import ARRIVED_RADIUS_M, LEAVE_NOW_WINDOW
from tempo.timeutil import utc
from tempo.transport.access import Routing
from tempo.transport.itinerary import Objective, Scorer, TripQuery, find_trips, journey_notes
from tempo.transport.location import (
    LocatedEvent,
    PhonePosition,
    PositionStatus,
    assess_position,
    is_at,
)
from tempo.transport.places import Coordinates
from tempo.transport.routing import (
    STREET_MODES,
    Journey,
    RoutingUnavailableError,
)


class DepartureStatus(StrEnum):
    ALREADY_THERE = "already_there"
    ON_TIME = "on_time"
    """A journey keeps the buffer and leaves more than ``LEAVE_NOW_WINDOW`` from now."""
    LEAVE_NOW = "leave_now"
    LEAVE_EARLIER = "leave_earlier"
    """Like ON_TIME/LEAVE_NOW, but earlier than the previously planned departure."""
    AT_RISK = "at_risk"
    LATE = "late"
    IMPOSSIBLE = "impossible"
    UNKNOWN_POSITION = "unknown_position"
    UNKNOWN_ROUTING = "unknown_routing"
    ON_BOARD = "on_board"
    """Set by the worker, never by ``check_departure``: the phone follows a ride of the trip."""


_POSITION_WORDS = {
    PositionStatus.STALE: "trop ancienne",
    PositionStatus.INACCURATE: "imprécise",
    PositionStatus.UNAVAILABLE: "indisponible",
}
"""Why the phone position is not used, in the words of the alert."""


@dataclass(frozen=True, slots=True)
class DepartureAdvice:
    status: DepartureStatus
    journey: Journey | None = None
    leave_at: datetime | None = None
    minutes_late: int = 0
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def check_departure(
    target: LocatedEvent,
    position: PhonePosition | None,
    provider: Routing,
    *,
    now: datetime,
    buffer: timedelta,
    planned_departure: datetime | None = None,
    preference: Scorer | None = None,
) -> DepartureAdvice:
    now_u, start = utc(now), utc(target.start)
    if target.place is None:
        raise ValueError("departure check needs a known place")
    destination = target.place.coordinates
    status = assess_position(position, now)
    if status is not PositionStatus.FRESH or position is None:
        return DepartureAdvice(
            DepartureStatus.UNKNOWN_POSITION,
            reason=f"position du téléphone {_POSITION_WORDS[status]}",
        )
    here = position.coordinates
    if here.distance_m(destination) <= ARRIVED_RADIUS_M:
        return DepartureAdvice(DepartureStatus.ALREADY_THERE)
    if start <= now_u:
        return DepartureAdvice(
            DepartureStatus.LATE,
            minutes_late=int((now_u - start).total_seconds() // 60),
            reason="l'événement a déjà commencé et vous n'y êtes pas",
        )

    deadline = start - buffer
    try:
        if deadline > now_u:
            on_time = find_trips(
                provider,
                TripQuery(
                    here,
                    destination,
                    depart_after=now_u,
                    arrive_before=deadline,
                    objective=Objective.LATEST_DEPARTURE,
                    preference=preference,
                ),
            )
            if (best := on_time.best) is not None:
                leave_at = utc(best.departure)
                if planned_departure is not None and leave_at < utc(planned_departure):
                    advice = DepartureStatus.LEAVE_EARLIER
                elif leave_at - now_u <= LEAVE_NOW_WINDOW:
                    advice = DepartureStatus.LEAVE_NOW
                else:
                    advice = DepartureStatus.ON_TIME
                return DepartureAdvice(advice, best, leave_at, warnings=journey_notes(best).all)
            if on_time.refused:
                return DepartureAdvice(DepartureStatus.UNKNOWN_ROUTING, reason=on_time.refused)

        fallback = find_trips(
            provider,
            TripQuery(
                here,
                destination,
                depart_after=now_u,
                objective=Objective.EARLIEST_ARRIVAL,
                preference=preference,
            ),
        )
    except RoutingUnavailableError as exc:
        return DepartureAdvice(DepartureStatus.UNKNOWN_ROUTING, reason=str(exc))

    earliest = fallback.best
    if earliest is None:
        if fallback.refused:
            return DepartureAdvice(DepartureStatus.UNKNOWN_ROUTING, reason=fallback.refused)
        return DepartureAdvice(
            DepartureStatus.IMPOSSIBLE, reason="aucun trajet trouvé depuis votre position"
        )
    arrival = utc(earliest.arrival)
    if arrival <= start:
        return DepartureAdvice(
            DepartureStatus.AT_RISK,
            earliest,
            utc(earliest.departure),
            reason=f"arrivée {int((start - arrival).total_seconds() // 60)} min avant le début, "
            f"moins que la marge de {int(buffer.total_seconds() // 60)} min",
            warnings=journey_notes(earliest).all,
        )
    return DepartureAdvice(
        DepartureStatus.LATE,
        earliest,
        utc(earliest.departure),
        minutes_late=-(-int((arrival - start).total_seconds()) // 60),
        reason="arrivée au plus tôt après le début",
        warnings=journey_notes(earliest).all,
    )


def checked_position(
    position: PhonePosition, legs: Sequence[Mapping[str, Any]], origin: Coordinates
) -> PhonePosition:
    """Where the departure is checked from: the place the journey leaves from (``origin``)
    while the phone is at it (``is_at``, as for the planned ride) and no nearer the boarding
    stop of the planned journey (``journey_payload`` legs) than it, as the plan leaves from it
    (user's decision of 19/12, issue #6: a few metres behind the point of the place never make
    the walk to the same bus longer, nor « Pars plus tôt »); without a known boarding stop (a
    journey on foot all the way, legs stored before the stops were), the place too while the
    phone is at it (same decision); else the phone position."""
    boarding = _boarding(legs)
    if not is_at(position, origin) or (
        boarding is not None
        and position.coordinates.distance_m(boarding[1]) < origin.distance_m(boarding[1])
    ):
        return position
    return replace(position, coordinates=origin)


def _boarding(legs: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], Coordinates] | None:
    """The first ride of the planned journey and its boarding stop, from MOTIS
    (``Leg.origin_point``); None when not known."""
    ride = next((leg for leg in legs if leg["mode"] not in STREET_MODES), None)
    point = None if ride is None else ride.get("origin_point")
    if ride is None or point is None:
        return None
    return ride, Coordinates(point["lat"], point["lon"], ride.get("origin_stop_id"))


def planned_ride(
    routing: Routing,
    legs: Sequence[Mapping[str, Any]],
    position: PhonePosition,
    origin: Coordinates,
    destination: Coordinates,
) -> Journey | None:
    """The journey, live, by the first ride of the planned journey (``journey_payload`` legs)
    from its boarding stop, while that ride may still be caught from ``position`` (issue #4);
    None once it is missed or when not known. Whether it still gets there in time is the
    caller's.

    The phone is where the journey leaves from (``is_at`` ``origin``, as for « Tu n'es pas
    parti », issue #5), or no farther from the boarding stop than ``origin`` is; and MOTIS,
    live, still has that ride leaving the stop at or after the minute the position was taken
    (its times are whole minutes). A position taken before the ride left never proves it
    missed; a ride cancelled or unknown to MOTIS is. The journey goes to the door as every
    departure check does (``find_trips``, saved access included)."""
    boarding = _boarding(legs)
    if boarding is None or not boarding[0].get("trip_id"):
        return None
    ride, stop = boarding
    if (
        not is_at(position, origin)
        and position.coordinates.distance_m(stop) > origin.distance_m(stop) + position.accuracy_m
    ):
        return None
    taken = utc(position.observed_at).replace(second=0, microsecond=0)
    try:
        found = find_trips(
            routing,
            TripQuery(stop, destination, depart_after=taken, objective=Objective.EARLIEST_ARRIVAL),
        )
    except RoutingUnavailableError:
        return None
    return min(
        (
            journey
            for journey in found.journeys
            if any(
                leg.trip_id == ride["trip_id"] and not leg.cancelled and utc(leg.start) >= taken
                for leg in journey.legs
            )
        ),
        key=lambda journey: utc(journey.arrival),
        default=None,
    )
