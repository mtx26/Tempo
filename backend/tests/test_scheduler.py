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
    BRIEF_SESSION_COST,
    CONDITION_PER_MINUTE,
    DAYLIGHT_WEIGHT,
    PREFERRED_WEIGHT,
    SHORT_BLOCK_COST,
    STABILITY_COST,
)
from tempo.scheduler.model import (
    Demand,
    PlanningProblem,
    PlanResult,
    PlanStatus,
    Session,
    SoftCondition,
    split,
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
from tests.test_scheduler_travel import still

TZ = ZoneInfo("Europe/Brussels")


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def windows(first: int, last: int, start: int = 8, end: int = 20) -> list[Interval]:
    return [Interval(at(d, start), at(d, end)) for d in range(first, last + 1)]


def study(
    demand: str,
    subject: str,
    minutes: int,
    target: datetime | None,
    not_before: datetime | None = None,
    **kw: Any,
) -> Demand:
    """Study work: split in sessions of 30 to 90 minutes, in the study windows of ``problem``
    unless ``allowed`` is given."""
    return Demand(
        demand,
        subject,
        minutes,
        30,
        90,
        not_before or at(7, 0),
        target,
        **{"allowed": STUDY_WINDOWS, **kw},
    )


STUDY_WINDOWS = (Interval(at(7, 0), at(13, 23, 59)),)
"""Marks a study demand whose allowed time is the study windows of ``problem``."""


def block(
    demand: str, subject: str, start: datetime, end: datetime, *, held: bool = False
) -> Session:
    """A session of ``demand`` (``held``: kept as it is)."""
    return Session(demand, subject, start, end, held=held, ref=f"block:{demand}" if held else None)


def problem(**overrides: Any) -> PlanningProblem:
    """The problem of a week: the study demands (``demands``) in ``availability`` (8:00-20:00
    by default) with the ``study_conditions`` and their ``previous_blocks``, the other
    demands (``activities``), the sessions kept (``fixed_blocks``); no journey (``still``)."""
    availability = tuple(overrides.pop("availability", windows(7, 13)))
    softs = tuple(overrides.pop("study_conditions", ()))
    previous = overrides.pop("previous_blocks", [])
    studies = [
        replace(
            d,
            allowed=availability if d.allowed is STUDY_WINDOWS else d.allowed,
            conditions=d.conditions or softs,
            previous=d.previous or tuple(b.interval for b in previous if b.demand == d.id),
        )
        for d in overrides.pop("demands", [])
    ]
    values: dict[str, Any] = {
        "horizon": Interval(at(7, 0), at(13, 23, 59)),
        "timezone": TZ,
        "busy": [],
        "demands": studies + overrides.pop("activities", []),
        "fixed": overrides.pop("fixed_blocks", []),
    }
    values.update(overrides)
    values.setdefault("travel", still(values["horizon"].start))
    return PlanningProblem(**values)


def again(p: PlanningProblem, result: PlanResult, **overrides: Any) -> PlanningProblem:
    """``p`` once ``result`` is published (its sessions are the previous ones)."""
    demands = [
        replace(d, previous=tuple(s.interval for s in result.sessions if s.demand == d.id))
        for d in p.demands
    ]
    return replace(p, demands=demands, **overrides)


def run(p: PlanningProblem, seconds: float = 10) -> PlanResult:
    result = solve(p, time_limit_seconds=seconds)
    assert result.status is not PlanStatus.NO_SOLUTION
    assert validate_plan(p, result) == []
    return result


def blocks(result: PlanResult) -> list[Session]:
    """The sessions of the families and those kept."""
    return [s for s in result.sessions if s.ref is None or s.held]


def placed(result: PlanResult) -> list[Session]:
    """The sessions placed at enumerated starts."""
    return [s for s in result.sessions if s.ref is not None and not s.held]


def minutes(result: PlanResult, task: str) -> int:
    return sum(s.minutes for s in result.sessions if s.demand == task)


def training(activity_id: str = "t", **kw: Any) -> Demand:
    """A training of one block (60 minutes by default) in its window on the 8th."""
    duration = kw.pop("duration", timedelta(minutes=60))
    length = int(duration.total_seconds() // 60)
    previous = kw.pop("previous_start", None)
    values: dict[str, Any] = {
        "title": "Entraînement",
        "start": kw.pop("earliest_start", at(8, 0)),
        "end": kw.pop("latest_end", at(8, 23, 59)),
        "previous": () if previous is None else (Interval(previous, previous + duration),),
    }
    values.update(kw)
    values.setdefault("allowed", (Interval(values["start"], values["end"] or at(13, 23, 59)),))
    return Demand(activity_id, minutes=length, low=length, high=length, **values)


# --- study blocks --------------------------------------------------------------------------------


def test_study_splits_across_disjoint_windows_without_crossing_gap() -> None:
    availability = [Interval(at(7, 9), at(7, 10)), Interval(at(7, 11), at(7, 12))]
    p = problem(availability=availability, demands=[study("a", "maths", 90, at(7, 18))])
    result = run(p)
    assert len(blocks(result)) == 2
    assert minutes(result, "a") == 90


def test_blocks_are_90_minutes_with_a_shared_remainder() -> None:
    """C21: sessions of the maximum length (90) preferred, 30-90 minutes when necessary. The
    rest of 30 is not left as a session shorter than half the longest: it is shared with the
    session before it (issue #47; 30 + 90 + 90 before), the days as even as they can be."""
    result = run(problem(demands=[study("a", "maths", 210, at(13, 23, 59))]))
    lengths = sorted(int(b.duration.total_seconds() // 60) for b in blocks(result))
    assert lengths == [60, 60, 90]


def test_work_that_only_fits_small_gaps_takes_one_session_a_gap() -> None:
    """Issue #47: with no shortest session, three hours that only fit six gaps of half an hour
    in one day are all placed, one session a gap."""
    gaps = tuple(Interval(at(8, hour), at(8, hour, 30)) for hour in range(9, 15))
    work = replace(study("a", "maths", 180, at(8, 23, 59)), low=1, high=120, allowed=gaps)
    result = run(problem(demands=[work]))
    assert sorted(int(b.duration.total_seconds() // 60) for b in blocks(result)) == [30] * 6
    assert not result.unplanned_minutes


def test_overshoot_is_only_the_rounding_to_the_grid() -> None:
    """The work placed exceeds the remaining work only by its rounding to the 15-min grid:
    100 min give 105 (two sessions), never a third session of 30 min beyond it."""
    result = run(problem(demands=[study("a", "maths", 100, at(13, 23, 59))]))
    assert minutes(result, "a") == 105 and result.unplanned_minutes == {}


def test_a_remainder_shorter_than_a_session_is_not_planned_nor_reported() -> None:
    """20 min left, or 10 min left beside a held session: nothing placed, no unplanned work,
    no deadline miss, the plan is complete."""
    held = block("a", "maths", at(7, 9), at(7, 10, 30), held=True)
    for p in (
        problem(demands=[study("a", "maths", 20, at(7, 23))]),
        problem(demands=[study("a", "maths", 10, at(7, 23))], fixed_blocks=[held]),
    ):
        result = run(p)
        assert [b for b in blocks(result) if b not in p.fixed] == []
        assert result.status is PlanStatus.COMPLETE
        assert (result.unplanned_minutes, result.deadline_misses) == ({}, [])


def test_late_held_effort_is_reserved_but_does_not_meet_the_deadline() -> None:
    held = block("a", "maths", at(7, 11), at(7, 12), held=True)
    result = run(
        problem(
            fixed_blocks=[held],
            demands=[study("a", "maths", 0, at(7, 10))],  # all of it held
        )
    )
    assert blocks(result) == [held]
    assert result.status is PlanStatus.PARTIAL
    assert result.deadline_misses == ["a"]
    effort = result.effort["a"]
    assert (
        effort.reserved_minutes,
        effort.before_deadline_minutes,
        effort.after_deadline_minutes,
    ) == (60, 0, 60)
    assert (effort.remaining_minutes, effort.unplanned_minutes) == (60, 0)


def test_blocks_stay_in_availability_and_outside_busy_time() -> None:
    busy = [Interval(at(7, 9), at(7, 18))]
    p = problem(availability=windows(7, 7), busy=busy, demands=[study("a", "a", 240, at(7, 23))])
    result = run(p)
    assert minutes(result, "a") == 180  # 08:00-09:00 and 18:00-20:00 only
    assert all(not b.interval.overlaps(busy[0]) for b in blocks(result))
    assert result.unplanned_minutes == {"a": 60}
    assert result.deadline_misses == ["a"]


def test_no_study_where_the_strict_conditions_leave_no_time() -> None:
    """No allowed interval left (``allowed=()``) is not the whole window: nothing is placed,
    the work is left unplanned (as the empty study availability before D2)."""
    p = problem(availability=(), demands=[study("a", "a", 120, at(9, 23))])
    result = run(p)
    assert result.sessions == []
    assert result.unplanned_minutes == {"a": 120}


def test_no_work_after_a_deadline() -> None:
    """C30: the feasible part is planned, never anything after the deadline."""
    p = problem(demands=[study("a", "a", 30 * 60, at(8, 23, 59))])
    result = run(p)
    assert all(utc(b.end) <= utc(at(8, 23, 59)) for b in blocks(result))
    assert result.unplanned_minutes["a"] > 0
    assert result.deadline_misses == ["a"]


def test_no_daily_study_cap_beyond_the_availability() -> None:
    """C20: no six-hour limit; the configured availability is the only bound."""
    p = problem(availability=windows(7, 7, 8, 20), demands=[study("a", "a", 540, at(7, 23))])
    assert minutes(run(p), "a") == 540


def test_no_per_subject_daily_count() -> None:
    """C23: one subject may get many sessions a day when it needs them."""
    p = problem(availability=windows(7, 7), demands=[study("a", "maths", 450, at(7, 23))])
    result = run(p)
    assert len(blocks(result)) == 5 and result.unplanned_minutes == {}


def test_break_between_sessions_when_room() -> None:
    """C27: a 15-minute break between study sessions is preferred."""
    p = problem(
        availability=windows(7, 7, 8, 15),
        demands=[
            study("a", "maths", 180, at(7, 23)),
            study("b", "chimie", 180, at(7, 23)),
        ],
    )
    ordered = sorted(blocks(run(p)), key=lambda b: utc(b.start))
    gaps = [utc(n.start) - utc(b.end) for b, n in itertools.pairwise(ordered)]
    assert len(ordered) == 4 and all(g >= timedelta(minutes=15) for g in gaps)


def test_consecutive_sessions_when_necessary() -> None:
    """C27: the break gives way when the time is needed."""
    p = problem(availability=windows(7, 7, 8, 11), demands=[study("a", "a", 180, at(7, 23))])
    assert minutes(run(p), "a") == 180


def test_sessions_of_one_task_do_not_follow_each_other_when_another_can() -> None:
    """C22: two sessions of the same task are not back to back when another task can come
    between; two tasks are two demands, whatever their titles (no cost at all here)."""
    p = problem(
        availability=windows(7, 7, 8, 13),
        demands=[
            study("a", "Chimie", 180, at(7, 23)),
            study("b", "Chimie", 90, at(7, 23)),
        ],
    )
    result = run(p)
    order = [b.demand for b in sorted(blocks(result), key=lambda b: utc(b.start))]
    assert order == ["a", "b", "a"] and result.objective == 0


def test_work_is_distributed_regularly_until_the_deadline() -> None:
    """C13: regular distribution rather than everything as early as possible."""
    p = problem(demands=[study("a", "a", 360, at(10, 23, 59))])
    per_day: dict[date, int] = {}
    for b in blocks(run(p)):
        day = b.start.astimezone(TZ).date()
        per_day[day] = per_day.get(day, 0) + int(b.duration.total_seconds() // 60)
    assert len(per_day) == 4 and max(per_day.values()) == 90


def test_task_without_deadline_has_no_artificial_deadline() -> None:
    """C24: the work uses the available time; what does not fit is unplanned, never a miss."""
    p = problem(availability=windows(7, 7, 8, 11), demands=[study("free", "lecture", 600, None)])
    result = run(p)
    assert minutes(result, "free") == 180 and result.unplanned_minutes == {"free": 420}
    assert result.deadline_misses == []


@pytest.mark.parametrize("order", [1, -1], ids=["due-first", "due-last"])
def test_work_with_a_deadline_takes_the_only_slot_first(order: int) -> None:
    """C24, decision of the user (03/12): one slot (9:00-10:30) for two tasks of 90 minutes,
    one due that day, one without deadline: the work due takes it, whatever the order of the
    demands."""
    demands = [study("due", "maths", 90, at(7, 23)), study("free", "lecture", 90, None)]
    p = problem(availability=[Interval(at(7, 9), at(7, 10, 30))], demands=demands[::order])
    result = run(p)
    assert (minutes(result, "due"), minutes(result, "free")) == (90, 0)
    assert result.unplanned_minutes == {"free": 90} and result.deadline_misses == []


@pytest.mark.parametrize("order", [1, -1], ids=["due-first", "due-last"])
def test_a_task_session_with_a_deadline_takes_the_only_slot_first(order: int) -> None:
    """The same for an activity of one block: one hour for
    two, the one without deadline allowed only then too."""
    hour = (Interval(at(8, 9), at(8, 10)),)
    sessions = [
        training("due", earliest_start=at(8, 9), latest_end=at(8, 10)),
        training("free", earliest_start=at(8, 9), latest_end=None, allowed=hour),
    ]
    result = run(problem(activities=sessions[::order]))
    assert [a.demand for a in placed(result)] == ["due"] and result.unplaced == ["free"]


@pytest.mark.parametrize("order", [1, -1], ids=["near-first", "near-last"])
def test_the_nearest_deadline_passes_first_even_when_less_is_placed(order: int) -> None:
    """Decision of the user (23/12, #60): one slot of two hours, 90 minutes due that day or
    120 due the next: the nearest deadline takes it, whatever the category and though fewer
    minutes are placed."""
    slot = (Interval(at(8, 9), at(8, 11)),)
    sessions = [
        training(
            "near",
            duration=timedelta(minutes=90),
            training=True,
            latest_end=at(8, 23),
            allowed=slot,
        ),
        training("far", duration=timedelta(minutes=120), latest_end=at(9, 23), allowed=slot),
    ]
    result = run(problem(activities=sessions[::order]))
    assert [a.demand for a in placed(result)] == ["near"] and result.unplaced == ["far"]


def test_many_deadlines_too_much_work_still_fill_the_time() -> None:
    """Six examinations every other day, more work than time: what is missing goes to the
    latest ones, and hardly any time stays free (a search a deadline left the last ones out,
    their time free)."""
    days = [Interval(at(d, 8), at(d, 18)) for d in range(7, 13)]
    demands = [study(f"e{k}", f"e{k}", 900, at(8 + k, 8)) for k in range(6)]
    result = run(problem(availability=days, demands=demands))
    assert minutes(result, "e0") + minutes(result, "e1") >= 1050  # of 1200
    assert sum(b.minutes for b in blocks(result)) >= 3000 and result.objective is not None


@pytest.mark.parametrize("others", [18, 62], ids=["20", "64"])
def test_the_nearest_deadline_passes_first_among_many(others: int) -> None:
    """The order stays strict however many deadlines there are: 30 minutes due first against
    240 due next in one slot, beside other deadlines already met."""
    slot = (Interval(at(7, 8), at(7, 12)),)
    near = training(
        "near",
        duration=timedelta(minutes=30),
        earliest_start=at(7, 0),
        latest_end=at(7, 22),
        allowed=slot,
    )
    far = replace(near, id="far", minutes=240, low=240, high=240, end=at(7, 23))
    met = [
        training(
            f"m{k}",
            duration=timedelta(minutes=15),
            latest_end=at(8 + k // 15, 8 + k % 15),
            allowed=(Interval(at(8 + k // 15, 7 + k % 15), at(8 + k // 15, 8 + k % 15)),),
        )
        for k in range(others)
    ]
    assert run(problem(activities=[near, far, *met])).unplaced == ["far"]


def test_what_can_never_be_placed_moves_nothing_of_a_published_plan() -> None:
    """The first goal's plan stays when no deadline can be served better: planned again
    unchanged, every session keeps its time."""
    taken = Interval(at(8, 9), at(8, 10))
    never = training("never", duration=timedelta(minutes=90), allowed=(taken,))
    demands = [study(i, i, 240, at(12, 0)) for i in ("a", "b")]
    first = run(problem(demands=demands, activities=[never]))
    assert first.unplaced == ["never"]
    again = run(problem(demands=demands, activities=[never], previous_blocks=blocks(first)))
    assert {(b.demand, b.start) for b in blocks(again)} == {
        (b.demand, b.start) for b in blocks(first)
    }


def test_days_start_fuller_and_lighten_gradually() -> None:
    """Decision of the user (27/12, #60): neither all at once nor evenly until the eve. Twelve
    hours, six days of up to eight: two hours a day would be even, two days full the earliest."""
    demands = [study(i, i, 180, at(13, 0)) for i in ("a", "b", "c", "d")]
    days = tuple(Interval(at(d, 8), at(d, 18)) for d in range(7, 13))
    result = run(problem(availability=list(days), demands=demands))
    load = [sum(b.minutes for b in blocks(result) if b.start.day == d) for d in range(7, 13)]
    assert sum(load) == 720 and max(load) <= 300
    assert load == sorted(load, reverse=True) and load[-1] == 0


def test_nothing_begins_while_its_preview_is_read_unless_it_must() -> None:
    """The earliest never means at once: a session begun before the user agrees makes the
    preview out of date (15 minutes). The only slot there is stays taken."""
    now = problem().horizon.start
    hours = (Interval(now, now + timedelta(hours=4)),)
    later = run(problem(demands=[study("a", "a", 60, at(13, 0), allowed=hours)]))
    assert timedelta(minutes=15) < blocks(later)[0].start - now <= timedelta(minutes=30)
    only = (Interval(now, now + timedelta(hours=1)),)
    must = run(problem(demands=[study("a", "a", 60, at(13, 0), allowed=only)]))
    assert blocks(must)[0].start == now


def test_fixed_blocks_are_kept_and_count_toward_the_work() -> None:
    kept = block("a", "a", at(7, 9), at(7, 10, 30), held=True)
    result = run(problem(demands=[study("a", "a", 90, at(13, 23))], fixed_blocks=[kept]))
    assert kept in blocks(result) and minutes(result, "a") == 180


def test_dst_change_keeps_the_local_quarter_hour_grid() -> None:
    start = datetime(2027, 3, 27, 0, tzinfo=TZ)
    hours = tuple(
        Interval(datetime(2027, 3, d, 8, tzinfo=TZ), datetime(2027, 3, d, 12, tzinfo=TZ))
        for d in (27, 28)
    )
    p = PlanningProblem(
        horizon=Interval(start, start + timedelta(days=2)),
        timezone=TZ,
        busy=[],
        demands=[study("a", "a", 360, datetime(2027, 3, 28, 23, tzinfo=TZ), start, allowed=hours)],
        travel=still(start),
    )
    for block in blocks(run(p)):
        local = block.start.astimezone(TZ)
        assert local.minute % 15 == 0 and 8 <= local.hour < 12


# --- stability (C10) ------------------------------------------------------------------------------


def test_identical_replan_keeps_every_block() -> None:
    p = problem(demands=[study("a", "a", 360, at(11, 23)), study("b", "b", 270, at(12, 23))])
    first = run(p)
    second = run(again(p, first))
    assert {(b.demand, b.start) for b in blocks(second)} == {
        (b.demand, b.start) for b in blocks(first)
    }


def test_a_new_commitment_moves_only_the_affected_block() -> None:
    p = problem(demands=[study("a", "a", 360, at(11, 23))])
    first = run(p)
    hit = blocks(first)[0]
    second = run(again(p, first, busy=[hit.interval]))
    kept = {(b.demand, b.start) for b in blocks(first)} & {
        (b.demand, b.start) for b in blocks(second)
    }
    assert len(kept) == len(blocks(first)) - 1


@pytest.mark.parametrize("change", ["commitment", "disjoint windows", "new activity"])
def test_a_published_plan_replanned_after_a_change_stays_valid_and_complete(change: str) -> None:
    """The replanning cases of the former scheduler benchmark: from a published plan of three
    subjects around the classes, a commitment over its first session, study windows split in
    two each day, or a new activity: the plan is valid (``run``) and places all the work."""
    classes = [Interval(at(d, 10), at(d, 12)) for d in range(7, 12)]
    p = problem(
        busy=classes,
        demands=[
            study("a", "a", 360, at(11, 23)),
            study("b", "b", 270, at(12, 23)),
            study("c", "c", 180, at(13, 23)),
        ],
    )
    published = again(p, run(p))
    split = tuple(
        part for d in range(7, 14) for part in (windows(d, d, 8, 11)[0], windows(d, d, 16, 20)[0])
    )
    if change == "commitment":
        hit = min((i for d in published.demands for i in d.previous), key=lambda i: utc(i.start))
        changed = replace(published, busy=[*classes, hit])
    elif change == "disjoint windows":
        changed = replace(published, demands=[replace(d, allowed=split) for d in published.demands])
    else:
        changed = replace(published, demands=[*published.demands, training()])
    result = run(changed)
    assert result.unplanned_minutes == {} and result.unplaced == []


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
    (session,) = placed(result)
    assert (session.start, session.end) == (at(8, 18), at(8, 18) + timedelta(minutes=item.minutes))


def test_activity_without_room_is_unplaced_not_forced() -> None:
    item = training(earliest_start=at(8, 10), latest_end=at(8, 11))
    result = run(problem(activities=[item], busy=[Interval(at(8, 10), at(8, 10, 30))]))
    assert result.unplaced == ["t"] and result.status is PlanStatus.PARTIAL


def test_allowed_intervals_are_hard() -> None:
    allowed = (Interval(at(8, 7), at(8, 9)),)
    result = run(problem(activities=[training(allowed=allowed)]))
    assert allowed[0].contains(Interval(placed(result)[0].start, placed(result)[0].end))


def test_a_window_off_the_grid_places_its_session_at_its_start() -> None:
    """A time given off the grid (#43): the window of exactly its length, which no start of the
    15-minute grid fits, places the session at its own start, and the plan stays valid."""
    allowed = (Interval(at(8, 15, 10), at(8, 16, 10)),)
    result = run(problem(activities=[training(allowed=allowed)]))
    assert [(p.start, p.end) for p in placed(result)] == [(at(8, 15, 10), at(8, 16, 10))]


def test_a_window_off_the_grid_and_the_minute_places_nothing() -> None:
    """A window starting between two minutes (from the instant of a request) offers no start of
    its own: as before, its session is not placed and the plan stays valid."""
    allowed = (Interval(at(8, 15, 5) + timedelta(seconds=30), at(8, 16, 10)),)
    result = run(problem(activities=[training(allowed=allowed)]))
    assert result.unplaced == ["t"]


def test_coach_order() -> None:
    """C28: the coach's order: never before the end of the activity it follows."""
    first = training("a", earliest_start=at(7, 6), latest_end=at(13, 22))
    second = training("b", earliest_start=at(7, 6), latest_end=at(13, 22), after=("a",))
    result = run(problem(activities=[second, first]))
    placed_ = {p.demand: p for p in placed(result)}
    assert utc(placed_["a"].end) <= utc(placed_["b"].start)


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
    assert len(placed(result)) == 1


def test_an_order_on_an_activity_not_placed_here_is_ignored() -> None:
    """A predecessor held, fixed or done is not a flexible activity of the problem."""
    item = training("b", earliest_start=at(8, 9), latest_end=at(8, 10), after=("held",))
    assert run(problem(activities=[item])).unplaced == []


def test_training_avoids_the_dark_but_is_not_forbidden_there() -> None:
    """The daylight condition of one day (wanted, ``DAYLIGHT_WEIGHT``): kept in daylight when
    possible, placed in the dark otherwise; it concerns only the sessions of its day."""
    light = wanted(
        (at(8, 8, 30), at(8, 16, 40)), weight=DAYLIGHT_WEIGHT, days=(Interval(at(8, 0), at(9, 0)),)
    )
    day = run(problem(activities=[training(conditions=(light,))]))
    start = placed(day)[0].start
    assert at(8, 8, 30) <= start and utc(placed(day)[0].end) <= utc(at(8, 16, 40))
    night = training(earliest_start=at(8, 18), latest_end=at(8, 21), conditions=(light,))
    assert run(problem(activities=[night])).unplaced == []
    other_day = training(
        earliest_start=at(9, 18),
        latest_end=at(9, 21),
        conditions=(light,),
        previous_start=at(9, 18),
    )
    assert placed(run(problem(activities=[other_day])))[0].start == at(9, 18)


def test_a_dated_condition_concerns_only_its_days() -> None:
    """A wanted condition dated Tuesday does not pull a Wednesday session (no cost there)."""
    tuesday = wanted((at(8, 9), at(8, 10)), days=(Interval(at(8, 0), at(9, 0)),))
    item = training(earliest_start=at(9, 17), latest_end=at(9, 19), conditions=(tuesday,))
    assert condition_cost(_soft(tuesday), *minutes_of(at(9, 17), at(9, 18))) == 0
    assert placed(run(problem(activities=[item])))[0].start.date() == date(2026, 12, 9)


def test_two_conditions_each_count_and_ranges_are_alternatives() -> None:
    """The ranges of one condition: one of them suffices; two conditions: each counts."""
    either = wanted((at(8, 9), at(8, 10)), (at(8, 15), at(8, 16)))
    afternoon = wanted((at(8, 14), at(8, 17)))
    result = run(problem(activities=[training(conditions=(either, afternoon))]))
    assert placed(result)[0].start == at(8, 15)


def test_an_avoided_soft_condition_costs_its_overlap() -> None:
    avoided = SoftCondition(PREFERRED_WEIGHT, False, (Interval(at(8, 0), at(8, 21)),))
    item = training(earliest_start=at(8, 20), latest_end=at(8, 22), conditions=(avoided,))
    assert placed(run(problem(activities=[item])))[0].start == at(8, 21)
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
        demands=[study("s", "maths", 180, at(8, 23))],
        study_conditions=[morning, afternoon],
    )
    result = run(p)
    assert minutes(result, "s") == 180
    assert all(at(8, 8) <= b.start and utc(b.end) <= utc(at(8, 12)) for b in blocks(result))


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
        demand = study("s", "maths", length, None)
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
            demands=[study("s", "maths", 90, at(8, 10, 30))],
            activities=[training(earliest_start=at(8, 9))],
        )
    )
    assert minutes(result, "s") == 90 and result.unplaced == []
    assert not Interval(placed(result)[0].start, placed(result)[0].end).overlaps(slot)


# --- objective balance ---


def test_preferences_never_outweigh_placing_work() -> None:
    """Placing dominates every preference and stability cost together, whatever the weights
    (C9, C24): a 15-minute session placed against a huge wanted condition far away."""
    far = wanted((at(13, 9), at(13, 10)), weight=10**9)
    item = training(earliest_start=at(8, 9), latest_end=at(8, 10), duration=timedelta(minutes=15))
    result = run(problem(activities=[item, replace(item, id="u", conditions=(far,))]))
    assert result.unplaced == [] and len(placed(result)) == 2


def test_lower_bound() -> None:
    """The cost no plan avoids (minutes to place, shortest and longest session): one shorter
    session for a rest; two when the rest is shorter than one session (105 = 75 + 30) or than
    half the longest (210 = 90 + 60 + 60: a brief one alone would cost more, issue #47); work
    shorter than half the longest is one brief session."""
    assert objective_lower_bound([(180, 30, 90), (0, 30, 90)]) == 0
    assert objective_lower_bound([(210, 30, 90), (165, 30, 90)]) == 3 * SHORT_BLOCK_COST
    assert objective_lower_bound([(105, 30, 90)]) == 2 * SHORT_BLOCK_COST
    assert objective_lower_bound([(45, 15, 120)]) == SHORT_BLOCK_COST + BRIEF_SESSION_COST


def test_a_short_rest_is_shared_between_the_last_two_sessions() -> None:
    """Issue #47 (decision of the user, 22/12): a session shorter than half the longest is
    avoided, never forbidden. A rest shorter than that takes from the session before it; work
    that is short altogether stays one session; a shortest session asked for still wins."""
    assert split(600, 15, 120, 15) == [120] * 5
    assert split(135, 15, 120, 15) == [75, 60]  # 2 h 10 on the grid: not 120 + 15
    assert split(255, 15, 120, 15) == [120, 75, 60]
    assert split(45, 15, 120, 15) == [45]
    assert split(180, 15, 120, 15) == [120, 60]  # half the longest is not brief
    assert split(210, 30, 90, 15) == [90, 75, 45]  # bounds asked for follow the rule too
    assert split(135, 60, 120, 15) == [75, 60] and split(105, 90, 120, 15) == [105]
    assert split(45, 60, 120, 15) == [] and split(135, 120, 120, 15) == [120]  # the rest left out


def test_two_week_realistic_plan_is_complete_in_time() -> None:
    subjects = [f"s{i}" for i in range(6)]
    classes = [
        Interval(at(d, 10), at(d, 12)) for d in range(7, 21) if date(2026, 12, d).weekday() < 5
    ]
    p = problem(
        horizon=Interval(at(7, 0), at(20, 23, 59)),
        availability=windows(7, 20),
        busy=classes,
        demands=[study(s, s, 600, at(20, 23, 59)) for s in subjects],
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
        demands=[study("s", "maths", 180, at(11, 23))],
        study_conditions=[tuesday, thursday],
    )
    builder = _Builder(p)
    builder.build()
    builder.warm_start()
    proto = builder.model.proto.solution_hint
    hinted = dict(zip(proto.vars, proto.values, strict=True))
    assert sum(hinted.get(b.present.index, 0) for b in builder.blocks) == 2  # 2 x 90 min


def test_the_start_keeps_published_sessions_that_follow_each_other_without_a_break() -> None:
    """Issue #65: the break between two sessions is a preference, so a published plan may have
    none; the solver still starts from every published session (a plan computed again without
    any change is found again, even when the time runs out)."""
    published = [
        Session("s", "maths", at(8, 8), at(8, 9, 30)),
        Session("s", "maths", at(8, 9, 30), at(8, 11)),  # right after the first one
        Session("s", "maths", at(8, 13), at(8, 14, 30)),
    ]
    p = problem(demands=[study("s", "maths", 270, at(11, 23))], previous_blocks=published)
    builder = _Builder(p)
    builder.build()
    builder.warm_start()
    proto = builder.model.proto.solution_hint
    hinted = dict(zip(proto.vars, proto.values, strict=True))
    g = p.preferences.granularity_minutes
    starts = sorted(
        builder.clock.to_datetime(hinted[b.slot.index] * g)
        for b in builder.blocks
        if hinted.get(b.present.index)
    )
    assert starts == [s.start for s in published]
