"""The validated decisions, end to end on a REAL PostgreSQL (operations -> planner -> storage).

Each test names the decision it checks (ARCHITECTURE.md §2, §8, §9)."""

import itertools
import uuid
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.models import (
    ActivityRow,
    AvailabilityRow,
    FixedEventRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    StudyTaskRow,
)
from tempo.db.store import (
    active_version,
    get_setting,
    notify,
    open_questions,
    propose,
    record_replan_attempt,
    set_setting,
)
from tempo.domain.models import EventStatus
from tempo.domain.ops import remaining_minutes
from tempo.planning.proposals import decide
from tempo.planning.service import mark_missed_blocks, replan
from tempo.planning.views import schedule_items
from tempo.sync.ics_repository import get_or_create_source
from tempo.worker.jobs import replan_due
from tests.integration.conftest import cache_profiles
from tests.integration.test_planning_service import NOW, TZ, at, published_trips, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.usefixtures("planner")


def ctx(session: Session, now: datetime = NOW) -> OpContext:
    return OpContext(session=session, now=now, tz=TZ, actor="test", routing=FakeRouting())


def ok(session: Session, name: str, now: datetime = NOW, **args: Any) -> dict[str, Any]:
    outcome = run_operation(ctx(session, now), name, args)
    assert outcome["ok"], outcome
    result: dict[str, Any] = outcome["result"]
    return result


def blocks(session: Session, **where: Any) -> list[PlanItemRow]:
    query = select(PlanItemRow).where(PlanItemRow.kind == "study")
    for key, value in where.items():
        query = query.where(getattr(PlanItemRow, key) == value)
    return list(session.scalars(query))


def lecture(session: Session, uid: str, start: datetime, end: datetime, title: str) -> None:
    source = get_or_create_source(session, "université")
    session.add(
        FixedEventRow(
            source_id=source.id,
            uid=uid,
            start_at=start,
            end_at=end,
            summary=title,
            location="Auditoire A.1",
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.flush()


def evening_at_home(session: Session) -> None:
    """Journeys link commitments directly: the user declares the evening at home before the
    10 December, so that day starts with a journey from home."""
    ok(
        session,
        "set_planned_location",
        place_id="home",
        start="2026-12-09T18:00",
        end="2026-12-10T07:00",
    )


def test_completed_task_removes_every_remaining_session_including_locked(session: Session) -> None:
    """C16: completed -> remaining sessions (locked ones too) removed, never 'missed'."""
    task = seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    planned = sorted(blocks(session, task_id=task.id, state="planned"), key=lambda b: b.start_at)
    ok(session, "log_work", block_id=str(planned[0].id))  # history to keep
    ok(session, "set_lock", target_id=f"block:{planned[-1].id}", locked=True)
    result = ok(session, "update_task", task_id=str(task.id), completed=True)
    assert result["cancelled_sessions"] == len(planned) - 1
    states = {b.id: b.state for b in blocks(session, task_id=task.id)}
    assert states[planned[0].id] == "done"
    assert all(state in ("done", "cancelled") for state in states.values())
    later = planned[-1].end_at + timedelta(hours=1)
    assert mark_missed_blocks(session, later) == 0
    replan(session, FakeRouting(), later, TZ, reason="t")
    kinds = [n.kind for n in session.scalars(select(NotificationRow))]
    assert "missed_block" not in kinds


def test_same_day_move_is_proposed_and_applied_only_on_approval(session: Session) -> None:
    """C31: today's placements move only with approval; the proposed slot is held."""
    seed(session)
    outing = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-07T13:00",
        window_end="2026-12-07T19:00",
        remote=True,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(outing["id"]))
    assert row is not None and row.start_at is not None
    first = row.start_at
    ok(
        session,
        "create_event",
        title="Dentiste",
        scheduling="fixed",
        start=first.isoformat(),
        duration_minutes=60,
        remote=True,
    )
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert row.start_at == first  # not moved automatically
    assert version.summary["status"] == "pending_approval"
    (proposal,) = session.scalars(select(ProposalRow).where(ProposalRow.kind == "move_activity"))
    target = datetime.fromisoformat(proposal.details["to_start"])
    assert target.date() == first.date() and target != first
    # The held slot stays free for it while the user decides.
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert row.start_at == first
    decide(session, proposal.id, True, actor="test", now=NOW)
    assert row.start_at == target and row.locked is False
    final = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert row.start_at == target and final.summary["pending_approval"] == []


def test_declined_same_day_move_is_not_replaced_today(session: Session) -> None:
    seed(session)
    outing = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-07T13:00",
        window_end="2026-12-08T19:00",
        remote=True,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(outing["id"]))
    assert row is not None and row.start_at is not None
    if row.start_at.astimezone(TZ).date() != NOW.date():
        row.place(at(7, 14))
        session.flush()
    ok(
        session,
        "create_event",
        title="Réunion",
        scheduling="fixed",
        start=row.start_at.isoformat(),
        duration_minutes=60,
        remote=True,
    )
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    (proposal,) = session.scalars(select(ProposalRow).where(ProposalRow.kind == "move_activity"))
    decide(session, proposal.id, False, actor="test", now=NOW)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert row.start_at is not None
    assert row.start_at.astimezone(TZ).date() == date(2026, 12, 8)


def test_explicit_request_to_reorganise_today_needs_no_second_approval(session: Session) -> None:
    """C31: a user-requested rearrangement of today is not proposed again."""
    seed(session)
    outing = ok(
        session,
        "create_event",
        title="Courses",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-07T13:00",
        window_end="2026-12-07T19:00",
        remote=True,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(outing["id"]))
    assert row is not None and row.start_at is not None
    ok(
        session,
        "create_event",
        title="Dentiste",
        scheduling="fixed",
        start=row.start_at.isoformat(),
        duration_minutes=60,
        remote=True,
    )
    result = ok(session, "plan_now", allow_today=True)
    assert result["pending_approval"] == []
    assert (
        list(session.scalars(select(ProposalRow).where(ProposalRow.kind == "move_activity"))) == []
    )


def test_general_unavailability_blocks_everything_category_only_its_own(session: Session) -> None:
    """C3: 'not available' covers every flexible activity; 'no training' only trainings."""
    seed(session)
    ok(session, "add_availability_exception", day="2026-12-10", available=False)
    ok(
        session,
        "add_availability_exception",
        day="2026-12-11",
        available=False,
        applies_to="training",
    )
    created = ok(
        session,
        "create_event",
        title="Gainage",
        kind="training",
        scheduling="flexible",
        duration_minutes=45,
        window_start="2026-12-10T06:00",
        window_end="2026-12-12T22:00",
        remote=True,
    )["activity"]
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    days = {b.start_at.astimezone(TZ).date() for b in blocks(session, version_id=version.id)}
    assert date(2026, 12, 10) not in days
    row = session.get(ActivityRow, uuid.UUID(created["id"]))
    assert row is not None and row.start_at is not None
    assert row.start_at.astimezone(TZ).date() == date(2026, 12, 12)
    rules = ok(session, "get_rules")
    assert {e["applies_to"] for e in rules["exceptions"]} == {"all", "training"}


def test_temporary_preference_expires_without_touching_the_permanent_one(session: Session) -> None:
    """C29: one mechanism for temporary preferences; the permanent value is unchanged."""
    seed(session)
    ok(
        session,
        "update_settings",
        activity_hours={"start": "18:00", "end": "21:00"},
        period_start="2026-12-07T00:00",
        period_end="2026-12-09T00:00",
    )
    assert get_setting(session, "activity_hours") == {"start": "06:00", "end": "22:00"}
    created = ok(
        session,
        "create_event",
        title="Lecture",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-08T06:00",
        window_end="2026-12-08T23:00",
        remote=True,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(created["id"]))
    assert row is not None and row.start_at is not None
    assert row.start_at.astimezone(TZ).hour >= 18
    assert ok(session, "get_rules")["temporary_preferences"]
    later = ok(session, "get_rules", now=at(10, 8))
    assert later["temporary_preferences"] == []


def test_residence_changes_after_the_last_class_and_asks_without_class(session: Session) -> None:
    """C12: after the last class of the change day; no class that day -> a question."""
    seed(session)
    session.add(PlaceRow(id="dad", name="Papa", latitude=50.60, longitude=4.70))
    session.flush()
    set_setting(
        session,
        "residence_alternation",
        {
            "residences": ["dad", "home"],
            "first_day": "2026-12-11",
            "switch_at": None,
            "period_days": 7,
        },
    )
    set_setting(session, "horizon_days", 9)
    lecture(session, "fri-1", at(11, 8), at(11, 10), "Chimie")
    lecture(session, "fri-2", at(11, 14), at(11, 16), "Physique")
    now = at(10, 20)
    version = replan(session, FakeRouting(), now, TZ, reason="t")
    friday = [
        (t["origin"], t["destination"])
        for t in published_trips(session)
        if t["start"].startswith("2026-12-11")
    ]
    # The chain goes on from Wednesday's class at the campus (no base change since, no
    # implicit return home); the residence changes after the last class of the change day.
    assert friday == [("campus", "dad")]
    assert any("18/12" in q for q in version.summary["questions"])
    ok(session, "set_residence_switch", now=now, day="2026-12-18", at="17:00")
    version = replan(session, FakeRouting(), now, TZ, reason="t")
    assert version.state == "active", version.summary["violations"]
    assert not any("18/12" in q for q in version.summary["questions"])
    # Within a day the journeys follow each other; between days the active residence is the
    # reference: no return is invented after the race, the next change leaves from it.
    travel = published_trips(session)
    assert [(t["origin"], t["destination"]) for t in travel if "2026-12-12" in t["start"]] == [
        ("dad", "club")
    ]
    (move,) = [t for t in travel if t["start"].startswith("2026-12-18")]
    assert (move["origin"], move["destination"]) == ("dad", "home")
    assert datetime.fromisoformat(move["start"]) >= at(18, 17)
    open_questions = [
        n
        for n in session.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
        if n.resolved_at is None and "18/12" in n.message
    ]
    assert open_questions == []  # resolved automatically once answered


def test_replanning_days_later_keeps_the_planned_origin(session: Session) -> None:
    """The chain survives a re-plan days after the last commitment: the next journey leaves
    from the last place reached (a forecast, not the GPS), until a declared change of base."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    friday = at(11, 8)  # two days after the last class (9 December at the campus)
    replan(session, FakeRouting(), friday, TZ, reason="t")
    assert [t["origin"] for t in published_trips(session) if t["destination"] == "club"] == [
        "campus"
    ]
    where = ok(session, "get_location", now=friday)
    assert (where["source"], where["place_id"], where["position"]) == (
        "previous_stop",
        "campus",
        "planned",
    )
    ok(
        session,
        "set_planned_location",
        place_id="home",
        start=at(10, 18).isoformat(),
        end=at(11, 7).isoformat(),
    )
    replan(session, FakeRouting(), friday, TZ, reason="t")
    assert [t["origin"] for t in published_trips(session) if t["destination"] == "club"] == ["home"]


@pytest.mark.parametrize(
    ("outcome", "remote", "origin"),
    [
        (None, False, "pool"),
        ("done", False, "pool"),
        ("partial", False, "pool"),
        ("missed", False, "campus"),
        ("cancel", False, "campus"),
        ("done", True, "campus"),
    ],
)
def test_attended_activity_is_the_last_place_reached(
    session: Session, outcome: str | None, remote: bool, origin: str
) -> None:
    """An activity attended in person (as planned, or reported done even partly) is a place
    reached once over; a missed, cancelled or remote one never is. A re-plan days later leaves
    from it."""
    seed(session)
    session.add(PlaceRow(id="pool", name="Piscine", latitude=50.67, longitude=4.62))
    session.flush()
    physio = ok(
        session,
        "create_event",
        title="Kiné",
        scheduling="fixed",
        start=at(10, 14).isoformat(),
        duration_minutes=60,
        place_id="pool",
        remote=remote,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    after = at(10, 16)
    if outcome == "cancel":
        ok(session, "cancel_event", now=after, activity_id=physio["id"])
    elif outcome is not None:
        ok(session, "report_activity", now=after, activity_id=physio["id"], outcome=outcome)
    replan(session, FakeRouting(), after, TZ, reason="t")  # the journey there leaves the plan
    friday = at(11, 8)
    replan(session, FakeRouting(), friday, TZ, reason="t")
    assert [t["origin"] for t in published_trips(session) if t["destination"] == "club"] == [origin]
    where = ok(session, "get_location", now=friday)
    assert (where["place_id"], where["position"]) == (origin, "planned")


def test_cancelled_training_is_restored_with_its_content(session: Session) -> None:
    """A cancelled activity is found, restored rather than recreated (its prescribed content is
    kept) and adapted in the same change, even once its original day is past."""
    seed(session)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    ok(session, "cancel_event", activity_id=str(training.id))
    assert not ok(session, "list_activities", text="Fractionné")["activities"]
    found = ok(session, "list_activities", text="Fractionné", include_inactive=True)["activities"]
    assert [a["status"] for a in found] == ["cancelled"]
    restored = ok(
        session, "update_event", activity_id=str(training.id), restore=True, duration_minutes=45
    )["activity"]
    assert (restored["status"], restored["duration_minutes"], restored["notes"]) == (
        "active",
        45,
        "6 x 800 m",
    )
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert training.start_at is not None
    assert training.start_at.astimezone(TZ).date() == date(2026, 12, 8)
    ok(session, "cancel_event", activity_id=str(training.id))
    later = at(10, 8)  # its window is past: reused on a new day, still with its content
    refused = run_operation(
        ctx(session, later), "update_event", {"activity_id": str(training.id), "restore": True}
    )
    assert not refused["ok"] and "passé" in refused["error"]
    again = ok(
        session,
        "update_event",
        now=later,
        activity_id=str(training.id),
        restore=True,
        window_start=at(11, 8).isoformat(),
        window_end=at(11, 20).isoformat(),
    )["activity"]
    assert (again["status"], again["notes"]) == ("active", "6 x 800 m")
    active = run_operation(
        ctx(session, later), "update_event", {"activity_id": str(training.id), "restore": True}
    )
    assert not active["ok"] and "seule une activité annulée" in active["error"]
    whole = run_operation(
        ctx(session, later),
        "update_event",
        {"activity_id": str(training.id), "restore": True, "scope": "series"},
    )
    assert not whole["ok"] and "une activité à la fois" in whole["error"]


def test_an_activity_starting_now_is_recorded_and_the_past_is_never_planned(
    session: Session,
) -> None:
    """« Je pars courir » : an activity starting now is recorded as it happens; one already over
    is refused, whether created or moved there (also when a prepared change is confirmed)."""
    seed(session)
    run: dict[str, Any] = {
        "title": "Course",
        "kind": "training",
        "scheduling": "fixed",
        "remote": True,
    }
    now = ok(session, "create_event", start=NOW.isoformat(), duration_minutes=45, **run)
    assert now["activity"]["status"] == "active"
    earlier = (NOW - timedelta(hours=2)).isoformat()
    past = run_operation(
        ctx(session), "create_event", {**run, "start": earlier, "duration_minutes": 45}
    )
    assert not past["ok"] and "passé" in past["error"]
    moved = run_operation(
        ctx(session), "update_event", {"activity_id": now["activity"]["id"], "start": earlier}
    )
    assert not moved["ok"] and "passé" in moved["error"]


def test_study_needs_no_availability_and_reports_its_capacity(session: Session) -> None:
    """Without specific study windows, study fits in the free active hours (availability is
    never asked); the plan reports the free time, the planned volume and the weekly average;
    a study may have no subject."""
    seed(session)
    session.execute(delete(AvailabilityRow))
    task = ok(session, "create_task", estimated_minutes=180, splittable=True)["task"]
    assert task["title"] == "Étude"
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    planned = blocks(session, task_id=uuid.UUID(task["id"]), state="planned")
    assert sum((b.end_at - b.start_at) // timedelta(minutes=1) for b in planned) == 180
    assert all(6 <= b.start_at.astimezone(TZ).hour < 22 for b in planned)
    capacity = version.summary["study_capacity"]
    assert capacity["free_minutes"] > capacity["planned_minutes"] >= 180
    assert capacity["weekly_free_minutes"] > 0
    assert ok(session, "explain_plan")["active_plan"]["study_capacity"] == capacity
    rules = ok(session, "get_rules")
    assert (rules["weekly_windows"], rules["study_availability"]) == ([], "activity_hours")


def test_weekly_goal_is_spread_over_each_week_and_renewed(session: Session) -> None:
    """« 4 h par semaine » : every week of the horizon gets its goal, spread over it; the
    current one counts only its own work, is never completed for good, and the next Monday the
    following week becomes current."""
    seed(session)
    set_setting(session, "horizon_days", 14)  # two weeks ahead: future weeks are planned too
    goal = ok(
        session, "create_task", title="Lecture", estimated_minutes=240, per="week", splittable=True
    )["task"]
    assert (goal["per"], goal["target_date"]) == ("week", "2026-12-13")
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    planned = blocks(session, task_id=uuid.UUID(goal["id"]), state="planned")
    for first, last in ((7, 13), (14, 20)):
        week = [b for b in planned if first <= b.start_at.astimezone(TZ).day <= last]
        minutes = sum((b.end_at - b.start_at) // timedelta(minutes=1) for b in week)
        assert 240 <= minutes < 240 + 90, (first, minutes)  # whole sessions may overshoot
        assert len({b.start_at.astimezone(TZ).date() for b in week}) > 1  # spread over the week
    ok(session, "log_work", now=at(8, 20), task_id=goal["id"], minutes=240)
    task = session.get(StudyTaskRow, uuid.UUID(goal["id"]))
    assert task is not None and not task.archived and remaining_minutes(task) == 0
    replan(session, FakeRouting(), at(14, 6), TZ, reason="t")
    assert (task.target_date, remaining_minutes(task)) == (date(2026, 12, 20), 240)


def test_a_missing_journey_states_its_real_cause(session: Session) -> None:
    """Asked why a journey is missing, the schedule gives the planner's real cause for each."""
    seed(session)
    evening_at_home(session)
    lecture(session, "am", at(10, 10), at(10, 12), "Analyse")
    lecture(session, "pm", at(10, 14), at(10, 16), "Algèbre")
    lecture(session, "where", at(11, 10), at(11, 12), "Chimie")
    row = session.scalars(select(FixedEventRow).where(FixedEventRow.uid == "where")).one()
    row.location = "Salle inconnue"
    call: dict[str, Any] = {
        "title": "Appel",
        "scheduling": "fixed",
        "duration_minutes": 30,
        "remote": True,
    }
    ok(session, "create_event", start=at(10, 18).isoformat(), **call)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    schedule = ok(session, "get_schedule", start=at(10, 0).isoformat(), end=at(12, 0).isoformat())
    why = {i["title"]: i.get("no_journey") for i in schedule["items"] if i["type"] != "travel"}
    assert why["Analyse"] is None  # reached by a journey from home
    assert why["Algèbre"].startswith("déjà sur place : Campus")
    assert why["Chimie"].startswith("lieu inconnu")
    assert why["Appel"].startswith("à distance")


@pytest.mark.parametrize("asked", [False, True], ids=["moved by the re-plan", "time asked"])
def test_a_change_reports_its_concrete_effects_and_only_new_problems(
    session: Session, asked: bool
) -> None:
    """A re-plan states what IT changes (old and new times), leaves zero counts out and repeats
    no problem the plan already had. A time the user asks for (``update_event``) is in the plan
    at once and reported by that operation's own result: the re-plan that follows reports only
    what it induces."""
    seed(session)
    blocked: dict[str, Any] = {"title": "Bloquée", "scheduling": "flexible", "remote": True}
    ok(
        session,
        "create_event",
        duration_minutes=120,
        window_start=at(9, 10).isoformat(),
        window_end=at(9, 12).isoformat(),
        **blocked,
    )
    first = ok(session, "plan_now")
    assert first["new_problems"] == ["« Bloquée » sans créneau possible"]
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    if asked:
        moved = ok(
            session, "update_event", activity_id=str(training.id), start=at(8, 15).isoformat()
        )
        assert datetime.fromisoformat(moved["activity"]["planned_start"]) == at(8, 15)
    else:  # a narrower window: the re-plan itself moves the training
        ok(
            session,
            "update_event",
            activity_id=str(training.id),
            window_start=at(8, 15).isoformat(),
            window_end=at(8, 17).isoformat(),
        )
    result = ok(session, "plan_now")
    moves = [c for c in result["changes"] if c.startswith("« Fractionné » déplacée")]
    if asked:
        assert moves == []
        assert training.start_at == at(8, 15)
    else:
        assert len(moves) == 1 and moves[0].startswith("« Fractionné » déplacée du 08/12")
        assert moves[0].endswith("au 08/12 à 15:00")
    assert not any(change.startswith("0 ") for change in result["changes"])
    assert result["new_problems"] == []  # « Bloquée » was already unplaced


def test_an_unchanged_or_only_live_journey_is_not_reported_recalculated(
    session: Session,
) -> None:
    """« trajets recalculés » means a change the user sees (times, status, places, lines,
    tracks, notices): neither a recalculation giving the same journeys nor a change of the
    realtime flags of a published itinerary."""
    seed(session)
    ok(session, "plan_now")
    again = ok(session, "plan_now")
    assert again["diff"]["journeys_changed"] is False
    assert "trajets recalculés" not in again["changes"]
    for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel")):
        assert row.journey is not None and row.journey["legs"]
        legs = [
            {**leg, "realtime_reported": True, "prediction_freshness": "unverified"}
            for leg in row.journey["legs"]
        ]
        row.journey = {**row.journey, "legs": legs}
        row.observed = {"refresh_status": "checked"}
    session.flush()
    live = ok(session, "plan_now")
    assert live["diff"]["journeys_changed"] is False


def test_a_rejected_attempt_keeps_its_journeys_with_problems(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``explain_plan`` shows, for the last rejected attempt, its journeys that are not routed,
    as the published journeys read (the attempt itself is never published)."""
    from tempo.planning import service
    from tempo.planning.engine import OutcomeStatus, PlanningInput, PlanningOutcome, run_planning
    from tests.integration.test_plan_characterization import bare_week
    from tests.test_engine import Timetable

    bare_week(session)
    replan(session, Timetable([at(9, 8, 50)]), NOW, TZ, reason="first")

    def invalid(data: PlanningInput, routing: Any) -> PlanningOutcome:
        outcome = run_planning(data, routing)
        outcome.status, outcome.violations = OutcomeStatus.INVALID, ["refusé pour le test"]
        return outcome

    monkeypatch.setattr(service, "run_planning", invalid)
    rejected = replan(session, Timetable([]), NOW + timedelta(minutes=5), TZ, reason="rejected")
    assert rejected.state == "rejected"
    explained = ok(session, "explain_plan", now=NOW + timedelta(minutes=5))
    (trip,) = explained["last_rejected_attempt"]["journeys_with_problems"]
    assert (trip["origin"], trip["destination"], trip["status"]) == ("home", "campus", "impossible")
    assert trip["legs"] == [] and trip["event_title"] == "Analyse"
    assert trip["origin_name"] == "Kot" and datetime.fromisoformat(trip["start"]) < at(9, 10)
    assert explained["active_plan"]["journeys_with_problems"] == []  # the plan stays routed


def test_a_move_proposed_for_a_session_brings_it_back_with_its_identifier(
    session: Session,
) -> None:
    """A session of the day that no longer fits leaves the plan while its move waits; the
    approval brings the same session (identifier, calendar UID) back at the proposed slot."""
    from tests.integration.test_plan_characterization import _displaced_block

    proposal, now = _displaced_block(session)
    identifier = uuid.UUID(proposal.details["ref"].removeprefix("block:"))
    assert proposal.details["ref"].startswith("block:") and uuid.UUID(proposal.details["task_id"])
    assert session.get(PlanItemRow, identifier) is None
    decide(session, proposal.id, True, actor="test", now=now)
    row = session.get(PlanItemRow, identifier)
    assert row is not None and (row.kind, row.state, row.locked) == ("study", "planned", False)
    target = (proposal.details["to_start"], proposal.details["to_end"])
    assert (row.start_at, row.end_at) == tuple(datetime.fromisoformat(t) for t in target)


def test_the_next_event_is_never_a_session_already_done(session: Session) -> None:
    """A session reported done stays visible (counted in today's study) but is not the next
    event: the user is past it."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    first = min(blocks(session), key=lambda b: b.start_at)
    # The solver may put a class, an activity or a trip right before the session: stand just
    # after whatever else ends before it, so that the session is the next event whatever the plan.
    others = schedule_items(session, NOW, NOW + timedelta(days=7), tz=TZ, as_of=NOW)
    ends = [
        datetime.fromisoformat(i["end"])
        for i in others
        if i["type"] != "travel" and i["id"] != f"block:{first.id}"
    ]
    early = max([NOW, *(e for e in ends if e <= first.start_at)])
    assert early < first.end_at
    before = ok(session, "get_summary", now=early)
    assert before["next_event"]["id"] == f"block:{first.id}"
    ok(session, "log_work", now=early, block_id=str(first.id))
    after = ok(session, "get_summary", now=early)
    assert after["next_event"]["id"] != f"block:{first.id}"
    if first.start_at.astimezone(TZ).date() == early.astimezone(TZ).date():
        assert after["today_study_minutes"] == before["today_study_minutes"]


def test_a_deadline_problem_is_notified_once_closed_when_solved_and_reopened(
    session: Session,
) -> None:
    """One notification per missed deadline, kept current day after day; closed once the plan
    covers it again, opened anew (delivered again) if it comes back."""
    seed(session)
    task = ok(
        session,
        "create_task",
        title="Mémoire",
        estimated_minutes=3000,
        splittable=True,
        target_date="2026-12-08",
    )["task"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    # Today's sessions may move (allow_today): each re-plan below is valid and published.
    later: dict[str, Any] = {"reason": "t", "allow_today": True}
    replan(session, FakeRouting(), at(8, 6), TZ, **later)  # the next day, still missed

    def deadlines() -> list[NotificationRow]:
        session.expire_all()
        query = select(NotificationRow).where(NotificationRow.kind == "deadline")
        return list(session.scalars(query))

    assert [(n.dedupe_key, n.resolved_at) for n in deadlines()] == [
        (f"deadline:{task['id']}", None)
    ]
    ok(session, "update_task", now=at(8, 6), task_id=task["id"], estimated_minutes=60)
    replan(session, FakeRouting(), at(8, 6), TZ, **later)
    assert deadlines()[0].resolved_at is not None
    ok(session, "update_task", now=at(8, 7), task_id=task["id"], estimated_minutes=3000)
    replan(session, FakeRouting(), at(8, 7), TZ, **later)
    (again,) = deadlines()
    assert again.resolved_at is None and again.acknowledged_at is None


def test_a_question_waiting_for_a_proposal_survives_replanning(session: Session) -> None:
    seed(session)
    details = {"timezone": "Europe/Brussels", "origin": "m", "sessions": []}
    proposal = propose(session, "coach_plan", "Plan : semaine à préciser", details, "coach_plan:m")
    notify(session, "question", "Semaine", "Quel lundi ?", f"proposal:{proposal}")
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert f"proposal:{proposal}" in [q.dedupe_key for q in open_questions(session)]


def test_exam_gets_the_full_margin_and_the_official_start_is_shown(session: Session) -> None:
    """C4 / C18: no tolerance for exams; the displayed start is always the official one."""
    seed(session)
    lecture(session, "exam", at(10, 9), at(10, 12), "Examen d'analyse")
    evening_at_home(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    trips = [t for t in published_trips(session) if t["event_title"] == "Examen d'analyse"]
    assert trips and datetime.fromisoformat(trips[0]["arrival"]) == at(10, 8, 50)
    classes = [t for t in published_trips(session) if t["event_title"] == "Analyse"]
    assert classes and datetime.fromisoformat(classes[0]["event_start"]).minute == 0
    # Soft tolerance: journeys at any time, nothing to save, the official start is kept.
    assert datetime.fromisoformat(classes[0]["end"]).minute == 0


def test_unconfirmed_journeys_are_refreshed_automatically(session: Session, planner: str) -> None:
    """C6: during an outage the plan keeps previous itineraries, then refreshes them. Step 6:
    those of the stored timetable (travel profiles), ``unconfirmed``."""
    seed(session)
    if planner == "new":
        cache_profiles(session, FakeRouting(), NOW, TZ)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    down = replan(session, FakeRouting(fail=True), NOW + timedelta(minutes=1), TZ, reason="t")
    assert down.state == "active" and down.summary["status"] == "partial"
    marked = {"unconfirmed"} if planner == "new" else {"stale"}
    assert {t["status"] for t in published_trips(session)} == marked
    assert down.summary["journeys_to_refresh"] > 0
    record_replan_attempt(session, NOW + timedelta(minutes=1), None)
    assert replan_due(session, NOW + timedelta(minutes=5), TZ) is None
    assert replan_due(session, NOW + timedelta(minutes=20), TZ) == "journeys to confirm"
    back = replan(session, FakeRouting(), NOW + timedelta(minutes=20), TZ, reason="t")
    assert {t["status"] for t in published_trips(session)} == {"routed"}
    assert active_version(session) == back


def test_located_splittable_task_gets_several_sessions(session: Session) -> None:
    """C7: splitting follows the task, not its place; each session has its journeys."""
    seed(session)
    task = ok(
        session,
        "create_task",
        title="Révisions bibliothèque",
        estimated_minutes=240,
        splittable=True,
        place_id="campus",
        target_date="2026-12-11",
    )["task"]
    sessions = list(
        session.scalars(select(ActivityRow).where(ActivityRow.task_id == uuid.UUID(task["id"])))
    )
    assert sorted(s.duration_minutes or 0 for s in sessions) == [60, 90, 90]
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert version.summary["status"] == "complete", version.summary["issues"]
    for row in sessions:
        assert row.start_at is not None
    # Splitting is always a decision (nature, intent), never a duration threshold.
    for minutes in (45, 180):
        refused = run_operation(
            ctx(session), "create_task", {"title": "Rapport", "estimated_minutes": minutes}
        )
        assert "splittable" in refused["error"]


def test_migration_drops_arbitrary_switch_time_and_removed_preferences(database_url: str) -> None:
    from alembic import command

    from tempo.db.migrations import alembic_config, upgrade_to_head

    name = f"{make_url(database_url).database}_mig"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    try:
        command.upgrade(alembic_config(url), "0007")
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO app_setting (key, value) VALUES "
                    "('residence_alternation', CAST(:alt AS jsonb)), "
                    "('study_preferences', CAST(:prefs AS jsonb))"
                ),
                {
                    "alt": '{"value": {"residences": ["a"], "first_day": "2026-11-27", '
                    '"switch_at": "12:00", "period_days": 7}}',
                    "prefs": '{"value": {"preferred_block_minutes": 60, '
                    '"max_daily_study_minutes": 360, "max_blocks_per_subject_per_day": 2, '
                    '"min_gap_same_subject_minutes": 30}}',
                },
            )
        upgrade_to_head(url)
        with engine.connect() as conn:
            rows: dict[str, Any] = dict(
                conn.execute(text("SELECT key, value->'value' FROM app_setting")).all()
            )
        assert rows["residence_alternation"]["switch_at"] is None
        assert rows["study_preferences"] == {"preferred_block_minutes": 60}
        engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_uncertain_exam_is_asked_and_planned_on_the_safe_side(session: Session) -> None:
    """An ambiguous title keeps the full margin and asks; the answer applies to the series."""
    seed(session)
    lecture(session, "quiz", at(10, 9), at(10, 11), "Test de chimie")
    lecture(session, "quiz-2", at(11, 9), at(11, 11), "Test de chimie")  # same title again
    evening_at_home(session)
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert [q for q in version.summary["questions"] if "Test de chimie" in q] != []
    assert len([q for q in version.summary["questions"] if "Test de chimie" in q]) == 1
    trip = next(t for t in published_trips(session) if t["event_title"] == "Test de chimie")
    assert datetime.fromisoformat(trip["arrival"]) == at(10, 8, 50)  # no tolerance meanwhile
    question = next(
        n for n in session.scalars(select(NotificationRow)) if "Test de chimie" in n.message
    )
    assert question.due_at == at(10, 9)
    for uid in ("quiz", "quiz-2"):
        event = session.scalars(select(FixedEventRow).where(FixedEventRow.uid == uid)).one()
        ok(session, "set_exam", event_id=f"event:{event.id}", exam=False)
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert not any("Test de chimie" in q for q in version.summary["questions"])
    trip = next(t for t in published_trips(session) if t["event_title"] == "Test de chimie")
    # A class again: tolerance allowed, unused here (nothing to save), official arrival.
    assert datetime.fromisoformat(trip["end"]) == at(10, 9)
    session.refresh(question)
    assert question.resolved_at is not None


def test_known_busy_weeks_beyond_the_horizon_are_anticipated(session: Session) -> None:
    """C13/C26: a full timetable after the horizon makes Tempo plan more now, and say so."""
    seed(session)  # horizon 6 days from 2026-12-07; study windows 08:00-20:00 every day
    target = date(2026, 12, 27)
    ok(
        session,
        "create_task",
        title="Mémoire",
        estimated_minutes=1800,
        splittable=True,
        target_date=target.isoformat(),
    )
    calm = replan(session, FakeRouting(), NOW, TZ, reason="t").summary["spread"]
    for day in range(14, 28):
        lecture(session, f"busy-{day}", at(day, 8), at(day, 20), "Stage")
    busy = replan(session, FakeRouting(), NOW, TZ, reason="t")
    (share_calm,) = calm.values()
    (share_busy,) = busy.summary["spread"].values()
    # Nothing can be done in the busy weeks: what does not fit there is planned now.
    assert share_busy > share_calm
    assert any("Mémoire" in w for w in busy.summary["warnings"]) or share_busy == 1800


def test_migrations_0008_0009_round_trip_keeps_user_data(database_url: str) -> None:
    from alembic import command

    from tempo.db.migrations import alembic_config, upgrade_to_head

    name = f"{make_url(database_url).database}_rt"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    try:
        upgrade_to_head(url)
        engine = create_engine(url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO place (id, name, latitude, longitude) "
                    "VALUES ('home', 'Kot', 50, 4);"
                    "INSERT INTO availability_window (id, weekday, start_minute, end_minute) "
                    "VALUES (gen_random_uuid(), 0, 480, 1200);"
                    "INSERT INTO app_setting (key, value) VALUES "
                    '(\'residence_alternation\', \'{"value": {"residences": ["home"], '
                    '"first_day": "2026-11-27", "switch_at": null, "period_days": 7}}\'),'
                    '(\'training_preferences\', \'{"value": {"time_of_day": "evening"}}\')'
                )
            )
        command.downgrade(alembic_config(url), "0007")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT place_id FROM availability_window")).scalar() == "home"
            rows: dict[str, Any] = dict(
                conn.execute(text("SELECT key, value->'value' FROM app_setting")).all()
            )
        assert rows["residence_alternation"]["switch_at"] == "12:00"
        assert rows["training_preferences"] == {"mornings": False}
        upgrade_to_head(url)
        with engine.connect() as conn:
            prefs = conn.execute(
                text("SELECT value->'value' FROM app_setting WHERE key = 'training_preferences'")
            ).scalar()
        assert prefs == {"time_of_day": "none"}
        engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_a_class_listing_several_rooms_reaches_their_place_once_they_are_aliases(
    session: Session,
) -> None:
    """A location naming several rooms resolves when each room is an alias of one place; an
    alias is added without re-sending coordinates and the same place is never created twice."""
    seed(session)
    nimy = {"place_id": "nimy", "name": "Plaine de Nimy", "latitude": 50.47, "longitude": 3.96}
    assert run_operation(ctx(session), "upsert_place", nimy)["ok"]
    lecture(session, "rooms", at(10, 14), at(10, 16), "Cours")
    row = session.scalars(select(FixedEventRow).where(FixedEventRow.uid == "rooms")).one()
    row.location = "NiDeVinci.Vaughan, NiDeVinci.Russel"
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert "nimy" not in [t["destination"] for t in published_trips(session)]
    ok(session, "upsert_place", place_id="nimy", aliases=["NiDeVinci.Vaughan", "NiDeVinci.Russel"])
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert [t["origin"] for t in published_trips(session) if t["destination"] == "nimy"] == [
        "campus"
    ]
    for twin in ({"name": "plaine de nimy"}, {"name": "Nimy", "aliases": ["NiDeVinci.Vaughan"]}):
        again = run_operation(
            ctx(session),
            "upsert_place",
            {"place_id": "nimy2", "latitude": 50.47, "longitude": 3.96, **twin},
        )
        assert not again["ok"] and "lieu déjà connu : nimy" in again["error"]
    place = session.get(PlaceRow, "nimy")
    assert place is not None and (place.name, place.latitude) == ("Plaine de Nimy", 50.47)


def test_a_place_is_a_duplicate_by_identity_never_by_nearness(session: Session) -> None:
    """Same coordinates or same MOTIS stop: the known place gets an alias instead. A nearby place
    (an access stop by the residence) or a namesake stays a place of its own."""
    seed(session)
    stop = {"place_id": "arret", "name": "Arrêt", "latitude": 50.6684, "longitude": 4.6123}
    near = run_operation(ctx(session), "upsert_place", {**stop, "motis_stop_id": "be_1"})
    assert near["ok"], near  # about 50 m from home: its own place
    same_stop = run_operation(
        ctx(session),
        "upsert_place",
        {
            "place_id": "autre",
            "name": "Autre",
            "latitude": 50.7,
            "longitude": 4.7,
            "motis_stop_id": "be_1",
        },
    )
    assert not same_stop["ok"] and "lieu déjà connu : arret" in same_stop["error"]


def test_published_calendar_matches_the_validated_day(session: Session) -> None:
    """4 December: one train there in the morning, classes, one train back; the calendar
    (get_schedule / phone feed) shows exactly the validated journeys, never overlapping."""
    from tempo.planning.views import schedule_items

    seed(session)
    created = run_operation(
        ctx(session),
        "upsert_place",
        {
            "place_id": "mons",
            "name": "Mons",
            "latitude": 50.45,
            "longitude": 3.95,
            "aliases": ["Mons B12"],
        },
    )
    assert created["ok"], created
    for uid, h in (("m1", 9), ("m2", 14)):
        lecture(session, uid, at(10, h), at(10, h + 2), "Cours")
        row = session.scalars(select(FixedEventRow).where(FixedEventRow.uid == uid)).one()
        row.location = "Mons B12"
    ok(
        session,
        "set_planned_location",
        place_id="home",
        start="2026-12-09T18:00",
        end="2026-12-11T18:00",
    )
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert version.state == "active", version.summary["violations"]
    day = [
        (t["origin"], t["destination"])
        for t in published_trips(session)
        if t["start"].startswith("2026-12-10")
    ]
    assert day == [("home", "mons"), ("mons", "home")]
    items = [
        i for i in schedule_items(session, at(10, 0), at(11, 0), tz=TZ) if i["type"] == "travel"
    ]
    assert [(i["origin"], i["destination"]) for i in items] == day
    spans = sorted(
        (datetime.fromisoformat(i["start"]), datetime.fromisoformat(i["end"])) for i in items
    )
    assert all(a[1] <= b[0] for a, b in itertools.pairwise(spans))
