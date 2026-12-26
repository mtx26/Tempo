"""Input and output types of the single deterministic planner: every activity to place is ONE
form of demand (``Demand``), its sessions in ONE CP-SAT model (no category is solved before
another).

All datetimes are timezone-aware; time primitives (``utc``, ``Interval``) live in
``tempo.timeutil``.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from tempo.const import BREAK_MINUTES, GRID_MINUTES, SAME_ACTIVITY_GAP_MINUTES
from tempo.timeutil import Interval, utc
from tempo.transport.travel import TravelBlock


@dataclass(frozen=True, slots=True)
class SoftCondition:
    """A soft condition on the sessions it concerns (ARCHITECTURE.md §8, ``solver``): wanted, a
    session inside one of ``spans`` is free, else it pays ``weight`` plus
    ``CONDITION_PER_MINUTE`` per minute away from the nearest span (counted across days);
    avoided, a session overlapping ``spans`` pays ``weight`` plus ``CONDITION_PER_MINUTE`` per
    minute of overlap. ``days``: a dated condition concerns only the sessions starting on these
    days; None: every session of its scope."""

    weight: int
    wanted: bool
    spans: tuple[Interval, ...]
    days: tuple[Interval, ...] | None = None


@dataclass(frozen=True, slots=True)
class Demand:
    """The work of one activity to place (ARCHITECTURE.md §8): ``minutes`` in sessions of
    ``low`` to ``high`` minutes (one block: ``low == high == minutes``), from ``start`` until
    ``end`` (its deadline; None: none, the horizon), inside ``allowed`` (its window less what
    its strict conditions forbid), with its soft conditions, never before the end of the
    activities of
    ``after`` (the order). ``previous``: its sessions in the published plan (stability).
    ``located``: it has journeys, its sessions are placed at enumerated starts (``pieces``);
    otherwise a split demand is placed in daily families of sessions of variable length. No
    minutes: all its work is in its kept sessions (its deadline still judged)."""

    id: str
    title: str
    minutes: int
    low: int
    high: int
    start: datetime
    end: datetime | None = None
    allowed: tuple[Interval, ...] = field(kw_only=True)
    conditions: tuple[SoftCondition, ...] = ()
    after: tuple[str, ...] = ()
    previous: tuple[Interval, ...] = ()
    located: bool = False
    work: bool = False
    """Its work is logged (study, a task): with a deadline, it passes first (``due``)."""
    training: bool = False
    """A flexible training: never on the local day of another (``solver._add_training_days``)."""

    def __post_init__(self) -> None:
        if self.minutes < 0 or not 0 < self.low <= self.high:
            raise ValueError("a demand needs minutes and positive session bounds")
        if self.end is not None and utc(self.end) <= utc(self.start):
            raise ValueError("a demand window must not be empty")

    @property
    def block(self) -> bool:
        """One block of all its minutes (not split)."""
        return self.low == self.high == self.minutes

    @property
    def due(self) -> bool:
        """Work with a deadline: left unplaced, it weighs ``UNPLANNED_DUE_PER_MINUTE``."""
        return self.work and self.end is not None


@dataclass(frozen=True, slots=True)
class Session:
    """A session of a demand in the plan: placed by the solver, or kept as it is (``held``:
    under way). ``ref``: the event it is (``Piece.ref``) or, kept, its
    stored row (``block:<id>``); None for a session of a family."""

    demand: str
    title: str
    start: datetime
    end: datetime
    held: bool = False
    ref: str | None = None

    def __post_init__(self) -> None:
        if utc(self.end) <= utc(self.start):
            raise ValueError("session end must be after start")

    @property
    def interval(self) -> Interval:
        return Interval(self.start, self.end)

    @property
    def duration(self) -> timedelta:
        return utc(self.end) - utc(self.start)

    @property
    def minutes(self) -> int:
        return int(self.duration.total_seconds() // 60)


@dataclass(frozen=True, slots=True)
class Preferences:
    """The general values of the sessions (setting ``session_preferences``): the grid, the
    break preferred after each session of a split demand and the gap preferred between two
    sessions of the same demand (soft, never stronger than placing the work)."""

    granularity_minutes: int = GRID_MINUTES
    break_minutes: int = BREAK_MINUTES
    min_gap_same_activity_minutes: int = SAME_ACTIVITY_GAP_MINUTES

    def __post_init__(self) -> None:
        # Upper bounds keep the CP-SAT model small (model building is not time-limited).
        if self.granularity_minutes not in (5, 10, 15, 30):
            raise ValueError("granularity must be 5, 10, 15 or 30 minutes")
        if not 0 <= self.min_gap_same_activity_minutes <= 240:
            raise ValueError("same-activity gap must be between 0 and 240 minutes")
        if not 0 <= self.break_minutes <= 60:
            raise ValueError("break must be between 0 and 60 minutes")

    def lengths(self, demand: Demand) -> tuple[int, int]:
        """The shortest and longest session of a split demand on the grid (its bounds rounded
        inwards, at least one step)."""
        g = self.granularity_minutes
        high = max(g, demand.high // g * g)
        return min(high, -(-demand.low // g) * g), high

    def to_plan(self, demand: Demand) -> int:
        """The most to plan for a demand: a block, its minutes; split, rounded up to the grid,
        nothing when shorter than one session (such a rest is not planned and never
        reported)."""
        if demand.block:
            return demand.minutes
        if demand.minutes < demand.low:
            return 0
        g = self.granularity_minutes
        return -(-demand.minutes // g) * g


SESSION_PREFERENCE_KEYS = frozenset(Preferences.__dataclass_fields__)
"""Stored ``session_preferences`` keys still meaningful (removed keys are ignored on load)."""


def enough(low: int, high: int, step: int) -> int:
    """The shortest session of ``low`` to ``high`` minutes that is not brief, on the grid
    ``step``: half the longest, at least the shortest. A brief session is avoided, never
    forbidden (``const.BRIEF_SESSION_COST``, issue #47)."""
    return max(low, -(-high // (2 * step)) * step)


def split(minutes: int, low: int, high: int, step: int) -> list[int]:
    """Sessions of ``low`` to ``high`` minutes for ``minutes`` of work, on the grid ``step``: the
    longest first, as few as possible; a rest shorter than ``low`` that no session can absorb
    is left out (never planned). A brief rest (``enough``) takes from the sessions before it,
    as far as they stay long enough. The one rule of splitting (pre-split located demands,
    greedy start)."""
    if minutes < low:
        return []
    count = -(-minutes // high)
    if count * low > minutes:
        count -= 1  # the last one would be too short: left out
        return [high] * count
    lengths = [high] * (count - 1) + [minutes - high * (count - 1)]
    floor = enough(low, high, step)
    missing = floor - lengths[-1]
    for index in range(count - 2, -1, -1):
        if missing <= 0:
            break
        taken = min(missing, lengths[index] - floor)
        lengths[index] -= taken
        lengths[-1] += taken
        missing -= taken
    return lengths


@dataclass(frozen=True, slots=True)
class Piece:
    """A session placed at an enumerated start, of fixed length: a demand of one block, or one
    of the sessions ``split`` gives a located split demand. ``previous``: its start in the
    published plan."""

    demand: Demand
    minutes: int
    index: int
    previous: datetime | None = None

    @property
    def ref(self) -> str:
        """The event it is: ``activity:<id>``, its rank after it for the following ones."""
        base = f"activity:{self.demand.id}"
        return base if self.index == 0 else f"{base}/{self.index}"

    @property
    def duration(self) -> timedelta:
        return timedelta(minutes=self.minutes)


def pieces(demands: Sequence[Demand], prefs: Preferences) -> list[Piece]:
    """The sessions placed at enumerated starts, in order (the solver's activities and the
    circuit's located items): each demand of one block, and the ``split`` sessions of each
    located split demand, a published session of the same length giving its previous start."""
    found: list[Piece] = []
    for demand in demands:
        if demand.block:
            previous = demand.previous[0].start if demand.previous else None
            found.append(Piece(demand, demand.minutes, 0, previous))
        elif demand.located:
            low, high = prefs.lengths(demand)
            published = sorted(demand.previous, key=lambda i: utc(i.start))
            cut = split(prefs.to_plan(demand), low, high, prefs.granularity_minutes)
            for index, length in enumerate(cut):
                same = next(
                    (
                        p
                        for p in published
                        if int((p.end - p.start).total_seconds() // 60) == length
                    ),
                    None,
                )
                if same is not None:
                    published.remove(same)
                found.append(Piece(demand, length, index, None if same is None else same.start))
    return found


@dataclass(frozen=True, slots=True)
class Passage:
    """The way along an arc of the open circuit of located items: the journeys taken one after
    the other (``spans``: the user travels, nothing else may overlap). No span: no journey (same
    place, or a break in the chain). ``blocks``: the journeys themselves, as published
    (``spans`` are their times)."""

    spans: tuple[Interval, ...] = ()
    blocks: tuple[TravelBlock, ...] = ()

    @classmethod
    def of(cls, blocks: Sequence[TravelBlock]) -> "Passage":
        spans = tuple(Interval(b.start, b.end) for b in blocks if utc(b.end) > utc(b.start))
        return cls(spans, tuple(blocks))

    def __add__(self, other: "Passage") -> "Passage":
        return Passage(self.spans + other.spans, self.blocks + other.blocks)


@dataclass(frozen=True, slots=True)
class Chain:
    """Where an activity at one start sits among the declared bases, what decides how the
    chain goes on after it (``engine.leaving``): the segments (between two changes of base) of
    its start and of its end, whether its base changes during it (``straddle``), whether the
    user goes back to the base after it when it is the evening's last activity
    (``engine.home_tonight``), and the first planned location beginning after it on the
    evening of its end (``engine.evening``)."""

    start: int
    end: int
    straddle: bool
    home_tonight: bool
    stay: datetime | None
    base: bool = False
    """Its place is the base in force at its start (a training at the residence)."""


type Step = int | str
"""A node of the circuit: a fixed node by its index, an inserted activity by its id."""


class TravelNetwork(Protocol):
    """The journeys of the plan inside the model (ARCHITECTURE.md §8): an open circuit through
    the fixed located nodes in chronological order (``nodes[0]``: where the user is when the
    plan is computed), into which flexible located activities are inserted. A gap ``k`` lies
    between fixed nodes ``k`` and ``k + 1`` (the last one runs to the end of the horizon, where
    no journey is invented). The planner reads every journey from here."""

    @property
    def nodes(self) -> Sequence[tuple[datetime, datetime]]:
        """Fixed nodes (start, end: the presence of a located commitment; ``nodes[0]`` is an
        instant), chronological."""
        ...

    @property
    def avoid(self) -> Sequence[Interval]:
        """Constant time the journeys of an inserted activity never overlap (commitments,
        uncertain periods); held sessions are added by the planner. Journeys between
        fixed nodes do not avoid them (a mandatory journey is kept)."""
        ...

    def located(self, activity: int) -> bool:
        """Whether the activity (index in ``PlanningProblem.activities``) has journeys."""
        ...

    def fixed(self, gap: int) -> Passage:
        """The way along gap ``gap`` when nothing is inserted."""
        ...

    def arrive(self, gap: int, activity: int, start: datetime) -> Passage | None:
        """From fixed node ``gap`` to the activity starting at ``start``, first of its gap;
        None: impossible."""
        ...

    def leave(self, activity: int, start: datetime, gap: int) -> Passage | None:
        """From the activity starting at ``start`` to the next fixed node of gap ``gap`` (or to
        the end), last of its gap; None: impossible."""
        ...

    def link(self, before: int, after: int, start: datetime) -> Passage | None:
        """Directly from activity ``before`` (ended by then) to activity ``after`` starting at
        ``start``; None: impossible."""
        ...

    def chain(self, activity: int, start: datetime) -> Chain | None:
        """Where the activity starting at ``start`` sits in the declared bases (``Chain``);
        None: no link with another activity (base unknown)."""
        ...

    def pause(self, activity: int, start: datetime, stay: bool) -> Passage | None:
        """After the activity starting at ``start``, when the chain stops before the next
        activity: back to the base in force at its end (``stay`` False), or to the planned
        location beginning after it (``Chain.stay``) by its start, through the base when the
        user can stay there long enough (``const.HOME_STAY``). None: impossible."""
        ...

    def resume(self, activity: int, start: datetime) -> Passage | None:
        """To the activity starting at ``start`` from the base in force then, the chain having
        stopped before it. None: impossible."""
        ...

    def returns(self, activity: int, start: datetime) -> tuple[datetime, datetime | None] | None:
        """For the rule of the way back (``const.HOME_STAY``; at night, its period only: in
        force before the next activity): the base the user goes back to after the activity
        starting at ``start`` (``pause``), as the change of base it follows (its period), and
        when they arrive there (None: impossible). None: no way back (by their own means)."""
        ...

    def departs(self, activity: int, start: datetime) -> tuple[datetime, datetime | None]:
        """For the rule of the way back: the change of base before the activity starting at
        ``start`` (the period of the base it is reached from) and when the user leaves there
        for it (None: no such journey)."""
        ...


@dataclass(frozen=True, slots=True)
class PlanningProblem:
    horizon: Interval
    timezone: ZoneInfo
    busy: list[Interval]
    """Everything fixed: commitments, journeys, uncertain periods."""
    demands: list[Demand] = field(default_factory=list)
    fixed: list[Session] = field(default_factory=list)
    """Sessions kept as they are (under way) of demands without journeys; the
    others are commitments (``busy``)."""
    preferences: Preferences = field(default_factory=Preferences)
    travel: TravelNetwork = field(kw_only=True)
    """The journeys inside the model (``TravelNetwork``), always on time (start less the
    arrival margin): one model, a network without located item when nothing has a journey."""

    def __post_init__(self) -> None:
        ids = [d.id for d in self.demands]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate demand id")


class PlanStatus(StrEnum):
    COMPLETE = "complete"
    """All requested work is placed."""
    PARTIAL = "partial"
    """A feasible plan exists but something could not be placed (reported)."""
    NO_SOLUTION = "no_solution"
    """The solver produced no plan: its time over (inconclusive), or a defect of the model
    (``solver_status``); nothing new is proposed."""


@dataclass(frozen=True, slots=True)
class Effort:
    """The work of a demand in a plan: its sessions (kept ones included), before and after its
    deadline, what it asked (kept sessions included) and what is missing (a rest shorter than
    one session is not missing)."""

    reserved_minutes: int
    before_deadline_minutes: int | None
    after_deadline_minutes: int
    remaining_minutes: int
    unplanned_minutes: int


def effort(
    demands: Sequence[Demand], sessions: Sequence[Session], kept: Sequence[Session]
) -> dict[str, Effort]:
    """The effort of each demand in ``sessions`` (``kept``: its sessions kept as they are, not
    in its minutes)."""
    by_demand: dict[str, list[Session]] = {}
    for item in sessions:
        by_demand.setdefault(item.demand, []).append(item)
    result = {}
    for demand in demands:
        reserved = before = 0
        for item in by_demand.get(demand.id, []):
            reserved += item.minutes
            if demand.end is not None:
                end = min(utc(item.end), utc(demand.end))
                before += max(0, int((end - utc(item.start)).total_seconds() // 60))
        fixed = sum(k.minutes for k in kept if k.demand == demand.id)
        missing = demand.minutes + fixed - reserved
        result[demand.id] = Effort(
            reserved,
            before if demand.end is not None else None,
            reserved - before if demand.end is not None else 0,
            demand.minutes + fixed,
            missing if missing >= demand.low else 0,
        )
    return result


@dataclass(frozen=True, slots=True)
class PlanResult:
    status: PlanStatus
    sessions: list[Session]
    """Every session of the plan, those kept as they are included, by start."""
    unplaced: list[str] = field(default_factory=list)
    """Demands of one block left unplaced (reported, never forced)."""
    unplanned_minutes: dict[str, int] = field(default_factory=dict)
    deadline_misses: list[str] = field(default_factory=list)
    """Demands with a deadline and work left unplanned before it: the remaining work is never
    placed after the deadline without the user's approval. A rest shorter than one session is
    not a miss (``effort``)."""
    solver_status: str = ""
    objective: float | None = None
    bound: float | None = None
    """The best proven bound of the objective (CP-SAT's, or the analytic one once reached):
    equal to ``objective`` once optimal (issue #9)."""
    prepared_seconds: float | None = None
    """From the start of planning to the solve (routing tables included)."""
    solver_seconds: float | None = None
    """CP-SAT's own wall time."""

    @property
    def measures(self) -> dict[str, Any]:
        """What the solve cost and gave, as each plan's audit records it (issue #9)."""
        return {
            "solver_status": self.solver_status,
            "objective": self.objective,
            "bound": self.bound,
            "prepared_seconds": self.prepared_seconds,
            "solver_seconds": self.solver_seconds,
        }

    effort: dict[str, Effort] = field(default_factory=dict)
    passages: list[tuple[Step, Step, Passage]] = field(default_factory=list)
    """The arcs of the circuit taken, in order (from, to, how)."""
