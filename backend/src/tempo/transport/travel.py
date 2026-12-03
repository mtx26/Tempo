"""Mandatory travel: the journey blocks of the plan and how a leg's journeys rank.

Conventions (ARCHITECTURE.md: travel is mandatory, never invented), applied by the planner's
single implementation of a journey (``planner._Legs``):
- Outbound trips must arrive ``buffer`` before the event and leave after the previous
  commitment; objective: latest departure (least waiting). The travel block spans from the
  chosen departure up to the event start (the margin is part of the block).
- Between two events the trip is direct: never via a residence.
- The way to a declared stop (planned location, residence) leaves after the last event and
  arrives before ``return_by`` (when the stop begins, else a bounded delay); objective:
  earliest arrival.
- The first ``JOURNEY_ALTERNATIVES`` alternatives are kept on each block. Live delays and
  consultative notices are reported as ``warnings``.
- A routing answer without a journey ⇒ IMPOSSIBLE (reported, gap blocked); routing
  unavailable ⇒ UNKNOWN, the gap conservatively blocked up to the longest acceptable journey
  (``max_journey``). No journey is ever fabricated.
- Each journey carries its anchor, its identity in the published plan: ``to:<ref>`` for the
  way to an event, else the anchor given by the caller (the way to the stop, or to a change of
  base, which has no event of its own).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from tempo.const import (
    MAX_TRAVEL,
    TOLERANCE_PER_MINUTE,
)
from tempo.timeutil import Interval, utc
from tempo.transport.itinerary import (
    Objective,
    TransportPreferences,
    TripQuery,
    journey_notes,
)
from tempo.transport.places import Place
from tempo.transport.routing import Journey


@dataclass(frozen=True, slots=True)
class Issue:
    """A diagnostic of the plan: its kind (``code``), what it is about (``subject``, its
    identity: the same point keeps it from one plan to the next whatever its figures) and its
    message (``text``)."""

    code: str
    subject: str
    text: str


class TravelStatus(StrEnum):
    ROUTED = "routed"
    STALE = "stale"
    """Routing unavailable: the itinerary of the published plan is kept, not revalidated."""
    UNCONFIRMED = "unconfirmed"
    """Routing unavailable: the itinerary of the stored timetable (travel profile), not
    confirmed in real time."""
    IMPOSSIBLE = "impossible"
    UNKNOWN = "unknown"

    @property
    def feasible(self) -> bool:
        return self in (TravelStatus.ROUTED, TravelStatus.STALE, TravelStatus.UNCONFIRMED)


@dataclass(frozen=True, slots=True)
class TravelBlock:
    start: datetime
    end: datetime
    origin: Place
    destination: Place
    status: TravelStatus
    journey: Journey | None = None
    alternatives: tuple[Journey, ...] = ()
    """The next acceptable journeys, best first (kept for re-planning and the user)."""
    returning: bool = False
    """Way back to the base after the last commitment of an outing (no deadline to meet)."""
    serves: tuple[str, ...] = ()
    """Refs of the events it leaves from / leads to (e.g. ``activity:<id>``)."""
    event_title: str = ""
    event_start: datetime | None = None
    """Official start of the commitment reached (outbound): what the user is shown."""
    event_end: datetime | None = None
    """Official end of the commitment left (way back): identity of the leg."""
    anchor: str = ""
    """Identity of the journey in the published plan (module docstring)."""


@dataclass(slots=True)
class TravelPlan:
    blocks: list[TravelBlock] = field(default_factory=list)
    issues: list[Issue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    """Live delays and disruption notices on routed journeys (informative, not blocking)."""


def class_trip(
    origin: Place,
    destination: Place,
    *,
    depart_after: datetime | None,
    arrive_before: datetime,
    occupied_window: Interval,
    official_end: datetime | None,
    official_start: datetime | None,
    buffer: timedelta,
    avoid: tuple[Interval, ...] = (),
    preferences: TransportPreferences | None = None,
) -> tuple[TripQuery, Callable[[Journey], Any] | None]:
    """The search of one leg and how its journeys rank: the tolerance used at the commitments
    it leaves (``official_end``) or reaches (``official_start``) when their lateness is
    tolerated (a tolerance minute costs ``TOLERANCE_PER_MINUTE`` minutes of travel and
    waiting), the time to avoid (``avoid``) and the transport preferences. None: the plain
    order of the objective."""
    official_deadline = official_start - buffer if official_start is not None else None
    tolerance = (official_end is not None and depart_after != official_end) or (
        official_deadline is not None and arrive_before != official_deadline
    )
    preference = preferences.for_route(origin.name, destination.name) if preferences else None

    def rank(journey: Journey) -> tuple[bool, bool, int, float, bool, int]:
        early = max(0.0, _minutes(official_end, journey.departure)) if official_end else 0.0
        late = 0.0
        end = journey.arrival
        if official_start is not None and official_deadline is not None:
            late = max(0.0, _minutes(journey.arrival, official_deadline))
            cost = _minutes(official_deadline, journey.departure)
            end = arrival_end(journey, official_start, buffer)
        else:
            cost = _minutes(journey.arrival, official_end or occupied_window.start)
        crosses = any(
            utc(journey.departure) < utc(w.end) and utc(w.start) < utc(end) for w in avoid
        )
        return (
            crosses,
            preference is not None and bool(early or late),
            preference(journey)[1] if preference is not None else 0,
            cost + TOLERANCE_PER_MINUTE * (early + late),
            bool(early or late),
            journey.transfers,
        )

    query = TripQuery(
        origin.coordinates,
        destination.coordinates,
        depart_after=depart_after,
        arrive_before=arrive_before,
        objective=Objective.LATEST_DEPARTURE if official_start else Objective.EARLIEST_ARRIVAL,
        span=MAX_TRAVEL,
        preferred_departure=official_end if tolerance else None,
        preferred_arrival=official_deadline if tolerance else None,
        preference=preference,
    )
    ranked = preference or tolerance or any(occupied_window.overlaps(w) for w in avoid)
    return query, rank if ranked else None


def journey_label(origin: Place, destination: Place, when: datetime) -> str:
    # UTC in labels: one stable text per journey, whatever timezone the caller used.
    return f"{origin.name} -> {destination.name} ({utc(when).isoformat()})"


def journey_warnings(plan: TravelPlan, journey: Journey, label: str) -> None:
    notes = journey_notes(journey, planning_snapshot=True)
    for message in [*(f"{note} ({label})" for note in notes.specific), *notes.general]:
        if message not in plan.warnings:
            plan.warnings.append(message)


def _minutes(later: datetime, earlier: datetime) -> float:
    return (utc(later) - utc(earlier)).total_seconds() / 60


def arrival_end(journey: Journey, official_start: datetime, buffer: timedelta) -> datetime:
    """End of an outbound block: the official start, or later when tolerance is used (the
    user is there ``buffer`` after arriving)."""
    return max(official_start, journey.arrival + buffer, key=utc)
