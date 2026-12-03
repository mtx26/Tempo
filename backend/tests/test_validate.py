"""The validator is the deterministic safety net: it must catch plans that break hard rules."""

from dataclasses import replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from tempo.scheduler.model import (
    PlacedActivity,
    PlannedBlock,
    PlanningProblem,
    PlanResult,
    PlanStatus,
    Preferences,
    StudyDemand,
)
from tempo.scheduler.validate import (
    Occupied,
    PlacedSession,
    Trip,
    validate_plan,
    validate_schedule,
)
from tempo.timeutil import Interval

TZ = ZoneInfo("Europe/Brussels")


def at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def make_problem() -> PlanningProblem:
    return PlanningProblem(
        horizon=Interval(at(0), at(0, day=3)),
        timezone=TZ,
        availability=[Interval(at(8), at(18))],
        busy=[Interval(at(12), at(13))],
        demands=[StudyDemand("a", "a", 180, target=at(16))],
        preferences=Preferences(),
    )


def plan(*blocks: PlannedBlock) -> PlanResult:
    return PlanResult(status=PlanStatus.COMPLETE, blocks=list(blocks))


def block(start: datetime, end: datetime) -> PlannedBlock:
    return PlannedBlock("a", "a", start, end)


def test_valid_plan_has_no_violations() -> None:
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(make_problem(), plan(*blocks)) == []


def test_overlap_with_busy_interval_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(11), at(12, 30))))
    assert any("busy" in v for v in violations)


def test_block_outside_availability_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(18), at(19, 30))))
    assert any("availability" in v for v in violations)


def test_overlapping_blocks_are_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(9, 30)), block(at(9), at(10))))
    assert any("overlap" in v for v in violations)


def test_block_longer_than_maximum_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(10))))
    assert any("duration" in v for v in violations)


def test_overplanning_beyond_rounding_is_detected() -> None:
    """At most the remaining work rounded up to the grid: 170 min -> 180."""
    problem = replace(make_problem(), demands=[StudyDemand("a", "a", 170, target=at(16))])
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(problem, plan(*blocks)) == []
    violations = validate_plan(problem, plan(*blocks, block(at(14), at(14, 30))))
    assert any("more than requested" in v for v in violations)


def test_a_complete_plan_may_leave_less_than_one_session() -> None:
    problem = replace(make_problem(), demands=[StudyDemand("a", "a", 200, target=at(16))])
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(problem, plan(*blocks)) == []  # 20 min left: not planned
    violations = validate_plan(problem, plan(blocks[0]))
    assert any("effort is missing" in v for v in violations)


def test_dropping_a_locked_block_is_detected() -> None:
    problem = make_problem()
    locked = PlannedBlock("a", "a", at(8), at(9, 30), locked=True)
    problem = PlanningProblem(
        horizon=problem.horizon,
        timezone=TZ,
        availability=problem.availability,
        busy=problem.busy,
        demands=problem.demands,
        fixed_blocks=[locked],
        preferences=problem.preferences,
    )
    violations = validate_plan(problem, plan(block(at(10), at(11, 30))))
    assert any("fixed block dropped" in v for v in violations)


def test_block_for_unknown_task_is_detected() -> None:
    stray = PlannedBlock("ghost", "ghost", at(8), at(9, 30))
    assert any("unknown task" in v for v in validate_plan(make_problem(), plan(stray)))


def test_block_outside_horizon_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8, day=4), at(9, 30, day=4))))
    assert any("horizon" in v for v in violations)


def test_block_after_the_deadline_is_detected() -> None:
    """C30: no work after a deadline without the user's approval."""
    violations = validate_plan(make_problem(), plan(block(at(16), at(17, 30))))
    assert any("deadline" in v for v in violations)


def test_block_overlapping_a_placed_activity_is_detected() -> None:
    activity = PlacedActivity("t", at(10), at(11, 30))
    result = PlanResult(PlanStatus.PARTIAL, [block(at(11), at(12))], activities=[activity])
    assert any("busy" in v for v in validate_plan(make_problem(), result))


def session(start: datetime, end: datetime, **kw: Any) -> PlacedSession:
    values: dict[str, Any] = {
        "ref": "activity:t",
        "title": "Entraînement",
        "start": start,
        "end": end,
        "earliest_start": at(6),
        "latest_end": at(22),
    }
    values.update(kw)
    return PlacedSession(**values)


def test_activity_rules_are_checked_on_the_final_plan() -> None:
    fixed = [Occupied("Cours", Interval(at(8), at(10)))]
    infeasible = Trip("Campus -> Club", Interval(at(10), at(10, 45)), False, "activity:t")
    found = validate_schedule([session(at(11), at(12))], fixed, [infeasible])
    assert any("not feasible" in v for v in found)
    unknown = validate_schedule(
        [session(at(11), at(12))],
        [],
        [],
        unknown_base=[Interval(at(10), at(14))],
        at_home=frozenset({"activity:t"}),
    )
    assert any("base is unknown" in v for v in unknown)
    late = validate_schedule([session(at(11), at(12), deadline=at(11, 30))], [], [])
    assert any("deadline" in v for v in late)
    study = validate_schedule(
        [session(at(11), at(12))], [], [], study=[Occupied("étude", Interval(at(11), at(12)))]
    )
    assert any("étude" in v for v in study)


def test_non_adjacent_overlap_is_detected() -> None:
    blocks = [
        PlannedBlock("a", "a", at(8), at(10), locked=True),
        PlannedBlock("a", "a", at(8, 30), at(9), locked=True),
        block(at(9, 15), at(10)),
    ]
    violations = validate_plan(make_problem(), plan(*blocks))
    assert any("overlap" in v for v in violations)


def test_complete_status_without_enough_blocks_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(9, 30))))
    assert any("complete" in v for v in violations)


def test_off_grid_block_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8, 1), at(8, 46))))
    assert any("grid" in v for v in violations)


def test_many_blocks_of_one_subject_are_a_soft_preference() -> None:
    five = [block(at(h), at(h, 30)) for h in (8, 9, 10, 11, 13)]
    result = PlanResult(PlanStatus.PARTIAL, five)
    assert validate_plan(make_problem(), result) == []


def test_physically_impossible_journey_sequences_are_rejected() -> None:
    """The 4 December sequence: an extra return and a second outbound overlapping it."""
    from datetime import timedelta

    from tempo.scheduler.validate import Leg, Stop, validate_journeys

    tol = timedelta(minutes=10)
    stops = [
        Stop("Cours 1", "mons", Interval(at(9), at(11)), tol),
        Stop("Cours 2", "mons", Interval(at(14), at(16)), tol),
    ]
    good = [
        Leg("LLN -> Mons", "lln", "mons", Interval(at(7, 40), at(9))),
        Leg("Mons -> LLN", "mons", "lln", Interval(at(16), at(17, 10))),
    ]
    assert validate_journeys(good, stops) == []
    bad = [
        *good,
        Leg("Mons -> LLN", "mons", "lln", Interval(at(11), at(12, 10))),
        Leg("LLN -> Mons", "lln", "mons", Interval(at(12), at(14))),
    ]
    found = validate_journeys(bad, stops)
    assert any("journeys overlap" in v for v in found)
    wrong_origin = [
        Leg("LLN -> Mons", "lln", "mons", Interval(at(7, 40), at(9))),
        Leg("LLN -> Mons", "lln", "mons", Interval(at(12), at(14))),
    ]
    assert any(
        "leaves lln but the user is at mons" in v for v in validate_journeys(wrong_origin, stops)
    )
    # A change of base leaves from the declared base: the previous place is no return to invent.
    move = Leg("LLN -> Mons", "lln", "mons", Interval(at(12), at(14)), from_base=True)
    assert validate_journeys([wrong_origin[0], move], stops) == []
    tolerated = [Leg("LLN -> Mons", "lln", "mons", Interval(at(7, 50), at(9, 10)))]
    assert validate_journeys(tolerated, stops) == []
    too_late = [Leg("LLN -> Mons", "lln", "mons", Interval(at(8), at(9, 11)))]
    assert any("overlaps Cours 1" in v for v in validate_journeys(too_late, stops))
    exam = [Stop("Examen", "mons", Interval(at(9), at(11)))]  # no tolerance
    assert any("overlaps Examen" in v for v in validate_journeys(tolerated, exam))
    # Leaving within the tolerance and arriving before the official end: only the attended
    # part (14:10-15:50 for Cours 2) is never overlapped.
    short = [*good[:1], Leg("Mons -> LLN", "mons", "lln", Interval(at(15, 52), at(15, 58)))]
    assert validate_journeys(short, stops) == []
    early = [*good[:1], Leg("Mons -> LLN", "mons", "lln", Interval(at(15, 45), at(15, 55)))]
    assert any("overlaps Cours 2" in v for v in validate_journeys(early, stops))


def test_two_fixed_commitments_at_once_are_not_a_journey_error() -> None:
    """A class and a race at the same time elsewhere: a source conflict (reported for
    arbitration), never a reason to reject the whole plan."""
    from tempo.scheduler.validate import Leg, Stop, validate_journeys

    stops = [
        Stop("10 km", "club", Interval(at(10), at(11))),
        Stop("Analyse", "campus", Interval(at(10), at(12))),
    ]
    legs = [
        Leg("Kot -> Club", "home", "club", Interval(at(9, 20), at(10))),
        Leg("Club -> Campus", "club", "campus", Interval(at(11), at(11, 30)), feasible=False),
        Leg("Campus -> Kot", "campus", "home", Interval(at(12), at(12, 30))),
    ]
    assert validate_journeys(legs, stops) == []
