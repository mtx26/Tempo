"""Search MOTIS without paging and select journeys under Tempo's time bounds."""

import functools
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from enum import StrEnum
from itertools import pairwise, product
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tempo.const import (
    JOURNEY_ALTERNATIVES,
    MAX_JOURNEY,
    PREFERRED_TRANSPORT_TIME_TOLERANCE_MINUTES,
    REPORTED_DELAY,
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
    """The caller's ranking, else fewer soft transport preferences missed, then the objective."""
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
    """What MOTIS answers, once per relevant access regime, keeping transport and planning
    bounds distinct (``find_trips`` chooses among them)."""
    if query.preference is not None:
        rank = _ranking(query, rank)  # Tempo ranks: the native first journeys are not enough.
    backward = query.arrive_before is not None and (
        query.depart_after is None or query.objective is Objective.LATEST_DEPARTURE
    )
    if not isinstance(provider, AccessRouting):
        provider = AccessRouting(provider, [], MAX_JOURNEY)
    dep_min, dep_max, arr_min, arr_max = query.bounds(provider.max_journey)
    answers = []
    for (out, d1, d2), (back, a1, a2) in product(
        provider.regimes(query.origin, dep_min, dep_max),
        provider.regimes(query.destination, arr_min, arr_max),
    ):
        if d1 >= a2 or a1 - d2 > provider.max_journey:
            continue
        both_at_same_place = out is not None and back is not None and out.place == back.place
        answers.append(
            _search(
                provider.inner,
                query,
                (d1, d2, a1, a2),
                backward=backward,
                rank=rank,
                start=None if both_at_same_place else out,
                end=None if both_at_same_place else back,
                max_travel=provider.max_journey,
            )
        )
    return answers


def _choose(
    answers: Iterable[Answer],
    query: TripQuery,
    rank: Callable[[Journey], Any] | None,
    within: Bounds | None = None,
) -> TripResult:
    ordering = _ranking(query, rank)
    # The access regimes partition the actual departure and arrival times, and one MOTIS
    # answer is a Pareto set: no journey is found twice.
    journeys = [j for answer in answers for j in answer.acceptable(query, ordering, within)]
    return TripResult(sorted(journeys, key=ordering))


def find_trips(
    provider: Routing, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
) -> TripResult:
    """Search MOTIS, then choose with Tempo's bounds, criteria and ranking."""
    return _choose(search(provider, query, rank=rank), query, rank)


class Timed:
    """A journey by its times (UTC) and transfers, built in full only when it is read
    (``journey``: ``load`` it, a stored one decoded, an undated route placed)."""

    __slots__ = ("_journey", "_load", "arrival", "departure", "transfers")

    def __init__(
        self,
        departure: datetime,
        arrival: datetime,
        transfers: int,
        *,
        load: Callable[[], Journey] | None = None,
        journey: Journey | None = None,
    ) -> None:
        self.departure, self.arrival, self.transfers = departure, arrival, transfers
        self._load, self._journey = load, journey

    @classmethod
    def of(cls, journey: Journey) -> "Timed":
        return cls(utc(journey.departure), utc(journey.arrival), journey.transfers, journey=journey)

    @property
    def duration(self) -> timedelta:
        return self.arrival - self.departure

    @property
    def journey(self) -> Journey:
        if self._journey is None:
            assert self._load is not None  # noqa: S101 - one or the other
            self._journey = self._load()
        return self._journey


@dataclass(frozen=True, slots=True)
class TimedAnswer:
    """An ``Answer`` whose itineraries are read by their times (``Timed``)."""

    bounds: Bounds
    max_travel: timedelta | None
    itineraries: tuple[Timed, ...]
    direct: tuple[Journey, ...]

    @classmethod
    def of(cls, answer: Answer) -> "TimedAnswer":
        timed = tuple(Timed.of(j) for j in answer.itineraries)
        return cls(answer.bounds, answer.max_travel, timed, answer.direct)

    @classmethod
    def stored(cls, raw: dict[str, Any]) -> "TimedAnswer":
        """A stored answer (``answer_payload``): bounds, times and undated routes decoded, each
        itinerary when it is read."""
        first, last, earliest, latest = (datetime.fromisoformat(b) for b in raw["bounds"])
        seconds = raw["max_travel_seconds"]
        return cls(
            (first, last, earliest, latest),
            None if seconds is None else timedelta(seconds=seconds),
            tuple(
                Timed(
                    utc(datetime.fromisoformat(j["departure"])),
                    utc(datetime.fromisoformat(j["arrival"])),
                    j["transfers"],
                    load=functools.partial(journey_from_payload, j),
                )
                for j in raw["itineraries"]
            ),
            tuple(journey_from_payload(j) for j in raw["direct"]),
        )

    def answer(self) -> Answer:
        return Answer(
            self.bounds,
            tuple(t.journey for t in self.itineraries),
            self.direct,
            self.max_travel,
        )


class TravelProfile:
    """The journeys of one whole-day search between two places (``search`` of a day query, on
    the static timetable), chosen on reading exactly as ``find_trips`` chooses: strict transport
    preferences filtered, soft ones ranked, then the objective. A query reads inside the day the
    profile was searched for; a journey dominated over that whole day is not kept by MOTIS.
    A stored profile (``stored``) is decoded as it is read: the times of its journeys first
    (``timed``), a journey in full when it is chosen, all of them for ``answers``."""

    __slots__ = ("_answers", "_timed", "destination", "max_journey", "origin")

    def __init__(
        self,
        origin: Coordinates,
        destination: Coordinates,
        answers: tuple[Answer, ...],
        max_journey: timedelta,
    ) -> None:
        self.origin, self.destination = origin, destination
        self.max_journey = max_journey
        """Door-to-door limit the profile was searched with (single-bound query windows)."""
        self._answers: tuple[Answer, ...] | None = answers
        self._timed: tuple[TimedAnswer, ...] | None = None

    @classmethod
    def stored(
        cls,
        origin: Coordinates,
        destination: Coordinates,
        payload: list[dict[str, Any]],
        max_journey: timedelta,
    ) -> "TravelProfile":
        """A stored profile: its answers as ``answer_payload`` wrote them."""
        profile = cls(origin, destination, (), max_journey)
        profile._answers = None
        profile._timed = tuple(TimedAnswer.stored(raw) for raw in payload)
        return profile

    @property
    def answers(self) -> tuple[Answer, ...]:
        if self._answers is None:
            self._answers = tuple(t.answer() for t in self.timed)
        return self._answers

    @property
    def timed(self) -> tuple[TimedAnswer, ...]:
        if self._timed is None:
            self._timed = tuple(TimedAnswer.of(a) for a in self.answers)
        return self._timed

    def trips(
        self, query: TripQuery, *, rank: Callable[[Journey], Any] | None = None
    ) -> TripResult:
        return _choose(self.answers, query, rank, query.bounds(self.max_journey))

    def reserve(
        self,
        arrive_before: datetime,
        preference: Callable[[Journey], tuple[int, int]] | None = None,
    ) -> Journey | None:
        """The journey the routing takes to arrive by ``arrive_before`` whatever ends before:
        latest departure within the door-to-door limit, transport preferences applied."""
        query = TripQuery(
            self.origin,
            self.destination,
            depart_after=arrive_before - self.max_journey,
            arrive_before=arrive_before,
            objective=Objective.LATEST_DEPARTURE,
            preference=preference,
        )
        return self.trips(query).best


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
        "legs": [leg_payload(leg, operator_key=operator_key, stale=stale) for leg in journey.legs],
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
    }


def answer_from_payload(raw: dict[str, Any]) -> Answer:
    return TimedAnswer.stored(raw).answer()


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
