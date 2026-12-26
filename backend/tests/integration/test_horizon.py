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
    query = select(PlanItemRow).join(ActivityRow).where(ActivityRow.title == "Lecture")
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
