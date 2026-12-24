"""The fixes of the review of step D2 (refonte U), on a REAL PostgreSQL: a recurring goal counts
and lists its period under way only, a session is its own calendar item, an update never drops
what it is given, a series is cancelled as an occurrence is, the deadline tie-break is for
dated work."""

import uuid
from collections import Counter
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import run_operation
from tempo.db.models import ActivityRow, PlanItemRow
from tempo.planning.service import replan
from tempo.planning.views import schedule_items, summary
from tests.integration.test_operations import ctx, err, ok
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting
from tests.test_scheduler import study, training


def goal(session: Session) -> ActivityRow:
    """A weekly goal of 4 hours of reading at the club, created on Monday 7 December."""
    made = ok(
        session,
        "create_event",
        kind="study",
        title="Lecture",
        duration_minutes=240,
        per="week",
        splittable=True,
        place_id="club",
    )
    return session.get_one(ActivityRow, uuid.UUID(made["activity"]["id"]))


def test_a_recurring_goal_counts_and_lists_its_period_under_way_only(session: Session) -> None:
    """Its past periods are closed at the recalculation (partly done or missed by their work),
    its later ones neither listed nor counted; once over, the goal no longer holds its place."""
    seed(session)
    first = goal(session)
    ok(session, "log_work", activity_id=str(first.id), minutes=60)
    later = NOW + timedelta(days=15)  # the third week
    listed = ok(session, "list_activities", now=later)["activities"]
    assert len([a for a in listed if a["series_id"] == str(first.series_id)]) == 1
    replan(session, FakeRouting(), later, TZ, reason="t")
    occurrences = list(
        session.scalars(
            select(ActivityRow)
            .where(ActivityRow.series_id == first.series_id)
            .order_by(ActivityRow.earliest_start_at)
        )
    )
    assert [a.status for a in occurrences[:3]] == ["partial", "missed", "active"]
    listed = ok(session, "list_activities", now=later)["activities"]
    mine = [a for a in listed if a["series_id"] == str(first.series_id)]
    assert [a["id"] for a in mine] == [str(occurrences[2].id)]
    assert mine[0]["remaining_minutes"] == 240
    work = sum(
        a["remaining_minutes"] or 0
        for a in listed
        if a["kind"] in ("study", "task") and a["status"] == "active"
    )
    assert summary(session, later, TZ)["remaining_study_minutes"] == work
    refused = run_operation(ctx(session, later), "delete_place", {"place_id": "club"})
    assert "Lecture" in refused["error"]  # its period under way
    ok(session, "cancel_event", activity_id=str(occurrences[2].id), scope="series", now=later)
    ok(session, "cancel_event", activity_id=str(occurrences[2].id), now=later)
    assert ok(session, "delete_place", place_id="club", now=later)


def test_every_session_is_its_own_calendar_item(session: Session) -> None:
    """A task of one block whose session was missed and placed again: two items, two ids;
    its start is the planned session's."""
    seed(session)
    made = ok(
        session,
        "create_event",
        kind="task",
        title="Dossier",
        duration_minutes=60,
        splittable=False,
        deadline=(NOW + timedelta(days=5)).date().isoformat(),
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get_one(ActivityRow, uuid.UUID(made["id"]))
    missed = row.shown[0]
    after = missed.end_at + timedelta(minutes=5)
    replan(session, FakeRouting(), after, TZ, reason="t")
    items = [
        i
        for i in schedule_items(session, NOW, NOW + timedelta(days=7), tz=TZ, as_of=after)
        if i.get("activity_id") == made["id"]
    ]
    assert [i["state"] for i in items] == ["missed", "planned"]
    assert Counter(i["id"] for i in items).most_common(1)[0][1] == 1
    assert {i["id"] for i in items} == {f"block:{s.id}" for s in row.shown}
    planned = next(s for s in row.sessions if s.state == "planned")
    assert row.start_at == planned.start_at != missed.start_at


def test_an_update_applies_what_it_is_given(session: Session) -> None:
    """Completed with other changes: applied, then closed. The splitting of work in a whole
    series is applied; for another activity it is refused, never ignored."""
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="task",
        title="Rapport",
        duration_minutes=120,
        splittable=True,
        deadline="2026-12-11",
    )["activity"]
    assert task["session_minutes"] == [30, 120]  # half an hour at least by default (issue #47)
    bounded = ok(
        session,
        "create_event",
        kind="task",
        title="Exercices",
        duration_minutes=120,
        splittable=True,
        session_min_minutes=60,
    )["activity"]
    assert bounded["session_minutes"] == [60, 120]  # the one asked for is kept
    done = ok(session, "update_event", activity_id=task["id"], completed=True, notes="rendu")
    assert (done["activity"]["status"], done["activity"]["notes"]) == ("done", "rendu")
    first = goal(session)
    ok(
        session,
        "update_event",
        activity_id=str(first.id),
        scope="series",
        session_min_minutes=45,
        session_max_minutes=60,
    )
    later = session.scalars(
        select(ActivityRow).where(
            ActivityRow.series_id == first.series_id, ActivityRow.earliest_start_at > NOW
        )
    ).first()
    assert later is not None and (later.session_min, later.session_max) == (45, 60)
    training_id = str(
        session.scalars(select(ActivityRow.id).where(ActivityRow.kind == "training")).one()
    )
    assert err(session, "update_event", activity_id=training_id, splittable=True) == (
        "découpage en séances : pour l'étude et les tâches seulement"
    )


def test_a_series_is_cancelled_as_an_occurrence_is(session: Session) -> None:
    """Its remaining planned sessions are cancelled, never left planned."""
    seed(session)
    ok(
        session,
        "create_event",
        title="Promenade",
        scheduling="flexible",
        window_start="2026-12-08T14:00",
        window_end="2026-12-08T18:00",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
        rrule="FREQ=DAILY;COUNT=3",
    )
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    rows = list(session.scalars(select(ActivityRow).where(ActivityRow.title == "Promenade")))
    assert any(s.state == "planned" for r in rows for s in r.sessions)
    ok(session, "cancel_event", activity_id=str(rows[0].id), scope="series")
    states = session.scalars(
        select(PlanItemRow.state).where(PlanItemRow.activity_id.in_([r.id for r in rows]))
    )
    assert set(states) == {"cancelled"}


def test_the_deadline_tie_break_is_for_dated_work() -> None:
    assert study("m", "Maths", 60, at(10, 18), work=True).due
    assert not training().due  # a training's window end is not a deadline
