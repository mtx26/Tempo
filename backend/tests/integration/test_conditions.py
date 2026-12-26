"""The conditions of the schedule (ARCHITECTURE.md §5, §8) at their habitual entry points: set
by ``set_condition`` (or written for the coach and the daylight), read by the planner
(``replan``). Strict ones bound where a flexible session may lie (never a fixed time, a session
under way or a journey); soft ones cost (wanted: outside every range, avoided: inside); the {after}
ranges are the order."""

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import tool_definitions
from tempo.db.models import (
    ActivityRow,
    BaseLocationRow,
    ConditionRow,
    PlaceRow,
    PlanItemRow,
    ScheduleVersion,
)
from tempo.planning.service import load_rules, replan
from tests.integration.conftest import residences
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


def test_an_avoided_strict_condition_never_moves_a_fixed_time_or_a_journey(
    session: Session,
) -> None:
    """Wednesday 9/12 06:00-13:00 avoided for everything: the class at 10:00 and its journey
    (09:20 from the club, after the training of Tuesday) and a fixed appointment stay where
    they are."""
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
    wednesday = {"from": "2026-12-09", "to": "2026-12-09", "start": "06:00", "end": "13:00"}
    condition(session, wanted=False, strict=True, ranges=[wednesday])
    version = plan(session)
    assert version.state == "active", version.summary["violations"]
    assert start_of(session, fixed) == at(9, 7)
    journeys = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    assert any(
        (j.destination_id, j.state) == ("campus", "routed")
        and at(9, 6) <= j.start_at.astimezone(TZ) < at(9, 10)
        for j in journeys
    )


def test_a_time_given_against_a_strict_condition_leaves_the_work_without_a_slot(
    session: Session,
) -> None:
    """A time and the other conditions all hold (#43, decision of 22/12; before: the time won,
    the conditions waiting): a task of one block given a time inside the range its strict
    condition avoids gets no slot, never another one; its time removed, the next plan applies
    the condition."""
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
    assert start_of(session, task) is None
    rules = ok(session, "get_rules")["conditions"]
    assert [c["id"] for c in rules].count(kept["id"]) == 1
    (time,) = [c for c in rules if c["source"] == "time"]
    ok(session, "delete_condition", id=time["id"])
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


@pytest.mark.parametrize(("scope", "forced"), [("activity", True), ("category", False)])
def test_a_dated_strict_wanted_condition_of_an_activity_holds_it_there(
    session: Session, scope: str, forced: bool
) -> None:
    """Strict, wanted and dated on one activity: the activity lies only in its ranges (the
    user's decision of 22/12, #43), whatever its other wishes; on a category, it concerns only
    the sessions of its days (a wish for the morning then wins)."""
    seed(session)
    activity = outing(session, at(9, 8), at(11, 20))
    thursday = {"from": "2026-12-10", "to": "2026-12-10", "start": "15:00", "end": "16:00"}
    where = {"activity_id": activity} if scope == "activity" else {"category": "personal"}
    condition(session, wanted=True, strict=True, ranges=[thursday], **where)
    morning = {"start": "09:00", "end": "10:00"}  # Wednesday's: its class and journey
    condition(session, wanted=True, activity_id=activity, weight=60_000, ranges=[morning])
    plan(session)
    assert start_of(session, activity) == (at(10, 15) if forced else at(11, 9))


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


def test_the_order_survives_an_absent_session(session: Session) -> None:
    """Never before the end of the earlier sessions, those placed: the middle one waits for its
    duration (to confirm) and the order of the others holds."""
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


def daylight_of(session: Session, activity: str) -> dict[str, tuple[str, str]]:
    """The daylight the planner reads for an activity: local day -> (sunrise, sunset)."""
    found = load_rules(session, NOW, NOW + timedelta(days=14), TZ).conditions
    return {
        f"{span.start.astimezone(TZ):%Y-%m-%d}": (
            f"{span.start.astimezone(TZ):%H:%M}",
            f"{span.end.astimezone(TZ):%H:%M}",
        )
        for c in found
        if c.activity == activity and c.wanted and c.weight == 30_000
        for span in c.spans
    }


def test_the_daylight_of_an_outdoor_training_is_read_with_the_plan(session: Session) -> None:
    """Sunrise to sunset on each local day of its window, at its place (else the residence),
    weight 30 000: it follows the window and the place as they are, none indoors, and nothing
    is stored."""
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
    assert sorted(two) == ["2026-12-10", "2026-12-11"]
    rise, sunset = two["2026-12-10"]
    assert "08:00" < rise < "09:00" and "16:00" < sunset < "17:00"
    plan(session)
    start = start_of(session, created)
    assert start is not None and rise <= start.strftime("%H:%M")
    ok(session, "update_event", activity_id=created, window_end=at(10, 22).isoformat())
    assert sorted(daylight_of(session, created)) == ["2026-12-10"]
    stored = select(ConditionRow).where(ConditionRow.activity_id == uuid.UUID(created))
    assert not session.scalars(stored).all()
    ok(session, "update_event", activity_id=created, indoor=True)
    assert daylight_of(session, created) == {}


def test_the_daylight_follows_a_residence_declared_afterwards(session: Session) -> None:
    """Issue #66: a training created before any residence has its daylight as soon as one is
    declared, and that of the new one when it changes."""
    session.add_all(
        [
            PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
            PlaceRow(id="east", name="Est", latitude=50.0, longitude=15.0),
        ]
    )
    session.flush()
    created = ok(
        session,
        "create_event",
        kind="training",
        title="Footing",
        scheduling="flexible",
        duration_minutes=45,
        window_start=at(10, 6).isoformat(),
        window_end=at(10, 22).isoformat(),
    )["activity"]["id"]
    assert daylight_of(session, created) == {}
    residences(session, "home")
    home = daylight_of(session, created)["2026-12-10"]
    session.execute(delete(BaseLocationRow))
    residences(session, "east")
    assert daylight_of(session, created)["2026-12-10"] < home  # further east: earlier


def test_a_time_given_holds_the_activity_with_its_other_conditions(
    session: Session,
) -> None:
    """``update_event start`` holds a flexible activity there by a strict condition of source
    time (#43); its other conditions (a wish, the conditions of its journeys) stay untouched;
    the plan is valid."""
    seed(session)
    created = outing(session, at(10, 8), at(10, 20))
    wish = condition(
        session, wanted=True, activity_id=created, ranges=[{"days": [3], "start": "17:00"}]
    )
    trip = condition(session, wanted=True, trips=True, activity_id=created, criteria={"line": "7"})
    ok(session, "update_event", activity_id=created, start=at(10, 14).isoformat())
    rows = session.scalars(
        select(ConditionRow).where(ConditionRow.activity_id == uuid.UUID(created))
    ).all()
    assert {str(r.id) for r in rows if r.source != "time"} == {wish["id"], trip["id"]}
    (time,) = [r for r in rows if r.source == "time"]
    held = [{"from": "2026-12-10T14:00", "to": "2026-12-10T15:00"}]
    assert (time.wanted, time.weight, time.ranges) == (True, None, held)
    version = plan(session)
    assert version.state == "active", version.summary["violations"]
    assert start_of(session, created) == at(10, 14)


def test_a_time_given_and_gone_no_longer_holds_the_work(session: Session) -> None:
    """A task held at the time given (#43) and not done then: its session missed, what remains
    is placed again later (its condition, over, no longer holds it, as before the lock left)."""
    seed(session)
    task = ok(
        session,
        "create_event",
        title="Rapport",
        kind="task",
        duration_minutes=60,
        splittable=False,
        deadline="2026-12-11",
        start=at(9, 14).isoformat(),
    )["activity"]["id"]
    assert start_of(session, task) == at(9, 14)
    version = replan(session, FakeRouting(), at(9, 16), TZ, reason="later")
    assert version.state == "active", version.summary["violations"]
    row = session.get_one(ActivityRow, uuid.UUID(task))
    states = sorted((s.state, s.start_at >= at(9, 16)) for s in row.sessions)
    assert states == [("missed", False), ("planned", True)]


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


def test_revision_given_the_start_of_its_exam_ends_before_it(session: Session) -> None:
    """User's decision of 23/12 (#69): revision for an examination ends when it starts. The
    model is told to give that start as the end of the work's window (``window_end``), and no
    session is planned after it."""
    seed(session)
    exam = at(9, 14)
    field = tool_definitions()
    described = next(t for t in field if t["name"] == "create_event")["input_schema"]
    assert (
        "ends when that examination starts" in described["properties"]["window_end"]["description"]
    )
    revision = ok(
        session,
        "create_event",
        kind="study",
        title="Chimie",
        duration_minutes=300,
        window_end=exam.isoformat(),
    )["activity"]["id"]
    plan(session)
    ends = [
        item.end_at
        for item in session.scalars(
            select(PlanItemRow).where(PlanItemRow.activity_id == uuid.UUID(revision))
        )
    ]
    assert ends and max(ends) <= exam


def test_a_study_session_avoided_at_its_time_is_planned_elsewhere(session: Session) -> None:
    """What Home Assistant's calendar sends for a session of study deleted (#77, user's decision
    of 26/12: « not at that time »): split work, its other sessions free, keeps its planned
    total, without a session on the slot."""
    seed(session)
    maths = session.scalars(select(ActivityRow).where(ActivityRow.kind == "study")).one()

    def sessions() -> list[tuple[datetime, datetime]]:
        rows = session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.activity_id == maths.id, PlanItemRow.state == "planned"
            )
        )
        return sorted((r.start_at.astimezone(TZ), r.end_at.astimezone(TZ)) for r in rows)

    def total() -> timedelta:
        return sum((end - start for start, end in sessions()), timedelta())

    plan(session)
    planned = total()
    begin, end = sessions()[-1]
    assert planned and len(sessions()) > 1
    slot = {"from": f"{begin:%Y-%m-%dT%H:%M}", "to": f"{end:%Y-%m-%dT%H:%M}"}
    ok(session, "update_event", activity_id=str(maths.id), clear_time=True)
    condition(session, wanted=False, strict=True, activity_id=str(maths.id), ranges=[slot])
    plan(session)
    assert not [s for s in sessions() if s[0] < end and s[1] > begin]
    assert total() == planned
