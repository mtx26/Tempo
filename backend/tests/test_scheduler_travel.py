"""The journeys inside the single CP-SAT model (``PlanningProblem.travel``, ARCHITECTURE.md §8):
invariants of the open circuit, with a hand-made network (constant journey durations)."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.scheduler.model import (
    Chain,
    FlexibleActivity,
    Passage,
    PlannedBlock,
    PlanningProblem,
    PlanResult,
    StudyDemand,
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
    ways: dict[int, list[Passage]] = field(default_factory=dict)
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

    def fixed(self, gap: int) -> Sequence[Passage]:
        if gap in self.ways:
            return self.ways[gap]
        if gap + 1 == len(self.fixed_nodes):
            return [Passage()]
        (_, origin), ((begin, _), destination) = self.fixed_nodes[gap], self.fixed_nodes[gap + 1]
        return [self._trip(origin, destination, begin)]

    def arrive(self, gap: int, activity: int, start: datetime) -> Sequence[Passage]:
        (_, end), origin = self.fixed_nodes[gap]
        passage = self._trip(origin, self.places[activity], start)
        departure = passage.spans[0].start if passage.spans else start
        return [passage] if utc(departure) >= utc(end) else []

    def leave(self, activity: int, start: datetime, gap: int) -> Sequence[Passage]:
        if gap + 1 == len(self.fixed_nodes):
            return [Passage()]  # no implicit return at the end of the horizon
        (begin, _), destination = self.fixed_nodes[gap + 1]
        passage = self._trip(self.places[activity], destination, begin)
        departure = passage.spans[0].start if passage.spans else begin
        return [passage] if utc(departure) >= utc(start + self.durations[activity]) else []

    def link(self, before: int, after: int, start: datetime) -> Passage | None:
        return self._trip(self.places[before], self.places[after], start)

    def chain(self, activity: int, start: datetime) -> Chain | None:
        return Chain(0, 0, straddle=False, covered=False, stay=None)

    def pause(self, activity: int, start: datetime, stay: bool) -> Passage | None:
        return None

    def owner(self, node: int) -> int | None:
        return None

    def resume(self, activity: int, start: datetime) -> Passage | None:
        return None


DEPOT = ((at(7), at(7)), "home")
MORNING = ((at(10), at(12)), "campus")
EVENING = ((at(16), at(18)), "campus")


def activity(
    name: str, minutes: int, start: datetime, end: datetime, **kw: object
) -> FlexibleActivity:
    return FlexibleActivity(name, name, timedelta(minutes=minutes), start, end, **kw)  # type: ignore[arg-type]


def problem(
    network: Network | None, activities: list[FlexibleActivity], **kw: object
) -> PlanningProblem:
    values: dict[str, object] = {
        "horizon": Interval(at(7), at(23)),
        "timezone": TZ,
        "availability": [],
        "busy": [Interval(*MORNING[0]), Interval(*EVENING[0])],
        "activities": activities,
        "travel": network,
    }
    values.update(kw)
    return PlanningProblem(**values)  # type: ignore[arg-type]


def network(activities: list[FlexibleActivity], places: dict[int, str], **kw: object) -> Network:
    durations = {i: a.duration for i, a in enumerate(activities)}
    return Network([DEPOT, MORNING, EVENING], places, durations, **kw)  # type: ignore[arg-type]


def route(result: PlanResult) -> list[object]:
    return [result.passages[0][0], *(head for _, head, _ in result.passages)]


def test_an_activity_is_inserted_in_the_chain_and_nothing_returns_home() -> None:
    """The circuit visits the fixed nodes in order, the training between the classes with its
    journeys there and back; after the last class no journey is invented (open circuit)."""
    club = [activity("club", 60, at(12), at(16))]
    result = solve(problem(network(club, {0: "club"}), club), time_limit_seconds=5, workers=1)
    assert route(result) == [0, 1, "club", 2, 3]
    (placed,) = result.activities
    spans = {(tail, head): p.spans for tail, head, p in result.passages}
    (there,) = spans[(1, "club")]
    (back,) = spans[("club", 2)]
    assert there.start >= at(12) and there.end == placed.start
    assert back.start >= placed.end and back.end == at(16)
    assert spans[(2, 3)] == ()


def test_a_journey_of_zero_minutes_takes_no_time() -> None:
    """An activity on the campus between two classes there: no journey, so the study fills
    every other minute of the gap (a journey of zero minutes is not an interval)."""
    gym = [activity("gym", 60, at(12), at(16))]
    demand = StudyDemand("maths", "Maths", 180, at(23))
    result = solve(
        problem(
            network(gym, {0: "campus"}),
            gym,
            availability=[Interval(at(12), at(16))],
            demands=[demand],
        ),
        time_limit_seconds=5,
        workers=1,
    )
    assert [a.activity_id for a in result.activities] == ["gym"]
    assert result.unplanned_minutes == {}
    assert all(p.spans == () for tail, _, p in result.passages if tail in (1, "gym"))


def _tolerance_network(activities: list[FlexibleActivity]) -> Network:
    """One class at 10:00 reached from home: on time with the 7:05 train (no tolerance), or
    8 minutes late with the 9:28 one (tolerance used)."""
    official = Passage((Interval(at(7, 5), at(10)),))
    late = Passage((Interval(at(9, 28), at(10, 8)),), late=timedelta(minutes=8))
    return Network(
        [DEPOT, ((at(10, 10), at(12)), "campus")],
        {},
        {i: a.duration for i, a in enumerate(activities)},
        ways={0: [official, late]},
    )


def test_a_class_tolerance_is_used_only_when_it_lets_something_be_placed() -> None:
    """The late train frees the morning: it is taken only when there is work for that time."""
    idle = solve(
        problem(_tolerance_network([]), [], busy=[Interval(at(10), at(12))]),
        time_limit_seconds=5,
        workers=1,
    )
    ((_, _, passage), _) = idle.passages
    assert passage.late == timedelta(0) and passage.spans[0].start == at(7, 5)
    work = StudyDemand("maths", "Maths", 120, at(23))
    busy = solve(
        problem(
            _tolerance_network([]),
            [],
            busy=[Interval(at(10), at(12))],
            availability=[Interval(at(7), at(9, 30))],
            demands=[work],
        ),
        time_limit_seconds=5,
        workers=1,
    )
    ((_, _, passage), _) = busy.passages
    assert passage.late == timedelta(minutes=8) and passage.spans[0].start == at(9, 28)
    assert busy.unplanned_minutes == {}
    for block in busy.blocks:
        assert not block.interval.overlaps(passage.spans[0])


def test_two_inserted_activities_follow_each_other_directly() -> None:
    """Two outings between the classes: one link between them, no journey back in between."""
    outings = [activity("club", 45, at(12), at(16)), activity("friend", 45, at(12), at(16))]
    result = solve(
        problem(network(outings, {0: "club", 1: "friend"}, minutes={}), outings),
        time_limit_seconds=10,
        workers=1,
    )
    assert len(result.activities) == 2
    order = route(result)
    assert order[:2] == [0, 1] and order[-2:] == [2, 3]
    assert set(order[2:4]) == {"club", "friend"}
    first, second = sorted(result.activities, key=lambda a: utc(a.start))
    (link,) = [
        p
        for tail, head, p in result.passages
        if (tail, head) == (first.activity_id, second.activity_id)
    ]
    assert link.spans[0].start >= first.end and link.spans[0].end == second.start


def test_a_mandatory_journey_across_a_locked_block_is_kept() -> None:
    """The only journey to the class crosses a locked study block: kept as it is (a journey
    between two fixed nodes avoids only what the model places)."""
    locked = PlannedBlock("maths", "Maths", at(9, 10), at(9, 40), locked=True)
    result = solve(
        problem(
            network([], {}),
            [],
            fixed_blocks=[locked],
            demands=[StudyDemand("maths", "Maths", 30, at(23))],
        ),
        time_limit_seconds=5,
        workers=1,
    )
    assert result.solver_status in ("OPTIMAL", "OPTIMAL_BY_BOUND", "FEASIBLE")
    assert locked in result.blocks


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
    (placed,) = result.activities
    spans = [s for tail, head, p in result.passages if "club" in (tail, head) for s in p.spans]
    assert spans and not any(s.overlaps(held) for s in spans)
    assert utc(placed.start) >= utc(at(13, 30))


def test_placing_dominates_every_preference_with_a_network() -> None:
    """A 30-minute task session without deadline, priority 1, possible only before the
    activity hours in the dark: placed (its placement weight is scaled above the 40 000 of the
    hours and the 30 000 of the dark). Without a network the current weights drop it."""
    early = activity(
        "task", 30, at(5), at(6), priority=1, deadline=False, training=True, outdoor=True
    )
    sun = lambda day: (at(8, 30), at(16, 40))  # noqa: E731
    base = problem(None, [early], horizon=Interval(at(0), at(23)), busy=[], sun=sun)
    assert solve(base, time_limit_seconds=5, workers=1).unplaced == ["task"]
    with_network = problem(
        Network([((at(0), at(0)), "home")], {}, {0: early.duration}),
        [early],
        horizon=Interval(at(0), at(23)),
        busy=[],
        sun=sun,
    )
    assert [
        a.activity_id for a in solve(with_network, time_limit_seconds=5, workers=1).activities
    ] == ["task"]


@pytest.mark.parametrize(("minutes", "placed"), [(47, False), (49, True)])
def test_placement_dominates_by_the_smallest_difference_of_placement_costs(
    minutes: int, placed: bool
) -> None:
    """Decision T4 (review F2): an activity without deadline, priority 1, placed only with the
    8 minutes of class tolerance of the late train (8 x 6 x 1 250 = 60 000). Unplaced, 47
    minutes cost 58 750, 49 cost 61 250: 1 250 apart from the tolerance, whatever the 40 000 of
    the activity hours (a preference) say."""
    work = activity("a", minutes, at(7, 15), at(9, 20), priority=1, deadline=False)
    result = solve(
        problem(
            _tolerance_network([work]),
            [work],
            busy=[Interval(at(10), at(12))],
            activity_hours=(time(9, 0), time(22, 0)),
        ),
        time_limit_seconds=10,
        workers=1,
    )
    ((_, _, passage), _) = result.passages
    assert ([a.activity_id for a in result.activities] == ["a"]) is placed
    assert passage.late == (timedelta(minutes=8) if placed else timedelta(0))


def test_no_preference_buys_class_tolerance_for_a_better_slot() -> None:
    """Review F2: both sessions fit the morning only with the 8 minutes of class tolerance
    (60 000); without it, ``a`` stays unplaced (58 750) and ``b`` goes to the evening, out of
    the activity hours (preferences only): 1 250 less in placement, so that plan, whatever the
    preferences."""
    first = activity("a", 47, at(7, 15), at(9, 20), priority=1, deadline=False)
    second = activity(
        "b",
        30,
        at(7, 15),
        at(22, 45),
        priority=3,
        allowed=(Interval(at(7, 15), at(9, 15)), Interval(at(22, 15), at(22, 45))),
    )
    result = solve(
        problem(
            _tolerance_network([first, second]),
            [first, second],
            busy=[Interval(at(10), at(12))],
            activity_hours=(time(7, 0), time(22, 0)),
        ),
        time_limit_seconds=10,
        workers=1,
    )
    ((_, _, passage), _) = result.passages
    assert {a.activity_id: a.start for a in result.activities} == {"b": at(22, 15)}
    assert passage.late == timedelta(0)
