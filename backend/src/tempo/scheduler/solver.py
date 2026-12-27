"""The single CP-SAT planner: the sessions of every demand (``scheduler.model.Demand``, one
form for every activity) in ONE model.

No category is planned before another: study, tasks, trainings and personal outings compete
for the same free time only through their deadlines and hard constraints; a minute left
unplanned weighs the same for all of them, and goes to the latest deadline
(ARCHITECTURE.md §8). Two encodings of a demand: split and without journeys, daily families of
sessions of variable start and length (``_add_demand``); otherwise sessions of fixed length at
enumerated starts (``_add_activity``: a block, or the ``split`` sessions of a located demand).

Time is measured in integer minutes from local midnight of the horizon's first day (UTC
arithmetic: DST days last 23 h / 25 h). Fixed intervals are rounded conservatively (busy time
widened, availability narrowed).

Hard rules (never relaxed): busy time (commitments, journeys, uncertain periods), kept sessions,
windows and allowed intervals (the strict conditions, known base for a training at the
residence), deadlines (no work after a deadline without the user's approval), the order
(``Demand.after``), session length bounds and the grid, no more work than the remaining work
rounded up to the grid (``Preferences.to_plan``: a rest shorter than one session is not
planned).

Successive goals (``solve``, ``_Search``): the first, below; the nearest deadline first when
work is missing; the fewest journeys and gently lighter days.

Soft preferences (first goal, weights below): placing work beats every preference; then the
soft conditions (``condition_cost``: a cost per candidate start of an activity, its linear form
on a session of a family, of variable start and length), stability (decreasing with the distance in
time), regular distribution until the deadline, and the session rules of every split demand
(located ones included): no second session of the same demand within a gap, a break after each
session, sessions of the maximum length.

The journeys are in the model (``PlanningProblem.travel``): an open circuit (``add_circuit``)
through the fixed located nodes, each located activity inserted in one gap or absent, every arc
taken its one way (``Passage``, on time: the tolerance only chooses the published journey) read
at the start of the activity it reaches or leaves (``add_element`` on its start index). The
journeys of an inserted activity avoid every constant (commitments, held sessions, uncertain
periods); the journeys between two fixed nodes avoid only what the model places (a mandatory
journey is kept). Placing is weighed above every preference and stability cost together: the
placement weight is scaled by one global factor (``_Builder._dominance``).
"""

import bisect
import functools
import itertools
import math
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from math import inf
from time import perf_counter
from typing import Any

from ortools.sat.python import cp_model

from tempo.const import (
    BRIEF_SESSION_COST,
    CONDITION_PER_MINUTE,
    DISTRIBUTION_PER_MINUTE,
    GOAL_PATIENCE_SECONDS,
    GOAL_SHARE,
    HOME_STAY,
    MISSING_BREAK_COST,
    PLAN_PROPOSAL_VALIDITY,
    SAME_ACTIVITY_COST,
    SHORT_BLOCK_COST,
    STABILITY_COST,
    UNPLANNED_PER_MINUTE,
)
from tempo.scheduler.model import (
    Chain,
    Demand,
    Passage,
    Piece,
    PlanningProblem,
    PlanResult,
    PlanStatus,
    Session,
    SoftCondition,
    Step,
    TravelNetwork,
    effort,
    pieces,
    split,
)
from tempo.timeutil import Interval, utc

# --- objective weights ---------------------------------------------------------------------
# The scale and its reasons: ARCHITECTURE.md §8.

type Span = tuple[int, int]


def stability_weight(days_ahead: int) -> int:
    return STABILITY_COST // (max(days_ahead, 0) + 1)


type _Form = tuple[
    cp_model.LinearExpr,
    int,
    Callable[[Span | None], tuple[list[tuple[cp_model.IntVar, int]], int]],
]
"""The linear form of a soft condition on a session of a family: what it misses, at most how much,
and the values of its variables for a session over a span (``_Builder._condition``)."""


@dataclass(frozen=True, slots=True)
class _Soft:
    """A ``SoftCondition`` in minutes of the model: its spans merged, its days (dated)."""

    weight: int
    wanted: bool
    spans: list[Span]
    days: list[Span] | None

    def concerns(self, start: int) -> bool:
        return self.days is None or any(d0 <= start < d1 for d0, d1 in self.days)


def condition_cost(soft: _Soft, start: int, end: int) -> int:
    """What a session ``[start, end)`` pays for a soft condition (ARCHITECTURE.md §8): nothing
    when the condition does not concern it (dated, another day) or is met; wanted and inside no
    span, ``weight`` plus ``CONDITION_PER_MINUTE`` per minute it must move to fit in the nearest
    one (across days too); avoided and overlapping, ``weight`` plus ``CONDITION_PER_MINUTE`` per
    minute of overlap. The one implementation: sessions at enumerated starts read it per start,
    sessions of a family follow its linear form (``_Builder._condition``)."""
    if not soft.concerns(start):
        return 0
    if soft.wanted:
        gap = min((max(0, a - start) + max(0, end - b) for a, b in soft.spans), default=0)
    else:
        gap = sum(max(0, min(end, b) - max(start, a)) for a, b in soft.spans)
    return 0 if gap == 0 else soft.weight + CONDITION_PER_MINUTE * gap


@dataclass(slots=True)
class _Block:
    demand: Demand
    day: int
    present: cp_model.IntVar
    start: cp_model.LinearExpr
    end: cp_model.IntVar
    effective: cp_model.IntVar
    slot: cp_model.IntVar
    size: cp_model.IntVar


@dataclass(slots=True)
class _Activity:
    item: Piece
    present: cp_model.IntVar
    index: cp_model.IntVar
    start: cp_model.IntVar
    starts: list[int]
    days: list[int]


@dataclass(slots=True)
class _Way:
    """How an arc of the circuit is taken: its literal, and its parts, each a passage
    (constant, or one per start of its activity, None where it is impossible), taken one after
    the other."""

    tail: Step
    head: Step
    choice: cp_model.IntVar
    parts: list[tuple["_Activity | None", list[Passage | None]]]

    def at(self, k: int) -> Passage | None:
        """Its passage at start ``k`` of its activity (a single part)."""
        act, passages = self.parts[0]
        return passages[0 if act is None else k]

    def passage(self, solver: cp_model.CpSolver) -> Passage | None:
        total = Passage()
        for act, passages in self.parts:
            found = passages[0 if act is None else solver.value(act.index)]
            if found is None:
                return None
            total = total + found
        return total


_NEVER = 2 * 24 * 3600
"""Seconds from a start to the time of a way back or a departure there is none of: no
departure of the same day is ``HOME_STAY`` after it (``_linked``)."""


def _held(back: tuple[int, int | None] | None, start: int, act: _Activity) -> bool:
    """Whether the way back of ``act`` starting at ``start`` (``TravelNetwork.returns`` in
    seconds) is the user already at a base that comes in force only after its end: the chain
    keeps them there until then (``engine._back_to``: already there, the user stays;
    ``engine._late``), whatever the time before the next activity, as the model must."""
    if back is None or back[1] is None:
        return False
    period, arrival = back
    return arrival == 60 * (start + act.item.minutes) < period


@dataclass(slots=True)
class _Stop:
    """The way out of an activity to its stop, or into it from its base, shared by its links
    of one kind (``_Builder._stop``)."""

    presence: cp_model.IntVar
    passages: list[Passage | None]
    point: cp_model.LinearExpr | int
    """Its arrival (out of the activity) or its departure (into it)."""
    kinds: list[cp_model.IntVar]


type _Stops = dict[tuple[int, str], _Stop | None]
"""The stops of a kind shared by the links of an activity (``_Builder._stop``)."""


class _Clock:
    def __init__(self, origin: datetime, timezone: object) -> None:
        self.origin = utc(origin)
        self.timezone = timezone

    def floor(self, value: datetime) -> int:
        return math.floor((utc(value) - self.origin).total_seconds() / 60)

    def ceil(self, value: datetime) -> int:
        return math.ceil((utc(value) - self.origin).total_seconds() / 60)

    def seconds(self, value: datetime) -> int:
        """To the second (the rule of the way back, judged on exact times: ``_linked``)."""
        return math.floor((utc(value) - self.origin).total_seconds())

    def to_datetime(self, minutes: int) -> datetime:
        return (self.origin + timedelta(minutes=minutes)).astimezone(self.timezone)  # type: ignore[arg-type]


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[Span] = []
    for start, end in sorted(s for s in spans if s[1] > s[0]):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _subtract(spans: list[Span], removed: list[Span]) -> list[Span]:
    """``spans`` minus ``removed`` (``removed`` sorted and non-overlapping)."""
    result: list[Span] = []
    for start, end in spans:
        cursor = start
        for r_start, r_end in removed:
            if r_end <= cursor or r_start >= end:
                continue
            if r_start > cursor:
                result.append((cursor, r_start))
            cursor = max(cursor, r_end)
        if cursor < end:
            result.append((cursor, end))
    return result


class _Builder:
    def __init__(self, problem: PlanningProblem) -> None:
        self.p = problem
        self.prefs = problem.preferences
        tz = problem.timezone
        self.first_day = problem.horizon.start.astimezone(tz).date()
        self.clock = _Clock(datetime.combine(self.first_day, time(0), tzinfo=tz), tz)
        self.h_start = self.clock.ceil(problem.horizon.start)
        self.h_end = self.clock.floor(problem.horizon.end)
        self.pieces = pieces(problem.demands, problem.preferences)
        self.model = cp_model.CpModel()
        self.penalties: list[cp_model.LinearExprT] = []
        self.blocks: list[_Block] = []
        self.activities: list[_Activity] = []
        self.to_plan: dict[str, int] = {}
        """Minutes to place of each demand of daily families."""
        self.free: dict[str, list[Span]] = {}
        """Where the sessions of each demand of daily families may lie, busy time excluded."""
        self.global_intervals: list[cp_model.IntervalVar] = []
        self.gaps: dict[tuple[Span, ...], dict[int, list[cp_model.IntervalVar]]] = {}
        """The gaps of a day between allowed intervals, shared by the demands with the same
        gaps, with their sessions of that day (none crosses a gap)."""
        self.gaps_of: dict[str, dict[int, list[cp_model.IntervalVar]]] = {}
        self.break_intervals: list[cp_model.IntervalVar] = []
        self.same_demand: dict[str, list[cp_model.IntervalVar]] = {}
        """Each session of a split demand with the gap after it, by demand."""
        self.softs: dict[SoftCondition, _Soft] = {}
        self.travel: TravelNetwork = problem.travel
        self.scale = 1
        """Factor of the placement weight (``_dominance``)."""
        self.placing: list[cp_model.LinearExprT] = []
        """The placement costs, scaled once all are known."""
        self.hinters: dict[int, list[Callable[[Span | None], None]]] = {}
        """By session of a family: what hints the variables of its soft conditions given its span
        (None: absent), so that a greedy hint is a whole solution (``_condition``)."""
        self.objective = cp_model.LinearExpr.sum([])
        """Placing, then the preferences and stability (``build``)."""
        self.bound = 0
        """The most the other costs (preferences, stability) can add up to."""
        self.missing: dict[datetime | None, list[tuple[cp_model.LinearExprT, int]]] = {}
        """The minutes left unplaced, and their most, by deadline (None: none)."""
        self.candidates: dict[int, tuple[int, list[int], list[int]]] = {}
        self.ways: list[_Way] = []
        self.circuit: list[cp_model.IntVar] = []
        """The fixed gaps of the circuit (``_add_travel``)."""
        self.features: dict[tuple[int, str], Any] = {}
        self.tables: dict[tuple[int, tuple[int, ...]], cp_model.IntVar] = {}
        """Element variables by index variable and values: equal tables are one variable."""
        self.shifted: dict[tuple[int, int], cp_model.IntVar] = {}
        """The start of an activity plus a table of shifts, by the table's variable."""
        self.positions: dict[tuple[int, tuple[int, ...]], cp_model.IntVar] = {}
        """Local start positions by activity and the starts they allow (``_way``)."""
        self.moments: dict[int, list[datetime]] = {}
        """The starts of each located activity as instants."""
        self.latest: dict[int, int] = {}
        self.earliest: dict[int, int] = {}
        self.backs: dict[int, list[tuple[int, int | None] | None]] = {}
        self.departs: dict[int, list[tuple[int, int | None] | None]] = {}
        self.later_bases: dict[int, list[int] | None] = {}
        """By activity, the change after which its way back reaches a later base (``_later``)."""
        self.own_intervals: list[cp_model.IntervalVar] = []
        """Study blocks and activities: what every journey avoids."""
        self.inserted_travel: list[cp_model.IntervalVar] = []
        self.fixed_travel: list[cp_model.IntervalVar] = []
        self.training_on: dict[int, dict[str, cp_model.IntVar]] = {}
        """By day and training demand: the day is taken by it (``_add_training_days``)."""
        last = problem.horizon.end.astimezone(tz).date()
        self.days: list[Span] = []
        day = self.first_day
        while day <= last:
            self.days.append(
                (
                    self.clock.floor(datetime.combine(day, time(0), tzinfo=tz)),
                    self.clock.floor(datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz)),
                )
            )
            day += timedelta(days=1)

    # -- helpers ----------------------------------------------------------------------------
    def _day_of(self, minute: int) -> int:
        return (self.clock.to_datetime(minute).date() - self.first_day).days

    def _local(self, minute: int) -> datetime:
        return self.clock.to_datetime(minute)

    def _busy(self) -> list[Span]:
        return _merge(
            [(self.clock.floor(b.start), self.clock.ceil(b.end)) for b in self.p.busy]
            + [(self.clock.floor(b.start), self.clock.ceil(b.end)) for b in self.p.fixed]
        )

    def _extended(
        self,
        start: cp_model.LinearExpr,
        end: cp_model.LinearExpr,
        extra: int,
        kept: cp_model.IntVar,
        present: cp_model.IntVar,
        tag: str,
    ) -> cp_model.IntervalVar:
        """The block followed by ``extra`` minutes when ``kept`` (a soft margin)."""
        stretched = self.model.new_int_var(0, 10**6, f"x_{tag}")
        self.model.add(stretched == end + extra * kept)
        length = self.model.new_int_var(0, 24 * 60, f"l_{tag}")
        self.model.add(length == stretched - start)
        return self.model.new_optional_interval_var(start, length, stretched, present, tag)

    def _zone(self, start: int, length: int, cost: int, tag: str) -> cp_model.IntervalVar:
        """Optional fixed interval kept by default; dropping it (to let a block in) costs."""
        on = self.model.new_bool_var(f"zone_{tag}")
        self._prefer(cost * (1 - on), cost)
        return self.model.new_optional_fixed_size_interval_var(start, length, on, f"z_{tag}")

    # -- build --------------------------------------------------------------------------------
    def build(self) -> None:
        busy = self._busy()
        for i, (s, e) in enumerate(busy):
            self.global_intervals.append(self.model.new_fixed_size_interval_var(s, e - s, f"b{i}"))
        for demand in self.p.demands:
            if not demand.block and not demand.located:
                self._add_demand(demand, busy)
        for index, piece in enumerate(self.pieces):
            self._add_activity(index, piece)
        self._add_fixed_zones()
        self._add_order()
        self._add_training_days()
        self._add_stability()
        model = self.model
        model.add_no_overlap(self.global_intervals)
        self._add_travel(self.travel)
        avoid = [
            self.model.new_fixed_size_interval_var(s, e - s, f"avoid_{i}")
            for i, (s, e) in enumerate(
                _merge(
                    [(self.clock.floor(w.start), self.clock.ceil(w.end)) for w in self.travel.avoid]
                    + [(self.clock.floor(b.start), self.clock.ceil(b.end)) for b in self.p.fixed]
                )
            )
        ]
        model.add_no_overlap(avoid + self.inserted_travel + self.own_intervals)
        model.add_no_overlap(self.fixed_travel + self.own_intervals)
        for days in self.gaps.values():
            for intervals in days.values():
                model.add_no_overlap(intervals)
        model.add_no_overlap(self.break_intervals)
        for intervals in self.same_demand.values():
            model.add_no_overlap(intervals)
        self.scale = self._dominance()
        preferences = cp_model.LinearExpr.sum(self.penalties)
        placing = cp_model.LinearExpr.sum(self.placing)
        self.objective = preferences + self.scale * placing

    def _prefer(self, cost: cp_model.LinearExprT, most: int) -> None:
        """A preference or stability cost, at most ``most``."""
        self.penalties.append(cost)
        self.bound += most

    def _place(self, minutes: cp_model.LinearExprT, most: int, demand: Demand) -> None:
        """Minutes of the demand left unplaced (at most ``most``), each at
        ``UNPLANNED_PER_MINUTE``: scaled (``_dominance``)."""
        self.placing.append(UNPLANNED_PER_MINUTE * minutes)
        self.missing.setdefault(demand.end and utc(demand.end), []).append((minutes, most))

    def shortfalls(self) -> list[tuple[cp_model.LinearExpr, int]]:
        """The minutes left unplaced for each deadline, and their most: the nearest first, those
        without deadline last (decision of the user, 23/12: whatever the category)."""
        dated = sorted(end for end in self.missing if end is not None)
        return [
            (cp_model.LinearExpr.sum([m for m, _ in found]), sum(most for _, most in found))
            for end in [*dated, None]
            if (found := self.missing.get(end))
        ]

    def _soft(self, condition: SoftCondition) -> _Soft:
        """A soft condition in minutes, converted once (shared by the demands it concerns)."""
        if condition not in self.softs:

            def minutes(intervals: tuple[Interval, ...]) -> list[Span]:
                return _merge(
                    [(self.clock.floor(i.start), self.clock.ceil(i.end)) for i in intervals]
                )

            days = None if condition.days is None else minutes(condition.days)
            self.softs[condition] = _Soft(
                condition.weight, condition.wanted, minutes(condition.spans), days
            )
        return self.softs[condition]

    def _condition(self, soft: _Soft, block: _Block, tag: str) -> None:
        """A soft condition on a session of variable start and length, the linear form
        of ``condition_cost`` (``_wanted``, ``_avoided``): what the session misses of it
        (``missed``, at most ``most``), and ``outside`` that pays the weight as soon as it is
        not zero."""
        d0, d1 = self.days[block.day]
        if soft.days is not None and not any(a < d1 and d0 < b for a, b in soft.days):
            return
        form = (self._wanted if soft.wanted else self._avoided)(soft, block, tag, d0, d1)
        if form is None:
            return
        missed, most, hint = form
        outside = self.model.new_bool_var(f"miss_{tag}")
        self.model.add(missed <= most * outside)

        def hints(span: Span | None) -> None:
            values, missing = hint(span)
            for var, value in values:
                self.model.add_hint(var, value)
            self.model.add_hint(outside, int(missing > 0))

        self.hinters.setdefault(id(block), []).append(hints)
        self._prefer(
            soft.weight * outside + CONDITION_PER_MINUTE * missed,
            soft.weight + CONDITION_PER_MINUTE * most,
        )

    def _wanted(self, soft: _Soft, block: _Block, tag: str, d0: int, d1: int) -> _Form | None:
        """The session picks one candidate span (those of its day, the last before and the
        first after it); ``early`` and ``late`` cover what it sticks out of it."""
        model, present = self.model, block.present
        near = (
            [s for s in soft.spans if s[1] <= d0][-1:]
            + [s for s in soft.spans if s[0] < d1 and s[1] > d0]
            + [s for s in soft.spans if s[0] >= d1][:1]
        )
        # The most a session of the day sticks out of its nearest span.
        most = min((max(0, a - d0) + max(0, d1 - b) for a, b in near), default=0)
        if most == 0:
            return None
        early = model.new_int_var(0, most, f"early_{tag}")
        late = model.new_int_var(0, most, f"late_{tag}")
        picks = [present] if len(near) == 1 else []
        if len(near) > 1:
            picks = [model.new_bool_var(f"pick_{tag}_{k}") for k in range(len(near))]
            model.add(sum(picks) == present)
        for pick, (a, b) in zip(picks, near, strict=True):
            model.add(early >= a - block.start).only_enforce_if(pick)
            model.add(late >= block.end - b).only_enforce_if(pick)

        def hint(span: Span | None) -> tuple[list[tuple[cp_model.IntVar, int]], int]:
            """The values of its variables for a session over ``span``, and what it misses."""
            if span is None:
                return [(early, 0), (late, 0)] + [(p, 0) for p in picks if p is not present], 0
            s, e = span
            gaps = [(max(0, a - s), max(0, e - b)) for a, b in near]
            best = min(range(len(near)), key=lambda k: sum(gaps[k]))
            chosen = [(p, int(k == best)) for k, p in enumerate(picks) if p is not present]
            return [(early, gaps[best][0]), (late, gaps[best][1]), *chosen], sum(gaps[best])

        return early + late, most, hint

    def _avoided(self, soft: _Soft, block: _Block, tag: str, d0: int, d1: int) -> _Form | None:
        """Its overlap with each span of the day (exact, by a minimum)."""
        model = self.model
        here = [(max(a, d0), min(b, d1)) for a, b in soft.spans if a < d1 and b > d0]
        most = min(sum(b - a for a, b in here), self.prefs.lengths(block.demand)[1])
        if most == 0:
            return None
        overlaps: list[tuple[cp_model.IntVar, cp_model.IntVar, int, int]] = []
        for k, (a, b) in enumerate(here):
            inside = model.new_int_var(d0 - d1, b - a, f"in_{tag}_{k}")
            start, end = block.start, block.end
            model.add_min_equality(inside, [end - start, end - a, b - start, b - a])
            overlap = model.new_int_var(0, b - a, f"over_{tag}_{k}")
            model.add(overlap >= inside).only_enforce_if(block.present)
            overlaps.append((inside, overlap, a, b))

        def hint(span: Span | None) -> tuple[list[tuple[cp_model.IntVar, int]], int]:
            """The values of its variables for a session over ``span``, and what it misses."""
            if span is None:
                return [(overlap, 0) for _, overlap, _, _ in overlaps], 0
            s, e = span
            inside = [min(e - s, e - a, b - s, b - a) for _, _, a, b in overlaps]
            values = [(var, v) for (var, _, _, _), v in zip(overlaps, inside, strict=True)]
            values += [
                (overlap, max(0, v)) for (_, overlap, _, _), v in zip(overlaps, inside, strict=True)
            ]
            return values, sum(max(0, v) for v in inside)

        missed = cp_model.LinearExpr.sum([overlap for _, overlap, _, _ in overlaps])
        return missed, most, hint

    def _allowed(self, demand: Demand, busy: list[Span]) -> list[Span]:
        """Where its sessions may lie (its allowed intervals, in the horizon), busy time
        excluded; the gaps of a day between two allowed intervals get their own no-overlap with
        its sessions, shared by the demands with the same gaps."""
        allowed = _merge(
            [
                (
                    max(self.h_start, self.clock.ceil(w.start)),
                    min(self.h_end, self.clock.floor(w.end)),
                )
                for w in demand.allowed
            ]
        )
        gaps = tuple(
            (left[1], right[0])
            for left, right in itertools.pairwise(allowed)
            if self._day_of(left[1]) == self._day_of(right[0])
        )
        if gaps not in self.gaps:
            days: dict[int, list[cp_model.IntervalVar]] = {}
            for index, (start, end) in enumerate(gaps):
                days.setdefault(self._day_of(start), []).append(
                    self.model.new_fixed_size_interval_var(
                        start, end - start, f"gap_{len(self.gaps)}_{index}"
                    )
                )
            self.gaps[gaps] = days
        self.gaps_of[demand.id] = self.gaps[gaps]
        return _subtract(allowed, busy)

    def _add_demand(self, demand: Demand, busy: list[Span]) -> None:
        """A split demand without journeys: a family of sessions of variable start and length
        each day it may use, the regular share of each day preferred."""
        prefs, g, model = self.prefs, self.prefs.granularity_minutes, self.model
        low, high = prefs.lengths(demand)
        need = prefs.to_plan(demand)
        self.to_plan[demand.id] = need
        if not need:
            return
        # Its window: from its start, until its deadline.
        target = 10**9 if demand.end is None else self.clock.floor(demand.end)
        outside = [(-(10**9), self.clock.ceil(demand.start)), (target, 10**9)]
        free = self.free[demand.id] = _subtract(self._allowed(demand, busy), outside)
        softs = [self._soft(c) for c in demand.conditions]
        families: list[tuple[int, list[Span]]] = []
        for index, (d_start, d_end) in enumerate(self.days):
            spans = _subtract(free, [(-(10**9), d_start), (d_end, 10**9)])
            if sum(e - s for s, e in spans) >= low:
                families.append((index, spans))
        # Regular share per day, never below one session of the maximum (preferred) length.
        share = max(math.ceil(need / max(1, len(families)) / g) * g, high)
        mine: list[_Block] = []
        for index, spans in families:
            family = self._add_family(demand, index, spans, need, softs)
            mine += family
            if family and share < need:
                load = sum(b.effective for b in family)
                excess = model.new_int_var(0, 24 * 60, f"excess_{demand.id}_{index}")
                model.add(excess >= load - share)
                self._prefer(DISTRIBUTION_PER_MINUTE * excess, DISTRIBUTION_PER_MINUTE * 24 * 60)
        unplanned = model.new_int_var(0, need, f"unplanned_{demand.id}")
        model.add(sum(b.effective for b in mine) + unplanned == need)
        self._place(unplanned, need, demand)

    def _add_family(
        self, demand: Demand, day: int, free: list[Span], need: int, softs: list[_Soft]
    ) -> list[_Block]:
        g, model = self.prefs.granularity_minutes, self.model
        low, high = self.prefs.lengths(demand)
        windows = [(s, e) for s, e in free if (e - low) // g >= math.ceil(s / g)]
        capacity = sum(e - s for s, e in free)
        # One more than the longest sessions hold, or one a window when they are small.
        count = max(math.ceil(min(need, capacity) / high) + 1, min(len(windows), need // g))
        count = min(count, capacity // low)
        if not windows or count <= 0:
            return []
        domain = cp_model.Domain.from_intervals(
            [[math.ceil(s / g), (e - low) // g] for s, e in windows]
        )
        latest = windows[-1][1]
        gaps = self.gaps_of[demand.id]
        family: list[_Block] = []
        for k in range(count):
            tag = f"{demand.id}_{day}_{k}"
            slot = model.new_int_var_from_domain(domain, f"s_{tag}")
            size = model.new_int_var(low // g, high // g, f"n_{tag}")
            present = model.new_bool_var(f"p_{tag}")
            start = g * slot
            end = model.new_int_var(windows[0][0], latest, f"e_{tag}")
            model.add(end == start + g * size)
            interval = model.new_optional_interval_var(start, g * size, end, present, f"iv_{tag}")
            self.global_intervals.append(interval)
            self.own_intervals.append(interval)
            if day in gaps:
                gaps[day].append(interval)
            effective = model.new_int_var(0, high, f"eff_{tag}")
            model.add(effective == g * size).only_enforce_if(present)
            model.add(effective == 0).only_enforce_if(~present)
            short = model.new_bool_var(f"short_{tag}")
            model.add(size == high // g).only_enforce_if([present, ~short])
            self._prefer(SHORT_BLOCK_COST * short, SHORT_BLOCK_COST)
            if 2 * low < high:  # shorter than half the preferred length: avoided, allowed
                brief = model.new_bool_var(f"brief_{tag}")
                model.add(2 * g * size >= high).only_enforce_if([present, ~brief])
                self._prefer(BRIEF_SESSION_COST * brief, BRIEF_SESSION_COST)
            self._session_rules(demand, start, end, present, tag)
            if family:
                model.add_implication(present, family[-1].present)
                model.add(start >= family[-1].end).only_enforce_if(present)
            block = _Block(demand, day, present, start, end, effective, slot, size)
            for c, soft in enumerate(softs):
                self._condition(soft, block, f"{tag}_{c}")
            family.append(block)
            self.blocks.append(block)
        return family

    def _session_rules(
        self,
        demand: Demand,
        start: cp_model.LinearExpr,
        end: cp_model.LinearExpr,
        present: cp_model.IntVar,
        tag: str,
    ) -> None:
        """The rules of a session of a split demand (soft): a break after it (the session plus
        its break overlaps no other session of a split demand), and no other session of the
        same demand within the gap."""
        model, prefs = self.model, self.prefs
        rest = model.new_bool_var(f"break_{tag}")
        model.add_implication(rest, present)
        self._prefer(MISSING_BREAK_COST * (present - rest), MISSING_BREAK_COST)
        self.break_intervals.append(
            self._extended(start, end, prefs.break_minutes, rest, present, f"bk_{tag}")
        )
        apart = model.new_bool_var(f"apart_{tag}")
        model.add_implication(apart, present)
        self._prefer(SAME_ACTIVITY_COST * (present - apart), SAME_ACTIVITY_COST)
        gap = prefs.min_gap_same_activity_minutes
        self.same_demand.setdefault(demand.id, []).append(
            self._extended(start, end, gap, apart, present, f"sd_{tag}")
        )

    def _add_fixed_zones(self) -> None:
        """The break and the gap of the same demand also follow kept sessions (soft)."""
        prefs = self.prefs
        for i, kept in enumerate(self.p.fixed):
            end = self.clock.ceil(kept.end)
            if prefs.break_minutes:
                self.break_intervals.append(
                    self._zone(end, prefs.break_minutes, MISSING_BREAK_COST, f"fb{i}")
                )
            if prefs.min_gap_same_activity_minutes and kept.demand in self.same_demand:
                self.same_demand[kept.demand].append(
                    self._zone(
                        end, prefs.min_gap_same_activity_minutes, SAME_ACTIVITY_COST, f"fs{i}"
                    )
                )

    # -- sessions at enumerated starts ------------------------------------------------------
    def _slot_cost(self, piece: Piece, softs: list[_Soft], start: int, duration: int) -> int:
        tz = self.p.timezone
        cost = sum(condition_cost(soft, start, start + duration) for soft in softs)
        if piece.previous is not None:
            previous = self.clock.floor(piece.previous)
            if start != previous:
                ahead = (piece.previous.astimezone(tz).date() - self.first_day).days
                weight = stability_weight(ahead)
                cost += weight + max(1, weight // 240) * abs(start - previous)
        return cost

    def _candidates(self, index: int, piece: Piece) -> tuple[int, list[int], list[int]]:
        """Duration, candidate starts (grid, or the start of a window the grid misses; windows,
        outside the busy time: the global no-overlap) and their preference costs (kept for the
        greedy hints)."""
        g, demand = self.prefs.granularity_minutes, piece.demand
        duration = piece.minutes
        busy = self._busy()
        low = max(self.clock.ceil(demand.start), self.h_start)
        high = self.clock.floor(demand.end or self.p.horizon.end) - duration
        windows = [(self.clock.ceil(w.start), self.clock.floor(w.end)) for w in demand.allowed]
        # A window that holds no start of the grid offers its own, a whole minute (a time given
        # off the grid), which the validator accepts as the start of a window.
        tight = {
            s
            for (s, e), w in zip(windows, demand.allowed, strict=True)
            if math.ceil(s / g) * g + duration > e and not (w.start.second or w.start.microsecond)
        }
        starts = [
            start
            for start in sorted({*range(math.ceil(low / g) * g, high + 1, g), *tight})
            if low <= start <= high
            and any(s <= start and start + duration <= e for s, e in windows)
            and not any(b < start + duration and start < e for b, e in busy)
        ]
        softs = [self._soft(c) for c in demand.conditions]
        found = (duration, starts, [self._slot_cost(piece, softs, s, duration) for s in starts])
        self.candidates[index] = found
        return found

    def _dominance(self) -> int:
        """The smallest factor of the placement weight such that any two plans leaving a
        different total unplaced differ by more than all the preferences and stability costs
        of the plan together (``bound``): no preference ever leaves something unplaced. Their
        unplaced totals differ by a multiple of ``step`` (the grid of the families, the lengths
        of the sessions at enumerated starts)."""
        step = math.gcd(self.prefs.granularity_minutes, *(a.item.minutes for a in self.activities))
        return self.bound // (UNPLANNED_PER_MINUTE * step) + 1

    def _add_activity(self, index: int, piece: Piece) -> None:
        """A session of fixed length at one of its candidate starts, or absent; that of a split
        demand follows the session rules."""
        model, g = self.model, self.prefs.granularity_minutes
        duration, starts, costs = self._candidates(index, piece)
        low = max(self.clock.ceil(piece.demand.start), self.h_start)
        present = model.new_bool_var(f"a_present_{index}")
        self._place(duration * (1 - present), duration, piece.demand)
        if not starts:
            model.add(present == 0)
            starts, costs = [max(low, 0) // g * g], [0]  # absent: no cost
        position = model.new_int_var(0, len(starts) - 1, f"a_pos_{index}")
        start_var = model.new_int_var(min(starts), max(starts), f"a_start_{index}")
        model.add_element(position, starts, start_var)
        if max(costs) > 0:
            cost = model.new_int_var(0, max(costs), f"a_cost_{index}")
            model.add_element(position, costs, cost)
            paid = model.new_int_var(0, max(costs), f"a_paid_{index}")
            model.add(paid == cost).only_enforce_if(present)
            model.add(paid == 0).only_enforce_if(~present)
            self._prefer(paid, max(costs))
        session = model.new_optional_fixed_size_interval_var(
            start_var, duration, present, f"a_session_{index}"
        )
        self.global_intervals.append(session)
        self.own_intervals.append(session)
        if not piece.demand.block:
            self._session_rules(piece.demand, start_var, start_var + duration, present, f"a{index}")
        days = [self._day_of(s) for s in starts]
        if piece.previous is not None and not piece.demand.training:
            # A training's published start may share its day with another's: its hint comes
            # from the greedy start (``_travel_hints``), which keeps one training a day.
            hint = self.clock.floor(piece.previous)
            if hint in starts:
                model.add_hint(position, starts.index(hint))
                model.add_hint(present, 1)
        self.activities.append(_Activity(piece, present, position, start_var, starts, days))

    def _add_order(self) -> None:
        """The sessions of a demand after the end of those of the demands it follows
        (``Demand.after``), when both are placed; a demand not placed here is ignored."""
        starts: dict[str, list[tuple[cp_model.IntVar, cp_model.LinearExprT]]] = {}
        ends: dict[str, list[tuple[cp_model.IntVar, cp_model.LinearExprT]]] = {}
        for act in self.activities:
            owner = act.item.demand.id
            starts.setdefault(owner, []).append((act.present, act.start))
            ends.setdefault(owner, []).append((act.present, act.start + act.item.minutes))
        for block in self.blocks:
            starts.setdefault(block.demand.id, []).append((block.present, block.start))
            ends.setdefault(block.demand.id, []).append((block.present, block.end))
        for demand in self.p.demands:
            for ref in demand.after:
                for present, start in starts.get(demand.id, []):
                    for placed, end in ends.get(ref, []):
                        self.model.add(start >= end).only_enforce_if([placed, present])

    def _add_training_days(self) -> None:
        """At most one flexible training a local day (demande du 08/12): a day taken by a
        session of one training is closed to the others (the days of the fixed trainings are
        already out of their allowed time, ``engine._demand``)."""
        model = self.model
        taken = self.training_on
        for act in self.activities:
            demand = act.item.demand
            if not demand.training:
                continue
            for day in set(act.days):
                on = taken.setdefault(day, {}).get(demand.id)
                if on is None:
                    on = model.new_bool_var(f"training_{demand.id}_{day}")
                    taken[day][demand.id] = on
                others = [i for i, d in enumerate(act.days) if d != day]
                # Placed on that day: the day is taken by its demand.
                model.add_linear_expression_in_domain(
                    act.index, cp_model.Domain.from_values(others)
                ).only_enforce_if([act.present, ~on])
        for by_demand in taken.values():
            if len(by_demand) > 1:
                model.add_at_most_one(by_demand.values())

    def _families(self) -> dict[tuple[str, int], list[_Block]]:
        """The sessions of each family, by demand and day."""
        families: dict[tuple[str, int], list[_Block]] = {}
        for block in self.blocks:
            families.setdefault((block.demand.id, block.day), []).append(block)
        return families

    def _add_stability(self) -> None:
        """Published sessions of the families: kept, shifted (cost grows with the shift) or
        dropped (full cost), the cost decreasing with the distance in time."""
        model, tz = self.model, self.p.timezone
        families = self._families()
        by_block: dict[int, list[cp_model.IntVar]] = {}
        published = [(d.id, p) for d in self.p.demands if d.id in self.to_plan for p in d.previous]
        for index, (demand, previous) in enumerate(published):
            start = self.clock.floor(previous.start)
            size = self.clock.floor(previous.end) - start
            candidates = families.get((demand, self._day_of(start)), [])
            if not candidates or size <= 0 or start < self.h_start:
                continue  # cannot be kept (work done, day past...): a constant
            weight = stability_weight((previous.start.astimezone(tz).date() - self.first_day).days)
            per_minute = max(1, weight // 240)
            matches: list[cp_model.IntVar] = []
            for k, block in enumerate(candidates):
                match = model.new_bool_var(f"keep_{index}_{k}")
                model.add_implication(match, block.present)
                model.add(block.effective == size).only_enforce_if(match)
                # The same local day: at most 25 hours apart (a change of clock).
                distance = model.new_int_var(0, 25 * 60, f"dist_{index}_{k}")
                model.add_abs_equality(distance, block.start - start)
                shift = model.new_int_var(0, per_minute * 25 * 60, f"shift_{index}_{k}")
                model.add(shift >= per_minute * distance).only_enforce_if(match)
                self.penalties.append(shift)  # bounded with the weight below
                matches.append(match)
                by_block.setdefault(id(block), []).append(match)
            model.add_at_most_one(matches)
            self._prefer(weight * (1 - sum(matches)), weight + per_minute * 25 * 60)
        for matches in by_block.values():
            if len(matches) > 1:
                model.add_at_most_one(matches)

    # -- journeys -----------------------------------------------------------------------------
    def _add_travel(self, net: TravelNetwork) -> None:
        """The open circuit: fixed nodes ``0..n-1`` in order, the end of the horizon ``n`` (no
        journey into or after it, closed back to node 0), the located activities after it,
        each inserted in one gap or absent (self loop)."""
        model = self.model
        nodes = [(self.clock.floor(start), self.clock.ceil(end)) for start, end in net.nodes]
        n = len(nodes)
        closing = model.new_bool_var("closing")
        model.add(closing == 1)
        arcs: list[tuple[int, int, cp_model.LiteralT]] = [(n, 0, closing)]
        for gap in range(n):
            taken = model.new_bool_var(f"gap_{gap}")
            arcs.append((gap, gap + 1, taken))
            self.circuit.append(taken)
            self.ways.append(_Way(gap, gap + 1, taken, [(None, [net.fixed(gap)])]))
            self._fixed_way(taken, f"{gap}_{gap + 1}", net.fixed(gap))
        located = [(i, a) for i, a in enumerate(self.activities) if net.located(i)]
        node_of = {i: n + 1 + j for j, (i, _) in enumerate(located)}
        self.moments = {i: [self._local(s) for s in a.starts] for i, a in located}
        for i, act in located:
            duration = act.item.minutes
            arcs.append((node_of[i], node_of[i], ~act.present))
            for gap in range(n):
                low, high = nodes[gap][0], nodes[gap + 1][1] if gap + 1 < n else 10**9
                inside = [low <= s and s + duration <= high for s in act.starts]
                if not any(inside):
                    continue
                moments = self.moments[i]
                entry = [
                    net.arrive(gap, i, m) if ok else None
                    for m, ok in zip(moments, inside, strict=True)
                ]
                exits = [
                    net.leave(i, m, gap) if ok else None
                    for m, ok in zip(moments, inside, strict=True)
                ]
                if all(p is None for p in entry) or all(p is None for p in exits):
                    continue
                aid = act.item.ref
                into = model.new_bool_var(f"in_{gap}_{i}")
                arcs.append((gap, node_of[i], into))
                self._arc(into, gap, aid, act, entry)
                out = model.new_bool_var(f"out_{i}_{gap}")
                arcs.append((node_of[i], gap + 1, out))
                self._arc(out, aid, gap + 1, act, exits)
        starts = [start for start, _ in nodes]
        chains = {i: [net.chain(i, m) for m in self.moments[i]] for i, _ in located}
        # The latest start and the earliest end of a located activity by day: the rule of the
        # way back is read only where one may follow another the same day (``_backs``).
        for _, act in located:
            for start in act.starts:
                end, day = start + act.item.minutes, self._day_of(start)
                self.latest[day] = max(self.latest.get(day, start), start)
                day = self._day_of(end - 1)
                self.earliest[day] = min(self.earliest.get(day, end), end)
        stops: _Stops = {}  # shared by the links of an activity
        for i, before in located:
            for j, after in located:
                make = None if i == j else self._link(net, (i, before), (j, after), starts, chains)
                if make is None:
                    continue
                lit = model.new_bool_var(f"link_{i}_{j}")
                arcs.append((node_of[i], node_of[j], lit))
                make(lit, stops)
        for stop in stops.values():
            if stop is not None:
                model.add(stop.presence == sum(stop.kinds))
        model.add_circuit(arcs)

    def _link(
        self,
        net: TravelNetwork,
        first: tuple[int, _Activity],
        second: tuple[int, _Activity],
        nodes: list[int],
        chains: dict[int, list[Chain | None]],
    ) -> "functools.partial[None] | None":
        """Activity ``before`` directly followed by ``after`` in one gap, as
        ``engine.leaving`` chains them: directly (D), or through a stop: back to the base when
        the base changes during ``before``, for the night (``Chain.home_tonight``: to a base in
        force before ``after`` begins, ``_later``) or, the same day, by the rule of the way back
        (``_rule``) (H), to a planned location beginning after it that day (S), or nothing when
        the base changes overnight (B), then from the base of ``after``. Only the starts of
        ``after`` in a gap where ``before`` can end are read; the direct way at each of them
        (after ``before`` ends: ``finish``), so that its tables are shared by the activities at
        the same place ending in the same gaps. Returns how the link is taken, given its literal
        and the stops it shares (None: impossible)."""
        (i, before), (j, after) = first, second
        duration = before.item.minutes

        def gap(minute: int) -> int:  # the last fixed node begun by then
            return bisect.bisect_right(nodes, minute)

        mine, theirs = chains[i], chains[j]
        ends = [s + duration for s, c in zip(before.starts, mine, strict=True) if c is not None]
        gaps = {gap(e) for e in ends}
        allowed = [
            c is not None and s >= min(ends, default=10**9) and gap(s) in gaps
            for s, c in zip(after.starts, theirs, strict=True)
        ]
        if not any(allowed):
            return None
        direct = [
            net.link(i, j, moment) if c is not None and gap(s) in gaps else None
            for s, moment, c in zip(after.starts, self.moments[j], theirs, strict=True)
        ]
        known = [c for c in mine if c is not None]
        later = [s for s, ok in zip(after.starts, allowed, strict=True) if ok]
        # Days grow with minutes; an end at midnight is the evening before (``engine.evening``).
        night = self._day_of(later[-1]) > self._day_of(min(ends) - 1)
        segments = {c.end for c in known} | {
            c.start for c, ok in zip(theirs, allowed, strict=True) if c is not None and ok
        }
        rule = None
        if self._day_of(later[0]) <= self._day_of(max(ends) - 1):  # the same day
            rule = self._rule(net, first, second, mine, allowed)
        possible = {
            "home": rule is not None
            or any(c.straddle or (night and c.home_tonight) for c in known),
            "stay": any(c.stay is not None and self.clock.floor(c.stay) < later[-1] for c in known),
            "break": night and len(segments) > 1,
        }
        reachable = any(d for d, ok in zip(direct, allowed, strict=True) if ok)
        if not reachable and not any(possible.values()):
            return None
        later_base = self._later(net, i, before, mine) if night and possible["home"] else None
        return functools.partial(
            self._linked,
            net,
            first,
            second,
            chains,
            direct,
            possible,
            rule,
            reachable,
            known,
            later_base,
        )

    def _rule(
        self,
        net: TravelNetwork,
        first: tuple[int, _Activity],
        second: tuple[int, _Activity],
        mine: list[Chain | None],
        allowed: list[bool],
    ) -> tuple[bool, bool] | None:
        """Whether the rule of the way back may send the user back to a base between
        ``before`` and ``after`` the same day (``engine._back_to``): a base passed before the
        one ``after`` is reached from (a change of base in between), or that one when they can
        stay there at least ``HOME_STAY`` before leaving for ``after``, or are already there
        before it is in force (``_held``). None: never."""
        (i, before), (j, after) = first, second
        own = [
            (b, s)
            for b, c, s in zip(self._backs(net, i, before), mine, before.starts, strict=True)
            if c
        ]
        backs = [b for b, _ in own]
        departs = [d for d, ok in zip(self._departs(net, j, after), allowed, strict=True) if ok]
        periods = [b[0] for b in backs if b is not None]
        arrivals = [b[1] for b in backs if b is not None and b[1] is not None]
        bases = [d[0] for d in departs if d is not None]
        leaves = [d[1] for d in departs if d is not None and d[1] is not None]
        if not periods or not bases:
            return None
        before_base = min(periods) < max(bases)
        fit = any(_held(b, s, before) for b, s in own) or (
            bool(arrivals and leaves) and max(leaves) - min(arrivals) >= HOME_STAY.total_seconds()
        )
        return (before_base, fit) if before_base or fit else None

    def _backs(
        self, net: TravelNetwork, index: int, act: _Activity
    ) -> list[tuple[int, int | None] | None]:
        """``TravelNetwork.returns`` at each start of the activity in seconds (the period of
        that base, the arrival), read only at the starts another activity may follow the same
        day (None: not read, or no way back)."""
        if index not in self.backs:
            values: list[tuple[int, int | None] | None] = []
            for start, moment in zip(act.starts, self.moments[index], strict=True):
                end = start + act.item.minutes
                found = None
                if self.latest.get(self._day_of(end - 1), -1) >= end:
                    found = net.returns(index, moment)
                values.append(
                    None
                    if found is None
                    else (
                        self.clock.seconds(found[0]),
                        None if found[1] is None else self.clock.seconds(found[1]),
                    )
                )
            self.backs[index] = values
        return self.backs[index]

    def _departs(
        self, net: TravelNetwork, index: int, act: _Activity
    ) -> list[tuple[int, int | None] | None]:
        """``TravelNetwork.departs`` at each start of the activity in seconds, read only at the
        starts another activity may precede the same day (None: not read)."""
        if index not in self.departs:
            values: list[tuple[int, int | None] | None] = []
            for start, moment in zip(act.starts, self.moments[index], strict=True):
                earliest = self.earliest.get(self._day_of(start))
                if earliest is None or earliest > start:
                    values.append(None)
                    continue
                period, departure = net.departs(index, moment)
                values.append(
                    (
                        self.clock.seconds(period),
                        None if departure is None else self.clock.seconds(departure),
                    )
                )
            self.departs[index] = values
        return self.departs[index]

    def _later(
        self, net: TravelNetwork, index: int, act: _Activity, chains: list[Chain | None]
    ) -> list[int] | None:
        """For the night: at each start of the activity, in minutes, the change of base from
        which the base the user goes back to after it is in force (``TravelNetwork.returns``),
        when the way back passed the base at its end for a later one; else that start (no
        bound). The way back of ``pause`` is the rule's with no following event, shared by
        every activity that may follow; the chain's stops at the next event and keeps the last
        base before it (``engine.leaving``, issue #21): both are one when the next activity
        begins after that change (``_linked``). None: at no start."""
        if index not in self.later_bases:
            values: list[int] = []
            duration = timedelta(minutes=act.item.minutes)
            for start, moment, c in zip(act.starts, self.moments[index], chains, strict=True):
                found = None if c is None else net.returns(index, moment)
                late = found is not None and utc(found[0]) > utc(moment + duration)
                values.append(self.clock.floor(found[0]) if found is not None and late else start)
            self.later_bases[index] = None if values == act.starts else values
        return self.later_bases[index]

    def _linked(
        self,
        net: TravelNetwork,
        first: tuple[int, _Activity],
        second: tuple[int, _Activity],
        chains: dict[int, list[Chain | None]],
        direct: list[Passage | None],
        possible: dict[str, bool],
        rule: tuple[bool, bool] | None,
        reachable: bool,
        known: list[Chain],
        later_base: list[int] | None,
        lit: cp_model.IntVar,
        stops: _Stops,
    ) -> None:
        """The link of ``_link`` taken when ``lit`` holds (``rule``: ``_rule``; ``later_base``:
        ``_later``)."""
        model = self.model
        (i, before), (j, after) = first, second
        duration = before.item.minutes
        mine, theirs = chains[i], chains[j]
        finish = before.start + duration
        model.add(after.start >= finish).only_enforce_if(lit)
        if len(known) < len(mine):
            linkable = self._feature(
                i, before, "linkable", lambda: [int(c is not None) for c in mine]
            )
            self._when(lit, linkable == 1)
        aid, bid = before.item.ref, after.item.ref
        kinds: list[cp_model.IntVar] = []
        if reachable:
            way = lit if not any(possible.values()) else model.new_bool_var(f"kd_{i}_{j}")
            kinds.append(way)
            self.ways.append(_Way(aid, bid, way, [(after, direct)]))
            self._way(way, f"{aid}_{bid}", after, direct, not_before=finish)
        if not any(possible.values()):
            return
        ours = [known[0] if c is None else c for c in mine]  # never read where None
        yours = [known[0] if c is None else c for c in theirs]

        def table(name: str, values: Callable[[], list[int]]) -> Any:
            return self._feature(i, before, name, values)

        straddle = table("straddle", lambda: [int(c.straddle) for c in ours])
        tonight = table("home_tonight", lambda: [int(c.home_tonight) for c in ours])
        ended = table("ended", lambda: [self._day_of(s + duration - 1) for s in before.starts])
        stay = table(
            "stay", lambda: [10**9 if c.stay is None else self.clock.floor(c.stay) for c in ours]
        )
        segment = table("ends_in", lambda: [c.end for c in ours])
        begun = self._feature(j, after, "day", lambda: after.days)
        arrived = self._feature(j, after, "starts_in", lambda: [c.start for c in yours])
        overnight = model.new_bool_var(f"night_{i}_{j}")
        self._when(overnight, begun >= ended + 1)
        self._when(~overnight, begun <= ended)
        changed = model.new_bool_var(f"changed_{i}_{j}")
        self._when(changed, segment != arrived)
        self._when(~changed, segment == arrived)
        same: cp_model.IntVar | int = 0  # back to a base between them the same day
        back: cp_model.IntVar | int = 0
        if rule is not None:
            back = self._back_rule(first, second, rule)
            same = model.new_bool_var(f"same_{i}_{j}")
            self._when(same, back == 1, overnight == 0, straddle == 0, stay >= after.start)
        # The base changes during ``before``: back to the new base for the night, or the same
        # day by the rule (``engine.leaving``); never directly to ``after``.
        moved = model.new_bool_var(f"moved_{i}_{j}")
        model.add(moved <= straddle)
        model.add(moved <= overnight + back)
        if kinds:  # D: no stop before the next activity
            self._when(kinds[0], straddle == 0, tonight + overnight <= 1)
            self._when(kinds[0], stay >= after.start, changed + overnight <= 1)
            if rule is not None:  # the same day: no base to go back to
                self._when(kinds[0], overnight >= back)
            if any(c.base for c in known):  # its place: the base at its start
                start = table("starts_in", lambda: [c.start for c in ours])
                self._when(kinds[0], start == arrived)
        resume = self._stop(net, (j, after), "resume", chains[j], stops)
        since = None if later_base is None else table("later_base", lambda: later_base)
        for name in ("home", "stay", "break"):
            pause = None if name == "break" else self._stop(net, first, name, chains[i], stops)
            if not possible[name] or resume is None or (name != "break" and pause is None):
                continue
            kind = model.new_bool_var(f"k{name}_{i}_{j}")
            kinds.append(kind)
            resume.kinds.append(kind)
            parts: list[tuple[_Activity | None, list[Passage | None]]] = [(after, resume.passages)]
            if pause is not None:
                pause.kinds.append(kind)
                parts.insert(0, (before, pause.passages))
                model.add(pause.point <= resume.point).only_enforce_if(kind)
            self.ways.append(_Way(aid, bid, kind, parts))
            if name == "home":  # the base changes during it, back for the night or with time
                self._when(kind, 2 * moved + overnight + tonight + 2 * same >= 2)
                if since is not None:  # at night, a base in force before ``after`` begins
                    model.add(after.start > since).only_enforce_if([kind, overnight])
            elif name == "stay":
                self._when(kind, straddle == 0, tonight + overnight <= 1)
                self._when(kind, stay <= after.start - 1)
                model.add(resume.point >= stay).only_enforce_if(kind)
            else:
                self._when(kind, straddle == 0, tonight == 0, overnight == 1, changed == 1)
                self._when(kind, stay >= after.start)
        model.add(sum(kinds) == lit)

    def _back_rule(
        self, first: tuple[int, _Activity], second: tuple[int, _Activity], rule: tuple[bool, bool]
    ) -> cp_model.IntVar:
        """Whether the rule of the way back sends the user back to a base between ``before`` and
        ``after`` the same day (``engine._back_to``, ``rule``: ``_rule``): to a base passed
        before the one ``after`` is reached from, or to that one when they can stay there at
        least ``HOME_STAY`` before leaving for ``after``; directly otherwise."""
        model = self.model
        (i, before), (j, after) = first, second
        passed, fit = rule
        # None (not read, no way back): a period after every base of the same day, a base
        # before every period (not read: no activity before it that day).
        never, ever = 60 * max(before.starts) + _NEVER, 60 * min(after.starts) - _NEVER
        period = self._feature(
            i, before, "back_at", lambda: [never if b is None else b[0] for b in self.backs[i]]
        )
        base = self._feature(
            j, after, "base_at", lambda: [ever if d is None else d[0] for d in self.departs[j]]
        )
        reasons: list[cp_model.IntVar] = []
        if passed:
            earlier = model.new_bool_var(f"passed_{i}_{j}")
            model.add(period < base).only_enforce_if(earlier)
            model.add(period >= base).only_enforce_if(~earlier)
            reasons.append(earlier)
        if fit:
            least = int(HOME_STAY.total_seconds())
            # In seconds, shifted from the start (few shifts: the times of a journey); none
            # arrives a day after any departure of the same day, or leaves a day before.
            home = self._feature(
                i,
                before,
                "home_arrival",
                lambda: [
                    60 * s + _NEVER
                    if b is None or b[1] is None
                    else 60 * s - _NEVER  # held there: they stay, whatever the time (``_held``)
                    if _held(b, s, before)
                    else b[1]
                    for b, s in zip(self.backs[i], before.starts, strict=True)
                ],
                scale=60,
            )
            leaves = self._feature(
                j,
                after,
                "home_departure",
                lambda: [
                    60 * s - _NEVER if d is None or d[1] is None else d[1]
                    for d, s in zip(self.departs[j], after.starts, strict=True)
                ],
                scale=60,
            )
            fits = model.new_bool_var(f"fits_{i}_{j}")
            model.add(leaves - home >= least).only_enforce_if(fits)
            model.add(leaves - home < least).only_enforce_if(~fits)
            here = model.new_bool_var(f"here_{i}_{j}")
            model.add(period == base).only_enforce_if(here)
            model.add(period != base).only_enforce_if(~here)
            stays = model.new_bool_var(f"stays_{i}_{j}")
            model.add_bool_and([here, fits]).only_enforce_if(stays)
            model.add_bool_or([~here, ~fits, stays])
            reasons.append(stays)
        back = model.new_bool_var(f"back_{i}_{j}")
        model.add_max_equality(back, reasons)
        return back

    def _feature(
        self,
        index: int,
        act: _Activity,
        name: str,
        values: Callable[[], list[int]],
        scale: int = 1,
    ) -> Any:
        """``values()`` read at the activity's start, one variable per activity and name
        (``scale``: their unit per minute, ``_table``)."""
        key = (index, name)
        if key not in self.features:
            self.features[key] = self._table(
                act, act.index, act.starts, values(), f"f_{name}_{index}", scale
            )
        return self.features[key]

    def _when(self, lit: cp_model.LiteralT, *conditions: Any) -> None:
        """``conditions`` hold when ``lit`` does (a constant one: ``lit`` false if it fails)."""
        for condition in conditions:
            if isinstance(condition, bool):
                if not condition:
                    self.model.add_bool_or([~lit])
            else:
                self.model.add(condition).only_enforce_if(lit)

    def _stop(
        self,
        net: TravelNetwork,
        activity: tuple[int, _Activity],
        name: str,
        chains: list[Chain | None],
        stops: _Stops,
    ) -> _Stop | None:
        """The way out of the activity to its stop (``home``: the base at its end, ``stay``:
        the planned location beginning after it) or into it from its base (``resume``), shared
        by its links of a kind in ``stops`` (present when one is taken). None: impossible at
        every start."""
        index, act = activity
        key = (index, name)
        if key in stops:
            return stops[key]
        passages: list[Passage | None] = []
        for moment, c in zip(self.moments[index], chains, strict=True):
            if c is None:
                passages.append(None)
            elif name == "resume":
                passages.append(net.resume(index, moment))
            elif name == "home":
                passages.append(net.pause(index, moment, False))
            elif name == "stay" and c.stay is not None:
                passages.append(net.pause(index, moment, True))
            else:
                passages.append(None)
        stop = None
        if any(passages):
            presence = self.model.new_bool_var(f"stop_{name}_{index}")
            point = self._way(
                presence,
                f"{name}_{index}",
                act,
                passages,
                point="departure" if name == "resume" else "arrival",
            )
            assert point is not None  # noqa: S101 - asked for
            stop = _Stop(presence, passages, point, [])
        stops[key] = stop
        return stop

    def _fixed_way(self, choice: cp_model.IntVar, tag: str, passage: Passage) -> None:
        """A fixed gap taken (``choice``) its way: constant journeys, which avoid only what the
        model places (``fixed_travel``)."""
        for k, span in enumerate(passage.spans):
            start, end = self.clock.floor(span.start), self.clock.ceil(span.end)
            if end > start:
                self.fixed_travel.append(
                    self.model.new_optional_fixed_size_interval_var(
                        start, end - start, choice, f"t_{tag}_{k}"
                    )
                )

    def _arc(
        self,
        arc: cp_model.IntVar,
        tail: Step,
        head: Step,
        act: _Activity,
        passages: list[Passage | None],
    ) -> None:
        """``arc`` taken its way: ``passages``, one per start of ``act``."""
        self.ways.append(_Way(tail, head, arc, [(act, passages)]))
        self._way(arc, f"{tail}_{head}", act, passages)

    def _way(
        self,
        choice: cp_model.IntVar,
        tag: str,
        act: _Activity,
        passages: list[Passage | None],
        *,
        point: str | None = None,
        not_before: cp_model.LinearExpr | None = None,
    ) -> cp_model.LinearExpr | int | None:
        """One way of ``act``, taken when ``choice`` holds: its passage at each start (None:
        impossible there) as optional intervals. With ``point``: the ``departure`` of its first
        journey (the activity's start without one) or the ``arrival`` of its last (the
        activity's end without one). ``not_before``: the earliest departure of its first
        journey."""
        model = self.model
        if not any(passages):
            model.add(choice == 0)
            return None
        # Only the starts where the way is possible are encoded: a local position, the start
        # index less the first of them, restricted to them when the way is taken.
        valid = [k for k, p in enumerate(passages) if p is not None]
        low, high = valid[0], valid[-1]
        passages, starts = passages[low : high + 1], act.starts[low : high + 1]
        index = act.index
        if len(valid) < len(act.starts):
            key = (act.index.index, tuple(valid))
            if key not in self.positions:
                domain = cp_model.Domain.from_values([k - low for k in valid])
                self.positions[key] = model.new_int_var_from_domain(domain, f"at_{tag}")
            index = self.positions[key]
            model.add(index == act.index - low).only_enforce_if(choice)
        width = max(len(p.spans) for p in passages if p is not None)
        for k in range(width):
            # A start where the way is impossible, or has no such journey, takes a value the
            # table already has (zero length): fewer values to encode, the same model.
            pieces = [p.spans[k] if p is not None and k < len(p.spans) else None for p in passages]
            known = next(self.clock.floor(x.start) for x in pieces if x is not None)
            begins = [known if x is None else self.clock.floor(x.start) for x in pieces]
            ends = [known if x is None else self.clock.ceil(x.end) for x in pieces]
            moving = [int(e > b) for b, e in zip(begins, ends, strict=True)]
            if not any(moving):
                continue
            begin = self._table(act, index, starts, begins, f"ts_{tag}_{k}")
            finish = self._table(act, index, starts, ends, f"te_{tag}_{k}")
            lengths = [e - b for b, e in zip(begins, ends, strict=True)]
            size = model.new_int_var(min(lengths), max(lengths), f"tz_{tag}_{k}")
            model.add(size == finish - begin).only_enforce_if(choice)
            present = choice
            if not all(moving):
                nonzero = model.new_bool_var(f"nz_{tag}_{k}")
                model.add(size >= 1).only_enforce_if(nonzero)
                model.add(size == 0).only_enforce_if(~nonzero)
                present = model.new_bool_var(f"mv_{tag}_{k}")
                model.add_bool_and([choice, nonzero]).only_enforce_if(present)
                model.add_bool_or([~choice, ~nonzero]).only_enforce_if(~present)
            self.inserted_travel.append(
                model.new_optional_interval_var(begin, size, finish, present, f"t_{tag}_{k}")
            )
            if k == 0 and not_before is not None:
                # Its first journey leaves then at the earliest (none: the activity's start).
                model.add(begin >= not_before).only_enforce_if(present)
        if point is None:
            return None
        duration = act.item.minutes
        values = [
            (start if point == "departure" else start + duration)
            if p is None or not p.spans
            else self.clock.floor(p.spans[0].start)
            if point == "departure"
            else self.clock.ceil(p.spans[-1].end)
            for start, p in zip(starts, passages, strict=True)
        ]
        return self._table(act, index, starts, values, f"t{point[0]}_{tag}")

    def _table(
        self,
        act: _Activity,
        index: cp_model.IntVar,
        starts: list[int],
        values: list[int],
        tag: str,
        scale: int = 1,
    ) -> cp_model.LinearExpr | int:
        """``values[index]``, the activity starting at ``starts[index]``: a constant, its start
        shifted by a constant, its start plus a table of shifts when these take fewer values
        (the times of a journey: fewer values to encode), else a table. ``scale``: the unit of
        ``values`` per minute (60: seconds)."""
        if len(set(values)) == 1:
            return values[0]
        shifts = [v - scale * s for v, s in zip(values, starts, strict=True)]
        if len(set(shifts)) == 1:
            return scale * act.start + shifts[0]
        if len(set(shifts)) >= len(set(values)):
            return self._element(index, values, tag)
        shift = self._element(index, shifts, f"{tag}_shift")
        key = (shift.index, scale)
        if key not in self.shifted:
            # Wide enough for any start: it only binds when the position is the activity's.
            low = scale * min(act.starts) + min(shifts)
            high = scale * max(act.starts) + max(shifts)
            self.shifted[key] = self.model.new_int_var(low, high, tag)
            self.model.add(self.shifted[key] == scale * act.start + shift)
        return self.shifted[key]

    def _element(self, index: cp_model.IntVar, values: list[int], tag: str) -> cp_model.IntVar:
        """``values[index]``: one variable per index and values."""
        key = (index.index, tuple(values))
        if key not in self.tables:
            self.tables[key] = self.model.new_int_var(min(values), max(values), tag)
            self.model.add_element(index, values, self.tables[key])
        return self.tables[key]

    # -- journeys, balanced days, earliest ----------------------------------------------------
    def comfort(self) -> cp_model.LinearExpr:
        """What chooses between plans equal otherwise (decision of the user, 27/12): the fewest
        minutes of journeys, then days that start fuller and lighten gradually. An hour of a day
        costs one more than the hour before it, twice (balance), and each minute waits its
        days (earliest): one more hour on a day weighs as much as two days of waiting. In
        1/24 of a minute-day, so that an hour later in the day counts too (as for a session of
        an hour)."""
        model = self.model
        busy = self._busy()
        gentle: list[cp_model.LinearExprT] = []
        most = 0
        for day, (d0, d1) in enumerate(self.days):
            sessions: list[tuple[cp_model.LinearExprT, int]] = [
                (b.effective, self.prefs.lengths(b.demand)[1]) for b in self.blocks if b.day == day
            ]
            for act in self.activities:
                others = [k for k, d in enumerate(act.days) if d != day]
                if len(others) == len(act.days):
                    continue
                on = model.new_bool_var("")
                model.add_linear_expression_in_domain(
                    act.index, cp_model.Domain.from_values(others)
                ).only_enforce_if([act.present, ~on])
                sessions.append((act.item.minutes * on, act.item.minutes))
            if not sessions:
                continue
            held = sum(max(0, min(e, d1) - max(s, d0)) for s, e in busy)
            load = cp_model.LinearExpr.sum([minutes for minutes, _ in sessions])
            top = held + sum(high for _, high in sessions)
            gentle.append(24 * day * load)
            most += 24 * day * top
            for hour in range(60, min(top, d1 - d0), 60):
                over = model.new_int_var(0, top - hour, "")
                model.add(over >= held + load - hour)
                gentle.append(48 * over)
                most += 48 * (top - hour)
        waits: list[tuple[cp_model.IntVar, cp_model.LinearExprT]] = [
            (b.present, b.start - self.days[b.day][0]) for b in self.blocks
        ]
        for act in self.activities:
            in_day = [m.hour * 60 + m.minute for m in map(self._local, act.starts)]
            waits.append((act.present, self._element(act.index, in_day, "")))
        for present, minutes in waits:
            wait = model.new_int_var(0, 25 * 60, "")
            model.add(wait >= minutes).only_enforce_if(present)
            gentle.append(wait)
            most += 25 * 60
        hurried = self._hurried()
        gentle += [24 * 60 * literal for literal in hurried]
        most += 24 * 60 * len(hurried)
        return (most + 1) * self._journeys() + cp_model.LinearExpr.sum(gentle)

    def _hurried(self) -> list[cp_model.IntVar]:
        """What would begin, or be left for, while the user still reads the preview, which it
        would make out of date before the agreement (``requests._out_of_date``): one literal
        each, avoided like an hour put off by a day, never more than the other goals."""
        model = self.model
        soon = self.h_start + int(PLAN_PROPOSAL_VALIDITY.total_seconds() // 60)
        found: list[cp_model.IntVar] = []
        for block in self.blocks:
            if self.days[block.day][0] <= soon:
                hurried = model.new_bool_var("")
                model.add(block.start > soon).only_enforce_if([block.present, ~hurried])
                found.append(hurried)
        begins: list[tuple[cp_model.IntVar, _Activity, list[int]]] = [
            (act.present, act, act.starts) for act in self.activities
        ]
        for way in self.ways:
            for owner, passages in way.parts:
                if owner is not None:
                    leaves = [
                        self.clock.floor(p.spans[0].start) if p is not None and p.spans else 10**9
                        for p in passages
                    ]
                    begins.append((way.choice, owner, leaves))
        for taken, act, minutes in begins:
            calm = [k for k, minute in enumerate(minutes) if minute > soon]
            if len(calm) < len(minutes):
                hurried = model.new_bool_var("")
                model.add_linear_expression_in_domain(
                    act.index, cp_model.Domain.from_values(calm)
                ).only_enforce_if([taken, ~hurried])
                found.append(hurried)
        return found

    def _journeys(self) -> cp_model.LinearExpr:
        """The minutes of journeys of the circuit."""

        def minutes(passage: Passage | None) -> int:
            spans = () if passage is None else passage.spans
            return sum(self.clock.ceil(s.end) - self.clock.floor(s.start) for s in spans)

        total: list[cp_model.LinearExprT] = []
        for way in self.ways:
            for act, passages in way.parts:
                lengths = [minutes(p) for p in passages]
                if act is None or len(set(lengths)) == 1:
                    total.append(lengths[0] * way.choice)
                    continue
                paid = self.model.new_int_var(0, max(lengths), "")
                self.model.add(paid >= self._element(act.index, lengths, "")).only_enforce_if(
                    way.choice
                )
                total.append(paid)
        return cp_model.LinearExpr.sum(total)

    # -- warm start ---------------------------------------------------------------------------
    def warm_start(self, *, regular: bool = True) -> None:
        """Greedy hints: the located sessions first (``_travel_hints``), the families around
        them and the journeys; then each variable keeps its first hint. Not ``regular``: a
        demand takes all the time of a day it needs, breaks included, before those due later
        (a deadline comes before a break, the next goal puts back those it can)."""
        self.model.clear_hints()  # type: ignore[no-untyped-call]
        self._warm_study(_merge(self._travel_hints(self.travel)), regular)
        proto = self.model.proto.solution_hint
        first: dict[int, int] = {}
        for var, value in zip(proto.vars, proto.values, strict=True):
            first.setdefault(var, value)
        self.model.clear_hints()  # type: ignore[no-untyped-call]
        for var, value in first.items():
            self.model.add_hint(self.model.get_int_var_from_proto_index(var), value)

    def _travel_hints(self, net: TravelNetwork) -> list[Span]:
        """Each located activity inserted in a gap at its cheapest feasible start (its published
        start first), most constrained first: alone, or among those already inserted there
        when ways link them in the order of their starts, so that a published plan with several
        activities between two commitments is found again whole (#65); the other gaps kept as
        they are. Returns the time this takes (activities and journeys)."""
        model = self.model
        by_arc: dict[tuple[Step, Step], list[_Way]] = {}
        for way in self.ways:
            by_arc.setdefault((way.tail, way.head), []).append(way)
        n = len(self.circuit)

        def spans(passage: Passage) -> list[Span]:
            return [(self.clock.floor(w.start), self.clock.ceil(w.end)) for w in passage.spans]

        default = {
            gap: spans(ways[0].at(0) or Passage())
            for gap in range(n)
            if (ways := by_arc.get((gap, gap + 1)))
        }

        def route(
            gap: int, chain: list[tuple[_Activity, int]]
        ) -> tuple[list[_Way], list[Span]] | None:
            """The ways along ``chain`` (activities and their starts, in time order) inserted in
            ``gap``, and the time they take with it; None: no way, or they overlap."""
            at = {id(act): k for act, k in chain}
            steps: list[Step] = [gap, *(act.item.ref for act, _ in chain), gap + 1]
            ways: list[_Way] = []
            taken = [(act.starts[k], act.starts[k] + act.item.minutes) for act, k in chain]
            days = [gap, *(act.days[k] for act, k in chain), gap]
            for arc, nights in zip(
                itertools.pairwise(steps), itertools.pairwise(days), strict=True
            ):
                # Between two activities of different days the user goes back to the base for
                # the night: the ways with a stop there first (the model forbids the direct one).
                between = isinstance(arc[0], str) and isinstance(arc[1], str)
                found = by_arc.get(arc, [])
                if between and nights[0] != nights[1]:
                    found = sorted(found, key=lambda w: -len(w.parts))
                for way in found:
                    parts = [p[0 if a is None else at[id(a)]] for a, p in way.parts]
                    if all(part is not None for part in parts):
                        ways.append(way)
                        taken += [s for part in parts if part is not None for s in spans(part)]
                        break
                else:
                    return None
            taken = sorted(span for span in taken if span[1] > span[0])
            if any(a[1] > b[0] for a, b in itertools.pairwise(taken)):
                return None
            return ways, taken

        busy: list[Span] = list(self._busy())
        chains: dict[int, list[tuple[_Activity, int]]] = {}
        routes: dict[int, tuple[list[_Way], list[Span]]] = {}
        trained: dict[int, str] = {}
        """The days taken by a training, with its demand (one training a day)."""
        located = [(i, a) for i, a in enumerate(self.activities) if net.located(i)]
        for index, act in sorted(located, key=lambda ia: len(ia[1].starts)):
            (_, _, costs) = self.candidates[index]
            demand = act.item.demand
            previous = None if act.item.previous is None else self.clock.floor(act.item.previous)
            order = sorted(
                (
                    k
                    for k in range(len(act.starts))
                    if not demand.training or trained.get(act.days[k], demand.id) == demand.id
                ),
                key=lambda k: (act.starts[k] != previous, costs[k] if k < len(costs) else 0),
            )
            # Its first start and gap with ways through the gap there, when the time they take
            # overlaps nothing held and no other gap.
            for k, gap in itertools.product(order, range(n)):
                chain = sorted(
                    [*chains.get(gap, []), (act, k)], key=lambda member: member[0].starts[member[1]]
                )
                found = route(gap, chain)
                if found is None:
                    continue
                others = busy + [
                    s
                    for g in range(n)
                    if g != gap
                    for s in (routes[g][1] if g in routes else default.get(g, []))
                ]
                if not any(s < oe and os < e for s, e in found[1] for os, oe in others):
                    break
            else:
                model.add_hint(act.present, 0)
                continue
            chains[gap], routes[gap] = chain, found
            if demand.training:
                trained[act.days[k]] = demand.id
        held = list(busy)
        for gap in range(n):
            if gap not in chains:
                model.add_hint(self.circuit[gap], 1)
                held += default.get(gap, [])
                continue
            model.add_hint(self.circuit[gap], 0)
            for member, k in chains[gap]:
                model.add_hint(member.present, 1)
                model.add_hint(member.index, k)
            for way in routes[gap][0]:
                model.add_hint(way.choice, 1)
            held += routes[gap][1]
        for day, by_demand in self.training_on.items():
            for owner, on in by_demand.items():
                model.add_hint(on, trained.get(day) == owner)
        return held

    def _cheap(self, demand: Demand, free: list[Span]) -> list[Span]:
        """The time of ``free`` where none of its soft conditions costs (inside every wanted
        one on the days it concerns, outside every avoided one): where the greedy places new
        sessions."""
        everything = [(-(10**9), 10**9)]
        for soft in (self._soft(c) for c in demand.conditions):
            if soft.wanted:
                others = [] if soft.days is None else _subtract(everything, soft.days)
                outside = _subtract(everything, _merge(soft.spans + others))
            else:
                outside = soft.spans
            free = _subtract(free, outside)
        return free

    def _warm_study(self, taken: list[Span], regular: bool) -> None:
        """Greedy hints of the families: the published sessions they can keep
        (``_published_hints``), then day by day, earliest deadlines first, regular daily
        shares, sessions as ``split`` cuts the rest; new sessions where no soft condition of
        the demand costs (``_cheap``), else (no such time: disjoint wanted conditions) in its
        free time; never in ``taken`` (the located sessions and their journeys)."""
        g = self.prefs.granularity_minutes
        gap = self.prefs.break_minutes if regular else 0
        families = self._families()
        demands = [d for d in self.p.demands if d.id in self.free]
        free = {d.id: _subtract(self.free[d.id], taken) for d in demands}
        remaining = dict(self.to_plan)
        placed: list[Span] = []
        slots = self._published_hints(families, demands, free, remaining, placed)
        days = Counter(demand for demand, _ in families)
        cheap = {d.id: self._cheap(d, free[d.id]) or free[d.id] for d in demands}
        order = sorted(demands, key=lambda d: utc(d.end or datetime.max.replace(tzinfo=UTC)))
        for day, (d_start, d_end) in enumerate(self.days):
            for demand in (d for d in order if (d.id, day) in families):
                low, high = self.prefs.lengths(demand)
                share = max(math.ceil(self.to_plan[demand.id] / days[demand.id] / g) * g, high)
                mine = slots.setdefault((demand.id, day), [])
                spans = _subtract(cheap[demand.id], [(-(10**9), d_start), (d_end, 10**9)])
                while (
                    len(mine) < len(families[demand.id, day])
                    and remaining[demand.id] > 0
                    and (not regular or sum(length for _, length in mine) < share)
                ):
                    length = next(iter(split(remaining[demand.id], low, high, g)), 0)
                    spot = _first_fit(spans, placed, length, g) if length else None
                    while spot is None and not regular and length - g >= low:
                        length -= g
                        spot = _first_fit(spans, placed, length, g)
                    if spot is None:
                        break
                    mine.append((spot, length))
                    placed.append((spot, spot + length + gap))
                    remaining[demand.id] -= length
        chosen = {
            id(block): (spot // g, length // g)
            for key, family in families.items()
            for block, (spot, length) in zip(family, sorted(slots.get(key, [])), strict=False)
        }
        for block in self.blocks:
            hint = chosen.get(id(block))
            self.model.add_hint(block.present, 1 if hint else 0)
            if hint:
                self.model.add_hint(block.slot, hint[0])
                self.model.add_hint(block.size, hint[1])
            for hinter in self.hinters.get(id(block), []):
                hinter(None if hint is None else (hint[0] * g, (hint[0] + hint[1]) * g))

    def _published_hints(
        self,
        families: dict[tuple[str, int], list[_Block]],
        demands: list[Demand],
        free: dict[str, list[Span]],
        remaining: dict[str, int],
        placed: list[Span],
    ) -> dict[tuple[str, int], list[Span]]:
        """The published sessions the families keep as they are, in time order (by demand and
        day: start, length): on the grid, of an allowed length, inside the free time of their
        demand (its window) and their day, overlapping no session kept before (its break is a
        preference: a published plan may have none, and is kept whole, #65), while the work and
        the sessions of the family last. ``remaining`` and ``placed`` (each with its break, for
        the new sessions) follow."""
        g, prefs = self.prefs.granularity_minutes, self.prefs
        kept: dict[tuple[str, int], list[Span]] = {}
        published = sorted(
            ((d, p) for d in demands for p in d.previous), key=lambda i: utc(i[1].start)
        )
        for demand, previous in published:
            start, end = self.clock.ceil(previous.start), self.clock.floor(previous.end)
            length, day = end - start, self._day_of(start)
            low, high = prefs.lengths(demand)
            hints = kept.setdefault((demand.id, day), [])
            if (
                not low <= length <= high
                or start % g
                or length % g
                or len(hints) >= len(families.get((demand.id, day), []))
                or remaining[demand.id] < length
                or end > self.days[day][1]
                or not any(s <= start and end <= e for s, e in free[demand.id])
                or any(start < e - prefs.break_minutes and s < end for s, e in placed)
            ):
                continue
            hints.append((start, length))
            placed.append((start, end + prefs.break_minutes))
            remaining[demand.id] -= length
        return kept


def _first_fit(free: list[Span], placed: list[Span], length: int, g: int) -> int | None:
    for start, end in _subtract(free, _merge(placed)):
        candidate = math.ceil(start / g) * g
        if candidate + length <= end:
            return candidate
    return None


def objective_lower_bound(needs: list[tuple[int, int, int]]) -> int:
    """Cost no plan can avoid (every other term is >= 0): work of a family (minutes to place,
    shortest and longest session) that is not a multiple of its longest (preferred) session
    needs a shorter one, two when the rest is shorter than one session (one of the longest
    gives way), or leaves work unplanned (dearer). A rest shorter than half the longest is
    brief when alone: with a longest one to give way, the cheaper of the two."""

    def unavoidable(need: int, low: int, high: int) -> int:
        rest = need % high
        if not rest:
            return 0
        if rest < low:
            return 2 * SHORT_BLOCK_COST
        alone = SHORT_BLOCK_COST + (BRIEF_SESSION_COST if 2 * rest < high else 0)
        return min(alone, 2 * SHORT_BLOCK_COST) if need > high else alone

    return sum(unavoidable(*need) for need in needs)


class _Stopper(cp_model.CpSolverSolutionCallback):
    """Stops a search that has a solution: at a value no solution can beat (``bound``), after
    ``share`` seconds while ``missing`` is not 0, or ``patience`` seconds after the last better
    solution (None: never). Without a solution by then it lasts its whole time limit: a model
    that slow to answer leaves the next goals no time to do so."""

    def __init__(
        self,
        solver: cp_model.CpSolver,
        bound: int,
        share: float,
        missing: cp_model.LinearExprT,
        patience: float | None,
    ) -> None:
        super().__init__()
        self.solver, self.bound, self.missing, self.patience = solver, bound, missing, patience
        self.reached = self.found = False
        self.until = perf_counter() + share
        self.timer: threading.Timer | None = None

    def cancel(self) -> None:
        if self.timer is not None:
            self.timer.cancel()

    def on_solution_callback(self) -> None:
        self.cancel()
        self.reached = self.objective_value <= self.bound
        if self.reached:
            self.stop_search()
            return
        left = self.until - perf_counter()
        if left <= 0 and not self.found:
            self.until = left = inf
        self.found = True
        wait = max(0.0, left) if self.value(self.missing) else inf
        if self.patience is not None:
            wait = min(wait, self.patience)
        if wait < inf:
            self.timer = threading.Timer(wait, self.solver.stop_search)
            self.timer.daemon = True
            self.timer.start()


class _Search:
    """Goals minimised one after the other in one model within one time limit, each from the
    solution of the one before; what a goal reached is kept for the next ones (``keep``)."""

    def __init__(self, model: cp_model.CpModel, until: float, workers: int) -> None:
        self.model, self.until, self.workers = model, until, workers
        self.best: cp_model.CpSolver | None = None
        """The last solution found."""

    def minimize(
        self,
        goal: cp_model.LinearExprT,
        lowest: int = 0,
        *,
        missing: cp_model.LinearExprT = 0,
        patience: float | None = None,
    ) -> tuple[str, float | None]:
        """``goal`` as low as the time left allows, or ``GOAL_SHARE`` of it while the solution
        has something ``missing``, for the next goals to serve; ``lowest``: a value no solution
        can beat. The status and the best proven bound."""
        model, solver = self.model, cp_model.CpSolver()
        left = max(0.0, self.until - perf_counter())
        stopper = _Stopper(solver, lowest, GOAL_SHARE * left, missing, patience)
        solver.parameters.max_time_in_seconds = left
        solver.parameters.num_workers = self.workers
        # Measured on the circuit's element constraints: probing them took 4 s of a 5-s budget on
        # a 4-day week; on two weeks with 18 activities, each presolve round about 6 s, one round
        # finding a first solution 10 s earlier and a better plan.
        solver.parameters.cp_model_probing_level = 0
        solver.parameters.max_presolve_iterations = 1
        model.minimize(goal)
        try:
            status = solver.solve(model, stopper)
        finally:
            stopper.cancel()
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return solver.status_name(status), None
        self.start_from(solver)
        if stopper.reached and status == cp_model.FEASIBLE:
            return "OPTIMAL_BY_BOUND", max(solver.best_objective_bound, lowest)
        return solver.status_name(status), solver.best_objective_bound

    def start_from(self, solver: cp_model.CpSolver) -> None:
        self.best = solver
        self.model.clear_hints()  # type: ignore[no-untyped-call]
        for index, value in enumerate(solver.response_proto.solution):
            self.model.add_hint(self.model.get_int_var_from_proto_index(index), value)

    def value(self, goal: cp_model.LinearExprT) -> int:
        """``goal`` in the last solution (its variables were in the model then)."""
        return 0 if self.best is None else round(self.best.value(goal))

    def keep(self, goal: cp_model.LinearExpr) -> None:
        self.model.add(goal <= self.value(goal))


def _nearest_first(builder: _Builder, search: _Search) -> tuple[bool, bool]:
    """What is missing goes to the latest deadlines: as many deadlines at a time as weights
    exact in floating point can put in strict order, what the later ones miss together last;
    those before the first one missing something are settled. A search that does better for none
    leaves the plan it started from (a published one stays). Whether the deadlines are served
    better than before, and whether they are proven to be at their best."""
    pending = builder.shortfalls()
    better, proven = False, True
    while True:
        while pending and not search.value(pending[0][0]):
            search.keep(pending.pop(0)[0])
        if len(pending) < 2:  # nothing later to take from: the first goal's own matter
            break
        size, later = 1, sum(most for _, most in pending[1:])
        weights = [later + 1]
        while size < len(pending) - 1 and weights[0] * (pending[size][1] + 1) < 2**40:
            weights = [w * (pending[size][1] + 1) for w in weights] + [later + 1]
            size += 1
        group = [missing for missing, _ in pending[:size]]
        rest = cp_model.LinearExpr.sum([missing for missing, _ in pending[size:]])
        goal = cp_model.LinearExpr.weighted_sum(group, weights) + rest
        before, start = search.value(goal), search.best
        if not better:
            builder.warm_start(regular=False)
        status, _ = search.minimize(goal, missing=goal, patience=GOAL_PATIENCE_SECONDS)
        proven = proven and status in _PROVEN
        if search.value(goal) < before:
            better = True
        elif start is not None:
            search.start_from(start)
        for missing in group:
            search.keep(missing)
        pending = pending[size:]
    return better, proven


_PROVEN = ("OPTIMAL", "OPTIMAL_BY_BOUND")


def solve(
    problem: PlanningProblem,
    *,
    time_limit_seconds: float,
    workers: int = 8,
    started: float | None = None,
) -> PlanResult:
    """Plan the sessions of every demand together, in one model (``_Search``): placing, the
    preferences and stability, from the published plan; when work is missing, the nearest
    deadline first; then the fewest journeys and gently lighter days (``_Builder.comfort``).
    ``objective``: the first goal in the plan found, ``bound``: its best proven bound, status
    optimal when the deadlines are too. ``started``: the ``time.perf_counter`` the time limit
    counts from (building the model included)."""
    builder = _Builder(problem)
    builder.build()
    builder.warm_start()
    prefs = problem.preferences
    families = [d for d in problem.demands if d.id in builder.to_plan]
    lowest = objective_lower_bound([(builder.to_plan[d.id], *prefs.lengths(d)) for d in families])
    before = perf_counter()
    prepared = None if started is None else before - started
    search = _Search(builder.model, (started or before) + time_limit_seconds, workers)
    missing = cp_model.LinearExpr.sum(builder.placing)
    status_name, bound = search.minimize(builder.objective, lowest, missing=missing)
    if search.best is not None:
        if search.value(missing):
            better, proven = _nearest_first(builder, search)
            if better or status_name not in _PROVEN:
                status_name, again = search.minimize(builder.objective, lowest)
                bound = bound if again is None else again
            if not proven or status_name not in _PROVEN:
                status_name = "FEASIBLE"
        search.keep(builder.objective)
        search.minimize(builder.comfort(), patience=GOAL_PATIENCE_SECONDS)
    spent = perf_counter() - before
    solver = search.best
    if solver is None:
        return PlanResult(
            status=PlanStatus.NO_SOLUTION,
            sessions=list(problem.fixed),
            unplanned_minutes={d.id: m for d in problem.demands if (m := prefs.to_plan(d))},
            solver_status=status_name,
            prepared_seconds=prepared,
            solver_seconds=spent,
        )
    clock = builder.clock
    planned = [
        Session(
            b.demand.id,
            b.demand.title,
            clock.to_datetime(solver.value(b.start)),
            clock.to_datetime(solver.value(b.end)),
        )
        for b in builder.blocks
        if solver.boolean_value(b.present)
    ]
    for act in builder.activities:
        if solver.boolean_value(act.present):
            piece = act.item
            begins = clock.to_datetime(solver.value(act.start))
            planned.append(
                Session(
                    piece.demand.id,
                    piece.demand.title,
                    begins,
                    begins + piece.duration,
                    ref=piece.ref,
                )
            )
    placed = {s.demand for s in planned}
    unplaced = [d.id for d in problem.demands if d.block and d.id not in placed]
    sessions = sorted([*problem.fixed, *planned], key=lambda s: utc(s.start))
    found = effort(problem.demands, sessions, problem.fixed)
    unplanned = {d: e.unplanned_minutes for d, e in found.items() if e.unplanned_minutes}
    lows = {d.id: d.low for d in problem.demands}
    misses = [  # a rest shorter than one session is not planned: no miss
        d
        for d, e in found.items()
        if e.before_deadline_minutes is not None
        and e.remaining_minutes - e.before_deadline_minutes >= lows[d]
    ]
    return PlanResult(
        status=PlanStatus.PARTIAL if unplanned or unplaced or misses else PlanStatus.COMPLETE,
        sessions=sessions,
        unplaced=unplaced,
        unplanned_minutes=unplanned,
        deadline_misses=misses,
        solver_status=status_name,
        objective=search.value(builder.objective),
        bound=bound,
        effort=found,
        prepared_seconds=prepared,
        solver_seconds=spent,
        passages=_route(builder, solver),
    )


def _route(builder: _Builder, solver: cp_model.CpSolver) -> list[tuple[Step, Step, Passage]]:
    """The arcs of the circuit taken, from node 0 to the end of the horizon."""
    taken: dict[Step, tuple[Step, Passage]] = {}
    for way in builder.ways:
        if solver.boolean_value(way.choice) and (passage := way.passage(solver)) is not None:
            taken[way.tail] = (way.head, passage)
    route: list[tuple[Step, Step, Passage]] = []
    step: Step = 0
    while step in taken:
        head, passage = taken.pop(step)
        route.append((step, head, passage))
        step = head
    return route


__all__ = ["objective_lower_bound", "solve"]
