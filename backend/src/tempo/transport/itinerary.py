"""Search MOTIS without paging and select journeys under Tempo's time bounds."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from itertools import pairwise, product
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tempo.const import (
    JOURNEY_ALTERNATIVES,
    MAX_JOURNEY,
    REPORTED_DELAY,
    SEARCH_SPAN,
)
from tempo.timeutil import utc
from tempo.transport.access import Access, AccessRouting, Routing
from tempo.transport.places import Coordinates
from tempo.transport.routing import (
    STREET_MODES,
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingProvider,
)


class Objective(StrEnum):
    LATEST_DEPARTURE = "latest_departure"
    EARLIEST_ARRIVAL = "earliest_arrival"
    SHORTEST = "shortest"


HOUR = r"^([01]\d|2[0-3]):[0-5]\d$"
HOUR_END = r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$"


class Boarding(BaseModel):
    """Local boarding times of a leg, both bounds included (a window across midnight is two)."""

    model_config = ConfigDict(extra="forbid")

    start: str = Field(pattern=HOUR, description="From (HH:MM)")
    end: str = Field(pattern=HOUR_END, description="Until, included (HH:MM, 24:00)")

    @model_validator(mode="after")
    def _ordered(self) -> "Boarding":
        if self.end < self.start:
            raise ValueError("embarquement : la fin suit le début (deux fenêtres pour minuit)")
        return self


class Criteria(BaseModel):
    """What a journey of a trip condition is (wanted) or is not (avoided), every criterion
    together, line, mode, stop and boarding time on one same leg (``slot.criteria``); the
    places only say which journeys it concerns (ARCHITECTURE.md §7)."""

    model_config = ConfigDict(extra="forbid")

    line: str | None = Field(default=None, max_length=80)
    mode: str | None = Field(default=None, max_length=32, description="MOTIS mode, for example BUS")
    stop: str | None = Field(
        default=None, max_length=200, description="Boarding, alighting or passing stop name"
    )
    via: str | None = Field(default=None, max_length=200, description="A transfer at this stop")
    max_transfers: int | None = Field(default=None, ge=0)
    boarding: list[Boarding] | None = Field(
        default=None, min_length=1, description="Local boarding time of the leg: one of these"
    )
    leave_after: str | None = Field(
        default=None, pattern=HOUR, description="Leaves no earlier than (local HH:MM)"
    )
    arrive_by: str | None = Field(
        default=None, pattern=HOUR_END, description="Arrives by (local HH:MM, the day it leaves)"
    )
    from_place: str | None = Field(
        default=None, description="Only journeys from this place (id, name or alias)"
    )
    to_place: str | None = Field(
        default=None, description="Only journeys to this place (id, name or alias)"
    )

    @model_validator(mode="after")
    def _content(self) -> "Criteria":
        content = (self.line, self.mode, self.stop, self.via, self.boarding)
        if self.max_transfers is None and not any((*content, self.leave_after, self.arrive_by)):
            raise ValueError(
                "indiquez une ligne, un mode, un arrêt, une étape, une heure ou une limite de "
                "correspondances"
            )
        return self

    def met(self, journey: Journey, tz: ZoneInfo) -> bool:
        departure, arrival = journey.departure.astimezone(tz), journey.arrival.astimezone(tz)
        if self.max_transfers is not None and journey.transfers > self.max_transfers:
            return False
        if self.leave_after is not None and departure.strftime("%H:%M") < self.leave_after:
            return False
        if self.arrive_by is not None and (arrival.date(), arrival.strftime("%H:%M")) > (
            departure.date(),
            self.arrive_by,
        ):
            return False
        if self.via is not None:
            transit = [leg for leg in journey.legs if leg.is_transit]
            transfers = {leg.destination_name.casefold() for leg in transit[:-1]} | {
                leg.origin_name.casefold() for leg in transit[1:]
            }
            if self.via.casefold() not in transfers:
                return False
        on_a_leg = any((self.line, self.mode, self.stop, self.boarding))
        return not on_a_leg or any(self._leg(leg, tz) for leg in journey.legs)

    def _leg(self, leg: Leg, tz: ZoneInfo) -> bool:
        if self.line and self.line.casefold() != (leg.line or "").casefold():
            return False
        if self.mode and self.mode.upper() != leg.mode:
            return False
        stops = (leg.origin_name, leg.destination_name, *leg.intermediate_stops)
        if self.stop and self.stop.casefold() not in {stop.casefold() for stop in stops}:
            return False
        if self.boarding is None:
            return True
        local = leg.scheduled_start.astimezone(tz).strftime("%H:%M")
        return leg.is_transit and any(b.start <= local <= b.end for b in self.boarding)

    def describe(self) -> str:
        parts = (
            self.line and f"ligne {self.line}",
            self.mode,
            self.stop and f"arrêt {self.stop}",
            self.via and f"étape {self.via}",
            self.max_transfers is not None and f"{self.max_transfers} correspondance(s) au plus",
            *(f"embarquement {b.start}-{b.end}" for b in self.boarding or ()),
            self.leave_after and f"départ dès {self.leave_after}",
            self.arrive_by and f"arrivée avant {self.arrive_by}",
        )
        return ", ".join(p for p in parts if p)


type Scorer = Callable[[Journey], tuple[int, int]]
"""How a journey meets the trip conditions of its route: (strict ones missed, weight of the
soft ones missed)."""


@dataclass(frozen=True, slots=True)
class TripCondition:
    """A condition of the journeys (``slot.trips``) as the planner, the conversation and the
    departure check read it (``db.store.trip_conditions``)."""

    id: str
    wanted: bool
    weight: int | None
    """None: strict (a journey that misses it is never taken)."""
    activity: str | None
    """Only the journeys to and from this activity; None: every journey."""
    criteria: Criteria
    applies: Callable[[datetime], bool]
    """When it applies (its ranges: weekdays, dated period), read at the journey's departure."""
    note: str = ""

    def concerns(self, origin: str | None, destination: str | None, serves: Iterable[str]) -> bool:
        return (
            (self.activity is None or f"activity:{self.activity}" in serves)
            and self.criteria.from_place in (None, origin)
            and self.criteria.to_place in (None, destination)
        )

    def missed(self, journey: Journey, tz: ZoneInfo) -> bool:
        return self.applies(journey.departure) and self.criteria.met(journey, tz) != self.wanted

    @property
    def label(self) -> str:
        """How an alert names it."""
        what = self.note or f"{'seulement' if self.wanted else 'jamais'} {self.criteria.describe()}"
        return f"« {what} » ({self.id})"


@dataclass(frozen=True, slots=True)
class TripConditions:
    """Every condition of the journeys: a journey that misses a strict one is not taken, the
    weights of the soft ones it misses rank it before its times (``Scorer``)."""

    conditions: tuple[TripCondition, ...] = ()
    timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    own: frozenset[str] = field(init=False, default=frozenset())
    """The refs of the activities whose journeys have conditions of their own."""

    def __post_init__(self) -> None:
        refs = frozenset(f"activity:{c.activity}" for c in self.conditions if c.activity)
        object.__setattr__(self, "own", refs)

    def scope(self, serves: Iterable[str]) -> tuple[str, ...]:
        """The refs among ``serves`` whose journeys have conditions of their own."""
        return tuple(sorted(self.own.intersection(serves)))

    def of(
        self, origin: str | None, destination: str | None, serves: Iterable[str] = ()
    ) -> tuple[TripCondition, ...]:
        """Those of a journey from ``origin`` to ``destination`` (place ids; None: not a
        place) serving ``serves`` (refs of the events it leaves or reaches)."""
        refs = tuple(serves)
        return tuple(c for c in self.conditions if c.concerns(origin, destination, refs))

    def scorer(
        self,
        origin: str | None,
        destination: str | None,
        serves: Iterable[str] = (),
        *,
        strict: bool = True,
    ) -> Scorer | None:
        """How a journey of this route meets its conditions (``strict`` False: the strict ones
        ignored, to name what they removed). None: none concerns it."""
        found = [c for c in self.of(origin, destination, serves) if strict or c.weight is not None]
        if not found:
            return None
        tz = self.timezone

        def score(journey: Journey) -> tuple[int, int]:
            strict_missed = weight = 0
            for condition in found:
                if condition.missed(journey, tz):
                    strict_missed += condition.weight is None
                    weight += condition.weight or 0
            return strict_missed, weight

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
    preference: Scorer | None = None
    alternatives: int = JOURNEY_ALTERNATIVES
    """Alternatives wanted with the best: how many journeys a native search must find."""
    realtime: bool = True
    """False: the static timetable only (travel profiles never store real time)."""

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
    refused: str | None = None
    """Why the service refused one of its requests (``Answer.refused``), if it did."""

    @property
    def best(self) -> Journey | None:
        return self.journeys[0] if self.journeys else None

    @property
    def alternatives(self) -> list[Journey]:
        return self.journeys[1:]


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


type Bounds = tuple[datetime, datetime, datetime, datetime]
"""Minimum/maximum departure, then minimum/maximum arrival, in UTC."""


@dataclass(frozen=True, slots=True)
class Answer:
    """What one access regime of a search received, door to door, before Tempo chooses: the
    single implementation of acceptance, for a live search (``find_trips``) and for a stored
    whole-day search (``TravelProfile``)."""

    bounds: Bounds
    itineraries: tuple[Journey, ...] = ()
    direct: tuple[Journey, ...] = ()
    """Undated routes without transit, placed within the bounds when chosen."""
    max_travel: timedelta | None = None
    """Door-to-door limit Tempo checks itself (personal access legs were added), else None."""
    refused: str | None = None
    """Why the service refused the request (``PlanPage.refused``): no journey, not an outage."""

    def acceptable(
        self,
        query: TripQuery,
        ordering: Callable[[Journey], Any],
        within: Bounds | None = None,
    ) -> list[Journey]:
        """Journeys meeting the bounds (narrowed to ``within``) and the query's criteria."""
        dep_min, dep_max, arr_min, arr_max = self.bounds
        if within is not None:
            dep_min, arr_min = max(dep_min, within[0]), max(arr_min, within[2])
            dep_max, arr_max = min(dep_max, within[1]), min(arr_max, within[3])
        candidates = list(self.itineraries)
        for direct in self.direct:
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
        journeys = []
        for journey in candidates:
            departure, arrival = utc(journey.departure), utc(journey.arrival)
            if not (dep_min <= departure <= dep_max and arr_min <= arrival <= arr_max) or (
                self.max_travel is not None and journey.duration > self.max_travel
            ):
                continue
            if query.max_walk is not None and walking(journey) > query.max_walk:
                continue
            if query.preference is not None and query.preference(journey)[0]:
                continue
            journeys.append(journey)
        return journeys


def _search(
    provider: RoutingProvider,
    query: TripQuery,
    bounds: Bounds,
    *,
    backward: bool,
    rank: Callable[[Journey], Any] | None,
    max_travel: timedelta,
    start: Access | None = None,
    end: Access | None = None,
) -> Answer:
    """One MOTIS request (two at most). An objective that follows the search direction needs
    only the first journeys from the anchor (with the alternatives), unless Tempo ranks or
    filters them itself; any other needs the whole window."""
    dep_min, dep_max, arr_min, arr_max = bounds
    out = start.duration if start else timedelta(0)
    back = end.duration if end else timedelta(0)
    budget = max_travel - out - back
    if budget <= timedelta(0) or dep_min + out > arr_max - back:
        return Answer(bounds)
    if backward:
        anchor, edge = arr_max - back, arr_min - back
    else:
        anchor, edge = dep_min + out, dep_max + out
    # MOTIS queries in whole minutes. Forward bounds are closed in Tempo, whereas the
    # native interval has an exclusive end. Request the complete boundary minute.
    minute = timedelta(minutes=1)
    native_edge = edge.replace(second=0, microsecond=0) + (timedelta(0) if backward else minute)
    native_anchor = anchor.replace(second=0, microsecond=0)
    if not backward and anchor > native_anchor and native_anchor + minute < native_edge:
        native_anchor += minute
    follows = query.objective is (
        Objective.LATEST_DEPARTURE if backward else Objective.EARLIEST_ARRIVAL
    )
    request = PlanRequest(
        start.point.coordinates if start else query.origin,
        end.point.coordinates if end else query.destination,
        native_anchor,
        backward,
        abs(native_edge - native_anchor),
        max_travel=budget,
        max_transfers=query.max_transfers,
        options=query.options,
        first=query.alternatives + 1
        if follows and rank is None and query.max_walk is None
        else None,
        origin_access=start is not None,
        destination_access=end is not None,
        realtime=query.realtime,
    )
    ordering = rank or RANKING[query.objective]

    def answer(page: PlanPage) -> Answer:
        return Answer(
            bounds,
            tuple(AccessRouting.door_to_door(j, start, end) for j in page.itineraries),
            tuple(AccessRouting.door_to_door(j, start, end) for j in page.direct),
            max_travel if out or back else None,
            page.refused,
        )

    page = provider.plan(request)
    found = answer(page)
    # The native extension stops when its first N + 1 hours hold no journey (measured:
    # Bastogne-Liège at night): an answer empty before the edge gets one whole-window request.
    reached = page.reached
    if (
        reached is not None
        and (reached > native_edge if backward else reached < native_edge)
        and not found.acceptable(query, ordering)
    ):
        found = answer(provider.plan(replace(request, first=None)))
    return found


def _ranking(query: TripQuery, rank: Callable[[Journey], Any] | None) -> Callable[[Journey], Any]:
    """The caller's ranking, else the least weight of soft trip conditions missed, then the
    objective."""
    if rank is not None:
        return rank
    order = RANKING[query.objective]
    if query.preference is None:
        return order
    scorer = query.preference

    def preferred(journey: Journey) -> Any:
        return scorer(journey)[1], order(journey)

    return preferred


def search(
    provider: Routing, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
) -> list[Answer]:
    """What MOTIS answers, once per relevant access regime and way (``_ways``), keeping
    transport and planning bounds distinct (``find_trips`` chooses among them)."""
    if query.preference is not None:
        rank = _ranking(query, rank)  # Tempo ranks: the native first journeys are not enough.
    backward = query.arrive_before is not None and (
        query.depart_after is None or query.objective is Objective.LATEST_DEPARTURE
    )
    if not isinstance(provider, AccessRouting):
        provider = AccessRouting(provider, [], MAX_JOURNEY)
    dep_min, dep_max, arr_min, arr_max = query.bounds(provider.max_journey)
    answers: list[Answer] = []
    for (out, d1, d2), (back, a1, a2) in product(
        provider.regimes(query.origin, dep_min, dep_max),
        provider.regimes(query.destination, arr_min, arr_max),
    ):
        if d1 >= a2 or a1 - d2 > provider.max_journey:
            continue
        both_at_same_place = out is not None and back is not None and out.place == back.place
        ends = ((None, None),) if both_at_same_place else product(_ways(out), _ways(back))
        answers.extend(
            _search(
                provider.inner,
                query,
                (d1, d2, a1, a2),
                backward=backward,
                rank=rank,
                start=start,
                end=end,
                max_travel=provider.max_journey,
            )
            for start, end in ends
        )
    return answers


def _ways(access: Access | None) -> tuple[Access | None, ...]:
    """A saved access point is one way among others (10/12): the place itself is routed too, and
    the ranking keeps the better journey. One stated for a single search is the only way."""
    return (access,) if access is None or access.one_off else (access, None)


def _choose(
    answers: Sequence[Answer],
    query: TripQuery,
    rank: Callable[[Journey], Any] | None,
    within: Bounds | None = None,
) -> TripResult:
    ordering = _ranking(query, rank)
    # The access regimes partition the actual departure and arrival times, one MOTIS answer is
    # a Pareto set, and a way through an access point ends with its access leg: no journey is
    # found twice.
    journeys = [j for answer in answers for j in answer.acceptable(query, ordering, within)]
    refused = next((a.refused for a in answers if a.refused), None)
    return TripResult(sorted(journeys, key=ordering), refused)


def find_trips(
    provider: Routing, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
) -> TripResult:
    """Search MOTIS, then choose with Tempo's bounds, criteria and ranking."""
    return _choose(search(provider, query, rank=rank), query, rank)


@dataclass(frozen=True, slots=True)
class TravelProfile:
    """The journeys of one whole-day search between two places (``search`` of a day query, on
    the static timetable), chosen on reading exactly as ``find_trips`` chooses: strict trip
    conditions filtered, soft ones ranked, then the objective. A query reads inside the day the
    profile was searched for; a journey dominated over that whole day is not kept by MOTIS."""

    origin: Coordinates
    destination: Coordinates
    answers: tuple[Answer, ...]
    max_journey: timedelta
    """Door-to-door limit the profile was searched with (single-bound query windows)."""

    def trips(
        self, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
    ) -> TripResult:
        return _choose(self.answers, query, rank, query.bounds(self.max_journey))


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
    # The operator's own words, without MOTIS's codes (user's request of 11/12).
    specific += [f"Avis : {alert.header}" for alert in journey.disruptions if alert.impact_periods]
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


def leg_payload(leg: Leg, *, operator_key: str) -> dict[str, Any]:
    """Common itinerary fields, preserving the two public names for the operator."""

    def time_status(reason: str | None) -> str:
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
        "prediction_freshness": "unverified" if leg.realtime else "scheduled",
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
        "origin_point": None
        if leg.origin_point is None
        else {"lat": leg.origin_point.lat, "lon": leg.origin_point.lon},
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
    planning_snapshot: bool = True,
    complete: bool = False,
) -> dict[str, Any]:
    """Passenger information of a journey (planning, refresh, conversation search).
    ``complete``: a journey of the static timetable as a travel profile stores it, only what
    ``journey_from_payload`` cannot recompute (``STATIC_LEG``)."""
    if journey is None:
        return {"departure": None, "arrival": None, "legs": [], "connections": [], "warnings": []}
    if complete:
        return {
            "departure": journey.departure.isoformat(),
            "arrival": journey.arrival.isoformat(),
            "transfers": journey.transfers,
            "source": journey.source,
            "itinerary_id": journey.itinerary_id,
            "legs": [
                {
                    **{
                        key: value
                        for key, value in leg_payload(leg, operator_key="agency").items()
                        if key in STATIC_LEG
                    },
                    "intermediate_stops": list(leg.intermediate_stops),
                }
                for leg in journey.legs
            ],
        }
    return {
        "departure": journey.departure.isoformat(),
        "arrival": journey.arrival.isoformat(),
        "legs": [leg_payload(leg, operator_key=operator_key) for leg in journey.legs],
        "connections": connection_margins(journey),
        "warnings": list(journey_notes(journey, planning_snapshot=planning_snapshot).specific),
    }


STATIC_LEG = frozenset(
    {
        "mode",
        "line",
        "headsign",
        "trip_id",
        "origin_stop_id",
        "destination_stop_id",
        "agency",
        "from",
        "to",
        "start",
        "end",
        "departure_track",
        "arrival_track",
        "departure_time_reason",
        "arrival_time_reason",
        "origin_point",
    }
)
"""Passenger fields a stored leg keeps (with its intermediate stops). The others are either
recomputed when a trip is published (connections, warnings, freshness and time statuses) or,
on the static timetable (``realtimeMode=OFF``, measured on 3 306 legs), equal to a kept one or
constant: scheduled times and tracks equal the kept ones, no real time, no cancelled leg or
skipped stop."""


def journey_from_payload(raw: dict[str, Any]) -> Journey:
    """The static journey of a ``complete`` payload (travel profiles)."""

    def instant(value: str) -> datetime:
        return datetime.fromisoformat(value)

    legs = tuple(
        Leg(
            leg["mode"],
            leg["from"],
            leg["to"],
            instant(leg["start"]),
            instant(leg["end"]),
            instant(leg["start"]),
            instant(leg["end"]),
            realtime=False,
            line=leg["line"],
            agency=leg["agency"],
            departure_track=leg["departure_track"],
            arrival_track=leg["arrival_track"],
            scheduled_departure_track=leg["departure_track"],
            scheduled_arrival_track=leg["arrival_track"],
            departure_time_reason=leg["departure_time_reason"],
            arrival_time_reason=leg["arrival_time_reason"],
            trip_id=leg["trip_id"],
            origin_stop_id=leg["origin_stop_id"],
            destination_stop_id=leg["destination_stop_id"],
            headsign=leg["headsign"],
            intermediate_stops=tuple(leg["intermediate_stops"]),
            # Absent from the profiles computed before boarding stops were kept (issue #4).
            origin_point=None if not (p := leg.get("origin_point")) else Coordinates(**p),
        )
        for leg in raw["legs"]
    )
    return Journey(
        legs,
        instant(raw["departure"]),
        instant(raw["arrival"]),
        raw["transfers"],
        raw["source"],
        raw["itinerary_id"],
    )


def answer_payload(answer: Answer) -> dict[str, Any]:
    """A search answer as stored in a travel profile (``answer_from_payload``)."""

    def journeys(found: tuple[Journey, ...]) -> list[dict[str, Any]]:
        return [journey_payload(j, operator_key="agency", complete=True) for j in found]

    return {
        "bounds": [bound.isoformat() for bound in answer.bounds],
        "max_travel_seconds": None
        if answer.max_travel is None
        else int(answer.max_travel.total_seconds()),
        "itineraries": journeys(answer.itineraries),
        "direct": journeys(answer.direct),
        "refused": answer.refused,
    }


def answer_from_payload(raw: dict[str, Any]) -> Answer:
    first, last, earliest, latest = (datetime.fromisoformat(b) for b in raw["bounds"])
    seconds = raw["max_travel_seconds"]
    return Answer(
        (first, last, earliest, latest),
        tuple(journey_from_payload(j) for j in raw["itineraries"]),
        tuple(journey_from_payload(j) for j in raw["direct"]),
        None if seconds is None else timedelta(seconds=seconds),
        raw.get("refused"),
    )


def describe_travel(item: dict[str, Any], tz: ZoneInfo) -> str:
    """The passenger's description of a journey, the same in the iCal feed and in Home
    Assistant (``travel_details``): when it leaves and arrives, one line per step (the stretches
    on foot or by the user's own access to transport joined), then what to know."""
    legs = [
        leg for leg in item.get("legs") or [] if all(leg.get(f) for f in ("start", "end", "mode"))
    ]
    if not legs:
        return "Aucun trajet possible à temps."
    header = f"Départ {_hhmm(legs[0]['start'], tz)}, arrivée {_hhmm(legs[-1]['end'], tz)}"
    if destination := item.get("destination_name"):
        header += f" à {destination}"
    if (margin := item.get("arrival_margin_seconds")) is not None:
        what = f"« {title} »" if (title := item.get("event_title")) else "le début"
        minutes = round(abs(margin) / 60)
        header += f", {minutes} min {'avant' if margin >= 0 else 'après le début de'} {what}"
    lines = [header + "."]
    if item.get("refresh_status") == "unavailable":
        lines.append("Mise à jour en temps réel indisponible.")
    elif item.get("refresh_status") == "disrupted":
        lines.append("Trajet perturbé : un autre itinéraire est recherché.")
    if item.get("stale_snapshot"):
        lines.append("Horaires et quais à vérifier (prévisions du planning périmées).")
    elif any(leg.get("prediction_freshness") == "unverified" for leg in legs):
        lines.append("Temps réel reçu, sans garantie qu'il soit à jour.")
    lines.append("")
    steps = _steps(legs)
    for k, step in enumerate(steps):
        if step[0]["mode"] not in STREET_MODES:
            lines += _ride(step[0], tz)
            continue
        if k + 1 < len(steps):
            ride = steps[k + 1][0]
            where = _stop(
                ride.get("from"), ride.get("departure_track"), ride.get("scheduled_departure_track")
            )
        else:
            where = item.get("destination_name") or _place(step[-1].get("to")) or "la destination"
        verb = "Changer à pied vers" if 0 < k < len(steps) - 1 else "Rejoindre"
        minutes = _between(step[0]["start"], step[-1]["end"])
        lines.append(f"{_span(step, tz)}  {verb} {where}, {minutes} min")
    notes = [
        f"Correspondance à {c['departure_stop']} : {c['margin_seconds'] // 60} min pour changer, "
        "non garantie."
        for c in item.get("connections", [])
    ]
    notes += [
        f"Autre possibilité : départ {_hhmm(a['departure'], tz)}, "
        f"arrivée {_hhmm(a['arrival'], tz)}."
        for a in item.get("alternatives", [])
    ]
    notes += list(item.get("warnings") or ())
    if notes:
        lines += ["", "À savoir :", *(f"- {note}" for note in notes)]
    return "\n".join(lines)


RIDE_NAMES = {
    "BUS": "Bus",
    "COACH": "Car",
    "TRAM": "Tram",
    "SUBWAY": "Métro",
    "METRO": "Métro",
    "FERRY": "Bateau",
    "FUNICULAR": "Funiculaire",
    "LONG_DISTANCE": "Train",
    "NIGHT_RAIL": "Train",
    "SUBURBAN": "Train",
    "HIGHSPEED_RAIL": "Train",
}
"""How a ride is named (a mode with RAIL in it: a train); another one: its line alone."""

PLACEHOLDERS = frozenset({"START", "END"})
"""Names MOTIS gives the ends of a journey: not shown."""


def _steps(legs: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The legs by step: each ride alone; the stretches between two rides (on foot, the user's
    access to transport) together."""
    steps: list[list[dict[str, Any]]] = []
    for leg in legs:
        street = leg["mode"] in STREET_MODES
        if street and steps and steps[-1][-1]["mode"] in STREET_MODES:
            steps[-1].append(leg)
        else:
            steps.append([leg])
    return steps


def ride_name(leg: dict[str, Any]) -> str:
    """A ride as the passenger looks for it at the stop: its mode and line (« Bus E110 »)."""
    mode = str(leg["mode"])
    name = RIDE_NAMES.get(mode) or ("Train" if "RAIL" in mode else None)
    return " ".join(part for part in (name, leg.get("line")) if part) or mode


def _ride(leg: dict[str, Any], tz: ZoneInfo) -> list[str]:
    """A ride: its times, mode, line and direction, then from where to where (tracks)."""
    what = ride_name(leg)
    if headsign := leg.get("headsign"):
        what += f" direction {headsign}"
    if leg.get("cancelled"):
        what += " (supprimé)"
    departure = _stop(
        _place(leg.get("from")), leg.get("departure_track"), leg.get("scheduled_departure_track")
    )
    arrival = _stop(
        _place(leg.get("to")), leg.get("arrival_track"), leg.get("scheduled_arrival_track")
    )
    lines = [f"{_span([leg], tz)}  {what}", f"   de {departure} à {arrival}"]
    if stops := leg.get("skipped_stops"):
        lines.append(f"   arrêts supprimés : {', '.join(stops)}")
    return lines


def _hhmm(value: str, tz: ZoneInfo) -> str:
    return f"{datetime.fromisoformat(value).astimezone(tz):%H:%M}"


def _span(legs: list[dict[str, Any]], tz: ZoneInfo) -> str:
    return f"{_hhmm(legs[0]['start'], tz)} → {_hhmm(legs[-1]['end'], tz)}"


def _between(start: str, end: str) -> int:
    seconds = (
        utc(datetime.fromisoformat(end)) - utc(datetime.fromisoformat(start))
    ).total_seconds()
    return round(seconds / 60)


def _place(name: str | None) -> str | None:
    return None if name in PLACEHOLDERS else name


def _stop(name: str | None, track: str | None, scheduled: str | None) -> str:
    """A stop with its reported track, else the scheduled one (a change is shown)."""
    if track:
        change = f", prévu {scheduled}" if scheduled and scheduled != track else ""
        return f"{name or '?'} (quai {track}{change})"
    return f"{name or '?'} (quai prévu {scheduled})" if scheduled else name or "?"
