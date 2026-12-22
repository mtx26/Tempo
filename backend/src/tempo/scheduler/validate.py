"""Independent deterministic validation of a whole plan against its HARD rules.

Kept separate from the solver on purpose: it runs on every planning output, on the FINAL plan
(the journeys actually routed by MOTIS after placement, not the estimates the solver used), and
a plan with violations is never published. Soft preferences (soft conditions, breaks,
distribution, stability) are never violations: they are penalised by the solver.

Checked (``validate_plan``, one rule set for every session of every demand): inside the
horizon, its window and allowed intervals (strict conditions), before its deadline, on the
grid, its length (a block: its minutes; split: within its session bounds), not at the residence
while its base is unknown, the order (never before the end of a session of a demand it
follows), at most one flexible training a local day (the days of the fixed trainings are out
of its allowed intervals), no overlap with busy time, commitments, journeys or another
session; kept sessions unchanged; no more work than asked (``Preferences.to_plan``), all of it
when the plan says complete; every journey serving a session is routed and does not overlap a
commitment. The journeys themselves: ``validate_journeys``.
"""

import itertools
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from tempo.scheduler.model import Demand, PlanningProblem, PlanResult, PlanStatus, Session
from tempo.timeutil import Interval, utc


def _label(item: Session) -> str:
    return f"{item.title} {item.start.isoformat()}-{item.end.isoformat()}"


def _overlap(a: Interval, b: Interval) -> bool:
    return utc(a.start) < utc(b.end) and utc(b.start) < utc(a.end)


@dataclass(frozen=True, slots=True)
class Occupied:
    """Time a fixed commitment takes (its attended part)."""

    label: str
    interval: Interval


@dataclass(frozen=True, slots=True)
class Trip:
    """A journey of the final plan, with the session it serves (if any)."""

    label: str
    interval: Interval
    feasible: bool
    """Routed (not impossible)."""
    serves: str | None = None
    """The ref of the placed session reached or left by this journey (None: fixed
    commitments only)."""


def _check(
    problem: PlanningProblem,
    demand: Demand,
    item: Session,
    unknown_base: Sequence[Interval],
    at_home: frozenset[str],
) -> list[str]:
    prefs, label, span = problem.preferences, _label(item), item.interval
    found: list[str] = []
    start, end = utc(item.start), utc(item.end)
    if start < utc(max(demand.start, problem.horizon.start, key=utc)):
        found.append(f"session before its window: {label}")
    if demand.end is not None and end > utc(demand.end):
        found.append(f"session after its deadline: {label}")
    if demand.end is None and end > utc(problem.horizon.end):
        found.append(f"session outside the horizon: {label}")
    if not any(w.contains(span) for w in demand.allowed):
        found.append(f"session outside its allowed periods: {label}")
    g, local = prefs.granularity_minutes, item.start.astimezone(problem.timezone)
    off_grid = local.minute % g or local.second or local.microsecond
    if off_grid and not any(utc(w.start) == utc(item.start) for w in demand.allowed):
        found.append(f"session off the {g}-minute grid: {label}")
    low, high = (demand.minutes, demand.minutes) if demand.block else prefs.lengths(demand)
    if not low <= item.minutes <= high or (not demand.block and item.minutes % g):
        found.append(f"invalid session length {item.minutes} min: {label}")
    if item.ref in at_home and any(_overlap(span, u) for u in unknown_base):
        found.append(f"session at the residence while its base is unknown: {label}")
    if any(_overlap(busy, span) for busy in problem.busy):
        found.append(f"session overlaps a busy interval: {label}")
    return found


def validate_plan(
    problem: PlanningProblem,
    result: PlanResult,
    *,
    occupied: Sequence[Occupied] = (),
    trips: Sequence[Trip] = (),
    unknown_base: Sequence[Interval] = (),
    at_home: frozenset[str] = frozenset(),
) -> list[str]:
    """Hard rules of every session of the final plan and of the journeys serving them (module
    docstring). Overlaps between FIXED commitments (or the journeys linking them) are source
    conflicts, reported for arbitration, not plan violations: the planner did not choose
    them."""
    demands = {d.id: d for d in problem.demands}
    kept = set(problem.fixed)
    found = [
        f"kept session dropped or moved: {_label(k)}" for k in kept if k not in result.sessions
    ]
    placed = [s for s in result.sessions if s not in kept]
    for item in placed:
        demand = demands.get(item.demand)
        if demand is None:
            found.append(f"session of an unknown demand: {_label(item)}")
            continue
        found += _check(problem, demand, item, unknown_base, at_home)
        for other in occupied:
            if _overlap(item.interval, other.interval):
                found.append(f"session overlaps {other.label}: {_label(item)}")
        for trip in trips:
            if _overlap(item.interval, trip.interval):
                found.append(f"session overlaps journey {trip.label}: {_label(item)}")
    ordered = sorted(result.sessions, key=lambda x: utc(x.start))
    for i, first in enumerate(ordered):
        for second in ordered[i + 1 :]:
            if utc(second.start) >= utc(first.end):
                break
            if not (first in kept and second in kept):
                found.append(f"sessions overlap: {_label(first)} / {_label(second)}")
    by_demand: defaultdict[str, list[Session]] = defaultdict(list)
    for item in placed:
        by_demand[item.demand].append(item)
    for demand in problem.demands:
        mine = by_demand.get(demand.id, [])
        for ref in demand.after:
            for item in mine:
                for before in by_demand.get(ref, []):
                    if utc(item.start) < utc(before.end):
                        found.append(f"order broken: {_label(item)} before {_label(before)}")
        planned = sum(item.minutes for item in mine)
        if planned > problem.preferences.to_plan(demand):
            found.append(f"{demand.id}: {planned} min planned, more than requested")
        if result.status is PlanStatus.COMPLETE and demand.minutes - planned >= demand.low:
            found.append(f"{demand.id}: status complete but work is missing")
    trainings: defaultdict[date, set[str]] = defaultdict(set)
    for item in placed:
        if item.demand in demands and demands[item.demand].training:
            trainings[item.start.astimezone(problem.timezone).date()].add(item.demand)
    for day, ids in sorted(trainings.items()):
        if len(ids) > 1:
            found.append(f"{day}: two flexible trainings the same day ({', '.join(sorted(ids))})")
    for trip in trips:
        if trip.serves is None:
            continue
        if not trip.feasible:
            found.append(f"journey {trip.label} for {trip.serves} is not feasible")
        for other in occupied:
            if _overlap(trip.interval, other.interval):
                found.append(f"journey {trip.label} overlaps {other.label}")
    return found


@dataclass(frozen=True, slots=True)
class Stop:
    """Where the user must be: a located commitment or activity of the final plan."""

    label: str
    place: str
    interval: Interval
    tolerance: timedelta = timedelta(0)
    """A commitment whose lateness is tolerated: how much a journey may overlap its start or
    its end (0 otherwise)."""
    travel_to: bool = True
    """False: the user goes there by their own means, from wherever they were."""
    travel_back: bool = True
    """False: the user goes back by their own means, or is taken to the base changed meanwhile
    with no journey: once it ends they are at ``base``."""
    base: str | None = None
    """Their base when it ends (None: unknown)."""


@dataclass(frozen=True, slots=True)
class Leg:
    """A routed journey of the final plan, with its places (an impossible one, reported
    elsewhere, only makes the user's place unknown: ``validate_journeys``)."""

    label: str
    origin: str
    destination: str
    interval: Interval
    from_base: bool = False
    """A change of base, or the journey from an activity's departure place: it leaves from the
    declared base (residence, planned location) or that place, not necessarily where the
    previous journey ended (nor through the departure place)."""


def validate_journeys(
    legs: Sequence[Leg],
    stops: Sequence[Stop],
    unknown: Sequence[datetime] = (),
    moved: Sequence[tuple[datetime, str | None, str]] = (),
) -> list[str]:
    """The journeys of the final plan are physically possible: no two at once, each leaves
    from where the user is (previous stop or arrival) and leads to the next stop, and a
    journey overlaps a stop only within its tolerance (never its attended part, between the
    tolerance after its start and before its end). From each instant of ``unknown`` (an
    uncertain period, a base unknown, an impossible journey, whatever its length), and during
    two commitments at once, the user's place is unknown. From each instant of ``moved`` ``(at,
    left, place)``, a change of base with no journey, they are at ``place``: taken there from
    wherever they are (``left`` None), or taken back from planned location ``left`` as it ends,
    if they are there; not during a stop, which decides (``Stop.base``). A stop the user goes
    to by their own means follows whatever was before; once one they go back from by their own
    means ends, they are at their base, unless another stop at that place goes on."""
    found: list[str] = []
    # Two commitments at once (different places) are a source conflict, reported for
    # arbitration: where the user is then, and until both are over, is unknown, never a journey
    # error.
    conflicted = {
        id(a)
        for a in stops
        for b in stops
        if a is not b and a.place != b.place and _overlap(a.interval, b.interval)
    }
    ordered = sorted(legs, key=lambda leg: utc(leg.interval.start))
    for first, second in itertools.pairwise(ordered):
        if utc(second.interval.start) < utc(first.interval.end):
            found.append(f"journeys overlap: {first.label} / {second.label}")
    for leg in ordered:
        for stop in stops:
            # Never its attended part: the tolerance at either end only.
            begins = utc(stop.interval.start) + stop.tolerance
            ends = utc(stop.interval.end) - stop.tolerance
            overlaps = utc(leg.interval.start) < ends and begins < utc(leg.interval.end)
            if overlaps and id(stop) not in conflicted:
                found.append(f"journey {leg.label} overlaps {stop.label}")
    # First at the same instant: the end of a stop the user goes back from by their own means
    # (at their base then, unless another stop there goes on, or ends then with its way back
    # planned), the place becoming unknown, then the journeys, then the stops.
    steps = [
        _Step(
            s.interval.end,
            "",
            "",
            True,
            s.place
            if any(
                o is not s
                and o.place == s.place
                and utc(o.interval.start) < utc(s.interval.end)
                and (utc(o.interval.end), o.travel_back) > (utc(s.interval.end), False)
                for o in stops
            )
            else s.base,
            first=True,
        )
        for s in stops
        if not s.travel_back and id(s) not in conflicted
    ]
    unknown = [*unknown, *(s.interval.end for s in stops if id(s) in conflicted)]
    steps += [
        _Step(at, left or "", "", True, place, first=True, only=left is not None)
        for at, left, place in moved
        if not any(utc(s.interval.start) <= utc(at) < utc(s.interval.end) for s in stops)
    ]
    steps += [_Step(at, "", "", True, None, first=True) for at in unknown]
    steps += [
        _Step(
            g.interval.start,
            g.origin,
            f"journey {g.label} leaves {g.origin}",
            g.from_base,
            g.destination,
            first=True,
        )
        for g in legs
    ]
    steps += [
        _Step(
            s.interval.start,
            s.place,
            f"{s.label} at {s.place}",
            id(s) in conflicted or not s.travel_to,
            None if id(s) in conflicted else s.place,
        )
        for s in stops
    ]
    where: str | None = None
    for step in sorted(steps, key=lambda s: (utc(s.at), not s.first)):
        if where is not None and where != step.place and not step.anywhere:
            found.append(f"{step.told} but the user is at {where}")
        if not step.only or where == step.place:
            where = step.then
    return found


@dataclass(frozen=True, slots=True)
class _Step:
    """A moment of the user's day for ``validate_journeys``: a stop, a journey, the end of a
    stop left by the user's own means or the instant the user's place becomes unknown (all but
    the stop first at the same instant), beginning at ``at`` from ``place``."""

    at: datetime
    place: str
    told: str
    """How it is named when the user is elsewhere."""
    anywhere: bool
    """It may begin wherever the user is: by their own means, from the base, or with the
    user's place unknown from then (``unknown``, conflict)."""
    then: str | None
    """Where the user is after it (None: unknown)."""
    first: bool = False
    """Before the stops at the same instant: the end of a stop left by the user's own means, a
    change with no journey, the place becoming unknown, or a journey (in that order)."""
    only: bool = False
    """It moves the user only from ``place`` (nothing otherwise)."""
