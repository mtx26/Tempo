"""The history of the changes and their undo (issue #80, ``planning.history``) on a REAL
PostgreSQL: what each change wrote comes back exactly, newest change of an element first."""

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from tempo.application.requests import (
    DecideIn,
    ProposeIn,
    Reply,
    confirm,
    open_turn,
    prepare,
    run_change,
    stage,
)
from tempo.assistant.catalog import CATALOG, OpContext
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ChangeRow,
    ConditionRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    RecurrenceSeriesRow,
    ScheduleVersion,
)
from tempo.db.store import active_version
from tempo.domain.ops import expand_all_series
from tempo.planning.history import ORDER, recording
from tempo.planning.proposals import decide
from tempo.planning.service import replan
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration

CLUB: dict[str, Any] = {
    "title": "Dentiste",
    "scheduling": "fixed",
    "start": "2026-12-10T18:00",
    "duration_minutes": 30,
    "travel_to": False,
    "travel_back": False,
}


def do(session: Session, name: str, /, now: datetime = NOW, **args: Any) -> Any:
    """A change made at once, as Home Assistant's form does."""
    outcome, _ = run_change(OpContext(session, now, TZ, "ha"), name, args)
    assert outcome["ok"], outcome
    return outcome["result"]


def refused(session: Session, name: str, /, **args: Any) -> str:
    outcome, _ = run_change(OpContext(session, NOW, TZ, "ha"), name, args)
    assert not outcome["ok"], outcome
    return str(outcome["error"])


def history(session: Session, **args: Any) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = do(session, "get_history", **args)["entries"]
    return entries


def undo_last(session: Session, now: datetime = NOW) -> Any:
    return do(session, "undo_change", now=now, change_id=history(session)[0]["id"])


def state(session: Session) -> dict[str, list[str]]:
    """Every row a change can write, as stored."""
    session.flush()
    return {
        table: sorted(session.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t")))  # noqa: S608
        for table in ORDER
    }


def claude(session: Session, now: datetime = NOW) -> OpContext:
    return OpContext(session, now, TZ, "claude", FakeRouting(), user_id="claude")


def preview(session: Session, *changes: tuple[str, dict[str, Any]]) -> Reply:
    asked = [{"name": name, "arguments": arguments} for name, arguments in changes]
    reply = prepare(claude(session), ProposeIn.model_validate({"changes": asked}))
    assert reply.status == "pending_confirmation", reply.text
    return reply


def answer(session: Session, reply: Reply, approve: bool = True) -> tuple[str, str]:
    assert reply.proposal_id
    body = DecideIn(proposal_id=uuid.UUID(reply.proposal_id), approve=approve)
    return confirm(claude(session), body)


# --- what is recorded ---


def test_recording_sees_the_orm_sql_statements_and_cascades(session: Session) -> None:
    seed(session)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    race = session.scalars(select(ActivityRow).where(ActivityRow.kind == "race")).one()
    race.title = "avant"
    change = uuid.uuid4()
    with recording(session, change):
        race.title = "après"
        session.flush()
        session.execute(delete(ActivityRow).where(ActivityRow.id == training.id))
    race.title = "ensuite"
    session.flush()
    rows = session.scalars(select(ChangeRow).order_by(ChangeRow.id)).all()
    assert {row.change_id for row in rows} == {change}
    found = {(r.table_name, r.before is None, r.after is None) for r in rows}
    assert found == {
        ("activity", False, False),
        ("activity", False, True),
        ("slot", False, True),
    }
    assert rows[0].before and rows[0].after
    assert (rows[0].before["title"], rows[0].after["title"]) == ("avant", "après")


def test_an_error_records_nothing_and_stops_the_recording(session: Session) -> None:
    seed(session)
    with pytest.raises(ZeroDivisionError), session.begin_nested():  # noqa: SIM117
        with recording(session, uuid.uuid4()):
            session.execute(delete(ConditionRow))
            raise ZeroDivisionError
    session.execute(delete(ConditionRow))
    assert session.scalars(select(ChangeRow)).all() == []


def test_one_change_for_one_decision(session: Session) -> None:
    """Two operations agreed together are one line; two direct ones are two; a preview refused
    leaves nothing."""
    seed(session)
    steps = (
        ("create_event", CLUB),
        ("create_reminder", {"message": "Carte", "at": "2026-12-10T08:00"}),
    )
    assert answer(session, preview(session, *steps), approve=False)[0] == "rejected"
    assert history(session) == [] and session.scalars(select(ChangeRow)).all() == []
    assert answer(session, preview(session, *steps))[0] == "completed"
    (line,) = history(session)
    assert line["actor"] == "claude" and line["undoable"]
    assert "Dentiste" in line["text"] and "Carte" in line["text"]
    do(session, "create_event", **CLUB | {"title": "Coiffeur", "start": "2026-12-10T20:00"})
    do(session, "create_reminder", message="Peigne", at="2026-12-10T08:00")
    assert len(history(session)) == 3


# --- the list ---


def test_a_line_says_what_the_preview_said(session: Session) -> None:
    seed(session)
    reply = preview(session, ("create_event", CLUB))
    answer(session, reply)
    (line,) = history(session)
    assert line["text"].rstrip(".") in reply.text


def test_what_is_shown_without_undo_and_what_is_not_shown(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")  # by Tempo itself: no line
    session.add(  # made before the changes were recorded
        AuditEntry(
            at=NOW - timedelta(days=1),
            actor="ha",
            action="op:create_event",
            entity="activity",
            entity_id="x",
            details={},
        )
    )
    do(session, "upsert_place", place_id="gare", name="Gare", latitude=50.1, longitude=4.1)
    place, old = history(session)
    assert "Gare" in place["text"] and not place["undoable"] and "undo_first" not in place
    assert old["text"] and not old["undoable"]
    assert "ne peut pas être annulé" in refused(session, "undo_change", change_id=place["id"])
    assert "ne peut pas être annulé" in refused(session, "undo_change", change_id=old["id"])


def test_an_element_sent_again_as_it_is_leaves_no_line(session: Session) -> None:
    seed(session)
    same: dict[str, Any] = {
        "source": "coachbox",
        "external_id": "s1",
        "kind": "training",
        "title": "Fractionné",
        "duration_minutes": 60,
        "window_start": "2026-12-08T00:00",
        "window_end": "2026-12-13T00:00",
        "suggested_day": "2026-12-09",
        "suggested_time": "18:00",
    }
    do(session, "create_event", **same)
    do(session, "create_event", **same)
    assert len(history(session)) == 1
    do(session, "create_event", **same | {"title": "Seuil"})
    assert history(session)[0]["text"].startswith("Modification de l'activité « Seuil »")


def test_older_lines_by_pages(session: Session) -> None:
    seed(session)
    for hour in (8, 9, 10):
        do(session, "create_reminder", message=f"r{hour}", at=f"2026-12-10T{hour:02}:00")
    page = do(session, "get_history", limit=2)
    assert page["more"] and ["r10" in page["entries"][0]["text"], len(page["entries"])] == [True, 2]
    rest = do(session, "get_history", limit=2, before=page["entries"][-1]["at"])
    assert not rest["more"] and ["r8" in e["text"] for e in rest["entries"]] == [True]


# --- undo ---


def _event(session: Session, **more: Any) -> str:
    return str(do(session, "create_event", **CLUB | more)["activity"]["id"])


def _series(session: Session) -> ActivityRow:
    made = do(session, "create_event", **CLUB, rrule="FREQ=WEEKLY")
    series = uuid.UUID(made["series_id"])
    rows = select(ActivityRow).where(ActivityRow.series_id == series)
    return list(session.scalars(rows.order_by(ActivityRow.earliest_start_at)))[1]


def _lesson(session: Session) -> str:
    row = (
        select(ActivityRow.id)
        .where(ActivityRow.kind == "class")
        .order_by(ActivityRow.earliest_start_at)
    )
    return str(session.scalars(row.limit(1)).one())


def _begun(session: Session) -> PlanItemRow:
    """A study session of the plan, under way."""
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    study = select(ActivityRow.id).where(ActivityRow.kind == "study")
    row = session.scalars(
        select(PlanItemRow).where(PlanItemRow.activity_id.in_(study)).order_by(PlanItemRow.start_at)
    ).first()
    assert row is not None
    row.start_at, row.end_at = NOW - timedelta(minutes=30), NOW + timedelta(minutes=30)
    session.flush()
    return row


Case = Callable[[Session], dict[str, Any]]
NIGHT: dict[str, Any] = {"wanted": False, "ranges": [{"start": "20:00"}]}
AWAY: dict[str, Any] = {"place_id": "club", "start": "2026-12-08T18:00", "end": "2026-12-09T08:00"}


def _made(name: str, key: str, **args: Any) -> Case:
    return lambda s: {"id": do(s, name, **args)[key]["id"]}


def _source(session: Session) -> dict[str, Any]:
    ids = {"source": "coachbox", "external_id": "s1"}
    do(session, "create_event", **CLUB | ids | {"kind": "training"})
    return ids


CASES: dict[str, list[Case]] = {
    "create_event": [
        lambda _: CLUB,
        lambda _: CLUB | {"rrule": "FREQ=WEEKLY"},
        lambda _: {"kind": "study", "title": "Chimie", "duration_minutes": 180, "splittable": True},
        lambda _: CLUB | {"start": "2026-12-06T10:00"},  # past: kept as done
    ],
    "update_event": [
        lambda s: {"activity_id": _event(s), "title": "Dentiste (contrôle)", "place_id": "club"},
        lambda s: {"activity_id": str(_series(s).id), "scope": "series", "title": "Club"},
        lambda s: {"activity_id": str(_series(s).id), "scope": "occurrence", "title": "Club"},
    ],
    "cancel_event": [
        lambda s: {"activity_id": _event(s)},
        lambda s: {"activity_id": str(_begun(s).activity_id)},
        lambda s: {"activity_id": str(_series(s).id), "scope": "series"},
        lambda s: {"activity_id": str(_series(s).id), "scope": "following"},
    ],
    "delete_event": [_source],
    "report_activity": [
        lambda s: {"activity_id": str(_begun(s).activity_id), "outcome": "done"},
        lambda s: {"activity_id": _event(s), "outcome": "done"},
    ],
    "log_work": [
        lambda s: {"activity_id": str(_begun(s).activity_id), "minutes": 300},
        lambda s: {"block_id": str(_begun(s).id)},
    ],
    "set_condition": [
        lambda _: NIGHT,
        lambda s: _made("set_condition", "condition", **NIGHT)(s) | NIGHT | {"wanted": True},
    ],
    "delete_condition": [_made("set_condition", "condition", **NIGHT)],
    "set_class_attendance": [lambda s: {"activity_id": _lesson(s), "attendance": "absent"}],
    "set_planned_location": [
        lambda _: AWAY,
        lambda s: (
            do(s, "set_planned_location", **AWAY)  # cut in two
            and {"place_id": "campus", "start": "2026-12-08T20:00", "end": "2026-12-08T22:00"}
        ),
    ],
    "clear_planned_location": [
        lambda s: (
            do(s, "set_planned_location", **AWAY)
            and {"start": "2026-12-08T20:00", "end": "2026-12-08T22:00"}
        ),
    ],
    "create_reminder": [lambda _: {"message": "Carte", "at": "2026-12-10T08:00"}],
    "cancel_reminder": [
        _made("create_reminder", "reminder", message="Carte", at="2026-12-10T08:00")
    ],
    "set_exam": [lambda s: {"activity_id": _lesson(s), "exam": True}],
}


def test_every_undoable_operation_has_its_case() -> None:
    assert CASES.keys() == {name for name, op in CATALOG.items() if op.undoable}


@pytest.mark.parametrize(
    ("name", "case"),
    [
        pytest.param(name, case, id=f"{name}-{index}")
        for name, cases in CASES.items()
        for index, case in enumerate(cases)
    ],
)
def test_every_undoable_operation_comes_back(session: Session, name: str, case: Case) -> None:
    seed(session)
    arguments = case(session)
    before = state(session)
    do(session, name, **arguments)
    assert state(session) != before
    line = history(session)[0]
    assert line["undoable"] and line["text"]
    undone = undo_last(session)
    assert undone == {"undone": line["text"], "kept": []}
    assert state(session) == before
    line = history(session)[0]
    assert (line["undoable"], line["undone_by"]) == (False, "ha")
    assert "déjà annulé" in refused(session, "undo_change", change_id=line["id"])


def test_the_newest_change_of_an_element_is_undone_first(session: Session) -> None:
    seed(session)
    activity = _event(session)
    do(session, "update_event", activity_id=activity, title="Contrôle")
    do(session, "create_reminder", message="Carte", at="2026-12-10T08:00")  # another element
    _, update, creation = history(session)
    assert update["undoable"] and not creation["undoable"]
    assert creation["undo_first"] == {"id": update["id"], "text": update["text"].rstrip(".")}
    said = refused(session, "undo_change", change_id=creation["id"])
    assert "annulez d'abord" in said and "Contrôle" in said
    do(session, "undo_change", change_id=update["id"])
    assert history(session)[2]["undoable"]  # undone, it no longer counts
    do(session, "undo_change", change_id=creation["id"])
    assert session.get(ActivityRow, uuid.UUID(activity)) is None


def test_occurrences_of_a_series_are_elements_of_their_own(session: Session) -> None:
    seed(session)
    second = _series(session)
    third = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id == second.series_id, ActivityRow.id != second.id)
        .order_by(ActivityRow.earliest_start_at.desc())
        .limit(1)
    ).one()
    do(session, "update_event", activity_id=str(second.id), scope="occurrence", title="A")
    do(session, "update_event", activity_id=str(third.id), scope="occurrence", title="B")
    _, first, creation = history(session)
    assert first["undoable"] and not creation["undoable"]


def test_overlapping_planned_locations_are_the_same_element(session: Session) -> None:
    seed(session)
    do(session, "set_planned_location", **AWAY)
    do(session, "clear_planned_location", start="2026-12-08T20:00", end="2026-12-08T22:00")
    do(
        session,
        "set_planned_location",
        place_id="campus",
        start="2026-12-08T20:30",
        end="2026-12-08T21:00",
    )
    _, clearing, first = history(session)
    assert not clearing["undoable"] and not first["undoable"]


def test_a_series_extended_since_leaves_no_occurrence_behind(session: Session) -> None:
    seed(session)
    occurrence = _series(session)
    later = NOW + timedelta(days=30)
    assert expand_all_series(session, later) > 0  # the worker, a month later
    undo_last(session, now=later)
    left = select(ActivityRow).where(ActivityRow.title == CLUB["title"])
    assert session.scalars(left).all() == []
    assert session.get(RecurrenceSeriesRow, occurrence.series_id) is None


def _extended(session: Session, change: dict[str, Any]) -> tuple[datetime, list[ActivityRow]]:
    """A weekly series changed whole, then extended by the worker a month later: that time and
    the occurrences added."""
    occurrence = _series(session)
    do(session, "update_event", activity_id=str(occurrence.id), scope="series", **change)
    rows = select(ActivityRow).where(ActivityRow.series_id == occurrence.series_id)
    known = {row.id for row in session.scalars(rows)}
    later = NOW + timedelta(days=30)
    assert expand_all_series(session, later) > 0
    added = [row for row in session.scalars(rows) if row.id not in known]
    return later, added


def test_occurrences_added_since_follow_the_series_put_back(session: Session) -> None:
    seed(session)
    later, added = _extended(session, {"title": "Club"})
    assert {row.title for row in added} == {"Club"}
    undo_last(session, now=later)
    rows = select(ActivityRow).where(ActivityRow.series_id == added[0].series_id)
    future = [row for row in session.scalars(rows) if row.earliest_start_at >= later]
    assert {row.id for row in added} <= {row.id for row in future}  # the same ones, updated
    assert {row.title for row in future} == {"Dentiste"}


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("cancel_event", lambda i: {"activity_id": i}),
        ("set_condition", lambda i: NIGHT | {"activity_id": i}),
        ("create_reminder", lambda i: {"message": "Carte", "target_id": i}),
    ],
)
def test_what_the_user_did_on_an_added_occurrence_is_undone_first(
    session: Session, name: str, arguments: Callable[[str], dict[str, Any]]
) -> None:
    seed(session)
    _, added = _extended(session, {"title": "Club"})
    do(session, name, **arguments(str(added[-1].id)))
    before = state(session)
    own, series = history(session)[:2]
    assert series["undo_first"]["id"] == own["id"]
    assert "annulez d'abord" in refused(session, "undo_change", change_id=series["id"])
    assert state(session) == before


def test_an_occurrence_changed_before_its_series_waits_for_the_series(session: Session) -> None:
    """Else it would come back as the series was, among occurrences changed since."""
    seed(session)
    occurrence = _series(session)
    do(session, "cancel_event", activity_id=str(occurrence.id))
    others = select(ActivityRow).where(
        ActivityRow.series_id == occurrence.series_id, ActivityRow.id != occurrence.id
    )
    other = session.scalars(others.order_by(ActivityRow.earliest_start_at)).all()[1]
    do(session, "update_event", activity_id=str(other.id), scope="series", title="Club")
    series, own = history(session)[:2]
    assert own["undo_first"]["id"] == series["id"]
    undo_last(session)
    do(session, "undo_change", change_id=own["id"])
    session.refresh(occurrence)
    assert (occurrence.status, occurrence.title) == ("active", "Dentiste")


def test_the_undo_of_an_old_series_change_is_confirmed_as_previewed(session: Session) -> None:
    """Two months later, inside the horizon the plan reads."""
    seed(session)
    made = do(
        session,
        "create_event",
        title="Gammes",
        scheduling="flexible",
        window_start="2026-12-07T08:00",
        window_end="2026-12-07T20:00",
        duration_minutes=30,
        rrule="FREQ=DAILY",
    )
    do(session, "cancel_event", activity_id=made["first"]["id"], scope="series")
    later = NOW + timedelta(days=58)
    change = {"name": "undo_change", "arguments": {"change_id": history(session)[0]["id"]}}
    ctx = claude(session, later)
    reply = prepare(ctx, ProposeIn.model_validate({"changes": [change]}))
    assert reply.status == "pending_confirmation" and reply.proposal_id, reply.text
    body = DecideIn(proposal_id=uuid.UUID(reply.proposal_id), approve=True)
    status, said = confirm(claude(session, later), body)
    assert status == "completed", said
    assert expand_all_series(session, later) > 0  # the worker goes on with the series


def test_the_reminder_of_a_cancelled_activity_comes_back_with_it(session: Session) -> None:
    seed(session)
    activity = _event(session)
    do(session, "create_reminder", message="Carte", target_id=activity, offset_minutes=30)
    before = state(session)
    do(session, "cancel_event", activity_id=activity)
    assert do(session, "list_reminders")["reminders"] == []
    undo_last(session)
    assert state(session) == before
    assert len(do(session, "list_reminders")["reminders"]) == 1


def test_a_reminder_added_since_does_not_hold_another_change(session: Session) -> None:
    seed(session)
    activity = _event(session)
    do(session, "update_event", activity_id=activity, start="2026-12-10T19:00")
    do(session, "create_reminder", message="Carte", target_id=activity, offset_minutes=30)
    reminder, moved, creation = history(session)
    assert reminder["undoable"] and moved["undoable"]
    assert creation["undo_first"]["id"] == reminder["id"]  # it would lose its activity
    do(session, "undo_change", change_id=moved["id"])
    assert len(do(session, "list_reminders")["reminders"]) == 1


def test_a_session_deleted_comes_back_without_its_purged_plan(session: Session) -> None:
    seed(session)
    source = _source(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    activity = session.scalars(select(ActivityRow).where(ActivityRow.source == "coachbox")).one()
    version = active_version(session)
    assert version is not None
    session.add(
        PlanItemRow(
            kind="session",
            activity_id=activity.id,
            start_at=NOW + timedelta(days=1),
            end_at=NOW + timedelta(days=1, hours=1),
            state="planned",
            version_id=version.id,
        )
    )
    session.flush()
    do(session, "delete_event", **source)
    session.execute(delete(ScheduleVersion).where(ScheduleVersion.id == version.id))
    undo_last(session)
    back = select(PlanItemRow).where(PlanItemRow.activity_id == activity.id)
    assert session.scalars(back).one().version_id is None


def test_a_session_moved_since_keeps_its_time_until_the_replan(session: Session) -> None:
    seed(session)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    identifier = str(training.id)
    do(session, "update_event", activity_id=identifier, start="2026-12-08T18:00")
    do(session, "update_event", activity_id=identifier, duration_minutes=90)
    (block,) = session.scalars(select(PlanItemRow).where(PlanItemRow.activity_id == training.id))
    moved = (block.start_at + timedelta(days=1), block.end_at + timedelta(days=1))
    block.start_at, block.end_at = moved
    session.flush()
    undo_last(session)
    session.refresh(block)
    assert (block.start_at, block.end_at) == moved
    assert session.get_one(ActivityRow, training.id).duration_minutes == 60


def test_the_order_after_an_activity_is_undone_before_it(session: Session) -> None:
    seed(session)
    first = _event(session)
    second = _event(session, title="Coiffeur", start="2026-12-10T20:00")
    do(
        session,
        "set_condition",
        activity_id=second,
        wanted=False,
        strict=True,
        ranges=[{"after": first}],
    )
    order, _, creation = history(session)
    assert creation["undo_first"]["id"] == order["id"]
    do(session, "update_event", activity_id=first, title="Contrôle")
    assert history(session)[1]["undoable"]  # its name does not matter to the order


def test_an_entry_of_an_operation_removed_since_has_a_plain_text(session: Session) -> None:
    session.add(
        AuditEntry(
            at=NOW, actor="api", action="op:set_lock", entity="block", entity_id="x", details={}
        )
    )
    session.flush()
    assert history(session)[0]["text"] == "Changement du planning."


def test_what_a_turn_prepares_is_not_in_the_history_yet(session: Session) -> None:
    seed(session)
    activity = _event(session)
    ctx = claude(session)
    turn = open_turn(ctx, "")
    stage(turn, "update_event", {"activity_id": activity, "title": "Contrôle"})
    outcome = run_change(ctx, "get_history", {})[0]["result"]["entries"]
    assert ["Dentiste" in e["text"] for e in outcome] == [True]
    said = run_change(ctx, "undo_change", {"change_id": outcome[0]["id"]})[0]["error"]
    assert "Contrôle" in said


def test_a_session_gone_or_missed_since_does_not_prevent_the_undo(session: Session) -> None:
    seed(session)
    block = _begun(session)
    activity = str(block.activity_id)
    do(session, "log_work", block_id=str(block.id))
    session.execute(delete(PlanItemRow).where(PlanItemRow.id == block.id))  # retention
    undo_last(session)
    found = do(session, "list_activities")["activities"]
    assert next(a for a in found if a["id"] == activity)["remaining_minutes"] == 300


def test_a_place_deleted_since_refuses_the_undo_whole(session: Session) -> None:
    seed(session)
    do(session, "upsert_place", place_id="gare", name="Gare", latitude=50.1, longitude=4.1)
    do(
        session,
        "create_event",
        **CLUB
        | {"kind": "training", "source": "coachbox", "external_id": "s1", "place_id": "gare"},
    )
    do(session, "delete_event", source="coachbox", external_id="s1")
    session.execute(delete(PlaceRow).where(PlaceRow.id == "gare"))
    before = state(session)
    line = history(session)[0]
    assert "n'existe plus" in refused(session, "undo_change", change_id=line["id"])
    assert state(session) == before


def test_a_coach_change_accepted_is_undone(session: Session) -> None:
    """The coach's new version of a training the user edited, accepted then undone: the user's
    version is back, still theirs."""
    seed(session)
    coach = CLUB | {"kind": "training", "source": "coachbox", "external_id": "s1"}
    activity = do(session, "create_event", **coach)["activity"]["id"]
    do(session, "update_event", activity_id=activity, title="Ma version")
    do(session, "create_event", **coach | {"title": "Version du coach"})
    proposal = session.scalars(select(ProposalRow)).one()
    assert len(history(session)) == 2 and history(session)[0]["undoable"]  # only proposed
    before = state(session)
    decide(session, proposal.id, True, actor="lia", now=NOW, tz=TZ)
    assert session.get_one(ActivityRow, uuid.UUID(activity)).title == "Version du coach"
    line = history(session)[0]
    assert line["undoable"] and line["text"].startswith("Accepté : ")
    undo_last(session)
    assert state(session) == before


# --- in a conversation ---


def test_an_undo_is_previewed_then_confirmed(session: Session) -> None:
    """A change made by hand, undone by an assistant: a preview, no line of its own."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    before = state(session)["activity"]
    do(session, "create_event", **CLUB)
    (line,) = history(session)
    step = ("undo_change", {"change_id": line["id"]})
    reply = preview(session, step)
    assert "Annulation : " in reply.text and "Dentiste" in reply.text
    assert [day["date"] for day in reply.display[0]["data"]["days"]] == ["2026-12-10"]
    assert answer(session, reply, approve=False)[0] == "rejected"
    assert history(session) == [line]
    status, said = answer(session, preview(session, step))
    assert status == "completed" and "Annulation" in said
    (undone,) = history(session)
    assert undone["undone_by"] == "claude" and state(session)["activity"] == before
    again = prepare(
        claude(session),
        ProposeIn.model_validate({"changes": [{"name": step[0], "arguments": step[1]}]}),
    )
    assert again.status == "interrupted" and "déjà annulé" in again.text


def test_an_undo_with_another_change_has_a_line_for_the_other_only(session: Session) -> None:
    seed(session)
    do(session, "create_event", **CLUB)
    first = history(session)[0]["id"]
    other = CLUB | {"title": "Coiffeur"}
    answer(
        session, preview(session, ("undo_change", {"change_id": first}), ("create_event", other))
    )
    newest, undone = history(session)
    assert "Coiffeur" in newest["text"] and "Dentiste" not in newest["text"]
    assert newest["undoable"] and undone["undone_by"] == "claude"


def test_a_request_with_a_place_keeps_the_place(session: Session) -> None:
    seed(session)
    gare = {"place_id": "gare", "name": "Gare", "latitude": 50.67, "longitude": 4.62}
    answer(
        session,
        preview(session, ("upsert_place", gare), ("create_event", CLUB | {"place_id": "gare"})),
    )
    undone = undo_last(session)
    assert "Dentiste" in undone["undone"] and "Gare" in undone["kept"][0]
    assert session.get(PlaceRow, "gare") is not None
    left = session.scalars(select(ActivityRow).where(ActivityRow.title == "Dentiste")).all()
    assert left == []
