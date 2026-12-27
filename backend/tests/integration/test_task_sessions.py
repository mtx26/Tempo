"""The sessions of a study or task the user sets at a day and time (issue #90,
``activity.part_of``) on a REAL PostgreSQL: one task, its sessions held at their times, the rest of
its work placed by Tempo."""

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import run_operation
from tempo.db.models import ActivityRow, PlanItemRow
from tempo.planning.service import replan
from tests.integration.test_history import do, history, preview, refused, state, undo_last
from tests.integration.test_operations import ctx
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def course(session: Session, **extra: Any) -> str:
    """Ten hours of chemistry before Monday 14/12."""
    values = {"title": "Chimie", "kind": "study", "duration_minutes": 600, "deadline": "2026-12-13"}
    return str(do(session, "create_event", **{**values, **extra})["activity"]["id"])


def set_session(session: Session, task: str, start: str, minutes: int = 120, **extra: Any) -> str:
    values = {"part_of": task, "start": start, "duration_minutes": minutes, **extra}
    return str(do(session, "create_event", **values)["activity"]["id"])


def plan(session: Session, now: datetime = NOW) -> None:
    replan(session, FakeRouting(), now, TZ, reason="t")


def placed(session: Session, activity: str) -> list[tuple[datetime, datetime]]:
    query = (
        select(PlanItemRow)
        .where(PlanItemRow.activity_id == uuid.UUID(activity), PlanItemRow.state == "planned")
        .order_by(PlanItemRow.start_at)
    )
    return [(s.start_at, s.end_at) for s in session.scalars(query)]


def total(session: Session, activity: str) -> int:
    spans = placed(session, activity)
    return int(sum((end - start for start, end in spans), timedelta()).total_seconds() // 60)


def status(session: Session, activity: str) -> str:
    row = session.get_one(ActivityRow, uuid.UUID(activity))
    session.refresh(row)
    return row.status


def listed(session: Session, now: datetime = NOW, **args: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = do(session, "list_activities", now=now, kind="study", **args)[
        "activities"
    ]
    return found


def test_a_session_is_held_at_its_time_and_the_rest_is_placed_around(session: Session) -> None:
    seed(session)
    task = course(session)
    notes = "Objectif | les bases\n\n09:00-10:00 | Fiches | Cahier | Chapitre 1"
    own = set_session(
        session, task, "2026-12-10T09:00", title="Annales", place_id="campus", notes=notes
    )
    plan(session)
    assert placed(session, own) == [(at(10, 9), at(10, 11))]
    assert total(session, task) == 480  # 600 less the 120 of the session
    (work,) = [a for a in listed(session) if a["title"] == "Chimie"]
    assert "Annales" not in [a["title"] for a in listed(session)]
    assert work["remaining_minutes"] == 600
    (shown,) = work["fixed_sessions"]
    assert (shown["id"], shown["title"], shown["place_id"], shown["notes"]) == (
        own,
        "Annales",
        "campus",
        notes,
    )
    assert [a["id"] for a in listed(session, text="annales")] == [task]
    assert do(session, "get_summary")["remaining_study_minutes"] >= 600
    items = do(session, "get_schedule", start="2026-12-10T00:00", end="2026-12-11T00:00")["items"]
    (item,) = [i for i in items if i.get("activity_id") == own]
    assert (item["part_of"], item["notes"]) == (task, notes)


def test_a_session_moved_resized_and_removed(session: Session) -> None:
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-09T09:00")
    do(session, "update_event", activity_id=own, start="2026-12-10T14:00", duration_minutes=180)
    plan(session)
    assert placed(session, own) == [(at(10, 14), at(10, 17))]
    assert total(session, task) == 420
    do(session, "cancel_event", activity_id=own)
    plan(session)
    assert placed(session, own) == [] and total(session, task) == 600


def test_the_work_done_is_logged_on_the_task(session: Session) -> None:
    seed(session)
    task = course(session)
    first = set_session(session, task, "2026-12-07T14:00")
    second = set_session(session, task, "2026-12-07T17:00")
    plan(session)
    after = at(7, 16, 5)
    do(session, "report_activity", now=after, activity_id=first, outcome="done")
    assert status(session, first) == "done"
    (work,) = [a for a in listed(session, after) if a["id"] == task]
    assert (work["done_minutes"], work["remaining_minutes"]) == (120, 480)
    # Partly done, told in minutes on the session itself: its rest is the task's to place again;
    # the same request sent again logs nothing more.
    later = at(7, 19, 5)
    said = {"activity_id": second, "minutes": 45, "idempotency_key": "k"}
    assert do(session, "log_work", now=later, **said)["logged_minutes"] == 45
    assert do(session, "log_work", now=later, **said)["logged_minutes"] == 0
    assert status(session, second) == "partial"
    plan(session, later)
    assert total(session, task) == 600 - 120 - 45


@pytest.mark.parametrize("said", [True, False])
def test_a_session_missed_goes_back_to_the_task(session: Session, said: bool) -> None:
    """Told missed, or past without a word; it can still be told done."""
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-07T14:00")
    plan(session)
    assert total(session, task) == 480
    later = at(7, 16, 5)
    if said:
        do(session, "report_activity", now=later, activity_id=own, outcome="missed")
    plan(session, later)
    assert status(session, own) == "missed" and total(session, task) == 600
    (block,) = session.scalars(
        select(PlanItemRow).where(PlanItemRow.activity_id == uuid.UUID(own))
    ).all()
    do(session, "log_work", now=later, block_id=str(block.id))
    plan(session, later)
    assert status(session, own) == "done" and total(session, task) == 480


def test_a_session_that_had_no_slot_goes_back_to_the_task_once_past(session: Session) -> None:
    seed(session)
    task = course(session)
    busy: dict[str, Any] = {"title": "Dentiste", "scheduling": "fixed", "start": "2026-12-07T09:00"}
    do(session, "create_event", **busy, duration_minutes=60, travel_to=False, travel_back=False)
    own = set_session(session, task, "2026-12-07T09:00")
    plan(session)
    assert placed(session, own) == []
    (work,) = [a for a in listed(session) if a["id"] == task]
    assert work["fixed_sessions"][0]["unplanned_minutes"] == 120
    plan(session, at(7, 11, 5))
    assert status(session, own) == "missed" and total(session, task) == 600


def test_the_deadline_and_the_end_of_the_task_are_those_of_its_sessions(session: Session) -> None:
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-09T09:00")
    late = {"part_of": task, "start": "2026-12-14T09:00", "duration_minutes": 60}
    assert "échéance" in refused(session, "create_event", **late)
    do(session, "update_event", activity_id=task, deadline="2026-12-20")
    do(session, "update_event", activity_id=own, start="2026-12-15T09:00")
    assert "travail entier" in refused(
        session, "update_event", activity_id=own, deadline="2026-12-30"
    )
    do(session, "update_event", activity_id=task, completed=True)
    assert status(session, own) == "cancelled"
    assert "rouvrez" in refused(session, "update_event", activity_id=own, restore=True)
    assert "rouvrez" in refused(session, "create_event", **late)


def test_what_a_session_of_a_task_is_refused(session: Session) -> None:
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-09T09:00")
    when = {"start": "2026-12-10T09:00", "duration_minutes": 60}
    assert "déjà une séance" in refused(session, "create_event", part_of=own, **when)
    assert "répétition" in refused(
        session, "create_event", part_of=task, rrule="FREQ=DAILY;COUNT=2", **when
    )
    assert "non précisés" in refused(session, "create_event", part_of=task, duration_minutes=60)
    past = {"start": "2026-12-06T09:00", "duration_minutes": 60}
    assert "déjà passé" in refused(session, "create_event", part_of=task, **past)


def test_the_preview_tells_the_task_and_what_exceeds_its_work(session: Session) -> None:
    seed(session)
    task = course(session, duration_minutes=120)
    asked = {"part_of": task, "title": "Annales", "duration_minutes": 180}
    reply = preview(session, ("create_event", {**asked, "start": "2026-12-09T09:00"}))
    assert "« Annales », séance de « Chimie » (180 min) le 09/12 à 09:00" in reply.text
    assert "60 min de plus que le travail restant" in reply.text


def test_a_session_added_is_undone_alone_and_keeps_its_task_from_being_undone(
    session: Session,
) -> None:
    seed(session)
    task = course(session)
    before = state(session)
    set_session(session, task, "2026-12-09T09:00")
    created = do(session, "get_history")["entries"][1]
    assert "annulez d'abord" in refused(session, "undo_change", change_id=created["id"])
    undo_last(session)
    assert state(session) == before


def test_split_work_given_a_time_is_told_to_set_a_session(session: Session) -> None:
    seed(session)
    task = course(session)
    answer = run_operation(
        ctx(session), "update_event", {"activity_id": task, "start": "2026-12-09T09:00"}
    )
    assert "ajoutez-lui une séance" in answer["error"]


def test_activities_held_at_a_time_are_grouped_as_they_are_and_undone(session: Session) -> None:
    """The way from one task per session to one task: nothing moves, and back."""
    seed(session)
    alone: dict[str, Any] = {
        "kind": "study",
        "duration_minutes": 120,
        "notes": "09:00-10:00 | Fiches",
    }
    first = do(session, "create_event", title="Bio", start="2026-12-10T09:00", **alone)
    second = do(
        session,
        "create_event",
        title="Bio (annales)",
        start="2026-12-11T14:00",
        place_id="campus",
        **alone,
    )
    own = [first["activity"]["id"], second["activity"]["id"]]
    do(session, "log_work", activity_id=own[0], minutes=30)
    do(session, "update_event", activity_id=own[0], start="2026-12-10T09:30")
    plan(session)
    before, times = state(session), [placed(session, a) for a in own]
    asked: dict[str, Any] = {
        "title": "Bio",
        "kind": "study",
        "duration_minutes": 240,
        "fixed_sessions": own,
    }
    reply = preview(session, ("create_event", {**asked, "deadline": "2026-12-12"}))
    assert "2 séance(s) déjà fixée(s) regroupée(s)" in reply.text
    task = do(session, "create_event", **asked, deadline="2026-12-12")["activity"]["id"]
    (work,) = listed(session, text="Bio")
    assert (work["id"], work["done_minutes"], work["remaining_minutes"]) == (task, 30, 210)
    assert [(s["id"], s["title"], s["place_id"]) for s in work["fixed_sessions"]] == [
        (own[0], "Bio", None),
        (own[1], "Bio (annales)", "campus"),
    ]
    undo_last(session)
    assert state(session) == before
    task = do(session, "create_event", **asked, deadline="2026-12-12")["activity"]["id"]
    plan(session)
    assert [placed(session, a) for a in own] == times and total(session, task) == 0


def test_what_cannot_be_grouped(session: Session) -> None:
    seed(session)
    free = course(session)
    asked: dict[str, Any] = {"title": "Bio", "kind": "study", "duration_minutes": 600}
    assert "tenue à une heure" in refused(session, "create_event", **asked, fixed_sessions=[free])
    held = do(session, "create_event", **asked, start="2026-12-10T09:00")["activity"]["id"]
    assert "échéance" in refused(
        session, "create_event", **asked, fixed_sessions=[held], deadline="2026-12-09"
    )


def test_a_grouping_is_undone_after_one_of_its_sessions_is_missed(session: Session) -> None:
    """The worker closed the session of the task: on its own again, its work is to be done."""
    seed(session)
    alone: dict[str, Any] = {"kind": "study", "duration_minutes": 120}
    own = do(session, "create_event", title="Bio", start="2026-12-07T14:00", **alone)["activity"]
    plan(session)
    alone["duration_minutes"] = 240
    do(session, "create_event", title="Tout Bio", fixed_sessions=[own["id"]], **alone)
    later = at(7, 16, 5)
    plan(session, later)
    assert status(session, own["id"]) == "missed"
    undo_last(session, later)
    plan(session, later)
    assert status(session, own["id"]) == "active" and total(session, own["id"]) == 120


SENT: dict[str, Any] = {"source": "devoirs", "external_id": "d1"}


def test_a_service_never_removes_the_sessions_of_the_user(session: Session) -> None:
    seed(session)
    task = course(session, **SENT)
    own = set_session(session, task, "2026-12-10T09:00")
    assert do(session, "delete_event", **SENT)["kept"]
    assert status(session, own) == "active"


def test_the_deadline_a_service_changes_is_that_of_the_sessions(session: Session) -> None:
    seed(session)
    task = course(session, **SENT)
    own = set_session(session, task, "2026-12-10T09:00")
    course(session, **SENT, deadline="2026-12-20")
    do(session, "update_event", activity_id=own, start="2026-12-15T09:00")
    plan(session)
    assert placed(session, own) == [(at(15, 9), at(15, 11))]


def test_a_deadline_is_never_before_a_session_set_at_a_time(session: Session) -> None:
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-11T09:00", title="Annales")
    earlier: dict[str, Any] = {"activity_id": task, "deadline": "2026-12-09"}
    assert "« Annales » est fixée le 11/12 à 09:00" in refused(session, "update_event", **earlier)
    do(session, "cancel_event", activity_id=own)
    do(session, "update_event", **earlier)
    assert "« Annales »" in refused(session, "update_event", activity_id=own, restore=True)
    do(session, "update_event", activity_id=own, restore=True, start="2026-12-09T14:00")
    plan(session)
    assert placed(session, own) == [(at(9, 14), at(9, 16))]


@pytest.mark.parametrize("by_block", [True, False])
def test_work_done_ahead_of_a_session_shortens_it(session: Session, by_block: bool) -> None:
    seed(session)
    task = course(session)
    own = set_session(session, task, "2026-12-10T09:00")
    plan(session)
    said: dict[str, Any] = {"activity_id": own}
    if by_block:
        block = select(PlanItemRow.id).where(PlanItemRow.activity_id == uuid.UUID(own))
        said = {"block_id": str(session.scalar(block))}
    said |= {"minutes": 90, "idempotency_key": "k"}
    assert do(session, "log_work", **said)["logged_minutes"] == 90
    assert do(session, "log_work", **said)["duplicate"]  # sent again: nothing more
    plan(session)
    assert placed(session, own) == [(at(10, 9), at(10, 9, 30))]
    assert total(session, task) == 600 - 90 - 30
    # The rest of it is then done at its time.
    later = at(10, 10, 35)
    do(session, "report_activity", now=later, activity_id=own, outcome="done")
    (work,) = [a for a in listed(session, later) if a["id"] == task]
    assert (status(session, own), work["done_minutes"]) == ("done", 120)


def test_a_time_over_is_grouped_where_the_plan_put_it_since(session: Session) -> None:
    seed(session)
    alone: dict[str, Any] = {"kind": "study", "duration_minutes": 120}
    own = do(session, "create_event", title="Bio", start="2026-12-07T14:00", **alone)["activity"]
    plan(session)
    later = at(7, 16, 5)
    asked = {"title": "Tout Bio", **alone, "fixed_sessions": [own["id"]]}
    answer = run_operation(ctx(session, now=later), "create_event", asked)
    assert "déjà passé" in answer["error"]
    plan(session, later)
    since = placed(session, own["id"])
    do(session, "create_event", now=later, **asked)
    plan(session, later)
    assert since[0][0] > later and placed(session, own["id"]) == since


def test_a_session_takes_the_journeys_of_its_task(session: Session) -> None:
    seed(session)
    task = course(session, place_id="campus", travel_to=False, travel_back=False)
    own = session.get_one(ActivityRow, uuid.UUID(set_session(session, task, "2026-12-10T09:00")))
    assert (own.place_id, own.travel_to, own.travel_back) == ("campus", False, False)
    other = set_session(session, task, "2026-12-11T09:00", place_id="", travel_back=False)
    assert session.get_one(ActivityRow, uuid.UUID(other)).travel_to is not False


def test_a_change_of_length_tells_what_exceeds_the_work(session: Session) -> None:
    seed(session)
    task = course(session, duration_minutes=120)
    own = set_session(session, task, "2026-12-10T09:00", 60)
    changed = do(session, "update_event", activity_id=own, duration_minutes=180)
    assert changed["minutes_over_work"] == 60
    assert (
        do(session, "update_event", activity_id=task, duration_minutes=150)["minutes_over_work"]
        == 30
    )


def test_an_element_of_a_service_once_grouped_is_the_user_s(session: Session) -> None:
    seed(session)
    alone: dict[str, Any] = {"title": "Devoir", "kind": "study", "splittable": False, **SENT}
    alone["duration_minutes"] = 120
    own = do(session, "create_event", **alone)["activity"]["id"]
    do(session, "update_event", activity_id=own, start="2026-12-10T09:00")
    session.get_one(ActivityRow, uuid.UUID(own)).user_modified = False  # not by its time alone
    course(session, fixed_sessions=[own])
    do(session, "create_event", **{**alone, "duration_minutes": 180})
    assert do(session, "delete_event", **SENT)["kept"]
    plan(session)
    assert placed(session, own) == [(at(10, 9), at(10, 11))]


def test_an_undo_never_leaves_a_session_after_the_deadline(session: Session) -> None:
    seed(session)
    task = course(session)
    do(session, "update_event", activity_id=task, deadline="2026-12-20")
    later = history(session)[0]["id"]
    own = set_session(session, task, "2026-12-15T09:00")
    assert "annulez d'abord" in refused(session, "undo_change", change_id=later)
    do(session, "cancel_event", activity_id=own)
    removed = history(session)[0]["id"]
    do(session, "update_event", activity_id=task, deadline="2026-12-13")
    assert "annulez d'abord" in refused(session, "undo_change", change_id=removed)


def test_work_placed_freely_is_not_grouped(session: Session) -> None:
    seed(session)
    alone: dict[str, Any] = {"kind": "study", "duration_minutes": 60, "splittable": False}
    free = do(session, "create_event", title="Lecture", **alone)["activity"]["id"]
    plan(session)
    assert placed(session, free)
    asked = {"title": "Bio", "kind": "study", "duration_minutes": 600, "fixed_sessions": [free]}
    assert "tenue à une heure" in refused(session, "create_event", **asked)
