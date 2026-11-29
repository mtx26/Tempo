"""Search native MOTIS windows and select journeys under Tempo's time bounds."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from itertools import pairwise, product
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tempo.const import (
    MAX_JOURNEY,
    MOTIS_INITIAL_WINDOW,
    MOTIS_MAX_WINDOW,
    PREFERRED_TRANSPORT_TIME_TOLERANCE_MINUTES,
    REPORTED_DELAY,
    ROUTING_MAX_PAGES,
    SEARCH_SPAN,
)
from tempo.timeutil import utc
from tempo.transport.access import Access, AccessRouting, Routing
from tempo.transport.places import Coordinates
from tempo.transport.routing import (
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingProvider,
    RoutingUnavailableError,
)


class Objective(StrEnum):
    LATEST_DEPARTURE = "latest_departure"
    EARLIEST_ARRIVAL = "earliest_arrival"
    SHORTEST = "shortest"


class TransportPreference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    origin: str | None = Field(default=None, max_length=200, description="Scope: origin place name")
    destination: str | None = Field(
        default=None, max_length=200, description="Scope: destination place name"
    )
    line: str | None = Field(default=None, max_length=80)
    mode: str | None = Field(default=None, max_length=32, description="MOTIS mode, for example BUS")
    stop: str | None = Field(
        default=None, max_length=200, description="Boarding, arrival or intermediate stop name"
    )
    departure: time | None = Field(default=None, description="Local boarding time, HH:MM")
    max_transfers: int | None = Field(default=None, ge=0, le=10)
    strict: bool = False

    @model_validator(mode="after")
    def check_criteria(self) -> "TransportPreference":
        if self.departure is not None and self.departure.tzinfo is not None:
            raise ValueError("l'heure préférée doit être locale")
        if not self.about_a_leg and self.max_transfers is None:
            raise ValueError(
                "indiquez une ligne, un mode, un arrêt, une heure ou une limite de correspondances"
            )
        return self

    @property
    def about_a_leg(self) -> bool:
        """Line, mode, stop and boarding time: one leg must meet them together."""
        return any((self.line, self.mode, self.stop, self.departure))

    def matches(self, journey: Journey, tz: ZoneInfo) -> bool:
        if self.max_transfers is not None and journey.transfers > self.max_transfers:
            return False
        return not self.about_a_leg or any(self._leg_matches(leg, tz) for leg in journey.legs)

    def _leg_matches(self, leg: Leg, tz: ZoneInfo) -> bool:
        if self.line and self.line.casefold() != (leg.line or "").casefold():
            return False
        if self.mode and self.mode.upper() != leg.mode:
            return False
        stops = (leg.origin_name, leg.destination_name, *leg.intermediate_stops)
        if self.stop and self.stop.casefold() not in {stop.casefold() for stop in stops}:
            return False
        if self.departure is None:
            return True
        local = leg.scheduled_start.astimezone(tz)
        difference = abs(
            local.hour * 60 + local.minute - (self.departure.hour * 60 + self.departure.minute)
        )
        tolerance = PREFERRED_TRANSPORT_TIME_TOLERANCE_MINUTES
        return leg.is_transit and min(difference, 1440 - difference) <= tolerance


@dataclass(frozen=True, slots=True)
class TransportPreferences:
    permanent: dict[str, TransportPreference]
    temporary: tuple[tuple[datetime, datetime, dict[str, TransportPreference | None]], ...]
    timezone: ZoneInfo

    def for_route(
        self, origin: str, destination: str
    ) -> Callable[[Journey], tuple[int, int]] | None:
        origin, destination = origin.casefold(), destination.casefold()

        def applies(rule: TransportPreference) -> bool:
            return (rule.origin is None or rule.origin.casefold() == origin) and (
                rule.destination is None or rule.destination.casefold() == destination
            )

        permanent = {name: rule for name, rule in self.permanent.items() if applies(rule)}
        temporary = [
            (
                start,
                end,
                {name: rule for name, rule in rules.items() if rule is None or applies(rule)},
            )
            for start, end, rules in self.temporary
        ]
        if not permanent and not any(rules for _, _, rules in temporary):
            return None

        def score(journey: Journey) -> tuple[int, int]:
            rules: dict[str, TransportPreference | None] = dict(permanent)
            for start, end, values in temporary:
                if utc(start) <= utc(journey.departure) < utc(end):
                    rules.update(values)
            missed = strict = 0
            for rule in rules.values():
                if rule is not None and not rule.matches(journey, self.timezone):
                    strict += int(rule.strict)
                    missed += int(not rule.strict)
            return strict, missed

        return score


@dataclass(frozen=True, slots=True)
class TripQuery:
    origin: Coordinates
    destination: Coordinates
    depart_after: datetime | None = None
    arrive_before: datetime | None = None
    objective: Objective = Objective.SHORTEST
    max_transfers: int | None = None
    max_walk: timedelta | None = None
    span: timedelta = SEARCH_SPAN
    options: tuple[tuple[str, str], ...] = ()
    preferred_departure: datetime | None = None
    preferred_arrival: datetime | None = None
    preference: Callable[[Journey], tuple[int, int]] | None = None

    def __post_init__(self) -> None:
        if self.depart_after is None and self.arrive_before is None:
            raise ValueError("a trip needs a minimum departure, an arrival deadline, or both")
        if (
            self.depart_after is not None
            and self.arrive_before is not None
            and utc(self.arrive_before) <= utc(self.depart_after)
        ):
            raise ValueError("empty time window")

    def bounds(self, limit: timedelta) -> tuple[datetime, datetime, datetime, datetime]:
        """Minimum/maximum departure, then minimum/maximum arrival, in UTC."""
        if self.depart_after is None:
            assert self.arrive_before is not None  # noqa: S101 - checked in __post_init__
            end = utc(self.arrive_before)
            return end - self.span - limit, end, end - self.span, end
        start = utc(self.depart_after)
        if self.arrive_before is None:
            return start, start + self.span, start, start + self.span + limit
        end = utc(self.arrive_before)
        return start, end, start, end


def walking(journey: Journey) -> timedelta:
    return sum(
        (leg.end - leg.start for leg in journey.legs if leg.mode == "WALK"), start=timedelta(0)
    )


RANKING: dict[Objective, Callable[[Journey], Any]] = {
    Objective.LATEST_DEPARTURE: lambda j: (
        -utc(j.departure).timestamp(),
        j.transfers,
        j.duration,
    ),
    Objective.EARLIEST_ARRIVAL: lambda j: (
        utc(j.arrival),
        j.transfers,
        j.duration,
    ),
    Objective.SHORTEST: lambda j: (j.duration, j.transfers, utc(j.arrival)),
}


@dataclass(slots=True)
class TripResult:
    journeys: list[Journey] = field(default_factory=list)
    """Acceptable journeys, best first."""
    explored: int = 0
    pages: int = 0
    limited: bool = False
    interrupted: bool = False

    @property
    def incomplete(self) -> bool:
        return self.limited or self.interrupted

    @property
    def best(self) -> Journey | None:
        return self.journeys[0] if self.journeys else None

    @property
    def alternatives(self) -> list[Journey]:
        return self.journeys[1:]


def _key(journey: Journey) -> tuple[Any, ...]:
    return (
        utc(journey.departure),
        utc(journey.arrival),
        journey.transfers,
        tuple(
            (
                leg.mode,
                leg.line,
                leg.origin_name,
                leg.destination_name,
                utc(leg.start),
                utc(leg.end),
            )
            for leg in journey.legs
        ),
    )


def _move_direct(journey: Journey, departure: datetime) -> Journey:
    shift = departure - utc(journey.departure)
    if not shift:
        return journey
    return replace(
        journey,
        departure=departure,
        arrival=utc(journey.arrival) + shift,
        legs=tuple(
            replace(
                leg,
                start=utc(leg.start) + shift,
                end=utc(leg.end) + shift,
                scheduled_start=utc(leg.scheduled_start) + shift,
                scheduled_end=utc(leg.scheduled_end) + shift,
            )
            for leg in journey.legs
        ),
    )


def _cursor_time(cursor: str, backward: bool) -> datetime:
    direction, sep, stamp = cursor.partition("|")
    if not sep or direction != ("EARLIER" if backward else "LATER"):
        raise ValueError("invalid MOTIS page cursor")
    return datetime.fromtimestamp(int(stamp), UTC)


def _search(
    provider: RoutingProvider,
    query: TripQuery,
    bounds: tuple[datetime, datetime, datetime, datetime],
    *,
    backward: bool,
    rank: Callable[[Journey], Any] | None,
    max_travel: timedelta,
    start: Access | None = None,
    end: Access | None = None,
) -> TripResult:
    dep_min, dep_max, arr_min, arr_max = bounds
    out = start.duration if start else timedelta(0)
    back = end.duration if end else timedelta(0)
    budget = max_travel - out - back
    result = TripResult()
    if budget <= timedelta(0) or dep_min + out > arr_max - back:
        return result
    if backward:
        anchor, edge = arr_max - back, arr_min - back
    else:
        anchor, edge = dep_min + out, dep_max + out
    # MOTIS queries in whole minutes. Forward bounds are closed in Tempo, whereas the
    # initial native interval has an exclusive end. Request the complete boundary minute.
    minute = timedelta(minutes=1)
    native_edge = edge.replace(second=0, microsecond=0) + (timedelta(0) if backward else minute)
    native_anchor = anchor.replace(second=0, microsecond=0)
    if not backward and anchor > native_anchor and native_anchor + minute < native_edge:
        native_anchor += minute
    aligned = rank is None and (
        query.objective is Objective.LATEST_DEPARTURE
        if backward
        else query.objective is Objective.EARLIEST_ARRIVAL
    )
    window = min(abs(native_edge - native_anchor), MOTIS_MAX_WINDOW)
    if aligned:
        window = min(window, MOTIS_INITIAL_WINDOW)
    request = PlanRequest(
        start.point.coordinates if start else query.origin,
        end.point.coordinates if end else query.destination,
        native_anchor,
        backward,
        window,
        max_travel=budget,
        max_transfers=query.max_transfers,
        options=query.options,
    )
    ordering = rank or RANKING[query.objective]
    seen: set[tuple[Any, ...]] = set()
    coverage = native_anchor
    while result.pages < ROUTING_MAX_PAGES:
        try:
            page = provider.plan(request)
        except RoutingUnavailableError:
            if not result.pages:
                raise
            result.interrupted = True
            break

        result.pages += 1
        candidates = [AccessRouting.door_to_door(j, start, end) for j in page.itineraries]
        for direct in page.direct:
            direct = AccessRouting.door_to_door(direct, start, end)
            earliest = max(dep_min, arr_min - direct.duration)
            latest = min(dep_max, arr_max - direct.duration)
            if earliest > latest:
                continue
            # A direct route is an undated option. The tolerance cost can change slope
            # at either official bound, so consider those placements as well as the edges.
            times = [earliest, latest]
            if query.preferred_departure is not None:
                times.append(utc(query.preferred_departure))
            if query.preferred_arrival is not None:
                times.append(utc(query.preferred_arrival) - direct.duration)
            candidates.append(
                min(
                    (_move_direct(direct, t) for t in times if earliest <= t <= latest),
                    key=ordering,
                )
            )

        for journey in candidates:
            key = _key(journey)
            if key in seen:
                continue
            seen.add(key)
            departure, arrival = utc(journey.departure), utc(journey.arrival)
            if not (dep_min <= departure <= dep_max and arr_min <= arrival <= arr_max) or (
                (out or back) and journey.duration > max_travel
            ):
                continue
            if query.max_walk is not None and walking(journey) > query.max_walk:
                continue
            if query.preference is not None and query.preference(journey)[0]:
                continue
            result.journeys.append(journey)

        cursor = page.cursor
        if cursor is None:
            break
        try:
            boundary = _cursor_time(cursor, backward)
        except (AttributeError, OverflowError, OSError, ValueError):
            result.interrupted = True
            break
        if (backward and boundary <= edge) or (not backward and boundary > edge):
            break
        if aligned and any(
            boundary + back <= utc(j.departure) if backward else boundary - out >= utc(j.arrival)
            for j in result.journeys
        ):
            break
        stalled = boundary >= coverage if backward else boundary <= coverage
        if stalled:
            # The server returns a zero-width interval when there are no usable offsets.
            result.limited = bool(page.itineraries) or result.pages > 1 or boundary != coverage
            break
        coverage = boundary
        request = replace(request, cursor=cursor)
    else:
        result.limited = True

    result.explored = len(seen)
    return result


def find_trips(
    provider: Routing, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
) -> TripResult:
    """Search once per relevant access regime, keeping transport and planning bounds distinct."""
    if query.preference is not None and rank is None:
        scorer = query.preference
        order = RANKING[query.objective]

        def preferred(journey: Journey) -> Any:
            return scorer(journey)[1], order(journey)

        rank = preferred
    backward = query.arrive_before is not None and (
        query.depart_after is None or query.objective is Objective.LATEST_DEPARTURE
    )
    if not isinstance(provider, AccessRouting):
        provider = AccessRouting(provider, [], MAX_JOURNEY)
    dep_min, dep_max, arr_min, arr_max = query.bounds(provider.max_journey)
    result = TripResult()
    error = None
    for (out, d1, d2), (back, a1, a2) in product(
        provider.regimes(query.origin, dep_min, dep_max),
        provider.regimes(query.destination, arr_min, arr_max),
    ):
        if d1 >= a2 or a1 - d2 > provider.max_journey:
            continue
        both_at_same_place = out is not None and back is not None and out.place == back.place
        try:
            found = _search(
                provider.inner,
                query,
                (d1, d2, a1, a2),
                backward=backward,
                rank=rank,
                start=None if both_at_same_place else out,
                end=None if both_at_same_place else back,
                max_travel=provider.max_journey,
            )
        except RoutingUnavailableError as exc:
            error = exc
            continue
        result.journeys.extend(found.journeys)
        result.explored += found.explored
        result.pages += found.pages
        result.limited |= found.limited
        result.interrupted |= found.interrupted

    if error is not None:
        if not result.pages:
            raise error
        result.interrupted = True
    # The access regimes partition the actual departure and arrival times. Duplicates
    # can only occur within one search and have already been removed by _search.
    result.journeys.sort(key=rank or RANKING[query.objective])
    return result


@dataclass(frozen=True, slots=True)
class JourneyNotes:
    """What the user must know about a chosen journey (informative, never blocking)."""

    specific: tuple[str, ...]
    """Live delays and consultative notices active during this trip."""
    general: tuple[str, ...]
    """Operator notices without a date: the same for every journey, reported once."""

    @property
    def all(self) -> list[str]:
        return [*self.specific, *self.general]


def journey_notes(journey: Journey, *, planning_snapshot: bool = False) -> JourneyNotes:
    specific: list[str] = []
    for leg in journey.legs:
        late = max(leg.delay, leg.arrival_delay)
        if leg.is_transit and leg.realtime and late >= REPORTED_DELAY:
            minutes = int(late.total_seconds() // 60)
            source = "indiqué à la planification" if planning_snapshot else "indiqué par MOTIS"
            specific.append(f"retard {source} +{minutes} min sur {leg.line or leg.mode}")
    specific += [
        f"avis associé par MOTIS ({alert.effect}) — {alert.header}"
        for alert in journey.disruptions
        if alert.impact_periods
    ]
    agencies = sorted(
        {
            leg.agency or leg.mode
            for leg in journey.legs
            if any(not alert.impact_periods for alert in leg.alerts)
        }
    )
    general = [f"avis généraux de l'exploitant ({agency})" for agency in agencies]
    return JourneyNotes(tuple(dict.fromkeys(specific)), tuple(general))


TIMESTAMP_STATUS = {
    "OBSERVED": "observed",
    "PREDICTED": "estimated",
    "PROPAGATED": "estimated",
    "INCONSISTENT_RT": "estimated",
    "NO_RT_DATA": "scheduled",
}


def leg_payload(leg: Leg, *, operator_key: str, stale: bool = False) -> dict[str, Any]:
    """Common itinerary fields, preserving the two public names for the operator."""

    def time_status(reason: str | None) -> str:
        if stale:
            return "stale"
        return TIMESTAMP_STATUS.get(reason or "", "unknown" if leg.realtime else "scheduled")

    return {
        "mode": leg.mode,
        "line": leg.line,
        "headsign": leg.headsign,
        "trip_id": leg.trip_id,
        "origin_stop_id": leg.origin_stop_id,
        "destination_stop_id": leg.destination_stop_id,
        operator_key: leg.agency,
        "from": leg.origin_name,
        "to": leg.destination_name,
        "start": leg.start.isoformat(),
        "end": leg.end.isoformat(),
        # MOTIS reports the origin of a prediction, but v2.11.4 does not return the
        # entity publication timestamp. The relay filters by age before ingest.
        "realtime": False,
        "realtime_reported": leg.realtime,
        "prediction_freshness": "stale" if stale else "unverified" if leg.realtime else "scheduled",
        "cancelled": leg.cancelled,
        "scheduled_start": leg.scheduled_start.isoformat(),
        "scheduled_end": leg.scheduled_end.isoformat(),
        "departure_track": leg.departure_track,
        "arrival_track": leg.arrival_track,
        "scheduled_departure_track": leg.scheduled_departure_track,
        "scheduled_arrival_track": leg.scheduled_arrival_track,
        "departure_time_reason": leg.departure_time_reason,
        "arrival_time_reason": leg.arrival_time_reason,
        "departure_time_status": time_status(leg.departure_time_reason),
        "arrival_time_status": time_status(leg.arrival_time_reason),
        "skipped_stops": list(leg.skipped_stops),
    }


def connection_margins(journey: Journey) -> list[dict[str, Any]]:
    """Time left between vehicles after subtracting the transfer legs known to MOTIS."""
    transit = [i for i, leg in enumerate(journey.legs) if leg.is_transit]
    margins = []
    for inbound, outbound in pairwise(transit):
        legs = journey.legs[inbound : outbound + 1]
        wait = sum((utc(b.start) - utc(a.end)).total_seconds() for a, b in pairwise(legs))
        margins.append(
            {
                "arrival_stop": legs[0].destination_name,
                "departure_stop": legs[-1].origin_name,
                "margin_seconds": int(wait),
            }
        )
    return margins


def journey_payload(
    journey: Journey | None,
    *,
    operator_key: str,
    stale: bool = False,
    planning_snapshot: bool = True,
) -> dict[str, Any]:
    """Passenger information of a journey (planning, refresh, conversation search)."""
    if journey is None:
        return {"departure": None, "arrival": None, "legs": [], "connections": [], "warnings": []}
    return {
        "departure": journey.departure.isoformat(),
        "arrival": journey.arrival.isoformat(),
        "legs": [leg_payload(leg, operator_key=operator_key, stale=stale) for leg in journey.legs],
        "connections": connection_margins(journey),
        "warnings": list(journey_notes(journey, planning_snapshot=planning_snapshot).specific),
    }


def describe_travel(item: dict[str, Any], tz: ZoneInfo) -> str:
    """Shared passenger information for iCal and Home Assistant."""
    legs = item.get("legs") or []
    if not legs:
        return (
            "Aucun trajet possible à temps."
            if item.get("status") == "impossible"
            else "Trajet non calculé."
        )
    lines = []
    if item.get("status") == "stale":
        lines.append("Itinéraire précédent conservé, non revalidé (routage indisponible).")
    if item.get("refresh_status") == "unavailable":
        lines.append("Actualisation indisponible.")
    elif item.get("refresh_status") == "disrupted":
        lines.append("Trajet compromis. Une nouvelle recherche est demandée.")
    if item.get("stale_snapshot"):
        lines.append("Horaires et quais à vérifier (prévisions du planning périmées).")
    elif any(leg.get("prediction_freshness") == "unverified" for leg in legs):
        lines.append("Prévisions MOTIS. Fraîcheur individuelle non vérifiée.")
    for leg in legs:
        if not all(leg.get(field) for field in ("start", "end", "mode")):
            continue
        lines.append(_passenger_leg(leg, tz))
        if stops := leg.get("skipped_stops"):
            lines.append(f"Arrêts signalés supprimés — {', '.join(stops)}")
    for connection in item.get("connections", []):
        minutes = connection["margin_seconds"] // 60
        lines.append(
            f"Correspondance {connection['arrival_stop']} → {connection['departure_stop']} "
            f"— marge calculée {minutes} min, correspondance non garantie."
        )
    if (margin := item.get("arrival_margin_seconds")) is not None:
        lines.append(f"Marge calculée avant le début de l'engagement — {margin // 60} min.")
    for alternative in item.get("alternatives", []):
        start = datetime.fromisoformat(alternative["departure"]).astimezone(tz)
        end = datetime.fromisoformat(alternative["arrival"]).astimezone(tz)
        lines.append(f"Itinéraire de secours — {start:%H:%M} → {end:%H:%M}.")
    lines.extend(item.get("warnings") or ())
    return "\n".join(lines)


def _passenger_leg(leg: dict[str, Any], tz: ZoneInfo) -> str:
    start, end = datetime.fromisoformat(leg["start"]), datetime.fromisoformat(leg["end"])
    minutes = round((utc(end) - utc(start)).total_seconds() / 60)
    if leg["mode"] == "WALK":
        return f"À pied {minutes} min"
    if leg["mode"] == "ACCESS":
        return f"Dépôt {minutes} min"
    departure = _stop(
        leg.get("from"), leg.get("departure_track"), leg.get("scheduled_departure_track")
    )
    arrival = _stop(leg.get("to"), leg.get("arrival_track"), leg.get("scheduled_arrival_track"))
    service = [
        part for part in (leg.get("agency") or leg.get("operator"), leg.get("headsign")) if part
    ]
    cancellation = " (supprimé)" if leg.get("cancelled") else ""
    return " · ".join(
        [
            f"{leg.get('line') or leg['mode']} {start.astimezone(tz):%H:%M} {departure} → "
            f"{end.astimezone(tz):%H:%M} {arrival}{cancellation}",
            *service,
        ]
    )


def _stop(name: str | None, track: str | None, scheduled: str | None) -> str:
    """A stop with its reported track, else the scheduled one (a change is shown)."""
    if track:
        change = f", prévu {scheduled}" if scheduled and scheduled != track else ""
        return f"{name or '?'} (quai {track}{change})"
    return f"{name or '?'} (quai prévu {scheduled})" if scheduled else name or "?"


class CachedRouting:
    """Provider wrapper for one planning run: identical requests reach MOTIS once."""

    def __init__(self, provider: RoutingProvider) -> None:
        self._provider = provider
        self._cache: dict[PlanRequest, PlanPage] = {}

    def plan(self, request: PlanRequest) -> PlanPage:
        if request not in self._cache:
            self._cache[request] = self._provider.plan(request)
        return self._cache[request]
