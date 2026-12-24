"""The rules of an activity hold whatever writes it (ARCHITECTURE.md §2, general rules 9, 12
and 15; issue #58): its creation, a change, the duration it waited for. Each test names the
request that was accepted without effect, or refused for no reason, before."""

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import CATALOG, run_operation
from tempo.db.models import ActivityRow, PlanItemRow
from tempo.planning.service import replan
from tests.integration.test_operations import ctx, err, ok
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def waiting(session: Session, kind: str, day: int, **values: Any) -> ActivityRow:
    """An element a service sent without what planning needs (``to_confirm``)."""
    row = ActivityRow(
        kind=kind,
        title="Test VMA" if kind == "training" else "Cross",
        scheduling="fixed" if kind == "race" else "flexible",
        status="to_confirm",
        earliest_start_at=at(day, 0),
        latest_end_at=at(day, 23, 59),
        **values,
    )
    session.add(row)
    session.flush()
    return row


def test_a_duration_given_makes_an_activity_to_confirm_plannable(session: Session) -> None:
    """One operation changes an activity, the one that waits for its duration too: it is
    planned as soon as it has it (before: ``update_event`` stored the duration of a training
    and left it waiting for ever)."""
    seed(session)
    pending = waiting(session, "training", 10)
    assert "confirm_activity" not in CATALOG
    assert (
        err(session, "update_event", activity_id=str(pending.id), duration_minutes=24 * 60)
        == "fenêtre plus courte que la durée"
    )
    done = ok(session, "update_event", activity_id=str(pending.id), duration_minutes=50)
    assert (done["activity"]["status"], done["activity"]["duration_minutes"]) == ("active", 50)


def test_a_race_to_confirm_waits_for_its_start_on_its_day(session: Session) -> None:
    seed(session)
    race = waiting(session, "race", 13)
    told = ok(session, "update_event", activity_id=str(race.id), duration_minutes=75)
    assert told["activity"]["status"] == "to_confirm"  # its start is still unknown
    assert "le départ doit être le jour de la course" in err(
        session, "update_event", activity_id=str(race.id), start="2026-12-14T10:00"
    )
    started = ok(session, "update_event", activity_id=str(race.id), start="2026-12-13T09:30")
    assert started["activity"]["status"] == "active"
    assert (race.earliest_start_at, race.latest_end_at) == (at(13, 9, 30), at(13, 10, 45))


def test_a_duration_longer_than_the_window_is_refused_at_a_change_too(session: Session) -> None:
    seed(session)
    outing = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-10T18:00",
        window_end="2026-12-10T20:00",
    )["activity"]
    assert (
        err(session, "update_event", activity_id=outing["id"], duration_minutes=180)
        == "fenêtre plus courte que la durée"
    )


def test_an_event_over_keeps_its_time_and_takes_the_rest(session: Session) -> None:
    """Over, an event is still corrected (its title, its notes): only a time already past is
    refused (before: nothing of it could change)."""
    seed(session)
    event = ok(
        session,
        "create_event",
        title="Dentist",
        scheduling="fixed",
        start="2026-12-08T10:00",
        duration_minutes=60,
    )["activity"]
    later = NOW + timedelta(days=2)
    renamed = ok(
        session, "update_event", now=later, activity_id=event["id"], title="Dentiste", notes="ok"
    )
    assert (renamed["activity"]["title"], renamed["activity"]["notes"]) == ("Dentiste", "ok")
    refused = run_operation(
        ctx(session, later), "update_event", {"activity_id": event["id"], "duration_minutes": 30}
    )
    assert refused["error"] == "horaire déjà passé : donnez un jour ou une fenêtre à venir"


def test_the_mode_is_asked_only_when_the_kind_does_not_say_it(session: Session) -> None:
    """A race and an all-day event are fixed, a training is flexible: only a personal event
    has to say it."""
    seed(session)
    race = ok(
        session,
        "create_event",
        kind="race",
        title="Cross",
        start="2026-12-13T10:00",
        duration_minutes=60,
    )["activity"]
    day = ok(session, "create_event", title="Salon", all_day=True, start="2026-12-12T00:00")
    training = ok(
        session,
        "create_event",
        kind="training",
        title="Footing",
        duration_minutes=45,
        window_start="2026-12-09T08:00",
        window_end="2026-12-09T20:00",
    )["activity"]
    assert (race["scheduling"], day["activity"]["scheduling"]) == ("fixed", "fixed")
    assert training["scheduling"] == "flexible"
    assert (
        err(
            session, "create_event", title="Coiffeur", start="2026-12-09T10:00", duration_minutes=30
        )
        == "heure fixe ou flexible non précisée"
    )


def test_study_is_split_and_a_task_is_one_block_unless_said(session: Session) -> None:
    """The splitting has a default (user's decision of 23/12): never asked."""
    seed(session)
    study = ok(session, "create_event", kind="study", title="Physique", duration_minutes=300)
    task = ok(session, "create_event", kind="task", title="Rapport", duration_minutes=300)
    whole = ok(
        session,
        "create_event",
        kind="study",
        title="Examen blanc",
        duration_minutes=180,
        splittable=False,
    )
    assert study["activity"]["session_minutes"] == [30, 120]
    assert task["activity"]["session_minutes"] is None
    assert whole["activity"]["session_minutes"] is None


def test_session_bounds_given_split_the_work(session: Session) -> None:
    """Sessions asked for are sessions made (before: bounds given to work of one block were
    dropped while the answer announced sessions); with one block asked for, it is said."""
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="task",
        title="Rapport",
        duration_minutes=300,
        session_max_minutes=60,
    )["activity"]
    assert task["session_minutes"] == [30, 60]
    block = ok(session, "create_event", kind="task", title="Ménage", duration_minutes=120)
    changed = ok(
        session, "update_event", activity_id=block["activity"]["id"], session_max_minutes=45
    )
    assert changed["activity"]["session_minutes"] == [30, 45]
    told = err(
        session,
        "create_event",
        kind="task",
        title="Tri",
        duration_minutes=120,
        splittable=False,
        session_max_minutes=45,
    )
    assert told == "séances demandées pour un travail d'un seul bloc"


def test_a_deadline_wins_over_the_end_of_the_window_at_a_change_as_at_creation(
    session: Session,
) -> None:
    seed(session)
    both: dict[str, Any] = {"deadline": "2026-12-10", "window_end": "2026-12-09T18:00"}
    created = ok(
        session, "create_event", kind="task", title="Rapport", duration_minutes=60, **both
    )["activity"]
    other = ok(session, "create_event", kind="task", title="Tri", duration_minutes=60)["activity"]
    changed = ok(session, "update_event", activity_id=other["id"], **both)["activity"]
    assert created["window_end"] == changed["window_end"] == "2026-12-11T00:00:00+01:00"


def test_a_series_says_what_it_cannot_take(session: Session) -> None:
    """A window or a deadline is the one of an occurrence: asked of a whole series, it is said
    (before: accepted, and nothing changed)."""
    seed(session)
    first = ok(
        session,
        "create_event",
        title="Solfège",
        scheduling="fixed",
        start="2026-12-08T19:00",
        duration_minutes=60,
        rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4",
    )["first"]
    goal = ok(
        session, "create_event", kind="study", title="Anglais", duration_minutes=120, per="week"
    )["activity"]
    told = "fenêtre, échéance : pour une occurrence à la fois, pas pour toute une série"
    for scope in ("series", "following"):
        assert (
            err(
                session,
                "update_event",
                activity_id=first["id"],
                scope=scope,
                window_end="2026-12-08T22:00",
            )
            == told
        )
        assert (
            err(session, "update_event", activity_id=goal["id"], scope=scope, clear_deadline=True)
            == told
        )


def test_what_was_done_is_told_after_the_fact(session: Session) -> None:
    """« J'ai couru une heure hier » (user's decision of 23/12): an event added once over, with
    its time, took place at that time and is kept as done, whatever its mode; without its
    time, it is asked; a series or a service's element already past stay refused (not the
    user's word)."""
    seed(session)
    run: dict[str, Any] = {
        "kind": "training",
        "title": "Footing",
        "start": "2026-12-06T18:00",
        "duration_minutes": 60,
    }
    told = ok(session, "create_event", **run)["activity"]
    assert (told["status"], told["scheduling"]) == ("done", "fixed")
    assert (told["window_start"], told["window_end"]) == (
        "2026-12-06T18:00:00+01:00",
        "2026-12-06T19:00:00+01:00",
    )
    day: dict[str, Any] = {"window_start": "2026-12-06T08:00", "window_end": "2026-12-06T20:00"}
    assert (
        err(session, "create_event", kind="training", title="Vélo", duration_minutes=60, **day)
        == "l'événement est déjà passé : heure à laquelle il a eu lieu non précisée"
    )
    past = "l'événement est déjà passé"
    fixed = {**run, "scheduling": "fixed"}
    assert err(session, "create_event", **fixed, source="coach", external_id="s1") == past
    assert err(session, "create_event", **fixed, rrule="FREQ=WEEKLY;COUNT=3") == past


def test_a_training_done_before_its_time_is_reported_and_its_session_removed(
    session: Session,
) -> None:
    """Done earlier than planned is done (user's decision of 23/12): the session planned for
    it is no longer needed; not yet begun, nothing of it can be missed."""
    seed(session)
    training = ok(
        session,
        "create_event",
        kind="training",
        title="Footing",
        duration_minutes=45,
        window_start="2026-12-09T08:00",
        window_end="2026-12-09T20:00",
        indoor=True,
    )["activity"]
    row = session.get(ActivityRow, uuid.UUID(training["id"]))
    assert row is not None
    row.place(at(9, 17), minutes=45)
    session.flush()
    assert (
        err(session, "report_activity", activity_id=training["id"], outcome="missed")
        == "activité pas encore commencée : rien à déclarer"
    )
    done = ok(session, "report_activity", activity_id=training["id"], outcome="done")["activity"]
    assert done["status"] == "done"
    assert [s.state for s in row.sessions] == ["cancelled"]


def test_a_whole_day_stays_planned_the_days_the_clocks_change(session: Session) -> None:
    """Read again from the base, an event of whole days over a change of clocks (23 h or 25 h
    long) is still an event with its time: a change of its notes leaves it planned."""
    seed(session)
    for first, last in (("2027-03-27", "2027-03-29"), ("2027-10-31", "2027-10-31")):
        days = ok(
            session,
            "create_event",
            title="Vacances",
            all_day=True,
            start=f"{first}T00:00",
            all_day_last_day=last,
        )["activity"]
        session.flush()
        session.expire_all()
        noted = ok(session, "update_event", activity_id=days["id"], notes="x")["activity"]
        assert (noted["status"], noted["duration_minutes"]) == ("active", days["duration_minutes"])


def test_a_deadline_removed_is_removed_whatever_else_is_given(session: Session) -> None:
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="task",
        title="Rapport",
        duration_minutes=60,
        deadline="2026-12-10",
    )["activity"]
    freed = ok(
        session, "update_event", activity_id=task["id"], clear_deadline=True, deadline="2026-12-20"
    )
    assert freed["activity"]["window_end"] is None


def test_a_series_keeps_its_window_as_one_occurrence_does(session: Session) -> None:
    seed(session)
    first = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-10T18:00",
        window_end="2026-12-10T20:00",
        rrule="FREQ=WEEKLY;COUNT=3",
    )["first"]
    for scope in ("occurrence", "following", "series"):
        assert (
            err(session, "update_event", activity_id=first["id"], scope=scope, duration_minutes=180)
            == "fenêtre plus courte que la durée"
        )


def test_a_series_held_at_a_time_and_made_longer_is_freed_again(session: Session) -> None:
    """Held at a time, a series takes a length beyond its window (the time given widens it);
    freeing that time afterwards is not a length asked for: accepted."""
    seed(session)
    first = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        start="2026-12-10T18:00",
        duration_minutes=60,
        window_start="2026-12-10T18:00",
        window_end="2026-12-10T20:00",
        rrule="FREQ=WEEKLY;COUNT=3",
    )["first"]
    ok(session, "update_event", activity_id=first["id"], scope="series", duration_minutes=150)
    freed = ok(session, "update_event", activity_id=first["id"], scope="series", clear_time=True)
    assert freed["changed"] == ["start"]


def test_a_session_of_study_lasts_at_least_half_an_hour(session: Session) -> None:
    """User's decision of 24/12 (#47): no session of study shorter than 30 minutes by default
    (no more quarters of an hour squeezed between two commitments); a rest shorter than that
    is not planned, the activity keeps showing it as left."""
    seed(session)
    study = ok(session, "create_event", kind="study", title="Chimie", duration_minutes=120)
    assert study["activity"]["session_minutes"] == [30, 120]
    short = ok(session, "create_event", kind="study", title="Fiche", session_max_minutes=20)
    assert short["activity"]["session_minutes"] == [20, 20]  # asked shorter: as asked
    lowered = ok(
        session, "update_event", activity_id=study["activity"]["id"], session_max_minutes=20
    )
    assert lowered["activity"]["session_minutes"] == [20, 20]  # the user's word, no refusal
    ok(session, "update_event", activity_id=study["activity"]["id"], session_max_minutes=120)
    ok(session, "log_work", activity_id=study["activity"]["id"], minutes=105)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    rest = [
        (item.end_at - item.start_at) // timedelta(minutes=1)
        for item in session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.activity_id == uuid.UUID(study["activity"]["id"]),
                PlanItemRow.state == "planned",
            )
        )
    ]
    assert rest == []
    (left,) = [
        a["remaining_minutes"]
        for a in ok(session, "list_activities")["activities"]
        if a["title"] == "Chimie"
    ]
    assert left == 15
