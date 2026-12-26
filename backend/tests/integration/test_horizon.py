"""One block whose window goes past the plan's horizon (issue #60), on a REAL PostgreSQL."""

from datetime import datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.db.models import ActivityRow, PlanItemRow
from tempo.planning.service import replan
from tests.integration.test_operations import ok
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def plan(session: Session, now: datetime = NOW) -> tuple[dict[str, Any], list[datetime]]:
    summary = replan(session, FakeRouting(), now, TZ, reason="test").summary
    query = (
        select(PlanItemRow)
        .join(ActivityRow)
        .where(ActivityRow.title == "Lecture", PlanItemRow.state == "planned")
    )
    return summary, [r.start_at.astimezone(TZ) for r in session.scalars(query)]


def block(session: Session, **values: Any) -> str:
    asked: dict[str, Any] = {
        "title": "Lecture",
        "kind": "study",
        "duration_minutes": 60,
        "splittable": False,
    }
    made = ok(session, "create_event", **asked | values)
    return str(made["activity"]["id"])


def test_one_block_never_goes_past_the_horizon(session: Session) -> None:
    """The horizon (until 13/12) is full: before, it was placed on the 20th, where neither the
    classes nor the conditions are read. It is not a missed deadline, there is a week left."""
    seed(session)
    full: dict[str, Any] = {"start": "2026-12-07T06:00", "end": "2026-12-13T23:59"}
    ok(session, "create_event", title="Camp", scheduling="fixed", travel_to=False, **full)
    work = block(session, deadline="2026-12-20")
    summary, starts = plan(session)
    assert starts == [] and work not in summary["deadline_misses"]
    _, starts = plan(session, at(14, 6))  # the horizon moves on: planned
    assert len(starts) == 1


def test_one_block_allowed_only_after_the_horizon_waits(session: Session) -> None:
    seed(session)
    work = block(session, deadline="2026-12-20")
    later = [{"from": "2026-12-16", "to": "2026-12-18"}]
    ok(session, "set_condition", activity_id=work, wanted=True, strict=True, ranges=later)
    summary, starts = plan(session)
    assert starts == [] and work not in summary["unplanned_minutes"]


@pytest.mark.parametrize("day", [15, 28])
def test_a_time_given_after_the_horizon_is_kept(session: Session, day: int) -> None:
    """Before, the session disappeared, and its activity had « no free slot »."""
    seed(session)
    work = block(session, start=f"2026-12-{day}T18:00")
    for _ in range(2):
        summary, starts = plan(session)
        assert starts == [at(day, 18)] and work not in summary["unplanned_minutes"]
    _, starts = plan(session, at(day, 6))
    assert starts == [at(day, 18)]


FAR = {"window_start": "2026-12-20T08:00", "window_end": "2026-12-20T22:00"}


@pytest.mark.parametrize(
    "asked",
    [
        {"kind": "study"},
        {"kind": "training", "splittable": None, "scheduling": "flexible", "indoor": True},
    ],
)
def test_a_window_opening_after_the_horizon_keeps_the_time_given(
    session: Session, asked: dict[str, Any]
) -> None:
    seed(session)
    block(session, start="2026-12-20T17:00", **asked, **FAR)
    for now in (NOW, NOW, at(20, 6)):
        assert plan(session, now)[1] == [at(20, 17)]


def test_a_goal_keeps_the_times_given_after_the_horizon(session: Session) -> None:
    seed(session)
    block(session, per="week", start="2026-12-09T17:00")
    query = select(PlanItemRow.start_at).join(ActivityRow).where(ActivityRow.title == "Lecture")
    before = set(session.scalars(query))
    assert len(before) > 2
    assert before <= set(plan(session)[1])


def test_the_session_after_the_horizon_follows_its_activity(session: Session) -> None:
    """Wherever its row is, or without one: at the time given, for the work left."""
    seed(session)
    work = block(session, start="2026-12-20T17:00")
    ok(session, "cancel_event", activity_id=work)
    assert plan(session)[1] == []
    ok(session, "update_event", activity_id=work, restore=True)
    assert plan(session)[1] == [at(20, 17)]
    row = session.scalars(
        select(PlanItemRow)
        .join(ActivityRow)
        .where(ActivityRow.title == "Lecture", PlanItemRow.state == "planned")
    ).one()
    row.start_at, row.end_at = at(12, 9), at(12, 10)  # as undoing a freed time leaves it
    ok(session, "log_work", activity_id=work, minutes=20)
    assert plan(session)[1] == [at(20, 17)]
    assert row.end_at == at(20, 17, 40)


def test_a_time_given_after_the_deadline_is_told(session: Session) -> None:
    seed(session)
    work = block(session, start="2026-12-23T10:00")
    ok(session, "update_event", activity_id=work, deadline="2026-12-22")
    summary, starts = plan(session)
    assert starts == [at(23, 10)]
    assert any("Lecture" in text and "échéance" in text for text in summary["warnings"])
