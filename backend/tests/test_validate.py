"""The validator is the deterministic safety net: it must catch plans that break hard rules."""

from dataclasses import replace
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from tempo.scheduler.model import (
    Demand,
    PlanningProblem,
    PlanResult,
    PlanStatus,
    Preferences,
    Session,
)
from tempo.scheduler.validate import Occupied, Trip, validate_plan
from tempo.timeutil import Interval
from tests.test_scheduler_travel import still

TZ = ZoneInfo("Europe/Brussels")


def at(hour: int, minute: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def study(minutes: int = 180) -> Demand:
    return Demand("a", "a", minutes, 30, 90, at(0), at(16), allowed=(Interval(at(8), at(18)),))


def make_problem(*demands: Demand, **kw: Any) -> PlanningProblem:
    return PlanningProblem(
        horizon=Interval(at(0), at(0, day=3)),
        timezone=TZ,
        busy=[Interval(at(12), at(13))],
        demands=list(demands) or [study()],
        preferences=Preferences(),
        travel=still(at(0)),
        **kw,
    )


def plan(*sessions: Session, status: PlanStatus = PlanStatus.COMPLETE) -> PlanResult:
    return PlanResult(status=status, sessions=list(sessions))


def block(start: datetime, end: datetime) -> Session:
    return Session("a", "a", start, end)


def test_valid_plan_has_no_violations() -> None:
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(make_problem(), plan(*blocks)) == []


def test_overlap_with_busy_interval_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(11), at(12, 30))))
    assert any("busy" in v for v in violations)


def test_block_outside_availability_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(18), at(19, 30))))
    assert any("allowed" in v for v in violations)


def test_overlapping_blocks_are_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(9, 30)), block(at(9), at(10))))
    assert any("overlap" in v for v in violations)


def test_block_longer_than_maximum_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(10))))
    assert any("length" in v for v in violations)


def test_overplanning_beyond_rounding_is_detected() -> None:
    """At most the remaining work rounded up to the grid: 170 min -> 180."""
    problem = make_problem(study(170))
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(problem, plan(*blocks)) == []
    violations = validate_plan(problem, plan(*blocks, block(at(14), at(14, 30))))
    assert any("more than requested" in v for v in violations)


def test_a_complete_plan_may_leave_less_than_one_session() -> None:
    problem = make_problem(study(200))
    blocks = [block(at(8), at(9, 30)), block(at(10), at(11, 30))]
    assert validate_plan(problem, plan(*blocks)) == []  # 20 min left: not planned
    violations = validate_plan(problem, plan(blocks[0]))
    assert any("work is missing" in v for v in violations)


def test_dropping_a_locked_block_is_detected() -> None:
    locked = Session("a", "a", at(8), at(9, 30), locked=True, ref="block:x")
    problem = make_problem(study(90), fixed=[locked])
    violations = validate_plan(problem, plan(block(at(10), at(11, 30))))
    assert any("kept session dropped" in v for v in violations)


def test_block_for_unknown_task_is_detected() -> None:
    stray = Session("ghost", "ghost", at(8), at(9, 30))
    assert any("unknown demand" in v for v in validate_plan(make_problem(), plan(stray)))


def test_block_outside_horizon_is_detected() -> None:
    late = Demand("a", "a", 180, 30, 90, at(0), None, allowed=(Interval(at(0), at(0, day=3)),))
    violations = validate_plan(
        make_problem(late), plan(Session("a", "a", at(8, day=3), at(9, 30, day=3)))
    )
    assert any("horizon" in v for v in violations)


def test_block_after_the_deadline_is_detected() -> None:
    """C30: no work after a deadline without the user's approval."""
    violations = validate_plan(make_problem(), plan(block(at(16), at(17, 30))))
    assert any("deadline" in v for v in violations)


def test_block_overlapping_a_placed_activity_is_detected() -> None:
    training = Demand("t", "t", 90, 90, 90, at(6), at(22), allowed=(Interval(at(6), at(22)),))
    activity = Session("t", "t", at(10), at(11, 30), ref="activity:t")
    result = plan(block(at(11), at(12)), activity, status=PlanStatus.PARTIAL)
    found = validate_plan(make_problem(study(), training), result)
    assert any("sessions overlap" in v for v in found)


def test_activity_rules_are_checked_on_the_final_plan() -> None:
    training = Demand(
        "t", "Entraînement", 60, 60, 60, at(6), at(22), allowed=(Interval(at(6), at(22)),)
    )
    session = Session("t", "Entraînement", at(11), at(12), ref="activity:t")
    problem = make_problem(training)
    fixed = [Occupied("Cours", Interval(at(8), at(10)))]
    infeasible = Trip("Campus -> Club", Interval(at(10), at(10, 45)), False, "activity:t")
    found = validate_plan(problem, plan(session), occupied=fixed, trips=[infeasible])
    assert any("not feasible" in v for v in found)
    unknown = validate_plan(
        problem,
        plan(session),
        unknown_base=[Interval(at(10), at(14))],
        at_home=frozenset({"activity:t"}),
    )
    assert any("base is unknown" in v for v in unknown)
    late = validate_plan(make_problem(replace(training, end=at(11, 30))), plan(session))
    assert any("deadline" in v for v in late)
    study_session = Session("a", "a", at(11), at(12))
    both = validate_plan(make_problem(training, study()), plan(session, study_session))
    assert any("sessions overlap" in v for v in both)


def test_non_adjacent_overlap_is_detected() -> None:
    kept = [
        Session("a", "a", at(8), at(10), locked=True, ref="block:1"),
        Session("a", "a", at(8, 30), at(9), locked=True, ref="block:2"),
    ]
    problem = make_problem(fixed=kept)
    violations = validate_plan(problem, plan(*kept, block(at(9, 15), at(10))))
    assert any("overlap" in v for v in violations)


def test_complete_status_without_enough_blocks_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8), at(9, 30))))
    assert any("complete" in v for v in violations)


def test_off_grid_block_is_detected() -> None:
    violations = validate_plan(make_problem(), plan(block(at(8, 1), at(8, 46))))
    assert any("grid" in v for v in violations)


def test_many_blocks_of_one_subject_are_a_soft_preference() -> None:
    five = [block(at(h), at(h, 30)) for h in (8, 9, 10, 11, 13)]
    assert validate_plan(make_problem(), plan(*five, status=PlanStatus.PARTIAL)) == []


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
    # Taken to a planned location at LLN at 11:30, with no journey (« on m'y conduit »): the
    # next journey leaves from there.
    assert validate_journeys(wrong_origin, stops, moved=[(at(11, 30), None, "lln")]) == []
    # Taken back from a planned location at Mons ending at 11:30 (« je rentre avec ma mère »):
    # only when the user is there.
    assert validate_journeys(wrong_origin, stops, moved=[(at(11, 30), "mons", "lln")]) == []
    assert validate_journeys(wrong_origin, stops, moved=[(at(11, 30), "bxl", "lln")]) != []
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
        Leg("Campus -> Kot", "campus", "home", Interval(at(12), at(12, 30))),
    ]
    assert validate_journeys(legs, stops, [at(11)]) == []  # Club -> Campus impossible at 11:00


def test_an_activity_reached_or_left_by_the_users_own_means() -> None:
    """« Aller » no: no journey is expected before it; « retour » no: once it ends the user is
    at their base, where the next journey leaves from (refonte U, step T2)."""
    from tempo.scheduler.validate import Leg, Stop, validate_journeys

    morning = Stop("Cours", "mons", Interval(at(9), at(11)))
    pool = Interval(at(14), at(15))
    there = Leg("LLN -> Mons", "lln", "mons", Interval(at(16), at(17)))
    # The user was at Mons: the pool is reached by their own means, from wherever they were.
    reached = Stop("Kiné", "pool", pool)
    found = validate_journeys([], [morning, reached])
    assert any("Kiné at pool but the user is at mons" in v for v in found)
    assert validate_journeys([], [morning, Stop("Kiné", "pool", pool, travel_to=False)]) == []
    # Back by their own means: at their base (LLN) afterwards, unknown when it is.
    home = Stop("Kiné", "pool", pool, travel_back=False, base="lln")
    assert validate_journeys([there], [home]) == []
    assert any(
        "leaves lln but the user is at pool" in v
        for v in validate_journeys([there], [Stop("Kiné", "pool", pool)])
    )
    elsewhere = Stop("Visite", "mons", Interval(at(18), at(19)))
    assert any(
        "Visite at mons but the user is at lln" in v
        for v in validate_journeys([], [home, elsewhere])
    )
    unknown = Stop("Kiné", "pool", pool, travel_back=False)
    assert validate_journeys([], [unknown, elsewhere]) == []


def test_two_flexible_trainings_the_same_day_are_detected() -> None:
    """Demande du 08/12 : au plus un entraînement flexible par jour local."""
    trainings = [
        Demand(ref, ref, 60, 60, 60, at(0), at(18), allowed=(Interval(at(8), at(18)),))
        for ref in ("t1", "t2")
    ]
    trainings = [replace(d, training=True) for d in trainings]
    sessions = [Session("t1", "t1", at(8), at(9)), Session("t2", "t2", at(14), at(15))]
    violations = validate_plan(make_problem(*trainings), plan(*sessions))
    assert any("two flexible trainings" in v for v in violations)
    other_day = [Session("t1", "t1", at(8), at(9)), Session("t2", "t2", at(8, day=2), at(9, day=2))]
    trainings = [
        replace(trainings[1], end=at(18, day=2), allowed=(Interval(at(8), at(18, day=2)),)),
        trainings[0],
    ]
    assert validate_plan(make_problem(*trainings), plan(*other_day)) == []


def starting(found: list[str], prefix: str) -> list[str]:
    return [v for v in found if v.startswith(prefix)]


def test_a_session_touching_a_fixed_commitment_or_a_journey_does_not_overlap_it() -> None:
    """Coverage audit of 21/12, boundary values of the half-open intervals: a session ending
    when a commitment or a journey starts is fine; one minute more is an overlap."""
    session = block(at(10), at(11))
    for start, overlaps in ((at(11), False), (at(10, 59), True)):
        busy = [Occupied("Cours", Interval(start, at(12)))]
        found = validate_plan(
            make_problem(), plan(session, status=PlanStatus.PARTIAL), occupied=busy
        )
        assert bool(starting(found, "session overlaps Cours")) is overlaps, found
        trip = [Trip("Kot -> Campus", Interval(start, at(11, 30)), True)]
        found = validate_plan(make_problem(), plan(session, status=PlanStatus.PARTIAL), trips=trip)
        assert bool(starting(found, "session overlaps journey Kot -> Campus")) is overlaps, found


def test_a_journey_serving_a_session_must_not_overlap_a_fixed_commitment() -> None:
    """Only a journey of a placed session is the planner's (``serves``); one linking fixed
    commitments is a source conflict, not a plan violation."""
    busy = [Occupied("Cours", Interval(at(9, 30), at(11)))]
    result = plan(block(at(14), at(15)), status=PlanStatus.PARTIAL)
    for serves, flagged in (("activity:t", True), (None, False)):
        trip = [Trip("Kot -> Club", Interval(at(9), at(10)), True, serves)]
        found = validate_plan(make_problem(), result, occupied=busy, trips=trip)
        assert bool(starting(found, "journey Kot -> Club overlaps Cours")) is flagged, found


def test_a_session_after_another_starts_once_it_ends() -> None:
    first = Demand("a", "a", 60, 60, 60, at(0), at(16), allowed=(Interval(at(8), at(18)),))
    then = replace(first, id="b", title="b", after=("a",))
    for start, broken in ((at(9), False), (at(8, 45), True)):
        sessions = [block(at(8), at(9)), Session("b", "b", start, start + (at(9) - at(8)))]
        found = validate_plan(make_problem(first, then), plan(*sessions))
        assert bool(starting(found, "order broken")) is broken, found


def test_a_session_before_its_window_is_detected() -> None:
    late = replace(study(), start=at(9))
    for start, early in ((at(9), False), (at(8, 45), True)):
        result = plan(block(start, start + (at(10) - at(9))), status=PlanStatus.PARTIAL)
        found = validate_plan(make_problem(late), result)
        assert bool(starting(found, "session before its window")) is early, found
