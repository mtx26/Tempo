"""The journeys inside the single CP-SAT model (``PlanningProblem.travel``, ARCHITECTURE.md §8):
invariants of the open circuit, with a hand-made network (constant journey durations). The
network of a plan without journey (``still``) serves the tests of the sessions
(``test_scheduler``, ``test_validate``)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from tempo.scheduler.model import (
    Chain,
    Demand,
    Passage,
    PlanningProblem,
    PlanResult,
    Session,
    SoftCondition,
)
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, utc

TZ = ZoneInfo("Europe/Brussels")


def at(hour: int, minute: int = 0, day: int = 8) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


@dataclass
class Network:
    """Fixed nodes with their place; a journey between two places takes ``minutes`` (30 by
    default) and ends at the start of what it reaches; none to the end of the horizon."""

    fixed_nodes: list[tuple[tuple[datetime, datetime], str]]
    places: dict[int, str]
    durations: dict[int, timedelta]
    minutes: dict[frozenset[str], int] = field(default_factory=dict)
    avoided: list[Interval] = field(default_factory=list)

    @property
    def nodes(self) -> Sequence[tuple[datetime, datetime]]:
        return [span for span, _ in self.fixed_nodes]

    @property
    def avoid(self) -> Sequence[Interval]:
        return self.avoided

    def located(self, activity: int) -> bool:
        return activity in self.places

    def _trip(self, origin: str, destination: str, arrive: datetime) -> Passage:
        if origin == destination:
            return Passage()
        minutes = self.minutes.get(frozenset({origin, destination}), 30)
        return Passage((Interval(arrive - timedelta(minutes=minutes), arrive),))

    def fixed(self, gap: int) -> Passage:
        if gap + 1 == len(self.fixed_nodes):
            return Passage()
        (_, origin), ((begin, _), destination) = self.fixed_nodes[gap], self.fixed_nodes[gap + 1]
        return self._trip(origin, destination, begin)

    def arrive(self, gap: int, activity: int, start: datetime) -> Passage | None:
        (_, end), origin = self.fixed_nodes[gap]
        passage = self._trip(origin, self.places[activity], start)
        departure = passage.spans[0].start if passage.spans else start
        return passage if utc(departure) >= utc(end) else None

    def leave(self, activity: int, start: datetime, gap: int) -> Passage | None:
        if gap + 1 == len(self.fixed_nodes):
            return Passage()  # no implicit return at the end of the horizon
        (begin, _), destination = self.fixed_nodes[gap + 1]
        passage = self._trip(self.places[activity], destination, begin)
        departure = passage.spans[0].start if passage.spans else begin
        return passage if utc(departure) >= utc(start + self.durations[activity]) else None

    def link(self, before: int, after: int, start: datetime) -> Passage | None:
        return self._trip(self.places[before], self.places[after], start)

    def chain(self, activity: int, start: datetime) -> Chain | None:
        return Chain(0, 0, straddle=False, home_tonight=False, stay=None)  # direct links only

    def pause(self, activity: int, start: datetime, stay: bool) -> Passage | None:
        return None

    def resume(self, activity: int, start: datetime) -> Passage | None:
        return None

    def returns(self, activity: int, start: datetime) -> tuple[datetime, datetime | None] | None:
        return None  # never back to the base between two activities

    def departs(self, activity: int, start: datetime) -> tuple[datetime, datetime | None]:
        return start, None


def still(start: datetime) -> Network:
    """The network of a plan without located activity: the user stays where they are."""
    return Network([((start, start), "home")], {}, {})


DEPOT = ((at(7), at(7)), "home")
MORNING = ((at(10), at(12)), "campus")
EVENING = ((at(16), at(18)), "campus")


def activity(name: str, minutes: int, start: datetime, end: datetime, **kw: object) -> Demand:
    """An activity of one block, its step in the circuit ``activity:<name>``."""
    kw.setdefault("allowed", (Interval(start, end),))
    return Demand(name, name, minutes, minutes, minutes, start, end, **kw)  # type: ignore[arg-type]


def problem(network: Network, activities: list[Demand], **kw: object) -> PlanningProblem:
    values: dict[str, object] = {
        "horizon": Interval(at(7), at(23)),
        "timezone": TZ,
        "busy": [Interval(*MORNING[0]), Interval(*EVENING[0])],
        "travel": network,
    }
    values.update(kw)
    values["demands"] = [*activities, *values.pop("demands", [])]  # type: ignore[misc]
    return PlanningProblem(**values)  # type: ignore[arg-type]


def network(activities: list[Demand], places: dict[int, str], **kw: object) -> Network:
    durations = {i: timedelta(minutes=a.minutes) for i, a in enumerate(activities)}
    return Network([DEPOT, MORNING, EVENING], places, durations, **kw)  # type: ignore[arg-type]


def route(result: PlanResult) -> list[object]:
    return [result.passages[0][0], *(head for _, head, _ in result.passages)]


def placed(result: PlanResult) -> list[Session]:
    return [s for s in result.sessions if s.ref is not None and not s.locked]


def study(minutes: int, **kw: object) -> Demand:
    kw.setdefault("allowed", (Interval(at(7), at(23)),))
    return Demand("maths", "Maths", minutes, 30, 90, at(7), at(23), **kw)  # type: ignore[arg-type]


def test_an_activity_is_inserted_in_the_chain_and_nothing_returns_home() -> None:
    """The circuit visits the fixed nodes in order, the training between the classes with its
    journeys there and back; after the last class no journey is invented (open circuit)."""
    club = [activity("club", 60, at(12), at(16))]
    result = solve(problem(network(club, {0: "club"}), club), time_limit_seconds=5, workers=1)
    assert route(result) == [0, 1, "activity:club", 2, 3]
    (session,) = placed(result)
    spans = {(tail, head): p.spans for tail, head, p in result.passages}
    (there,) = spans[(1, "activity:club")]
    (back,) = spans[("activity:club", 2)]
    assert there.start >= at(12) and there.end == session.start
    assert back.start >= session.end and back.end == at(16)
    assert spans[(2, 3)] == ()


def test_a_journey_of_zero_minutes_takes_no_time() -> None:
    """An activity on the campus between two classes there: no journey, so the study fills
    every other minute of the gap (a journey of zero minutes is not an interval)."""
    gym = [activity("gym", 60, at(12), at(16))]
    demand = study(180, allowed=(Interval(at(12), at(16)),))
    result = solve(
        problem(network(gym, {0: "campus"}), gym, demands=[demand]),
        time_limit_seconds=5,
        workers=1,
    )
    assert [a.demand for a in placed(result)] == ["gym"]
    assert result.unplanned_minutes == {}
    assert all(p.spans == () for tail, _, p in result.passages if tail in (1, "activity:gym"))


def test_two_inserted_activities_follow_each_other_directly() -> None:
    """Two outings between the classes: one link between them, no journey back in between."""
    outings = [activity("club", 45, at(12), at(16)), activity("friend", 45, at(12), at(16))]
    result = solve(
        problem(network(outings, {0: "club", 1: "friend"}, minutes={}), outings),
        time_limit_seconds=10,
        workers=1,
    )
    assert len(placed(result)) == 2
    order = route(result)
    assert order[:2] == [0, 1] and order[-2:] == [2, 3]
    assert set(order[2:4]) == {"activity:club", "activity:friend"}
    first, second = sorted(placed(result), key=lambda a: utc(a.start))
    (link,) = [p for tail, head, p in result.passages if (tail, head) == (first.ref, second.ref)]
    assert link.spans[0].start >= first.end and link.spans[0].end == second.start


def test_a_mandatory_journey_across_a_locked_block_is_kept() -> None:
    """The only journey to the class crosses a locked study block: kept as it is (a journey
    between two fixed nodes avoids only what the model places)."""
    locked = Session("maths", "Maths", at(9, 10), at(9, 40), locked=True, ref="block:m")
    result = solve(
        problem(network([], {}), [], fixed=[locked], demands=[study(0)]),
        time_limit_seconds=5,
        workers=1,
    )
    assert result.solver_status in ("OPTIMAL", "OPTIMAL_BY_BOUND", "FEASIBLE")
    assert locked in result.sessions


def test_an_inserted_journey_avoids_what_is_held() -> None:
    """A held slot (pending proposal) on the way to the club: the training goes elsewhere."""
    club = [activity("club", 60, at(12), at(16))]
    held = Interval(at(12), at(13))
    result = solve(
        problem(
            network(club, {0: "club"}, avoided=[held]),
            club,
            busy=[Interval(*MORNING[0]), Interval(*EVENING[0])],
        ),
        time_limit_seconds=5,
        workers=1,
    )
    (session,) = placed(result)
    spans = [
        s for tail, head, p in result.passages if "activity:club" in (tail, head) for s in p.spans
    ]
    assert spans and not any(s.overlaps(held) for s in spans)
    assert utc(session.start) >= utc(at(13, 30))


def test_placing_dominates_every_preference() -> None:
    """A 10-minute task session possible only at 5:00, in the dark and against a heavy wanted
    condition elsewhere: placed, its placement weight scaled above every preference together
    (``_dominance``)."""
    away = SoftCondition(10**8, True, (Interval(at(14), at(15)),))
    early = activity("task", 10, at(5), at(6), conditions=(away,))
    p = problem(still(at(0)), [early], horizon=Interval(at(0), at(23)), busy=[])
    assert [a.demand for a in placed(solve(p, time_limit_seconds=5, workers=1))] == ["task"]
