"""The single CP-SAT planner: study blocks and flexible activities in ONE model.

Each test names the validated decision it checks (ARCHITECTURE.md §8)."""

import itertools
import random
import time as clock
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from ortools.sat.python import cp_model

from tempo.const import (
    CONDITION_PER_MINUTE,
    DAYLIGHT_WEIGHT,
    PREFERRED_WEIGHT,
    SHORT_BLOCK_COST,
    STABILITY_COST,
)
from tempo.scheduler.model import (
    FlexibleActivity,
    PlannedBlock,
    PlanningProblem,
    PlanResult,
    PlanStatus,
    SoftCondition,
    StudyDemand,
)
from tempo.scheduler.solver import (
    _Block,
    _Builder,
    _Soft,
    condition_cost,
    objective_lower_bound,
    solve,
    stability_weight,
)
from tempo.scheduler.validate import validate_plan
from tempo.timeutil import Interval, utc

TZ = ZoneInfo("Europe/Brussels")


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def windows(first: int, last: int, start: int = 8, end: int = 20) -> list[Interval]:
    return [Interval(at(d, start), at(d, end)) for d in range(first, last + 1)]


def problem(**overrides: Any) -> PlanningProblem:
    values: dict[str, Any] = {
        "horizon": Interval(at(7, 0), at(13, 23, 59)),
        "timezone": TZ,
        "availability": windows(7, 13),
        "busy": [],
    }
    values.update(overrides)
    return PlanningProblem(**values)


def run(p: PlanningProblem, seconds: float = 10) -> PlanResult:
    result = solve(p, time_limit_seconds=seconds)
    assert result.status is not PlanStatus.NO_SOLUTION
    assert validate_plan(p, result) == []
    return result


def minutes(result: PlanResult, task: str) -> int:
    return sum(int(b.duration.total_seconds() // 60) for b in result.blocks if b.task_id == task)


def training(activity_id: str = "t", **kw: Any) -> FlexibleActivity:
    values: dict[str, Any] = {
        "activity_id": activity_id,
        "title": "Entraînement",
        "duration": timedelta(minutes=60),
        "earliest_start": at(8, 0),
        "latest_end": at(8, 23, 59),
    }
    values.update(kw)
    return FlexibleActivity(**values)


# --- study blocks --------------------------------------------------------------------------------


def test_study_splits_across_disjoint_windows_without_crossing_gap() -> None:
    availability = [Interval(at(7, 9), at(7, 10)), Interval(at(7, 11), at(7, 12))]
    p = problem(availability=availability, demands=[StudyDemand("a", "maths", 90, at(7, 18))])
    result = run(p)
    assert len(result.blocks) == 2
    assert minutes(result, "a") == 90


def test_blocks_are_90_minutes_with_one_shorter_remainder() -> None:
    """C21: sessions of the maximum length (90) preferred, 30-90 minutes when necessary."""
    result = run(problem(demands=[StudyDemand("a", "maths", 210, at(13, 23, 59))]))
    lengths = sorted(int(b.duration.total_seconds() // 60) for b in result.blocks)
    assert lengths == [30, 90, 90]


def test_overshoot_is_only_the_rounding_to_the_grid() -> None:
    """The work placed exceeds the remaining work only by its rounding to the 15-min grid:
    100 min give 105 (two sessions), never a third session of 30 min beyond it."""
    result = run(problem(demands=[StudyDemand("a", "maths", 100, at(13, 23, 59))]))
    assert minutes(result, "a") == 105 and result.unplanned_minutes == {}


def test_a_remainder_shorter_than_a_session_is_not_planned_nor_reported() -> None:
    """20 min left, or 10 min left beside a locked session: nothing placed, no unplanned work,
    no deadline miss, the plan is complete."""
    locked = PlannedBlock("a", "maths", at(7, 9), at(7, 10, 30), locked=True)
    for p in (
        problem(demands=[StudyDemand("a", "maths", 20, at(7, 23))]),
        problem(demands=[StudyDemand("a", "maths", 100, at(7, 23))], fixed_blocks=[locked]),
    ):
        result = run(p)
        assert [b for b in result.blocks if b not in p.fixed_blocks] == []
        assert result.status is PlanStatus.COMPLETE
        assert (result.unplanned_minutes, result.deadline_misses) == ({}, [])


def test_late_locked_effort_is_reserved_but_does_not_meet_the_deadline() -> None:
    locked = PlannedBlock("a", "maths", at(7, 11), at(7, 12), locked=True)
    result = run(
        problem(
            fixed_blocks=[locked],
            demands=[StudyDemand("a", "maths", 60, at(7, 10), completed_minutes=15)],
        )
    )
    assert result.blocks == [locked]
    assert result.status is PlanStatus.PARTIAL
    assert result.deadline_misses == ["a"]
    effort = result.study_effort["a"]
    assert (
        effort.reserved_minutes,
        effort.before_deadline_minutes,
        effort.after_deadline_minutes,
    ) == (60, 0, 60)
    assert (effort.remaining_minutes, effort.unplanned_minutes, effort.completed_minutes) == (
        60,
        0,
        15,
    )


def test_blocks_stay_in_availability_and_outside_busy_time() -> None:
    busy = [Interval(at(7, 9), at(7, 18))]
    p = problem(
        availability=windows(7, 7), busy=busy, demands=[StudyDemand("a", "a", 240, at(7, 23))]
    )
    result = run(p)
    assert minutes(result, "a") == 180  # 08:00-09:00 and 18:00-20:00 only
    assert all(not b.interval.overlaps(busy[0]) for b in result.blocks)
    assert result.unplanned_minutes == {"a": 60}
    assert result.deadline_misses == ["a"]


def test_no_work_after_a_deadline() -> None:
    """C30: the feasible part is planned, never anything after the deadline."""
    p = problem(demands=[StudyDemand("a", "a", 30 * 60, at(8, 23, 59))])
    result = run(p)
    assert all(utc(b.end) <= utc(at(8, 23, 59)) for b in result.blocks)
    assert result.unplanned_minutes["a"] > 0
    assert result.deadline_misses == ["a"]


def test_no_daily_study_cap_beyond_the_availability() -> None:
    """C20: no six-hour limit; the configured availability is the only bound."""
    p = problem(availability=windows(7, 7, 8, 20), demands=[StudyDemand("a", "a", 540, at(7, 23))])
    assert minutes(run(p), "a") == 540


def test_no_per_subject_daily_count() -> None:
    """C23: one subject may get many sessions a day when it needs them."""
    p = problem(availability=windows(7, 7), demands=[StudyDemand("a", "maths", 450, at(7, 23))])
    result = run(p)
    assert len(result.blocks) == 5 and result.unplanned_minutes == {}


def test_break_between_sessions_when_room() -> None:
    """C27: a 15-minute break between study sessions is preferred."""
    p = problem(
        availability=windows(7, 7, 8, 15),
        demands=[
            StudyDemand("a", "maths", 180, at(7, 23)),
            StudyDemand("b", "chimie", 180, at(7, 23)),
        ],
    )
    blocks = sorted(run(p).blocks, key=lambda b: utc(b.start))
    gaps = [utc(n.start) - utc(b.end) for b, n in itertools.pairwise(blocks)]
    assert len(blocks) == 4 and all(g >= timedelta(minutes=15) for g in gaps)


def test_consecutive_sessions_when_necessary() -> None:
    """C27: the break gives way when the time is needed."""
    p = problem(availability=windows(7, 7, 8, 11), demands=[StudyDemand("a", "a", 180, at(7, 23))])
    assert minutes(run(p), "a") == 180


def test_sessions_of_one_task_do_not_follow_each_other_when_another_can() -> None:
    """C22: two sessions of the same task are not back to back when another task can come
    between; two tasks are two demands, whatever their titles (no cost at all here)."""
    p = problem(
        availability=windows(7, 7, 8, 13),
        demands=[
            StudyDemand("a", "Chimie", 180, at(7, 23)),
            StudyDemand("b", "Chimie", 90, at(7, 23)),
        ],
    )
    result = run(p)
    order = [b.task_id for b in sorted(result.blocks, key=lambda b: utc(b.start))]
    assert order == ["a", "b", "a"] and result.objective == 0


def test_work_is_distributed_regularly_until_the_deadline() -> None:
    """C13: regular distribution rather than everything as early as possible."""
    p = problem(demands=[StudyDemand("a", "a", 360, at(10, 23, 59))])
    per_day: dict[date, int] = {}
    for b in run(p).blocks:
        day = b.start.astimezone(TZ).date()
        per_day[day] = per_day.get(day, 0) + int(b.duration.total_seconds() // 60)
    assert len(per_day) == 4 and max(per_day.values()) == 90


def test_task_without_deadline_has_no_artificial_deadline() -> None:
    """C24: the work uses the available time; what does not fit is unplanned, never a miss."""
    p = problem(
        availability=windows(7, 7, 8, 11), demands=[StudyDemand("free", "lecture", 600, None)]
    )
    result = run(p)
    assert minutes(result, "free") == 180 and result.unplanned_minutes == {"free": 420}
    assert result.deadline_misses == []


@pytest.mark.parametrize("order", [1, -1], ids=["due-first", "due-last"])
def test_work_with_a_deadline_takes_the_only_slot_first(order: int) -> None:
    """C24, decision of the user (03/12): one slot (9:00-10:30) for two tasks of 90 minutes,
    one due that day, one without deadline: the work due takes it (a tie-break of the unplaced
    weight, ``UNPLANNED_DUE_PER_MINUTE``), whatever the order of the demands."""
    demands = [StudyDemand("due", "maths", 90, at(7, 23)), StudyDemand("free", "lecture", 90, None)]
    p = problem(availability=[Interval(at(7, 9), at(7, 10, 30))], demands=demands[::order])
    result = run(p)
    assert (minutes(result, "due"), minutes(result, "free")) == (90, 0)
    assert result.unplanned_minutes == {"free": 90} and result.deadline_misses == []


@pytest.mark.parametrize("order", [1, -1], ids=["due-first", "due-last"])
def test_a_task_session_with_a_deadline_takes_the_only_slot_first(order: int) -> None:
    """The same tie-break for task sessions (``FlexibleActivity.due``): one hour for two."""
    sessions = [
        FlexibleActivity(name, name, timedelta(minutes=60), at(8, 9), at(8, 10), due=due)
        for name, due in (("due", True), ("free", False))
    ]
    result = run(problem(activities=sessions[::order]))
    assert [a.activity_id for a in result.activities] == ["due"] and result.unplaced == ["free"]


def test_fixed_blocks_are_kept_and_count_toward_the_work() -> None:
    kept = PlannedBlock("a", "a", at(7, 9), at(7, 10, 30), locked=True)
    result = run(problem(demands=[StudyDemand("a", "a", 180, at(13, 23))], fixed_blocks=[kept]))
    assert kept in result.blocks and minutes(result, "a") == 180


def test_dst_change_keeps_the_local_quarter_hour_grid() -> None:
    start = datetime(2027, 3, 27, 0, tzinfo=TZ)
    p = PlanningProblem(
        horizon=Interval(start, start + timedelta(days=2)),
        timezone=TZ,
        availability=[
            Interval(datetime(2027, 3, d, 8, tzinfo=TZ), datetime(2027, 3, d, 12, tzinfo=TZ))
            for d in (27, 28)
        ],
        busy=[],
        demands=[StudyDemand("a", "a", 360, datetime(2027, 3, 28, 23, tzinfo=TZ))],
    )
    for block in run(p).blocks:
        local = block.start.astimezone(TZ)
        assert local.minute % 15 == 0 and 8 <= local.hour < 12


# --- stability (C10) ------------------------------------------------------------------------------


def test_identical_replan_keeps_every_block() -> None:
    p = problem(
        demands=[StudyDemand("a", "a", 360, at(11, 23)), StudyDemand("b", "b", 270, at(12, 23))]
    )
    first = run(p)
    second = run(replace(p, previous_blocks=list(first.blocks)))
    assert {(b.task_id, b.start) for b in second.blocks} == {
        (b.task_id, b.start) for b in first.blocks
    }


def test_a_new_commitment_moves_only_the_affected_block() -> None:
    p = problem(demands=[StudyDemand("a", "a", 360, at(11, 23))])
    first = run(p)
    hit = first.blocks[0]
    second = run(replace(p, previous_blocks=list(first.blocks), busy=[hit.interval]))
    kept = {(b.task_id, b.start) for b in first.blocks} & {
        (b.task_id, b.start) for b in second.blocks
    }
    assert len(kept) == len(first.blocks) - 1


def test_moving_is_cheaper_further_in_time() -> None:
    weights = [stability_weight(days) for days in range(0, 14)]
    assert weights == sorted(weights, reverse=True) and weights[0] == STABILITY_COST
    assert weights[1] > weights[7] > weights[13] > 0


# --- flexible activities ---


def wanted(*spans: tuple[datetime, datetime], **kw: Any) -> SoftCondition:
    """A wanted soft condition over these spans (weight ``PREFERRED_WEIGHT`` by default)."""
    return SoftCondition(
        kw.pop("weight", PREFERRED_WEIGHT), True, tuple(Interval(*s) for s in spans), **kw
    )


def test_activity_uses_its_preferred_time() -> None:
    item = training(conditions=(wanted((at(8, 18), at(8, 19))),))
    result = run(problem(activities=[item]))
    (placed,) = result.activities
    assert (placed.start, placed.end) == (at(8, 18), at(8, 18) + item.duration)


def test_activity_without_room_is_unplaced_not_forced() -> None:
    item = training(earliest_start=at(8, 10), latest_end=at(8, 11))
    result = run(problem(activities=[item], busy=[Interval(at(8, 10), at(8, 10, 30))]))
    assert result.unplaced == ["t"] and result.status is PlanStatus.PARTIAL


def test_allowed_intervals_are_hard() -> None:
    allowed = (Interval(at(8, 7), at(8, 9)),)
    result = run(problem(activities=[training(allowed=allowed)]))
    assert allowed[0].contains(Interval(result.activities[0].start, result.activities[0].end))


def test_coach_order() -> None:
    """C28: the coach's order: never before the end of the activity it follows."""
    first = training("a", earliest_start=at(7, 6), latest_end=at(13, 22))
    second = training("b", earliest_start=at(7, 6), latest_end=at(13, 22), after=("a",))
    result = run(problem(activities=[second, first]))
    placed = {p.activity_id: p for p in result.activities}
    assert utc(placed["a"].end) <= utc(placed["b"].start)


def test_coach_order_survives_absent_middle_session() -> None:
    """The order holds between the sessions placed when one in the middle is absent: every
    pair, not only the adjacent ones."""
    items = [
        training("a", earliest_start=at(8, 11), latest_end=at(8, 12)),
        training("b", allowed=(), after=("a",)),
        training("c", earliest_start=at(8, 9), latest_end=at(8, 10), after=("a", "b")),
    ]
    result = run(problem(activities=items))
    assert "b" in result.unplaced
    assert len(result.activities) == 1


def test_an_order_on_an_activity_not_placed_here_is_ignored() -> None:
    """A predecessor locked, fixed or done is not a flexible activity of the problem."""
    item = training("b", earliest_start=at(8, 9), latest_end=at(8, 10), after=("locked",))
    assert run(problem(activities=[item])).unplaced == []


def test_training_avoids_the_dark_but_is_not_forbidden_there() -> None:
    """The daylight condition of one day (wanted, ``DAYLIGHT_WEIGHT``): kept in daylight when
    possible, placed in the dark otherwise; it concerns only the sessions of its day."""
    light = wanted(
        (at(8, 8, 30), at(8, 16, 40)), weight=DAYLIGHT_WEIGHT, days=(Interval(at(8, 0), at(9, 0)),)
    )
    day = run(problem(activities=[training(conditions=(light,))]))
    start = day.activities[0].start
    assert at(8, 8, 30) <= start and utc(day.activities[0].end) <= utc(at(8, 16, 40))
    night = training(earliest_start=at(8, 18), latest_end=at(8, 21), conditions=(light,))
    assert run(problem(activities=[night])).unplaced == []
    other_day = training(
        earliest_start=at(9, 18),
        latest_end=at(9, 21),
        conditions=(light,),
        previous_start=at(9, 18),
    )
    assert run(problem(activities=[other_day])).activities[0].start == at(9, 18)


def test_a_dated_condition_concerns_only_its_days() -> None:
    """A wanted condition dated Tuesday does not pull a Wednesday session (no cost there)."""
    tuesday = wanted((at(8, 9), at(8, 10)), days=(Interval(at(8, 0), at(9, 0)),))
    item = training(earliest_start=at(9, 17), latest_end=at(9, 19), conditions=(tuesday,))
    assert condition_cost(_soft(tuesday), *minutes_of(at(9, 17), at(9, 18))) == 0
    assert run(problem(activities=[item])).activities[0].start.date() == date(2026, 12, 9)


def test_two_conditions_each_count_and_ranges_are_alternatives() -> None:
    """The ranges of one condition: one of them suffices; two conditions: each counts."""
    either = wanted((at(8, 9), at(8, 10)), (at(8, 15), at(8, 16)))
    afternoon = wanted((at(8, 14), at(8, 17)))
    result = run(problem(activities=[training(conditions=(either, afternoon))]))
    assert result.activities[0].start == at(8, 15)


def test_an_avoided_soft_condition_costs_its_overlap() -> None:
    avoided = SoftCondition(PREFERRED_WEIGHT, False, (Interval(at(8, 0), at(8, 21)),))
    item = training(earliest_start=at(8, 20), latest_end=at(8, 22), conditions=(avoided,))
    assert run(problem(activities=[item])).activities[0].start == at(8, 21)
    soft = _soft(avoided)
    assert condition_cost(soft, *minutes_of(at(8, 20, 30), at(8, 21, 30))) == (
        PREFERRED_WEIGHT + 30 * CONDITION_PER_MINUTE
    )


def test_the_distance_to_a_wanted_condition_counts_across_days() -> None:
    """Outside its ranges, a session pays the weight and 10 per minute it must move to fit in
    the nearest one, the day before or after included."""
    monday = wanted((at(7, 9), at(7, 10)))
    soft = _soft(monday)
    assert condition_cost(soft, *minutes_of(at(7, 9), at(7, 10))) == 0
    tuesday = condition_cost(soft, *minutes_of(at(8, 9), at(8, 10)))
    assert tuesday == PREFERRED_WEIGHT + CONDITION_PER_MINUTE * 24 * 60
    heavier = replace(monday, weight=60_000)
    assert condition_cost(_soft(heavier), *minutes_of(at(8, 9), at(8, 10))) == tuesday + 45_000


def _soft(condition: SoftCondition) -> _Soft:
    return _Builder(problem())._soft(condition)


def minutes_of(start: datetime, end: datetime) -> tuple[int, int]:
    clock_ = _Builder(problem()).clock
    return clock_.floor(start), clock_.floor(end)


def test_a_session_of_study_follows_the_soft_conditions() -> None:
    """Preferably in the morning (wanted) and not on Tuesday afternoon (avoided): the study
    lies there when it fits."""
    morning = SoftCondition(
        PREFERRED_WEIGHT, True, tuple(Interval(at(d, 8), at(d, 12)) for d in range(1, 21))
    )
    afternoon = SoftCondition(PREFERRED_WEIGHT, False, (Interval(at(8, 12), at(8, 20)),))
    p = problem(
        horizon=Interval(at(8, 0), at(8, 23)),
        demands=[StudyDemand("s", "maths", 180, at(8, 23))],
        study_conditions=[morning, afternoon],
    )
    result = run(p)
    assert minutes(result, "s") == 180
    assert all(at(8, 8) <= b.start and utc(b.end) <= utc(at(8, 12)) for b in result.blocks)


@pytest.mark.parametrize("seed", range(10))
def test_the_linear_cost_of_a_study_session_is_the_cost_of_a_condition(seed: int) -> None:
    """The linear form of a soft condition on a study session of variable start and length
    (``_Builder._condition``) costs exactly ``condition_cost`` (design-D ``check_linear.py``):
    random ranges around the day, wanted or avoided, dated or not, the session forced to a
    random start and length."""
    rnd = random.Random(seed)  # noqa: S311 - reproducible cases, not security
    for _ in range(30):
        day = rnd.randrange(8, 12)
        spans = []
        for _ in range(rnd.randint(1, 3)):
            begins = at(rnd.randrange(day - 1, day + 2), rnd.randrange(0, 22))
            spans.append(Interval(begins, begins + timedelta(minutes=rnd.randrange(15, 600, 15))))
        dated = rnd.random() < 0.3
        other = day + rnd.choice((0, 1))  # its day, or the next one (not concerned)
        days = (Interval(at(other, 0), at(other + 1, 0)),) if dated else None
        condition = SoftCondition(
            rnd.choice((1, PREFERRED_WEIGHT)), rnd.random() < 0.5, tuple(spans), days
        )
        builder = _Builder(problem())
        soft, model = builder._soft(condition), builder.model
        begin = builder.clock.floor(at(day, rnd.randrange(6, 20), rnd.choice((0, 15, 30, 45))))
        length = rnd.randrange(30, 91, 15)
        start = model.new_int_var(begin, begin, "start")
        end = model.new_int_var(begin + length, begin + length, "end")
        present = model.new_bool_var("present")
        model.add(present == 1)
        demand = StudyDemand("s", "maths", length, None)
        block = _Block(demand, day - 7, present, start, end, end, start, start)
        builder._condition(soft, block, "t")
        model.minimize(cp_model.LinearExpr.sum(builder.penalties))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        assert solver.solve(model) == cp_model.OPTIMAL
        found = round(solver.objective_value)
        assert found == condition_cost(soft, begin, begin + length), (condition, begin, length)


def test_no_category_is_planned_before_another() -> None:
    """C25: one model: a training that could take the only study slot goes elsewhere, so the
    study fits too."""
    slot = Interval(at(8, 9), at(8, 10, 30))
    result = run(
        problem(
            horizon=Interval(at(8, 0), at(8, 23)),
            availability=[slot],
            demands=[StudyDemand("s", "maths", 90, at(8, 10, 30))],
            activities=[training(earliest_start=at(8, 9))],
        )
    )
    assert minutes(result, "s") == 90 and result.unplaced == []
    assert not Interval(result.activities[0].start, result.activities[0].end).overlaps(slot)


# --- objective balance ---


def test_preferences_never_outweigh_placing_work() -> None:
    """Placing dominates every preference and stability cost together, whatever the weights
    (C9, C24): a 15-minute session placed against a huge wanted condition far away."""
    far = wanted((at(13, 9), at(13, 10)), weight=10**9)
    item = training(earliest_start=at(8, 9), latest_end=at(8, 10), duration=timedelta(minutes=15))
    result = run(problem(activities=[item, replace(item, activity_id="u", conditions=(far,))]))
    assert result.unplaced == [] and len(result.activities) == 2


def test_lower_bound() -> None:
    assert objective_lower_bound({"a": 180, "b": 0}, 90) == 0
    assert objective_lower_bound({"a": 210, "b": 165}, 90) == 2 * SHORT_BLOCK_COST


def test_two_week_realistic_plan_is_complete_in_time() -> None:
    subjects = [f"s{i}" for i in range(6)]
    classes = [
        Interval(at(d, 10), at(d, 12)) for d in range(7, 21) if date(2026, 12, d).weekday() < 5
    ]
    p = PlanningProblem(
        horizon=Interval(at(7, 0), at(20, 23, 59)),
        timezone=TZ,
        availability=windows(7, 20),
        busy=classes,
        demands=[StudyDemand(s, s, 600, at(20, 23, 59)) for s in subjects],
        activities=[
            training(f"t{d}", earliest_start=at(d, 6), latest_end=at(d + 2, 22))
            for d in (7, 10, 14, 17)
        ],
    )
    began = clock.monotonic()
    result = run(p, seconds=10)
    assert clock.monotonic() - began < 15
    assert result.status is PlanStatus.COMPLETE, (result.unplanned_minutes, result.unplaced)


def test_the_greedy_places_study_under_two_disjoint_wanted_conditions() -> None:
    """« Plutôt mardi » and « plutôt jeudi », two conditions: no time is free of every cost,
    yet the greedy hints still place the work (D1 review, M5)."""
    tuesday = SoftCondition(PREFERRED_WEIGHT, True, (Interval(at(8, 8), at(8, 20)),))
    thursday = SoftCondition(PREFERRED_WEIGHT, True, (Interval(at(10, 8), at(10, 20)),))
    p = problem(
        demands=[StudyDemand("s", "maths", 180, at(11, 23))],
        study_conditions=[tuesday, thursday],
    )
    builder = _Builder(p)
    builder.build()
    builder.warm_start()
    proto = builder.model.proto.solution_hint
    hinted = dict(zip(proto.vars, proto.values, strict=True))
    assert sum(hinted.get(b.present.index, 0) for b in builder.blocks) == 2  # 2 x 90 min
