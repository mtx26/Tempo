"""The conditions of the schedule (ARCHITECTURE.md §5, §8) at their habitual entry points: set
by ``set_condition`` (or written for the coach and the daylight), read by the planner
(``replan``). Strict ones bound where a flexible session may lie (never a fixed time, a locked
item or a journey); soft ones cost (wanted: outside every range, avoided: inside); the {after}
ranges are the order."""

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.db.models import ActivityRow, ConditionRow, PlanItemRow, ScheduleVersion
from tempo.planning.service import replan
from tests.integration.test_operations import ok
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def plan(session: Session) -> ScheduleVersion:
    return replan(session, FakeRouting(), NOW, TZ, reason="t")


def outing(session: Session, first: datetime, last: datetime, **extra: Any) -> str:
    """A flexible outing of an hour without journey, Tempo choosing its time in the window."""
    created = ok(
        session,
        "create_event",
        title=extra.pop("title", "Sortie"),
        scheduling="flexible",
        duration_minutes=60,
        window_start=first.isoformat(),
        window_end=last.isoformat(),
        travel_to=False,
        travel_back=False,
        **extra,
    )
    return str(created["activity"]["id"])


def start_of(session: Session, activity: str) -> datetime | None:
    row = session.get(ActivityRow, uuid.UUID(activity))
    assert row is not None
    return None if row.start_at is None else row.start_at.astimezone(TZ)


def condition(session: Session, **arguments: Any) -> dict[str, Any]:
    found: dict[str, Any] = ok(session, "set_condition", **arguments)["condition"]
    return found


MORNING = {"days": [3], "start": "09:00", "end": "11:00"}
"""Thursday 10/12 (no class), 09:00-11:00."""


@pytest.mark.parametrize("scope", ["everything", "category", "activity", "dated", "other"])
def test_an_avoided_strict_condition_keeps_its_scope_out_of_its_ranges(
    session: Session, scope: str
) -> None:
    """Everything, one category, one activity or a dated range: never placed there; another
    category is not concerned."""
    seed(session)
    activity = outing(session, at(10, 9), at(10, 12))
    ranges = [{"from": "2026-12-10", "to": "2026-12-10", "start": "09:00", "end": "11:00"}]
    where = {
        "everything": {},
        "category": {"category": "personal"},
        "activity": {"activity_id": activity},
        "dated": {},
        "other": {"category": "training"},
    }[scope]
    used = ranges if scope == "dated" else [MORNING]
    condition(session, wanted=False, strict=True, ranges=used, **where)
    plan(session)
    start = start_of(session, activity)
    assert start is not None
    if scope == "other":
        return
    assert start == at(10, 11)


def test_the_night_keeps_every_flexible_session_out(session: Session) -> None:
    """The night of a new installation (22:00-06:00, avoided strict for everything)."""
    seed(session)
    late = outing(session, at(9, 21), at(9, 23, 30))
    plan(session)
    assert start_of(session, late) == at(9, 21)
    for block in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "session")):
        start, end = block.start_at.astimezone(TZ), block.end_at.astimezone(TZ)
        assert start.hour >= 6 and end <= start.replace(hour=22, minute=0)


def test_an_avoided_strict_condition_never_moves_a_fixed_time_a_lock_or_a_journey(
    session: Session,
) -> None:
    """Wednesday 9/12 06:00-13:00 avoided for everything: the class at 10:00 and its journey
    (09:20 from the club, after the training of Tuesday), a fixed appointment and a locked
    outing stay where they are."""
    seed(session)
    fixed = ok(
        session,
        "create_event",
        title="Dentiste",
        scheduling="fixed",
        start=at(9, 7).isoformat(),
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )["activity"]["id"]
    locked = outing(session, at(9, 6), at(9, 13), locked=True, start=at(9, 12).isoformat())
    wednesday = {"from": "2026-12-09", "to": "2026-12-09", "start": "06:00", "end": "13:00"}
    condition(session, wanted=False, strict=True, ranges=[wednesday])
    version = plan(session)
    assert version.state == "active", version.summary["violations"]
    assert start_of(session, fixed) == at(9, 7) and start_of(session, locked) == at(9, 12)
    journeys = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    assert any(
        (j.destination_id, j.state) == ("campus", "routed")
        and at(9, 6) <= j.start_at.astimezone(TZ) < at(9, 10)
        for j in journeys
    )


def test_work_locked_at_a_time_keeps_its_conditions_for_when_it_is_freed(
    session: Session,
) -> None:
    """§2 (decision of 03/12, for every category, tasks included): a task of one block given a
    time inside the range its strict condition avoids stays there, locked, its condition kept;
    freed (``set_lock``), the next plan applies the condition again."""
    seed(session)
    task = ok(
        session,
        "create_event",
        title="Rapport",
        kind="task",
        duration_minutes=60,
        splittable=False,
        deadline="2026-12-11",
    )["activity"]["id"]
    wednesday = {"from": "2026-12-09", "to": "2026-12-09", "start": "14:00", "end": "18:00"}
    kept = condition(session, wanted=False, strict=True, activity_id=task, ranges=[wednesday])
    ok(session, "update_event", activity_id=task, start=at(9, 15).isoformat())
    plan(session)
    assert start_of(session, task) == at(9, 15)
    assert [c["id"] for c in ok(session, "get_rules")["conditions"]].count(kept["id"]) == 1
    ok(session, "set_lock", target_id=f"activity:{task}", locked=False)
    plan(session)
    start = start_of(session, task)
    assert start is not None and not at(9, 14) - timedelta(hours=1) < start < at(9, 18)


@pytest.mark.parametrize(
    ("ranges", "scope", "expected"),
    [
        ([{"days": [3]}], {}, (10, None)),  # a weekday, for everything: Thursday
        ([{"start": "15:00", "end": "16:00"}], {"activity": True}, (None, 15)),  # hours
        ([{"start": "15:00", "end": "16:00"}], {"category": "personal"}, (None, 15)),
        # Several ranges: one suffices (the outing cannot be on Tuesday).
        (
            [{"days": [1], "start": "09:00"}, {"days": [3], "start": "15:00", "end": "16:00"}],
            {"activity": True},
            (10, 15),
        ),
    ],
)
def test_a_wanted_condition_draws_its_scope(
    session: Session,
    ranges: list[dict[str, Any]],
    scope: dict[str, Any],
    expected: tuple[int | None, int | None],
) -> None:
    seed(session)
    activity = outing(session, at(9, 8), at(11, 20))
    where = {"activity_id": activity} if scope.get("activity") else scope
    condition(session, wanted=True, ranges=ranges, **where)
    plan(session)
    start = start_of(session, activity)
    assert start is not None
    day, hour = expected
    assert day is None or start.day == day
    assert hour is None or start.hour == hour


def test_a_dated_wanted_condition_holds_on_its_days(session: Session) -> None:
    """A period: on Friday 11/12, 15:00-16:00 (it concerns only the sessions of that day)."""
    seed(session)
    activity = outing(session, at(11, 8), at(11, 20))
    friday = {"from": "2026-12-11", "to": "2026-12-11", "start": "15:00", "end": "16:00"}
    condition(session, wanted=True, activity_id=activity, ranges=[friday])
    plan(session)
    assert start_of(session, activity) == at(11, 15)


def test_two_wanted_conditions_each_count(session: Session) -> None:
    seed(session)
    activity = outing(session, at(10, 8), at(10, 20))
    mine = {"activity_id": activity}
    condition(session, wanted=True, ranges=[{"start": "14:00", "end": "17:00"}], **mine)
    condition(session, wanted=True, ranges=[{"start": "15:00", "end": "18:00"}], **mine)
    plan(session)
    start = start_of(session, activity)
    assert start is not None and at(10, 15) <= start <= at(10, 16)  # inside both


def test_a_dated_condition_concerns_only_its_days(session: Session) -> None:
    """A wanted range dated Wednesday does not charge a Thursday session: Thursday 15:00 meets
    the other condition and pays nothing."""
    seed(session)
    activity = outing(session, at(9, 8), at(10, 20))
    mine = {"activity_id": activity}
    wednesday = {"from": "2026-12-09", "to": "2026-12-09", "start": "09:00", "end": "10:00"}
    condition(session, wanted=True, ranges=[wednesday], **mine)
    condition(session, wanted=True, ranges=[{"start": "15:00", "end": "16:00"}], **mine)
    plan(session)
    assert start_of(session, activity) == at(10, 15)


@pytest.mark.parametrize(
    ("morning", "afternoon", "hour"), [(15_000, 60_000, 15), (60_000, 15_000, 9)]
)
def test_the_weight_of_a_condition_arbitrates(
    session: Session, morning: int, afternoon: int, hour: int
) -> None:
    seed(session)
    activity = outing(session, at(10, 8), at(10, 20))
    mine = {"activity_id": activity, "wanted": True}
    condition(session, weight=morning, ranges=[{"start": "09:00", "end": "10:00"}], **mine)
    condition(session, weight=afternoon, ranges=[{"start": "15:00", "end": "16:00"}], **mine)
    plan(session)
    start = start_of(session, activity)
    assert start is not None and start.hour == hour


def test_the_distance_to_a_wanted_condition_counts_across_days(session: Session) -> None:
    """Wanted on Tuesday 15:00-16:00, the outing possible only on Thursday: placed as near as
    possible, at the start of Thursday allowed by the night."""
    seed(session)
    activity = outing(session, at(10, 0), at(10, 23))
    tuesday = [{"days": [1], "start": "15:00", "end": "16:00"}]
    condition(session, wanted=True, activity_id=activity, ranges=tuesday)
    plan(session)
    assert start_of(session, activity) == at(10, 6)


def test_an_avoided_soft_condition_is_a_cost(session: Session) -> None:
    """« Plutôt pas le matin »: placed after it when possible, inside it otherwise."""
    seed(session)
    free = outing(session, at(10, 8), at(10, 14))
    tight = outing(session, at(11, 8), at(11, 9), title="Course")
    condition(session, wanted=False, ranges=[{"start": "06:00", "end": "12:00"}])
    plan(session)
    placed = start_of(session, free)
    assert placed is not None and placed >= at(10, 12) and start_of(session, tight) == at(11, 8)


def test_the_order_survives_an_absent_session_and_ignores_a_locked_one(session: Session) -> None:
    """Never before the end of the earlier sessions, those placed: the middle one waits for its
    duration (to confirm) and the order of the others holds; a locked predecessor is a fixed
    commitment, not ordered."""
    seed(session)
    first = outing(session, at(10, 15), at(10, 18), title="Première")
    middle = outing(session, at(9, 8), at(11, 20), title="Milieu")
    last = outing(session, at(9, 8), at(11, 20), title="Dernière")
    row = session.get(ActivityRow, uuid.UUID(middle))
    assert row is not None
    row.status, row.duration_minutes = "to_confirm", None
    after = [{"after": first}, {"after": middle}]
    condition(session, wanted=False, strict=True, activity_id=last, ranges=after)
    condition(session, wanted=True, activity_id=last, ranges=[{"days": [2], "start": "09:00"}])
    plan(session)
    placed, before = start_of(session, last), start_of(session, first)
    assert placed is not None and before is not None and placed >= before + timedelta(hours=1)
    locked = outing(session, at(11, 15), at(11, 17), locked=True, start=at(11, 15).isoformat())
    other = outing(session, at(11, 8), at(11, 20), title="Après le verrou")
    condition(session, wanted=False, strict=True, activity_id=other, ranges=[{"after": locked}])
    condition(session, wanted=True, activity_id=other, ranges=[{"start": "09:00", "end": "10:00"}])
    plan(session)
    assert start_of(session, other) == at(11, 9)  # before the locked one: not ordered


def daylight_of(session: Session, activity: str) -> list[ConditionRow]:
    """Its daylight conditions, by day."""
    found = session.scalars(
        select(ConditionRow).where(
            ConditionRow.activity_id == uuid.UUID(activity), ConditionRow.source == "daylight"
        )
    )
    return sorted(found, key=lambda c: str(c.ranges[0]["from"]))


def test_the_daylight_of_an_outdoor_training_follows_its_writes(session: Session) -> None:
    """One wanted condition per local day of its window, sunrise to sunset at its place (else
    the residence), weight 30 000; recalculated when its window or place changes, removed
    indoors; a change by hand holds until the next recalculation."""
    seed(session)
    created = ok(
        session,
        "create_event",
        kind="training",
        title="Footing",
        scheduling="flexible",
        duration_minutes=45,
        window_start=at(10, 6).isoformat(),
        window_end=at(11, 22).isoformat(),
        travel_to=False,
        travel_back=False,
    )["activity"]["id"]
    two = daylight_of(session, created)
    assert [c.ranges[0]["from"] for c in two] == ["2026-12-10", "2026-12-11"]
    assert all(c.wanted and c.weight == 30_000 and len(c.ranges) == 1 for c in two)
    (light,) = two[0].ranges
    assert "08:00" < light["start"] < "09:00" and "16:00" < light["end"] < "17:00"
    plan(session)
    start = start_of(session, created)
    assert start is not None and light["start"] <= start.strftime("%H:%M")
    manual = {"from": "2026-12-10", "to": "2026-12-10", "start": "12:00", "end": "13:00"}
    by_hand = ok(
        session,
        "set_condition",
        id=str(two[0].id),
        wanted=True,
        activity_id=created,
        ranges=[manual],
    )["condition"]
    assert by_hand["source"] == "daylight"  # still a daylight condition
    ok(session, "update_event", activity_id=created, title="Footing long")  # not recalculated
    assert daylight_of(session, created)[0].ranges == [manual]
    ok(session, "update_event", activity_id=created, window_end=at(10, 22).isoformat())
    (one,) = daylight_of(session, created)
    assert one.ranges[0]["from"] == "2026-12-10" and one.ranges[0] != manual
    ok(session, "update_event", activity_id=created, place_id="club")
    (moved,) = daylight_of(session, created)
    assert moved.id != one.id  # recalculated at the club
    ok(session, "update_event", activity_id=created, indoor=True)
    assert daylight_of(session, created) == []


def test_a_requested_time_locks_the_activity_and_keeps_its_conditions(
    session: Session,
) -> None:
    """``update_event start`` fixes a flexible activity there: placed and locked, its
    conditions (a wish, the conditions of its journeys) untouched, never applied while it is
    locked; the plan is valid (decision of 03/12)."""
    seed(session)
    created = outing(session, at(10, 8), at(10, 20))
    wish = condition(
        session, wanted=True, activity_id=created, ranges=[{"days": [3], "start": "17:00"}]
    )
    trip = condition(session, wanted=True, trips=True, activity_id=created, criteria={"line": "7"})
    moved = ok(session, "update_event", activity_id=created, start=at(10, 14).isoformat())
    assert moved["activity"]["locked"] is True
    rows = session.scalars(
        select(ConditionRow).where(ConditionRow.activity_id == uuid.UUID(created))
    ).all()
    assert {str(r.id) for r in rows} == {wish["id"], trip["id"]}
    version = plan(session)
    assert version.state == "active", version.summary["violations"]
    assert start_of(session, created) == at(10, 14)


def test_an_order_after_a_deleted_activity_is_ignored(session: Session) -> None:
    """« Never before the end of X » after X was deleted: the planner and the validator ignore
    it, the plan is valid and the activity placed (its cleaning at the deletion: D2)."""
    seed(session)
    gone = outing(session, at(10, 15), at(10, 18), title="Supprimée")
    kept = outing(session, at(9, 8), at(11, 20), title="Restée")
    condition(session, wanted=False, strict=True, activity_id=kept, ranges=[{"after": gone}])
    session.delete(session.get_one(ActivityRow, uuid.UUID(gone)))
    session.flush()
    version = plan(session)
    assert version.state == "active", version.summary["violations"]
    assert start_of(session, kept) is not None
