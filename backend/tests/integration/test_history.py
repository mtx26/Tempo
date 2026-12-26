"""The history of the changes and their undo (issue #80, ``planning.history``) on a REAL
PostgreSQL: what each change wrote comes back exactly, newest change of an element first."""

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from tempo.application.requests import DecideIn, ProposeIn, Reply, confirm, prepare, run_change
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
)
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


def test_occurrences_added_since_follow_the_series_put_back(session: Session) -> None:
    seed(session)
    occurrence = _series(session)
    series = occurrence.series_id
    do(session, "update_event", activity_id=str(occurrence.id), scope="series", title="Club")
    later = NOW + timedelta(days=30)
    added = expand_all_series(session, later)
    rows = select(ActivityRow).where(ActivityRow.series_id == series)
    count = len(session.scalars(rows).all())
    session.execute(  # the worker's transaction came after the change's
        text(
            "UPDATE activity SET created_at = now() + interval '1 day' WHERE title = 'Club' "
            "AND id NOT IN (SELECT (after->>'id')::uuid FROM change_row "
            "WHERE table_name = 'activity')"
        )
    )
    undo_last(session, now=later)
    titles = [row.title for row in session.scalars(rows)]
    assert added > 0 and len(titles) == count and set(titles) == {"Dentiste"}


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
