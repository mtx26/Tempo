"""Mandatory travel: the journeys of one part of the chain (origin -> commitments -> stop).

Conventions (ARCHITECTURE.md: travel is mandatory, never invented). Journeys are chosen by
the single itinerary service (``itinerary.find_trips``):
- Outbound trips must arrive ``buffer`` before the event and leave after the previous
  commitment; objective: latest departure (least waiting). The travel block spans from the
  chosen departure up to the event start (the margin is part of the block).
- Between two events the trip is direct: never via a residence.
- The way to a declared stop (planned location, residence) leaves after the last event and
  arrives before ``return_by`` (when the stop begins, else a bounded delay); objective:
  earliest arrival.
- The first ``JOURNEY_ALTERNATIVES`` alternatives are kept on each block. Live delays and
  consultative notices are reported as ``warnings``.
- A routing answer without a journey ⇒ IMPOSSIBLE (reported, gap blocked). A routing outage
  keeps the itinerary of the published plan for the same leg when it still fits (STALE: not
  revalidated, refreshed as soon as MOTIS answers again); otherwise UNKNOWN, the gap
  conservatively blocked up to the longest acceptable journey (``max_journey``). No journey is
  ever fabricated.
- Each journey carries its anchor, its identity in the published plan: ``to:<ref>`` for the
  way to an event, else the anchor given by the caller (the way to the stop, or to a change of
  base, which has no event of its own).
"""

import itertools
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from tempo.const import (
    BUFFER,
    JOURNEY_ALTERNATIVES,
    MAX_JOURNEY,
    MAX_TRAVEL,
    TOLERANCE_PER_MINUTE,
)
from tempo.timeutil import Interval, utc
from tempo.transport.access import Routing
from tempo.transport.itinerary import (
    Objective,
    TransportPreferences,
    TripQuery,
    TripResult,
    find_trips,
    journey_notes,
)
from tempo.transport.location import LocatedEvent
from tempo.transport.places import Place
from tempo.transport.routing import Journey, RoutingUnavailableError

type Previous = Callable[[Place, Place, datetime, bool], Journey | None]
"""Itinerary of the published plan for a leg: (origin, destination, event start for an outbound
leg or event end for a return, outbound?)."""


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


@dataclass(frozen=True, slots=True)
class _Rules:
    buffer: timedelta
    max_journey: timedelta
    previous: Previous | None
    avoid: tuple[Interval, ...] = ()
    preferences: TransportPreferences | None = None
    anchor: str = ""

    def kept(
        self, origin: Place, destination: Place, at: datetime, outbound: bool
    ) -> Journey | None:
        return None if self.previous is None else self.previous(origin, destination, at, outbound)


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
    """The search of one leg and how its journeys rank: the attendance at a class (a tolerance
    minute costs ``TOLERANCE_PER_MINUTE`` minutes of travel and waiting), the time to avoid
    (``avoid``) and the transport preferences. None: the plain order of the objective."""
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


def _trip(
    routing: Routing,
    origin: Place,
    destination: Place,
    rules: _Rules,
    *,
    depart_after: datetime | None,
    arrive_before: datetime,
    occupied_window: Interval,
    official_end: datetime | None,
    official_start: datetime | None = None,
) -> TripResult:
    """Search once and apply attendance and study preferences to the returned alternatives."""
    query, rank = class_trip(
        origin,
        destination,
        depart_after=depart_after,
        arrive_before=arrive_before,
        occupied_window=occupied_window,
        official_end=official_end,
        official_start=official_start,
        buffer=rules.buffer,
        avoid=rules.avoid,
        preferences=rules.preferences,
    )
    return find_trips(routing, query, rank=rank)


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


def _outbound(
    routing: Routing,
    plan: TravelPlan,
    origin: Place,
    target: LocatedEvent,
    previous: LocatedEvent | None,
    rules: _Rules,
    earliest_departure: datetime | None = None,
) -> None:
    """Find one window up to the hard deadline, then price lost class attendance."""
    destination = target.place
    assert destination is not None  # noqa: S101 - unknown places are never routed
    official_start = target.official_start or target.start
    official_deadline = official_start - rules.buffer
    serves = tuple(r for r in ((previous.ref if previous else ""), target.ref) if r)
    anchor = f"to:{target.ref}" if target.ref else rules.anchor

    def block(
        start: datetime,
        end: datetime,
        status: TravelStatus,
        journey: Journey | None = None,
        alternatives: tuple[Journey, ...] = (),
    ) -> None:
        plan.blocks.append(
            TravelBlock(
                start,
                end,
                origin,
                destination,
                status,
                journey,
                alternatives,
                serves=serves,
                event_title=target.title,
                event_start=official_start,
                anchor=anchor,
            )
        )

    deadline = target.start - rules.buffer
    not_before = earliest_departure if previous is None else previous.end
    label = journey_label(origin, destination, official_deadline)
    # Conservative start when nothing is known: never more than an acceptable journey.
    worst = deadline - rules.max_journey
    gap_start = worst if not_before is None else max(not_before, worst, key=utc)
    if not_before is not None and utc(not_before) >= utc(deadline):
        plan.issues.append(Issue("impossible_connection", label, f"impossible connection {label}"))
        block(not_before, target.start, TravelStatus.IMPOSSIBLE)
        return
    official_end = None if previous is None else previous.official_end or previous.end

    try:
        found = _trip(
            routing,
            origin,
            destination,
            rules,
            depart_after=gap_start,
            arrive_before=deadline,
            occupied_window=Interval(gap_start, target.start),
            official_end=official_end,
            official_start=official_start,
        )
    except RoutingUnavailableError as exc:
        kept = rules.kept(origin, destination, official_start, True)
        if (
            kept is not None
            and utc(kept.arrival) <= utc(deadline)
            and (not_before is None or utc(kept.departure) >= utc(not_before))
        ):
            plan.issues.append(
                Issue(
                    "routing_unavailable",
                    label,
                    f"routing unavailable for {label}: previous kept ({exc})",
                )
            )
            block(
                kept.departure,
                arrival_end(kept, official_start, rules.buffer),
                TravelStatus.STALE,
                kept,
            )
        else:
            plan.issues.append(
                Issue("routing_unavailable", label, f"routing unavailable for {label}: {exc}")
            )
            block(gap_start, target.start, TravelStatus.UNKNOWN)
        return
    journey = found.best
    if journey is None:
        plan.issues.append(Issue("impossible_connection", label, f"impossible connection {label}"))
        block(gap_start, target.start, TravelStatus.IMPOSSIBLE)
        return
    block(
        journey.departure,
        arrival_end(journey, official_start, rules.buffer),
        TravelStatus.ROUTED,
        journey,
        tuple(found.alternatives[:JOURNEY_ALTERNATIVES]),
    )
    journey_warnings(plan, journey, label)


def arrival_end(journey: Journey, official_start: datetime, buffer: timedelta) -> datetime:
    """End of an outbound block: the official start, or later when tolerance is used (the
    user is there ``buffer`` after arriving)."""
    return max(official_start, journey.arrival + buffer, key=utc)


def _return_trip(
    routing: Routing,
    plan: TravelPlan,
    last: LocatedEvent,
    end_place: Place,
    return_by: datetime,
    rules: _Rules,
) -> None:
    """Way back after ``last``: leaving after its official end is preferred; leaving earlier
    within the tolerance costs ``TOLERANCE_PER_MINUTE`` per minute (see ``_outbound``)."""
    origin = last.place
    assert origin is not None  # noqa: S101 - unknown places are never routed
    official_end = last.official_end or last.end
    label = journey_label(origin, end_place, official_end)
    start = last.end
    if utc(return_by) <= utc(start):
        plan.issues.append(Issue("no_return", label, f"no return journey found {label}"))
        return
    status = TravelStatus.ROUTED
    alternatives: tuple[Journey, ...] = ()
    try:
        found = _trip(
            routing,
            origin,
            end_place,
            rules,
            depart_after=utc(start),
            arrive_before=return_by,
            occupied_window=Interval(start, return_by),
            official_end=utc(official_end),
        )
        journey = found.best
        alternatives = tuple(found.alternatives[:JOURNEY_ALTERNATIVES])
    except RoutingUnavailableError as exc:
        kept = rules.kept(origin, end_place, official_end, False)
        if (
            kept is not None
            and utc(start) <= utc(kept.departure)
            and utc(kept.arrival) <= utc(return_by)
        ):
            plan.issues.append(
                Issue(
                    "routing_unavailable",
                    label,
                    f"routing unavailable for return {label}: previous kept",
                )
            )
            journey, status = kept, TravelStatus.STALE
        else:
            plan.issues.append(
                Issue(
                    "routing_unavailable", label, f"routing unavailable for return {label}: {exc}"
                )
            )
            journey, status = None, TravelStatus.UNKNOWN
    if journey is not None:
        start, end = journey.departure, journey.arrival
    else:
        if status is TravelStatus.ROUTED:
            status = TravelStatus.IMPOSSIBLE
            plan.issues.append(Issue("no_return", label, f"no return journey found {label}"))
        end = min(return_by, last.end + rules.max_journey, key=utc)
        if utc(end) <= utc(start):
            return
    plan.blocks.append(
        TravelBlock(
            start,
            end,
            origin,
            end_place,
            status,
            journey,
            alternatives,
            returning=True,
            serves=(last.ref,) if last.ref else (),
            event_end=official_end,
            anchor=rules.anchor,
        )
    )
    if journey is not None and status is TravelStatus.ROUTED:
        journey_warnings(plan, journey, label)


def plan_day_travel(
    events: Iterable[LocatedEvent],
    provider: Routing,
    *,
    buffer: timedelta = BUFFER,
    start_place: Place | None = None,
    end_place: Place | None = None,
    return_by: datetime | None = None,
    max_journey: timedelta = MAX_JOURNEY,
    previous: Previous | None = None,
    avoid: tuple[Interval, ...] = (),
    earliest_departure: datetime | None = None,
    preferences: TransportPreferences | None = None,
    anchor: str = "",
) -> TravelPlan:
    """Journeys of one part of the chain: from ``start_place`` (not before
    ``earliest_departure``) to each located event in turn (directly, never via a residence),
    then to ``end_place``, arriving before ``return_by`` (default: ``MAX_TRAVEL`` after the
    last event). ``start_place`` / ``end_place`` None: that leg is not planned (an unknown
    origin is reported by the caller). ``anchor``: identity of the way to ``end_place`` and
    of the way to an event without reference."""
    rules = _Rules(buffer, max_journey, previous, avoid, preferences, anchor)
    ordered = sorted((e for e in events if e.place is not None), key=lambda e: utc(e.start))
    plan = TravelPlan()
    if not ordered:
        return plan
    first = ordered[0]
    if start_place is not None and start_place != first.place:
        _outbound(provider, plan, start_place, first, None, rules, earliest_departure)
    for before, current in itertools.pairwise(ordered):
        if before.place != current.place:
            assert before.place is not None  # noqa: S101 - filtered above
            _outbound(provider, plan, before.place, current, before, rules)
    last = max(ordered, key=lambda e: utc(e.end))
    if end_place is not None and end_place != last.place:
        _return_trip(provider, plan, last, end_place, return_by or last.end + MAX_TRAVEL, rules)
    return plan
