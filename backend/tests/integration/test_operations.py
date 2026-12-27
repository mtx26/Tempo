"""Operation catalogue on a REAL PostgreSQL: the needs of ARCHITECTURE.md §1 (B02 to B11, their
status in §12) that do not need Home Assistant or a real LLM (events, series, tasks, work log,
rules, stability, proposals, reminders)."""

import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.application.requests import finish, open_turn, stage
from tempo.assistant.catalog import CATALOG, OpContext, run_operation
from tempo.const import PREFERRED_WEIGHT
from tempo.db.models import (
    ActivityRow,
    NotificationRow,
    PhonePositionRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    RecurrenceSeriesRow,
    ReminderRow,
    ScheduleVersion,
    WorkLogRow,
)
from tempo.db.store import TripNotice, active_version, notify, notify_trip, propose, set_setting
from tempo.domain.ops import DomainError, expand_all_series, expand_series, logged
from tempo.planning.proposals import decide
from tempo.planning.service import build_input, replan
from tempo.transport.motis import AddressMatch
from tempo.transport.places import Coordinates
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest, RoutingUnavailableError
from tests.integration.conftest import add_class
from tests.integration.test_planning_service import NOW, TZ, at, seed, study_rows
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def ctx(session: Session, now: datetime = NOW) -> OpContext:
    return OpContext(session=session, now=now, tz=TZ, actor="test", routing=FakeRouting())


def ok(session: Session, name: str, /, now: datetime = NOW, **args: Any) -> dict[str, Any]:
    outcome = run_operation(ctx(session, now), name, args)
    assert outcome["ok"], outcome
    result: dict[str, Any] = outcome["result"]
    return result


def err(session: Session, name: str, **args: Any) -> str:
    outcome = run_operation(ctx(session), name, args)
    assert not outcome["ok"], outcome
    return str(outcome["error"])


def test_catalogue_schemas_are_strict_objects() -> None:
    assert len(CATALOG) >= 30
    for op in CATALOG.values():
        schema = op.model.model_json_schema()
        assert schema["type"] == "object"
        assert schema.get("additionalProperties") is False, op.name


def test_invalid_arguments_and_unknown_operation_are_rejected(session: Session) -> None:
    assert "inconnue" in run_operation(ctx(session), "drop_tables", {})["error"]
    assert "arguments invalides" in err(
        session, "create_event", kind="study", title="x", sql="DROP"
    )


def test_fixed_appointment_in_a_free_slot_moves_nothing(session: Session) -> None:
    """B11: adding an event in free time keeps every existing study block."""
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="initial")
    before = {(b.start_at, b.end_at) for b in study_rows(session, first)}
    ok(
        session,
        "create_event",
        title="Dentiste",
        scheduling="fixed",
        start="2026-12-10T21:00",
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )
    result = ok(session, "plan_now")
    assert result["published"] and result["diff"]["moved_sessions"] == []
    after = {(b.start_at, b.end_at) for b in study_rows(session, active_version(session))}
    assert after == before


def test_fixed_appointment_over_study_is_respected_with_few_changes(session: Session) -> None:
    """B10/B11: a conflicting appointment displaces only what it overlaps."""
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="initial")
    blocks = list(study_rows(session, first))
    start, end = blocks[0].start_at, blocks[0].end_at  # the session itself moves (same row)
    ok(
        session,
        "create_event",
        title="Rendez-vous banque",
        scheduling="fixed",
        start=start.isoformat(),
        end=end.isoformat(),
        travel_to=False,
        travel_back=False,
    )
    result = ok(session, "plan_now")
    assert result["published"]
    assert result["diff"]["kept_sessions"] >= len(blocks) - 2
    version = active_version(session)
    assert version is not None
    for block in study_rows(session, version):
        assert block.end_at <= start or block.start_at >= end


def test_global_reorganisation_only_when_asked(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="initial")
    assert ok(session, "plan_now", mode="global")["state"] == "active"
    assert active_version(session).summary["mode"] == "global"  # type: ignore[union-attr]


def test_dry_run_publishes_nothing(session: Session) -> None:
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="initial")
    result = ok(session, "plan_now", dry_run=True)
    assert result["published"] is False
    assert active_version(session).id == first.id  # type: ignore[union-attr]


def test_compound_preview_uses_real_plan_and_rolls_back_all_steps(session: Session) -> None:
    """A turn runs its changes for real and previews them with the real re-plan; a failed step
    corrected in the turn records nothing; everything is rolled back, the active plan
    included."""
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="initial")
    turn = open_turn(replace(ctx(session), user_id="student"), "économie et dentiste")
    task = {"title": "Économie", "kind": "study", "duration_minutes": 90, "splittable": True}
    assert stage(turn, "create_event", task)["ok"]
    event = {
        "title": "Dentiste",
        "duration_minutes": 30,
        "scheduling": "fixed",
        "travel_to": False,
        "travel_back": False,
    }
    assert not stage(turn, "create_event", event)["ok"]  # a fixed event without its start
    assert stage(turn, "create_event", {**event, "start": "2026-12-10T21:00"})["ok"]
    preview = finish(turn, "Prêt.")
    assert preview.status == "pending_confirmation" and preview.proposal_id is not None
    row = session.get(ProposalRow, uuid.UUID(preview.proposal_id))
    assert row is not None and len(row.details["diff"]["added_sessions"]) >= 1
    assert [s["name"] for s in row.details["plan_changes"]] == ["create_event", "create_event"]
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Économie")) is None
    active = active_version(session)
    assert active is not None and active.id == first.id


def test_flexible_activity_diff_distinguishes_resize_and_cancellation(session: Session) -> None:
    seed(session)
    activity = ok(
        session,
        "create_event",
        title="Bibliothèque",
        scheduling="flexible",
        window_start="2026-12-09T17:00",
        window_end="2026-12-09T22:00",
        duration_minutes=45,
        travel_to=False,
        travel_back=False,
    )["activity"]
    identifier = activity["id"]
    first = ok(session, "plan_now")
    assert identifier in first["diff"]["added_sessions"]
    ok(session, "update_event", activity_id=identifier, duration_minutes=60)
    revised = ok(session, "plan_now")
    assert revised["diff"]["resized_sessions"] == [identifier]
    assert revised["diff"]["added_sessions"] == revised["diff"]["removed_sessions"] == []
    ok(session, "cancel_event", activity_id=identifier)
    cancelled = ok(session, "plan_now")
    assert identifier not in cancelled["diff"]["removed_sessions"]  # cancelled with its activity
    assert not [
        s
        for s in session.get_one(ActivityRow, uuid.UUID(identifier)).sessions
        if s.state == "planned"
    ]


def test_sessions_are_matched_by_closest_start_then_duration() -> None:
    """A published session keeps its identifier: matched task by task to the new session of
    closest start, then closest duration. Repeated equal durations are moves (no longer an
    addition and a removal), a change of day too; a shortened session stays itself."""
    from tempo.planning.service import _match_sessions

    task, other = uuid.uuid4(), uuid.uuid4()

    def block(hour: int, minutes: int = 60, owner: uuid.UUID = task) -> tuple[Any, ...]:
        return (owner, NOW.replace(hour=hour), NOW.replace(hour=hour) + timedelta(minutes=minutes))

    assert _match_sessions([block(8), block(12)], [block(9), block(13)]) == {0: 0, 1: 1}
    shortened_and_added = [block(10, 60), (task, at(8, 10), at(8, 11, 30))]
    assert _match_sessions([block(10, 90)], shortened_and_added) == {0: 0}
    assert _match_sessions([block(10)], [(task, at(9, 10), at(9, 11))]) == {0: 0}
    assert _match_sessions([block(10)], [block(10, owner=other)]) == {}


def test_address_search_reuses_locations_and_reports_ambiguity(session: Session) -> None:
    seed(session)
    saved = ok(session, "find_address", text="Auditoire A")
    assert saved["matches"][0]["place_id"] == "campus" and not saved["ambiguous"]
    ok(session, "upsert_place", place_id="campus_b", name="Campus", latitude=50, longitude=4)
    ambiguous = ok(session, "find_address", text="Campus")
    assert ambiguous["ambiguous"] and len(ambiguous["matches"]) == 2
    coords = ok(session, "find_address", text="50.0, 4.0")["matches"][0]
    assert coords["kind"] == "COORDINATES" and coords["latitude"] == 50
    assert "hors limites" in err(session, "find_address", text="500, 4.0")


def test_old_routing_snapshot_keeps_the_route_without_live_claims(session: Session) -> None:
    version = ScheduleVersion(
        state="active",
        solver_status="OPTIMAL",
        summary={"planned_at": (NOW - timedelta(minutes=2)).isoformat()},
    )
    session.add(version)
    session.flush()
    session.add(
        PlanItemRow(
            kind="travel",
            anchor="to:event:x",
            start_at=NOW,
            end_at=NOW + timedelta(hours=1),
            state="routed",
            origin_id="home",
            destination_id="campus",
            version_id=version.id,
            journey={
                "origin_name": "Kot",
                "destination_name": "Campus",
                "legs": [{"realtime": True}],
                "arrival_margin_seconds": 600,
            },
        )
    )
    session.flush()
    result = ok(
        session, "get_schedule", start=NOW.isoformat(), end=(NOW + timedelta(hours=2)).isoformat()
    )
    old = result["items"][0]
    assert old["status"] == "routed" and old["stale_snapshot"]
    assert old["legs"][0]["realtime"] is False and old["arrival_margin_seconds"] == 600


def test_all_day_events_informative_or_busy(session: Session) -> None:
    seed(session)
    ok(
        session,
        "create_event",
        title="Anniversaire",
        scheduling="fixed",
        all_day=True,
        start="2026-12-08",
        busy=False,
    )
    loaded = build_input(session, NOW, TZ).data
    assert not any(c.title == "Anniversaire" for c in loaded.commitments)  # blocks nothing
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    ok(
        session,
        "create_event",
        title="Stage",
        scheduling="fixed",
        all_day=True,
        start="2026-12-09",
        all_day_last_day="2026-12-10",
        busy=True,
    )
    version = replan(session, FakeRouting(), NOW, TZ, reason="t2")
    for block in study_rows(session, version):
        assert block.start_at.astimezone(TZ).day not in (9, 10)


def test_an_all_day_event_of_a_calendar_is_never_busy_time(session: Session) -> None:
    """Issue #25: an all-day event of a calendar is shown, never busy: no commitment, no
    journey, the time stays free; the timed events stay busy."""
    seed(session)
    due, other = at(8, 21), at(9, 21)
    day_off = add_class(
        session, "r", due, due + timedelta(minutes=30), "Rapport", None, feed="calendar.cours"
    )
    day_off.kind, day_off.all_day, day_off.busy = "personal", True, False
    add_class(
        session, "c", other, other + timedelta(hours=1), "Algèbre", None, feed="calendar.cours"
    )
    session.flush()
    titles = [c.title for c in build_input(session, NOW, TZ).data.commitments]
    assert "Rapport" not in titles and "Algèbre" in titles
    day: dict[str, Any] = {
        "start": due.isoformat(),
        "end": (due + timedelta(minutes=30)).isoformat(),
    }
    [item] = ok(session, "get_schedule", **day)["items"]
    assert item["title"] == "Rapport" and item["busy"] is False  # shown, not busy
    assert ok(session, "free_time", **day)["free_minutes"] == 30


def test_flexible_outing_is_placed_in_its_window(session: Session) -> None:
    seed(session)
    created = ok(
        session,
        "create_event",
        title="Cinéma",
        scheduling="flexible",
        duration_minutes=150,
        window_start="2026-12-11T18:00",
        window_end="2026-12-11T23:30",
        place_id="campus",
    )
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, __import__("uuid").UUID(created["activity"]["id"]))
    assert row is not None and row.start_at is not None
    assert at(11, 18) <= row.start_at <= at(11, 21)


def test_unknown_duration_for_flexible_event_is_asked_not_invented(session: Session) -> None:
    seed(session)
    assert "durée non précisée" in err(
        session,
        "create_event",
        title="Sortie",
        scheduling="flexible",
        window_start="2026-12-11T18:00",
        window_end="2026-12-11T23:00",
    )


def test_series_with_exception_following_and_whole_series(session: Session) -> None:
    """B02: recurring event, one-occurrence change, cancel one, this-and-following."""
    seed(session)
    made = ok(
        session,
        "create_event",
        title="Solfège",
        scheduling="fixed",
        start="2026-12-08T19:00",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
        rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=6",
    )
    assert made["occurrences_created"] == 6
    rows = list(
        session.scalars(
            select(ActivityRow)
            .where(ActivityRow.series_id.is_not(None))
            .order_by(ActivityRow.earliest_start_at)
        )
    )
    # DST-safe wall clock: every occurrence at 19:00 local
    assert all(r.earliest_start_at.astimezone(TZ).hour == 19 for r in rows)
    ok(session, "update_event", activity_id=str(rows[1].id), start="2026-12-15T20:00")
    ok(session, "cancel_event", activity_id=str(rows[2].id))
    # each its own exception: changed alone, cancelled
    assert (rows[1].user_modified, rows[2].status) == (True, "cancelled")
    # re-expansion never resurrects the cancelled one nor resets the moved one
    expand_all_series(session, NOW)
    session.refresh(rows[1])
    assert rows[1].earliest_start_at.astimezone(TZ).hour == 20
    assert session.get(ActivityRow, rows[2].id).status == "cancelled"  # type: ignore[union-attr]
    split = ok(
        session,
        "update_event",
        activity_id=str(rows[3].id),
        scope="following",
        title="Solfège avancé",
    )
    assert split["series_id"] != split["previous_series_id"]
    titles = [
        r.title
        for r in session.scalars(
            select(ActivityRow)
            .where(ActivityRow.status == "active", ActivityRow.series_id.is_not(None))
            .order_by(ActivityRow.earliest_start_at)
        )
    ]
    assert titles[:2] == ["Solfège", "Solfège"] and set(titles[2:]) == {"Solfège avancé"}
    new_first = session.scalars(
        select(ActivityRow).where(
            ActivityRow.title == "Solfège avancé", ActivityRow.status == "active"
        )
    ).first()
    assert new_first is not None
    cancelled = ok(session, "cancel_event", activity_id=str(new_first.id), scope="series")
    assert cancelled["cancelled"] >= 1


def test_recurring_training_keeps_indoor(session: Session) -> None:
    """Every occurrence of a series keeps ``indoor``: the ones materialised later on the
    rolling horizon and those rebuilt by a change of the whole series."""
    seed(session)
    made = ok(
        session,
        "create_event",
        title="Fractionné",
        kind="training",
        scheduling="flexible",
        window_start="2026-12-08T17:00",
        window_end="2026-12-08T21:00",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
        indoor=True,
        rrule="FREQ=WEEKLY;BYDAY=TU",
    )

    def occurrences() -> set[bool]:
        rows = session.scalars(
            select(ActivityRow).where(
                ActivityRow.series_id == made["series_id"], ActivityRow.status == "active"
            )
        )
        return {r.indoor for r in rows}

    assert expand_all_series(session, NOW + timedelta(days=28)) > 0
    assert occurrences() == {True}
    first = made["first"]["id"]
    ok(session, "update_event", activity_id=first, scope="series", indoor=False)
    assert expand_all_series(session, NOW + timedelta(days=56)) > 0
    assert occurrences() == {False}


def test_invalid_rrule_rejected(session: Session) -> None:
    seed(session)
    assert "récurrence" in err(
        session,
        "create_event",
        title="x",
        scheduling="fixed",
        start="2026-12-08T19:00",
        duration_minutes=30,
        rrule="FREQ=MINUTELY",
    )


def time_of(session: Session, activity_id: str) -> list[list[dict[str, Any]]]:
    """The ranges of the time given to an activity (its condition of source time)."""
    return [
        c["ranges"]
        for c in ok(session, "get_rules")["conditions"]
        if c["activity_id"] == activity_id and c["source"] == "time"
    ]


def test_a_time_given_to_a_flexible_event_holds_it_there(session: Session) -> None:
    """C15 (#43, user's decisions of 21/12 and 22/12): a time given to a flexible event places
    it there and holds it by a strict condition of its own, which a new time replaces and
    whose removal frees it; its window widens to a time outside it (the user's word)."""
    seed(session)
    outing = ok(
        session,
        "create_event",
        title="Marche",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-09T08:00",
        window_end="2026-12-09T20:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    assert time_of(session, outing["id"]) == []
    moved = ok(session, "update_event", activity_id=outing["id"], start="2026-12-09T15:00")
    assert "locked" not in moved["activity"] and "start" in moved["changed"]
    row = session.get_one(ActivityRow, uuid.UUID(outing["id"]))
    assert row.start_at == at(9, 15)  # placed there
    assert time_of(session, outing["id"]) == [
        [{"from": "2026-12-09T15:00", "to": "2026-12-09T16:00"}]
    ]
    ok(session, "update_event", activity_id=outing["id"], start="2026-12-10T15:00")
    session.refresh(row)
    assert (row.start_at, row.latest_end_at) == (at(10, 15), at(10, 16))
    (ranges,) = time_of(session, outing["id"])  # replaced, never two
    assert ranges == [{"from": "2026-12-10T15:00", "to": "2026-12-10T16:00"}]
    ok(session, "update_event", activity_id=outing["id"], duration_minutes=90)
    assert time_of(session, outing["id"]) == [  # held from the same time for its new length
        [{"from": "2026-12-10T15:00", "to": "2026-12-10T16:30"}]
    ]
    (time,) = [c for c in ok(session, "get_rules")["conditions"] if c["source"] == "time"]
    ok(session, "delete_condition", id=time["id"])
    assert time_of(session, outing["id"]) == []
    ok(session, "update_event", activity_id=outing["id"], start="2026-12-10T15:10")
    assert time_of(session, outing["id"]) != []
    freed = ok(session, "update_event", activity_id=outing["id"], clear_time=True)
    assert time_of(session, outing["id"]) == [] and "start" in freed["changed"]
    assert "inconnue" in run_operation(ctx(session), "set_lock", {})["error"]


def one_block_task(session: Session, **extra: Any) -> dict[str, Any]:
    """A task of an hour in one block, due Friday 11/12, without journey."""
    values: dict[str, Any] = {
        "title": "Rapport",
        "kind": "task",
        "duration_minutes": 60,
        "splittable": False,
        "deadline": "2026-12-11",
        **extra,
    }
    created: dict[str, Any] = ok(session, "create_event", **values)["activity"]
    return created


def planned_sessions(session: Session, activity_id: str) -> list[PlanItemRow]:
    query = select(PlanItemRow).where(
        PlanItemRow.activity_id == uuid.UUID(activity_id), PlanItemRow.state == "planned"
    )
    return list(session.scalars(query))


def test_a_time_given_to_work_of_one_block_holds_it_for_what_remains(
    session: Session,
) -> None:
    """§2 (user's decisions of 21/12 and 22/12): a time given to study or a task of one block
    holds it there, for every category, for what remains of it (20 min logged of 60: a block
    of 40)."""
    seed(session)
    task = one_block_task(session)
    ok(session, "log_work", activity_id=task["id"], minutes=20)
    moved = ok(session, "update_event", activity_id=task["id"], start="2026-12-09T15:00")
    assert "start" in moved["changed"]
    (block,) = planned_sessions(session, task["id"])
    assert (block.start_at, block.end_at) == (at(9, 15), at(9, 15, 40))
    assert time_of(session, task["id"]) == [
        [{"from": "2026-12-09T15:00", "to": "2026-12-09T15:40"}]
    ]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    (block,) = planned_sessions(session, task["id"])
    assert (block.start_at, block.end_at) == (at(9, 15), at(9, 15, 40))


@pytest.mark.parametrize(
    ("start", "accepted"),
    [
        ("2026-12-11T23:00", True),  # its hour ends at the deadline (midnight)
        ("2026-12-11T23:01", False),
        ("2026-12-07T05:00", True),  # the window's start, an hour before now
        ("2026-12-07T04:59", True),  # before it: the window opens there
    ],
)
def test_a_time_given_to_work_is_where_it_goes_before_its_deadline(
    session: Session, start: str, accepted: bool
) -> None:
    """Boundary values (user's decisions of 21/12): the time given places the task there, its
    window widened if it opened later, a time already past included; only a block that would
    end after the deadline is refused."""
    seed(session)
    task = one_block_task(session, window_start="2026-12-07T05:00")
    if accepted:
        ok(session, "update_event", activity_id=task["id"], start=start)
        (block,) = planned_sessions(session, task["id"])
        assert block.start_at == datetime.fromisoformat(start).replace(tzinfo=TZ)
    else:
        assert "heure après l'échéance (le 11/12)" in err(
            session, "update_event", activity_id=task["id"], start=start
        )
        assert planned_sessions(session, task["id"]) == [] == time_of(session, task["id"])


def test_a_task_created_at_the_time_now_is_placed_now(session: Session) -> None:
    """« je le commence maintenant »: without a window start, the window opens at the time
    given, even a minute already begun (``ctx.now`` has its seconds)."""
    seed(session)
    now = NOW + timedelta(seconds=17)
    created = ok(
        session,
        "create_event",
        now=now,
        title="Rapport",
        kind="task",
        duration_minutes=60,
        splittable=False,
        start="2026-12-07T06:00",
    )["activity"]
    (block,) = planned_sessions(session, created["id"])
    assert block.start_at == NOW
    replan(session, FakeRouting(), now, TZ, reason="t")  # under way: kept as it is
    (block,) = planned_sessions(session, created["id"])
    assert block.start_at == NOW


def test_the_work_of_a_goal_stays_flexible_whatever_the_scope(session: Session) -> None:
    """Issue #41: study and tasks are flexible. A recurring goal is refused « fixed » for its
    whole series, or from one occurrence on, as it is for one occurrence: the same rule on both
    paths, and nothing changes."""
    seed(session)
    goal = ok(
        session,
        "create_event",
        title="Maths",
        kind="study",
        duration_minutes=60,
        splittable=False,
        per="week",
    )
    series = uuid.UUID(goal["series_id"])
    first = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id == series)
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert first is not None
    for scope in ("occurrence", "following", "series"):
        told = err(
            session, "update_event", activity_id=str(first.id), scope=scope, scheduling="fixed"
        )
        assert "flexibles" in told, (scope, told)
    session.expire_all()
    rows = session.scalars(select(ActivityRow).where(ActivityRow.series_id == series)).all()
    assert rows and {row.scheduling for row in rows} == {"flexible"}


def goal_weeks(session: Session, series: uuid.UUID) -> list[ActivityRow]:
    """The active occurrences of a recurring goal, in order."""
    session.expire_all()
    return list(
        session.scalars(
            select(ActivityRow)
            .where(ActivityRow.series_id == series, ActivityRow.status == "active")
            .order_by(ActivityRow.earliest_start_at)
        )
    )


def test_a_time_given_to_a_whole_goal_holds_each_week_at_that_time(session: Session) -> None:
    """Issue #41 (decisions of the user, 23/12): the rule of one occurrence, for the series. A
    weekly goal of one block given a time keeps its weeks and its series; each week to come is
    held at that day and time, those created later too; the week under way is left as it is.
    A time that would end after its week, the deadline of each occurrence, is refused, when it
    is given and when the goal is made longer later; so is a time for a goal split in
    sessions (its hours are a condition)."""
    seed(session)
    goal = ok(
        session,
        "create_event",
        title="Maths",
        kind="study",
        duration_minutes=60,
        splittable=False,
        per="week",
    )
    series = uuid.UUID(goal["series_id"])
    before = [(w.id, w.earliest_start_at, w.latest_end_at) for w in goal_weeks(session, series)]
    under_way = goal_weeks(session, series)[0]

    def given(start: str, **more: Any) -> dict[str, Any]:
        return {"activity_id": str(under_way.id), "scope": "series", "start": start, **more}

    # A Sunday at 23:30: the hour would end on the Monday after.
    assert "période" in err(session, "update_event", **given("2026-12-20T23:30"))
    assert "par une condition" in err(
        session, "update_event", **given("2026-12-15T18:00", splittable=True)
    )
    ok(session, "update_event", **given("2026-12-20T23:00"))  # ends with its week: accepted
    told = ok(session, "update_event", **given("2026-12-15T18:00"))  # a Tuesday
    assert told["series_id"] == str(series) and "start" in told["changed"]
    weeks = goal_weeks(session, series)
    assert [(w.id, w.earliest_start_at, w.latest_end_at) for w in weeks] == before
    assert time_of(session, str(under_way.id)) == []  # the week under way is not held
    assert [time_of(session, str(w.id)) for w in weeks[1:3]] == [
        [[{"from": "2026-12-15T18:00", "to": "2026-12-15T19:00"}]],
        [[{"from": "2026-12-22T18:00", "to": "2026-12-22T19:00"}]],
    ]
    later = expand_series(
        session, session.get_one(RecurrenceSeriesRow, series), NOW + timedelta(days=90)
    )
    assert later > 0
    assert all(time_of(session, str(w.id)) for w in goal_weeks(session, series)[1:])
    ok(session, "update_event", **given("2026-12-20T22:00"))  # a Sunday, for one hour
    longer = {"activity_id": str(under_way.id), "scope": "series", "duration_minutes": 180}
    assert "période" in err(session, "update_event", **longer)  # until Monday, 1:00
    split = ok(
        session,
        "create_event",
        title="Physique",
        kind="study",
        duration_minutes=240,
        splittable=True,
        per="week",
    )
    one = goal_weeks(session, uuid.UUID(split["series_id"]))[0]
    assert "par une condition" in err(
        session, "update_event", activity_id=str(one.id), scope="series", start="2026-12-15T18:00"
    )


def test_a_time_given_from_one_period_of_a_goal_on(session: Session) -> None:
    """Issue #41: « this one and the following » on a recurring goal. From the week under way,
    that week keeps its time (never cancelled: its work is logged on it) and the weeks to come
    are held; from a week to come, that week and the following ones are held, the weeks before
    it keep the time they had."""
    seed(session)
    goal = ok(
        session,
        "create_event",
        title="Maths",
        kind="study",
        duration_minutes=60,
        splittable=False,
        per="week",
    )
    series = uuid.UUID(goal["series_id"])
    under_way, *_ = goal_weeks(session, series)
    told = ok(
        session,
        "update_event",
        activity_id=str(under_way.id),
        scope="following",
        start="2026-12-15T18:00",
    )
    session.refresh(under_way)
    assert under_way.status == "active" and time_of(session, str(under_way.id)) == []
    _, *weeks = goal_weeks(session, uuid.UUID(told["series_id"]))
    assert [w.earliest_start_at for w in weeks[:2]] == [at(14, 0), at(21, 0)]
    assert time_of(session, str(weeks[0].id)) == [
        [{"from": "2026-12-15T18:00", "to": "2026-12-15T19:00"}]
    ]
    again = ok(
        session,
        "update_event",
        activity_id=str(weeks[1].id),
        scope="following",
        start="2026-12-23T10:00",  # a Wednesday
    )
    assert time_of(session, str(weeks[0].id)) == [
        [{"from": "2026-12-15T18:00", "to": "2026-12-15T19:00"}]
    ]
    moved = goal_weeks(session, uuid.UUID(again["series_id"]))
    assert moved[0].earliest_start_at == at(21, 0)
    assert time_of(session, str(moved[0].id)) == [
        [{"from": "2026-12-23T10:00", "to": "2026-12-23T11:00"}]
    ]
    # Asked again from the week under way, it still reaches the week left after it.
    request: dict[str, Any] = {
        "activity_id": str(under_way.id),
        "scope": "following",
        "start": "2026-12-16T09:00",
    }
    ok(session, "update_event", **request)
    assert time_of(session, str(weeks[0].id)) == [
        [{"from": "2026-12-16T09:00", "to": "2026-12-16T10:00"}]
    ]
    # That week in a series of its own, no week to come is left to hold: said.
    ok(session, "update_event", activity_id=str(weeks[0].id), scope="following", title="Algèbre")
    assert "sans occurrence à venir" in err(session, "update_event", **request)
    session.refresh(under_way)
    assert under_way.status == "active"


@pytest.mark.parametrize(
    ("per", "refused", "accepted", "held"),
    [
        ("day", "2026-12-09T23:30", "2026-12-09T23:00", ("2026-12-08T23:00", "2026-12-09T00:00")),
        ("month", "2027-01-29T18:00", "2027-01-28T18:00", ("2027-01-28T18:00", "2027-01-28T19:00")),
    ],
)
def test_a_goal_by_day_or_month_is_held_within_every_period(
    session: Session, per: str, refused: str, accepted: str, held: tuple[str, str]
) -> None:
    """Issue #41 (decision of the user, 23/12): the time of a goal ends within each of its
    periods. A daily goal: not across midnight. A monthly goal: no day from the 29th on, which
    a shorter month lacks; the 28th holds every month."""
    seed(session)
    goal = ok(
        session,
        "create_event",
        title="Lecture",
        kind="study",
        duration_minutes=60,
        splittable=False,
        per=per,
    )
    series = uuid.UUID(goal["series_id"])
    first = goal_weeks(session, series)[0]
    request: dict[str, Any] = {"activity_id": str(first.id), "scope": "series"}
    assert "période" in err(session, "update_event", **request, start=refused)
    ok(session, "update_event", **request, start=accepted)
    expand_series(session, session.get_one(RecurrenceSeriesRow, series), NOW + timedelta(days=90))
    times = [t[0][0] for w in goal_weeks(session, series) if (t := time_of(session, str(w.id)))]
    assert {"from": held[0], "to": held[1]} in times
    assert all(t["from"][-5:] == accepted[-5:] for t in times)
    if per == "month":
        assert {t["from"][8:10] for t in times} == {"28"} and len(times) >= 2


def test_a_time_given_to_an_occurrence_of_a_goal_fixes_that_occurrence_only(
    session: Session,
) -> None:
    """A weekly goal of one block: a time given to this week's occurrence holds it there, as
    any activity of one block; the goal and its other weeks are unchanged."""
    seed(session)
    goal = ok(
        session,
        "create_event",
        title="Maths",
        kind="study",
        duration_minutes=60,
        splittable=False,
        per="week",
    )
    occurrences = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id == uuid.UUID(goal["series_id"]))
        .order_by(ActivityRow.earliest_start_at)
    ).all()
    first, *others = occurrences

    def weeks() -> list[tuple[Any, ...]]:
        return [(o.start_at, o.earliest_start_at, o.latest_end_at) for o in others]

    before = weeks()
    ok(session, "update_event", activity_id=str(first.id), start="2026-12-09T15:00")
    assert [time_of(session, str(o.id)) != [] for o in occurrences] == [True] + [False] * len(
        others
    )
    session.refresh(first)
    assert [(b.start_at, b.end_at) for b in first.shown] == [(at(9, 15), at(9, 16))]
    assert weeks() == before and before


def test_a_time_outside_the_window_of_a_flexible_event_widens_it(session: Session) -> None:
    """The same rule for an event, at its creation and later: its window widens to the time
    given (before: refused, « heure hors de la fenêtre »)."""
    seed(session)
    event: dict[str, Any] = {
        "kind": "training",
        "title": "Footing",
        "scheduling": "flexible",
        "window_start": "2026-12-07T14:00",
        "window_end": "2026-12-07T20:00",
        "duration_minutes": 60,
    }
    created = ok(session, "create_event", **event, start="2026-12-07T19:30")["activity"]
    row = session.get_one(ActivityRow, uuid.UUID(created["id"]))
    assert (row.start_at, row.earliest_start_at, row.latest_end_at) == (
        at(7, 19, 30),
        at(7, 14),
        at(7, 20, 30),
    )
    ok(session, "update_event", activity_id=created["id"], start="2026-12-07T12:00")
    session.refresh(row)
    assert (row.start_at, row.earliest_start_at, row.latest_end_at) == (
        at(7, 12),
        at(7, 12),
        at(7, 20, 30),
    )


def test_a_time_after_the_deadline_pushed_back_in_the_same_request_names_it_exceeded(
    session: Session,
) -> None:
    """The deadline given in the same request applies first: the time fits the new one, and the
    deadline pushed back is named exceeded (a preview shows it, the agreement allows it)."""
    seed(session)
    task = one_block_task(session)
    moved = ok(
        session,
        "update_event",
        activity_id=task["id"],
        start="2026-12-12T10:00",
        deadline="2026-12-12",
    )
    assert time_of(session, task["id"]) != []
    assert datetime.fromisoformat(moved["deadline_exceeded"]) == at(12, 0)  # end of 11/12


def test_a_time_given_to_work_without_deadline_or_duration(session: Session) -> None:
    """Without a deadline, any time from its window's start; without a duration (to confirm),
    the time is refused unless the same request gives the duration."""
    seed(session)
    free = one_block_task(session, deadline=None)
    ok(session, "update_event", activity_id=free["id"], start="2026-12-20T10:00")
    assert time_of(session, free["id"]) != []
    unknown = one_block_task(session, title="Lettre", duration_minutes=None)
    assert err(session, "update_event", activity_id=unknown["id"], start="2026-12-09T15:00") == (
        "durée non précisée"
    )
    ok(
        session,
        "update_event",
        activity_id=unknown["id"],
        start="2026-12-09T15:00",
        duration_minutes=30,
    )
    (block,) = planned_sessions(session, unknown["id"])
    assert (block.start_at, block.end_at) == (at(9, 15), at(9, 15, 30))


def test_a_time_given_to_split_work_is_refused(session: Session) -> None:
    """Split in sessions: its hours are a condition of its own instead (``set_condition``)."""
    seed(session)
    split = one_block_task(session, title="Révisions", splittable=True, duration_minutes=180)
    assert "par une condition" in err(
        session, "update_event", activity_id=split["id"], start="2026-12-09T15:00"
    )


def test_work_created_at_a_time(session: Session) -> None:
    """``create_event`` with its time: work of one block is held there (#43); split work or a
    recurring goal is refused, its hours being a condition (user's decisions of 21/12)."""
    seed(session)
    task = one_block_task(session, start="2026-12-09T15:00")
    (block,) = planned_sessions(session, task["id"])
    assert (block.start_at, block.end_at) == (at(9, 15), at(9, 16))
    assert time_of(session, task["id"]) == [
        [{"from": "2026-12-09T15:00", "to": "2026-12-09T16:00"}]
    ]
    split = {"splittable": True, "duration_minutes": 180, "start": "2026-12-09T15:00"}
    assert "par une condition" in err(
        session, "create_event", title="Révisions", kind="study", **split
    )
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Révisions")) is None


def test_a_goal_created_with_its_time_is_held_like_its_series(session: Session) -> None:
    """Issue #41 (the owner's rule of 23/12: one general mechanism, no rule of its own for the
    creation): a recurring goal of one block created with a time is a goal whose series is
    given that time. Each week to come is held at that day and time; the week under way is
    not; the same refusals apply (a time ending after its week, a goal split in sessions)."""
    seed(session)
    goal: dict[str, Any] = {
        "title": "Lecture",
        "kind": "study",
        "duration_minutes": 60,
        "per": "week",
    }
    late = err(session, "create_event", **goal, splittable=False, start="2026-12-13T23:30")
    assert "période" in late
    assert "par une condition" in err(
        session, "create_event", **goal, splittable=True, start="2026-12-09T15:00"
    )
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Lecture")) is None
    created = ok(session, "create_event", **goal, splittable=False, start="2026-12-09T15:00")
    weeks = goal_weeks(session, uuid.UUID(created["series_id"]))
    assert [w.earliest_start_at for w in weeks[:2]] == [at(7, 0), at(14, 0)]
    assert time_of(session, str(weeks[0].id)) == []  # under way (Monday): left free
    assert [time_of(session, str(w.id)) for w in weeks[1:3]] == [
        [[{"from": "2026-12-16T15:00", "to": "2026-12-16T16:00"}]],
        [[{"from": "2026-12-23T15:00", "to": "2026-12-23T16:00"}]],
    ]


def test_a_time_given_to_a_flexible_series_holds_each_occurrence(session: Session) -> None:
    """« la marche tous les mardis à 15 h »: each occurrence held at that time (#43), those
    created later too; a new time given to the series becomes theirs. One occurrence freed
    (``delete_condition``) no longer follows the time of its series; ``clear_time`` frees the
    series."""
    seed(session)
    created = ok(
        session,
        "create_event",
        title="Marche",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-08T14:00",
        window_end="2026-12-08T18:00",
        start="2026-12-08T15:00",
        rrule="FREQ=WEEKLY;BYDAY=TU",
        travel_to=False,
        travel_back=False,
    )
    series = uuid.UUID(created["series_id"])

    def held() -> list[list[dict[str, Any]]]:
        rows = session.scalars(
            select(ActivityRow)
            .where(ActivityRow.series_id.is_not(None), ActivityRow.status == "active")
            .order_by(ActivityRow.earliest_start_at)
        ).all()
        return [time_of(session, str(r.id))[0] for r in rows]

    first = held()
    assert first[:2] == [
        [{"from": "2026-12-08T15:00", "to": "2026-12-08T16:00"}],
        [{"from": "2026-12-15T15:00", "to": "2026-12-15T16:00"}],
    ]
    later = expand_series(
        session, session.get_one(RecurrenceSeriesRow, series), NOW + timedelta(days=60)
    )
    assert later > 0 and len(held()) == len(first) + later  # each new one held too
    occurrence = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id == series)
        .order_by(ActivityRow.earliest_start_at)
    ).first()
    assert occurrence is not None
    ok(
        session,
        "update_event",
        activity_id=str(occurrence.id),
        scope="series",
        start="2026-12-08T16:30",
    )
    assert held()[:2] == [
        [{"from": "2026-12-08T16:30", "to": "2026-12-08T17:30"}],
        [{"from": "2026-12-15T16:30", "to": "2026-12-15T17:30"}],
    ]
    occurrences = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id.is_not(None), ActivityRow.status == "active")
        .order_by(ActivityRow.earliest_start_at)
    ).all()
    second = str(occurrences[1].id)
    (time,) = [c for c in ok(session, "get_rules")["conditions"] if c["activity_id"] == second]
    ok(session, "delete_condition", id=time["id"])
    head = str(occurrences[0].id)
    ok(session, "update_event", activity_id=head, scope="series", title="Promenade")
    assert time_of(session, second) == [] and time_of(session, head) != []
    ok(session, "update_event", activity_id=head, scope="series", clear_time=True)
    assert [time_of(session, str(r.id)) for r in occurrences] == [[]] * len(occurrences)


def test_task_without_duration_then_estimated_then_partial_progress(session: Session) -> None:
    """B03: kept unplanned without duration; planned once estimated; partial progress."""
    seed(session)
    task = ok(session, "create_event", kind="task", title="Lettre de motivation", splittable=False)[
        "activity"
    ]
    assert (task["status"], task["duration_minutes"]) == ("to_confirm", None)
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert task["id"] not in {str(b.activity_id) for b in study_rows(session, version)}
    ok(
        session,
        "update_event",
        activity_id=task["id"],
        duration_minutes=120,
        splittable=True,
        deadline="2026-12-10",
    )
    version = replan(session, FakeRouting(), NOW, TZ, reason="t2")
    planned = sum(
        (b.end_at - b.start_at).total_seconds() // 60
        for b in study_rows(session, version)
        if str(b.activity_id) == task["id"]
    )
    assert planned == 120
    done = ok(session, "log_work", activity_id=task["id"], minutes=45, idempotency_key="k1")
    assert done["activity"]["remaining_minutes"] == 75
    again = ok(session, "log_work", activity_id=task["id"], minutes=45, idempotency_key="k1")
    assert again["duplicate"] and again["activity"]["remaining_minutes"] == 75


def test_study_volume_with_correction_never_double_counts(session: Session) -> None:
    """B05: 15 h before Friday, in sessions of 60 to 120 min (the defaults, decision of 07/12),
    the longest preferred; done blocks and corrections."""
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="study",
        title="Physique",
        duration_minutes=900,
        splittable=True,
        deadline="2026-12-11",
    )["activity"]
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    blocks = [b for b in study_rows(session, version) if str(b.activity_id) == task["id"]]
    lengths = [(b.end_at - b.start_at).total_seconds() // 60 for b in blocks]
    assert sum(lengths) + version.summary["unplanned_minutes"].get(task["id"], 0) == 900
    assert all(60 <= x <= 120 for x in lengths)
    assert sum(1 for x in lengths if x == 120) >= len(lengths) // 2
    first = blocks[0]
    ok(session, "log_work", block_id=str(first.id))
    assert "déjà" in err(session, "log_work", block_id=str(first.id))
    row = session.get(ActivityRow, __import__("uuid").UUID(task["id"]))
    assert row is not None and logged(session, [row.id]).get(row.id, 0) == lengths[0]
    ok(session, "log_work", activity_id=task["id"], minutes=-30, note="j'ai surestimé")
    assert logged(session, [row.id]).get(row.id, 0) == lengths[0] - 30
    assert (
        len(list(session.scalars(select(WorkLogRow).where(WorkLogRow.activity_id == row.id)))) == 2
    )
    assert "correction impossible" in err(
        session, "log_work", activity_id=task["id"], minutes=-10_000
    )


def test_not_enough_time_reports_remainder_and_missed_deadline(session: Session) -> None:
    """B12: what fits is planned, the rest stays as remainder, the deadline is a miss."""
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="study",
        title="Chimie",
        duration_minutes=3000,
        splittable=True,
        deadline="2026-12-08",
    )["activity"]
    result = ok(session, "plan_now")
    assert result["status"] == "partial"
    assert result["unplanned_minutes"][task["id"]] > 0
    assert task["id"] in result["deadline_misses"]
    explained = ok(session, "explain_plan")["active_plan"]
    assert explained["deadline_misses"] == ["Chimie"]
    # Why: the free study time before the deadline is smaller than the work (the "core").
    capacity = explained["deadline_capacity"]["Chimie"]
    assert capacity["needed_minutes"] == 3000
    assert 0 < capacity["free_minutes_before_deadline"] < 3000
    assert capacity["deadline"].startswith("2026-12-08")


def test_non_splittable_located_task_is_one_session(session: Session) -> None:
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="task",
        title="Courses",
        duration_minutes=60,
        place_id="campus",
        splittable=False,
        deadline="2026-12-10",
    )["activity"]
    sessions_ = list(session.scalars(select(ActivityRow).where(ActivityRow.kind == "task")))
    assert len(sessions_) == 1 and sessions_[0].duration_minutes == 60
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    session.refresh(sessions_[0])
    assert sessions_[0].start_at is not None
    early = run_operation(
        ctx(session, sessions_[0].start_at - timedelta(minutes=1)),
        "report_activity",
        {"activity_id": str(sessions_[0].id), "outcome": "done"},
    )
    assert "pas encore commencée" in early["error"]
    after = sessions_[0].start_at + timedelta(minutes=61)
    ok(session, "report_activity", after, activity_id=str(sessions_[0].id), outcome="done")
    row = session.get(ActivityRow, __import__("uuid").UUID(task["id"]))
    assert (
        row is not None and row.status == "done" and logged(session, [row.id]).get(row.id, 0) == 60
    )


def test_an_avoided_dated_condition_blocks_a_day(session: Session) -> None:
    """B07: an avoided strict condition dated one day removes that day only, its note kept."""
    seed(session)
    ok(
        session,
        "create_event",
        kind="study",
        title="Histoire",
        duration_minutes=600,
        splittable=True,
        deadline="2026-12-12",
    )
    family = {"from": "2026-12-08", "to": "2026-12-08"}
    made = ok(
        session,
        "set_condition",
        wanted=False,
        strict=True,
        ranges=[family],
        note="journée famille",
    )["condition"]
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    days = {b.start_at.astimezone(TZ).day for b in study_rows(session, version)}
    assert 8 not in days and days & {9, 10}
    (listed,) = [c for c in ok(session, "get_rules")["conditions"] if c["id"] == made["id"]]
    assert (listed["note"], listed["strict"], listed["ranges"]) == (
        "journée famille",
        True,
        [family],
    )
    ok(session, "delete_condition", id=made["id"])
    assert made["id"] not in {c["id"] for c in ok(session, "get_rules")["conditions"]}


def test_planned_location_does_not_touch_gps(session: Session) -> None:
    seed(session)
    ok(
        session,
        "set_planned_location",
        place_id="club",
        start="2026-12-08T00:00",
        end="2026-12-09T00:00",
    )
    assert ok(session, "get_location")["gps"]["available"] is False
    assert ok(session, "get_rules")["planned_locations"][0]["place_id"] == "club"


def test_obsolete_proposal_is_not_applied(session: Session) -> None:
    """B13: a proposal whose input changed becomes obsolete instead of being applied."""
    seed(session)
    made = ok(
        session,
        "create_event",
        title="Club",
        scheduling="fixed",
        start="2026-12-09T18:00",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
    )
    act = session.get(ActivityRow, __import__("uuid").UUID(made["activity"]["id"]))
    assert act is not None
    session.flush()
    details = {"activity_id": str(act.id), "values": {"title": "Club du coach"}}
    propose(session, "coach_plan_change", "changement du coach", details, "k-obsolete")
    proposal = session.scalars(select(ProposalRow)).one()
    act.earliest_start_at = at(9, 19)  # inputs change after the proposal was computed
    act.latest_end_at = at(9, 20)
    session.flush()
    decided = decide(session, proposal.id, True, actor="test", now=NOW, tz=TZ)
    assert decided["status"] == "obsolete"
    session.refresh(act)
    assert act.title == "Club" and act.earliest_start_at == at(9, 19)  # nothing applied
    with pytest.raises(DomainError, match=r"^proposition déjà obsolète$"):  # review of 04/12
        decide(session, proposal.id, False, actor="test", now=NOW, tz=TZ)


def test_relative_reminder_follows_its_target_without_duplicates(session: Session) -> None:
    """B14: reminder before an activity; moving it moves the reminder; no duplicate."""
    from sqlalchemy.orm import sessionmaker

    from tempo.worker.jobs import reminders_job

    seed(session)
    made = ok(
        session,
        "create_event",
        title="Médecin",
        scheduling="fixed",
        start="2026-12-08T15:00",
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )
    activity_id = made["activity"]["id"]
    ok(
        session,
        "create_reminder",
        message="Médecin dans 30 min",
        target_id=f"activity:{activity_id}",
        offset_minutes=30,
    )
    ok(session, "create_reminder", message="Prendre la carte", at="2026-12-08T14:00")
    session.flush()

    class Once:
        def __call__(self) -> "_Borrowed":
            return _Borrowed(session)

    sessions = Once()
    assert reminders_job(sessions, at(8, 14, 35), TZ) == 2  # type: ignore[arg-type]
    assert reminders_job(sessions, at(8, 14, 40), TZ) == 0  # type: ignore[arg-type]
    notes = [n for n in session.scalars(select(NotificationRow)) if n.kind == "reminder"]
    assert len(notes) == 2  # the repeat is de-duplicated
    ok(session, "update_event", activity_id=activity_id, start="2026-12-08T17:00")
    assert reminders_job(sessions, at(8, 15, 0), TZ) == 0  # type: ignore[arg-type]
    reminders_job(sessions, at(8, 16, 31), TZ)  # type: ignore[arg-type]
    notes = [n for n in session.scalars(select(NotificationRow)) if n.kind == "reminder"]
    assert len(notes) == 3
    ok(session, "cancel_event", activity_id=activity_id)
    reminders_job(sessions, at(8, 16, 40), TZ)  # type: ignore[arg-type]
    statuses = {r.message: r.status for r in session.scalars(select(ReminderRow))}
    assert statuses == {"Médecin dans 30 min": "cancelled", "Prendre la carte": "done"}
    _ = sessionmaker


def _reminder_notes(session: Session) -> list[tuple[str, str]]:
    rows = session.scalars(
        select(NotificationRow)
        .where(NotificationRow.kind == "reminder")
        .order_by(NotificationRow.dedupe_key)
    )
    return sorted((n.message, n.title) for n in rows)


def test_a_reminder_missed_for_days_is_sent_late_once(session: Session) -> None:
    """#59: an outage longer than six hours never drops a reminder in silence, at a time, before
    an activity or recurring (each missed day); one already sent is not sent again."""
    from tempo.db.models import JobRunRow
    from tempo.worker.jobs import reminders_job

    seed(session)
    made = ok(
        session,
        "create_event",
        title="Médecin",
        scheduling="fixed",
        start="2026-12-08T15:00",
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )
    ok(session, "create_reminder", message="Payer", at="2026-12-08T14:00")
    target = f"activity:{made['activity']['id']}"
    ok(session, "create_reminder", message="Carte", target_id=target, offset_minutes=30)
    ok(session, "create_reminder", message="Vitamines", at="2026-12-07T09:00", rrule="FREQ=DAILY")
    sessions: Any = lambda: _Borrowed(session)  # noqa: E731
    assert reminders_job(sessions, at(7, 9), TZ) == 1
    session.merge(JobRunRow(name="reminders", last_success_at=at(7, 9)))
    session.flush()
    assert reminders_job(sessions, at(9, 10), TZ) == 4
    assert reminders_job(sessions, at(9, 10, 1), TZ) == 0
    assert _reminder_notes(session) == [
        ("Carte", "Rappel (en retard, prévu le 08/12 à 14:30)"),
        ("Payer", "Rappel (en retard, prévu le 08/12 à 14:00)"),
        ("Vitamines", "Rappel"),
        ("Vitamines", "Rappel (en retard, prévu le 08/12 à 09:00)"),
        ("Vitamines", "Rappel (en retard, prévu le 09/12 à 09:00)"),
    ]


def _fixed(session: Session, start: str) -> str:
    made = ok(
        session,
        "create_event",
        title="Médecin",
        scheduling="fixed",
        start=start,
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )
    return str(made["activity"]["id"])


def _last_success(session: Session, when: datetime) -> None:
    from tempo.db.models import JobRunRow

    session.merge(JobRunRow(name="reminders", last_success_at=when))
    session.flush()


def test_a_reminder_sent_then_missed_at_its_new_time_is_sent_late(session: Session) -> None:
    """#59: sent, its activity moved, then an outage until just after the new start."""
    from tempo.worker.jobs import reminders_job

    seed(session)
    made = _fixed(session, "2026-12-08T15:00")
    ok(session, "create_reminder", message="Carte", target_id=made, offset_minutes=30)
    sessions: Any = lambda: _Borrowed(session)  # noqa: E731
    assert reminders_job(sessions, at(8, 14, 30), TZ) == 1
    ok(session, "update_event", activity_id=made, start="2026-12-09T15:00")
    _last_success(session, at(9, 14))
    assert reminders_job(sessions, at(9, 15, 5), TZ) == 1
    ok(session, "update_event", activity_id=made, start="2026-12-10T18:00")
    _last_success(session, at(10, 14))
    ok(session, "update_event", activity_id=made, start="2026-12-10T14:20")  # brought closer
    assert reminders_job(sessions, at(10, 14, 25), TZ) == 1


def test_what_nobody_missed_is_not_announced_late(session: Session) -> None:
    """#59: an activity corrected to a past time, a recurring reminder dated before it was
    created."""
    from tempo.worker.jobs import reminders_job

    seed(session)
    made = _fixed(session, "2026-12-09T15:00")
    ok(session, "create_reminder", message="Carte", target_id=made, offset_minutes=30)
    ok(session, "create_reminder", message="Eau", at="2026-12-01T09:00", rrule="FREQ=DAILY")
    row = session.get(ActivityRow, uuid.UUID(made))
    assert row is not None
    row.earliest_start_at, row.latest_end_at = at(8, 9), at(8, 9, 30)
    _last_success(session, at(8, 11, 59))
    sessions: Any = lambda: _Borrowed(session)  # noqa: E731
    assert reminders_job(sessions, at(8, 12), TZ) == 0


def test_a_reminder_is_sent_before_each_session(session: Session) -> None:
    """#59: a session of yesterday still planned hides neither the next one nor its reminder;
    created since, the reminder says nothing of yesterday's."""
    from tempo.worker.jobs import reminders_job

    seed(session)
    made = ok(
        session,
        "create_event",
        title="Rangement",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-06T08:00",
        window_end="2026-12-12T20:00",
        travel_to=False,
        travel_back=False,
    )["activity"]["id"]
    row = session.get(ActivityRow, uuid.UUID(made))
    assert row is not None
    row.sessions = [
        PlanItemRow(
            kind="session", state="planned", start_at=start, end_at=start + timedelta(hours=1)
        )
        for start in (at(6, 10), at(8, 10), at(9, 10))
    ]
    session.flush()
    ok(session, "create_reminder", message="Sacs", target_id=made, offset_minutes=30)
    sessions: Any = lambda: _Borrowed(session)  # noqa: E731
    assert reminders_job(sessions, at(7, 12), TZ) == 0
    assert reminders_job(sessions, at(8, 9, 30), TZ) == 1
    _last_success(session, at(8, 9, 30))
    assert reminders_job(sessions, at(9, 10, 5), TZ) == 1


@pytest.mark.parametrize("closed", [True, False], ids=["closed", "begun"])
def test_a_reminder_that_could_never_be_sent_is_refused(session: Session, closed: bool) -> None:
    """#59: before an activity closed or already begun, as at a time already past."""
    seed(session)
    made = ok(
        session,
        "create_event",
        title="Médecin",
        scheduling="fixed",
        start="2026-12-08T15:00",
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )["activity"]["id"]
    row = session.get(ActivityRow, uuid.UUID(made))
    assert row is not None
    if closed:
        ok(session, "cancel_event", activity_id=made)
    else:
        row.earliest_start_at, row.latest_end_at = at(1, 9), at(1, 10)
        session.flush()
    said = err(session, "create_reminder", message="Carte", target_id=f"activity:{made}")
    assert "« Médecin »" in said and "aucun rappel ne partirait" in said
    assert list(session.scalars(select(ReminderRow))) == []


class _Borrowed:
    """Context manager handing the test session to a job without closing it; ``commit`` is
    a flush so the test transaction can still be rolled back."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def __enter__(self) -> Session:
        return _NoCommit(self.session)  # type: ignore[return-value]

    def __exit__(self, *_: object) -> None:
        return None


class _NoCommit:
    def __init__(self, session: Session) -> None:
        self._session = session

    def commit(self) -> None:
        self._session.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class GeocodingRouting(FakeRouting):
    """Fake routing with a local geocoder knowing a few names."""

    def __init__(self, names: dict[str, Coordinates]) -> None:
        super().__init__()
        self.names = names

    def geocode(self, text: str, *, near: Coordinates | None = None) -> list[AddressMatch]:
        return [AddressMatch(n, c, "PLACE") for n, c in self.names.items() if text in n]


def test_journey_search_needs_no_saved_place(session: Session) -> None:
    """Any address, place name or coordinates is searched as given, changing nothing; the origin
    defaults to where the user will be (planned, or the fresh phone position for now)."""
    seed(session)
    town = Coordinates(50.31, 4.11)
    context = OpContext(
        session=session,
        now=NOW,
        tz=TZ,
        actor="t",
        routing=GeocodingRouting({"Erquelinnes": town, "Erquelinnes Gare": town}),
    )
    places = {p.id for p in session.scalars(select(PlaceRow))}
    found = run_operation(
        context,
        "search_journey",
        {"destination": "Erquelinnes", "arrive_before": "2026-12-10T14:30"},
    )
    assert found["ok"], found
    journey = found["result"]
    assert (journey["status"], journey["to"]) == ("ok", "Erquelinnes")
    # Planned: back home the evening after Wednesday's class (decision of 06/12).
    assert journey["from"] == "Kot"
    assert datetime.fromisoformat(journey["best"]["arrival"]) <= at(10, 14, 30)
    for origin in ("50.85, 4.35", "Auditoire A", "place:campus"):
        alias = run_operation(
            context,
            "search_journey",
            {"origin": origin, "destination": "Erquelinnes", "arrive_before": "2026-12-10T14:30"},
        )
        assert alias["ok"] and alias["result"]["status"] == "ok", (origin, alias)
    unknown = run_operation(
        context,
        "search_journey",
        {"destination": "Nulle part", "arrive_before": "2026-12-10T14:30"},
    )
    assert unknown["ok"] and unknown["result"]["status"] == "place_unknown"
    assert {p.id for p in session.scalars(select(PlaceRow))} == places  # nothing saved
    assert not context.changed


def test_planned_origin_is_where_the_user_is_when_the_journey_leaves(session: Session) -> None:
    """The planned position changes during the search window (class on campus until noon, home
    from 13:00): the journey leaving at about 14:00 starts from home, not from the campus."""
    seed(session)
    home: dict[str, Any] = {
        "place_id": "home",
        "start": at(9, 13).isoformat(),
        "end": at(9, 20).isoformat(),
    }
    ok(session, "set_planned_location", **home)
    found = ok(
        session,
        "search_journey",
        destination="place:club",
        arrive_before=at(9, 14, 30).isoformat(),
        window_minutes=180,  # from 11:30, during the class
    )
    leaves = datetime.fromisoformat(found["best"]["departure"])
    assert leaves >= at(9, 13) and found["from"] == "Kot", found


def test_journey_search_modes_and_errors(session: Session) -> None:
    """B09 (fake routing; the real MOTIS is covered in test_assistant_live_motis)."""
    seed(session)
    arrive = ok(
        session,
        "search_journey",
        origin="place:home",
        destination="place:campus",
        arrive_before="2026-12-08T10:00",
    )
    assert arrive["status"] == "ok"
    assert datetime.fromisoformat(arrive["best"]["arrival"]) <= at(8, 10)
    depart = ok(
        session,
        "search_journey",
        origin="place:home",
        destination="place:campus",
        depart_after="2026-12-08T10:00",
    )
    assert datetime.fromisoformat(depart["best"]["departure"]) >= at(8, 10)
    window = ok(
        session,
        "search_journey",
        origin="place:home",
        destination="place:campus",
        depart_after="2026-12-08T09:50",
        arrive_before="2026-12-08T10:05",
    )
    assert window["status"] == "no_candidate"
    assert (
        ok(
            session,
            "search_journey",
            origin="gps",
            destination="place:campus",
            depart_after="2026-12-08T10:00",
        )["status"]
        == "origin_unknown"
    )
    down = run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=FakeRouting(fail=True)),
        "search_journey",
        {
            "origin": "place:home",
            "destination": "place:campus",
            "depart_after": "2026-12-08T10:00",
        },
    )
    assert down["result"]["status"] == "error"


def test_read_operations_answer(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert ok(session, "get_context")["timezone"] == "Europe/Brussels"
    schedule = ok(session, "get_schedule", start="2026-12-07T00:00", end="2026-12-14T00:00")
    assert {i["type"] for i in schedule["items"]} >= {"class", "study", "race"}
    assert ok(session, "list_activities")["activities"][0]["title"] == "maths"
    assert ok(session, "get_sources_status")["llm_required"] is False
    assert ok(session, "explain_plan")["active_plan"]["status"] == "complete"
    assert ok(session, "get_history") == {"entries": [], "more": False}  # no change made
    assert "intervalle" in err(
        session, "get_schedule", start="2026-12-07T00:00", end="2026-12-06T00:00"
    )
    _ = (date, timedelta)


class FullWindowTimetable:
    """MOTIS-like provider: a departure every 15 min, the 09:45 one is the only fast one (20 min
    instead of 50). ONE answer holds every journey of the requested direction."""

    def __init__(self, fail_after: int | None = None) -> None:
        self.calls: list[tuple[datetime, bool]] = []
        self.fail_after = fail_after

    def _journey(self, start: datetime) -> Journey:
        trip = timedelta(minutes=20 if start.astimezone(TZ).strftime("%H:%M") == "09:45" else 50)
        leg = Leg("BUS", "a", "b", start, start + trip, start, start + trip, realtime=False)
        return Journey((leg,), start, start + trip, 0, "fake")

    def plan(self, request: PlanRequest) -> PlanPage:
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RoutingUnavailableError("MOTIS down")
        self.calls.append((request.time, request.arrive_by))
        slots = [self._journey(at(8, 6) + timedelta(minutes=15 * i)) for i in range(60)]
        if request.arrive_by:
            return PlanPage(tuple(j for j in slots if j.arrival <= request.time))
        return PlanPage(tuple(j for j in slots if j.departure >= request.time))


def _search_over(session: Session, provider: Any, **inputs: Any) -> dict[str, Any]:
    result: dict[str, Any] = run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=provider),
        "search_journey",
        {"origin": "place:home", "destination": "place:campus", **inputs},
    )["result"]
    return result


def test_journey_search_answers_the_same_from_one_full_window_response(session: Session) -> None:
    """Independent of how the provider pages: best, alternatives (capped, in bounds), bounds."""
    seed(session)
    both = _search_over(
        session,
        FullWindowTimetable(),
        depart_after="2026-12-08T09:00",
        arrive_before="2026-12-08T12:00",
    )
    assert both["status"] == "ok"
    assert datetime.fromisoformat(both["best"]["departure"]) == at(8, 9, 45)
    assert both["best"]["duration_minutes"] == 20
    assert 0 < len(both["alternatives"]) <= 3  # max_alternatives defaults to 3
    assert all(
        at(8, 9) <= datetime.fromisoformat(j["departure"])
        and datetime.fromisoformat(j["arrival"]) <= at(8, 12)
        for j in [both["best"], *both["alternatives"]]
    )
    wide = _search_over(
        session,
        FullWindowTimetable(),
        depart_after="2026-12-08T06:00",
        window_minutes=600,
        max_alternatives=8,
    )
    assert len(wide["alternatives"]) == 8
    assert datetime.fromisoformat(wide["best"]["departure"]) == at(8, 9, 45)
    arrival_only = _search_over(session, FullWindowTimetable(), arrive_before="2026-12-08T12:00")
    assert arrival_only["status"] == "ok" and arrival_only["best"]["duration_minutes"] == 20
    assert datetime.fromisoformat(arrival_only["best"]["arrival"]) <= at(8, 12)


def test_journey_search_statuses_from_one_full_window_response(session: Session) -> None:
    seed(session)
    tight = _search_over(
        session,
        FullWindowTimetable(),
        depart_after="2026-12-08T09:50",
        arrive_before="2026-12-08T10:05",
    )
    assert tight["status"] == "no_candidate" and "aucun itinéraire" in tight["detail"]
    down = _search_over(
        session,
        FullWindowTimetable(fail_after=0),
        depart_after="2026-12-08T09:00",
        arrive_before="2026-12-08T12:00",
    )
    assert down["status"] == "error" and down["detail"] == "routage indisponible : MOTIS down"
    assert "best" not in down


def test_journey_search_with_only_an_arrival_asks_motis_for_arrivals(session: Session) -> None:
    seed(session)
    provider = FullWindowTimetable()
    found = _search_over(session, provider, arrive_before="2026-12-08T12:00")
    assert found["status"] == "ok"
    assert provider.calls and all(arrive_by for _, arrive_by in provider.calls)


def test_journey_search_asks_motis_for_as_many_journeys_as_alternatives_wanted(
    session: Session,
) -> None:
    seed(session)
    wanted: list[int | None] = []

    class Recording(FullWindowTimetable):
        def plan(self, request: PlanRequest) -> PlanPage:
            wanted.append(request.first)
            return super().plan(request)

    common = {"depart_after": "2026-12-08T06:00", "objective": "earliest_arrival"}
    _search_over(session, Recording(), **common)
    _search_over(session, Recording(), max_alternatives=8, **common)
    assert wanted == [4, 9]  # the best and the alternatives (3 by default)


def test_journey_search_longer_than_motis_covers_is_refused(session: Session) -> None:
    seed(session)
    detail = err(
        session,
        "search_journey",
        origin="place:home",
        destination="place:campus",
        depart_after="2026-12-08T00:00",
        arrive_before="2026-12-12T00:00",
    )
    assert (
        detail == "plage trop longue : le moteur d'itinéraires couvre au plus 95 h 59 min, "
        "réduisez la plage"
    )


def test_strict_transport_preference_filters_and_a_soft_one_only_ranks(session: Session) -> None:
    seed(session)
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=FullWindowTimetable())
    inputs = {
        "origin": "place:home",
        "destination": "place:campus",
        "depart_after": "2026-12-08T09:00",
        "arrive_before": "2026-12-08T12:00",
    }

    def best_duration() -> int:
        result = run_operation(ctx, "search_journey", inputs)["result"]
        assert result["status"] == "ok"
        return int(result["best"]["duration_minutes"])

    assert best_duration() == 20
    rule = {"wanted": True, "trips": True, "criteria": {"line": "NOPE"}}
    soft = run_operation(ctx, "set_condition", rule)
    assert soft["ok"] and soft["result"]["condition"]["weight"] == PREFERRED_WEIGHT
    assert best_duration() == 20  # soft: nobody matches, nothing is excluded
    replaced = {"id": soft["result"]["condition"]["id"], **rule, "strict": True}
    assert run_operation(ctx, "set_condition", replaced)["ok"]
    excluded = run_operation(ctx, "search_journey", inputs)["result"]
    assert excluded["status"] == "no_candidate"  # strict: every journey fails the rule


@pytest.mark.parametrize(
    ("condition", "fast"),
    [
        ({}, False),
        ({"ranges": [{"days": [1]}]}, False),  # Tuesday 8/12
        ({"ranges": [{"days": [2, 3]}]}, True),
        ({"ranges": [{"from": "2026-12-08T09:30", "to": "2026-12-08T10:00"}]}, False),
        ({"ranges": [{"from": "2026-12-08T09:50"}]}, True),  # the 09:45 leaves before
        ({"ranges": [{"to": "2026-12-07"}]}, True),
        ({"criteria": {"leave_after": "10:00", "from_place": "home"}}, False),
        ({"criteria": {"leave_after": "10:00", "from_place": "campus"}}, True),
        ({"criteria": {"leave_after": "10:00", "to_place": "club"}}, True),
        ({"activity": True}, True),  # to the campus, not the training
        ({"activity": True, "to_training": True}, False),
    ],
    ids=[
        "always",
        "its weekday",
        "other weekdays",
        "its period",
        "period after",
        "period before",
        "from its place",
        "from another place",
        "to another place",
        "another journey than its activity's",
        "its activity's journey",
    ],
)
def test_a_trip_condition_applies_when_its_ranges_say_to_the_journeys_it_concerns(
    session: Session, condition: dict[str, Any], fast: bool
) -> None:
    """« Jamais avant 10 h » (wanted strict, leave after 10:00): the fast 09:45 is excluded when
    the condition applies (its weekdays and period, read on the departure; its places; the
    journeys to and from its activity)."""
    seed(session)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=FullWindowTimetable())
    rule: dict[str, Any] = {
        "wanted": True,
        "strict": True,
        "trips": True,
        "criteria": condition.get("criteria", {"leave_after": "10:00"}),
        "ranges": condition.get("ranges", []),
    }
    if condition.get("activity"):
        rule["activity_id"] = str(training.id)
    assert run_operation(ctx, "set_condition", rule)["ok"]
    target = f"activity:{training.id}" if condition.get("to_training") else "place:campus"
    result = run_operation(
        ctx,
        "search_journey",
        {
            "origin": "place:home",
            "destination": target,
            "depart_after": "2026-12-08T09:00",
            "arrive_before": "2026-12-08T12:00",
        },
    )["result"]
    assert (result["best"]["duration_minutes"] == 20) is fast


def test_a_category_condition_restricts_trainings_through_the_conversation(
    session: Session,
) -> None:
    """B07: 'my trainings only in the morning, 7-9' (wanted strict) constrains placement;
    removable."""
    seed(session)
    windows = [{"days": [1, 2], "start": "07:00", "end": "09:00"}]
    made = ok(
        session, "set_condition", wanted=True, strict=True, category="training", ranges=windows
    )["condition"]
    rules = ok(session, "get_rules")
    (listed,) = [c for c in rules["conditions"] if c["id"] == made["id"]]
    assert (listed["category"], listed["ranges"], listed["weight"]) == ("training", windows, None)
    ok(session, "plan_now")
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    start = training.start_at.astimezone(TZ)  # type: ignore[union-attr]
    assert (
        start.weekday() in (1, 2)
        and start.hour >= 7
        and start + timedelta(hours=1) <= (start.replace(hour=9, minute=0))
    )
    ok(session, "delete_condition", id=made["id"])
    assert made["id"] not in {c["id"] for c in ok(session, "get_rules")["conditions"]}
    ok(session, "plan_now")  # local mode: stability keeps the morning slot (B11)
    session.refresh(training)
    assert training.start_at is not None
    ok(session, "plan_now", mode="global")  # explicit reorganisation: preferred slot again
    session.refresh(training)
    assert training.start_at == at(8, 14)


def test_a_condition_rejects_an_unknown_category_and_bad_ranges(session: Session) -> None:
    seed(session)
    every = {"wanted": True, "ranges": [{"start": "07:00"}]}
    assert "arguments invalides" in err(session, "set_condition", **every, category="race")
    assert "la fin doit suivre le début" in err(
        session, "set_condition", wanted=True, ranges=[{"start": "10:00", "end": "09:00"}]
    )
    assert "finit avant de commencer" in err(
        session, "set_condition", wanted=True, ranges=[{"from": "2026-12-09", "to": "2026-12-08"}]
    )
    assert "pas de poids" in err(session, "set_condition", **every, strict=True, weight=10)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    order = {"wanted": False, "strict": True, "ranges": [{"after": str(training.id)}]}
    assert "after" in err(session, "set_condition", **order)  # an activity's condition only
    assert "introuvable" in err(session, "set_condition", **order, activity_id=str(training.id))
    assert "condition introuvable" in err(session, "delete_condition", id=str(training.id))


def test_trainings_and_races_are_created_through_the_conversation(session: Session) -> None:
    """B06: a race is fixed; a training is flexible in its window with a preferred start."""
    seed(session)
    race = ok(
        session,
        "create_event",
        kind="race",
        title="Cross",
        scheduling="fixed",
        start="2026-12-13T10:00",
        duration_minutes=45,
        place_id="club",
    )["activity"]
    assert race["kind"] == "race" and race["scheduling"] == "fixed"
    training = ok(
        session,
        "create_event",
        kind="training",
        title="Footing",
        scheduling="flexible",
        window_start="2026-12-10T00:00",
        window_end="2026-12-11T23:59",
        duration_minutes=40,
        notes="40 min EF",
    )["activity"]
    assert training["kind"] == "training"
    wished = {"days": [3], "start": "17:00", "end": "17:40"}
    made = ok(session, "set_condition", wanted=True, activity_id=training["id"], ranges=[wished])[
        "condition"
    ]
    assert (made["weight"], made["source"], made["activity_id"]) == (15_000, "user", training["id"])
    assert "fixe" in err(
        session,
        "create_event",
        kind="race",
        title="10 km",
        scheduling="flexible",
        window_start="2026-12-12T00:00",
        window_end="2026-12-12T23:00",
        duration_minutes=60,
    )
    assert "arguments invalides" in err(  # one way to wish a time: a condition
        session,
        "create_event",
        kind="training",
        title="x",
        scheduling="flexible",
        window_start="2026-12-10T00:00",
        window_end="2026-12-10T12:00",
        preferred_start="2026-12-10T10:00",
        duration_minutes=40,
    )


def test_lateness_tolerated_is_set_and_changed_through_the_conversation(session: Session) -> None:
    """Decision 7 (refonte U, R3): « retard toléré », yes by default, no for a race; given at
    creation, changed by ``update_event`` (one occurrence or a whole series), shown in the
    schedule and read by the planner (``Commitment.late_allowed``)."""
    seed(session)
    fixed: dict[str, Any] = {
        "scheduling": "fixed",
        "duration_minutes": 60,
        "travel_to": False,
        "travel_back": False,
    }
    race = ok(
        session, "create_event", kind="race", title="Cross", start="2026-12-12T10:00", **fixed
    )
    dentist = ok(session, "create_event", title="Dentiste", start="2026-12-12T08:00", **fixed)
    interview = ok(
        session,
        "create_event",
        title="Entretien",
        start="2026-12-12T14:00",
        late_allowed=False,
        **fixed,
    )
    assert [e["activity"]["late_allowed"] for e in (race, dentist, interview)] == [
        False,
        True,
        False,
    ]
    changed = ok(session, "update_event", activity_id=race["activity"]["id"], late_allowed=True)
    assert changed["activity"]["late_allowed"] is True
    weekly = ok(
        session,
        "create_event",
        title="Chorale",
        start="2026-12-08T19:00",
        rrule="FREQ=WEEKLY;COUNT=3",
        late_allowed=False,
        **fixed,
    )
    occurrences = session.scalars(
        select(ActivityRow).where(ActivityRow.series_id == uuid.UUID(weekly["series_id"]))
    ).all()
    assert {r.late_allowed for r in occurrences} == {False}
    ok(
        session,
        "update_event",
        activity_id=weekly["first"]["id"],
        scope="series",
        late_allowed=True,
    )
    assert {r.late_allowed for r in occurrences} == {True}
    schedule = ok(session, "get_schedule", start="2026-12-12T00:00", end="2026-12-13T00:00")
    created = ("Cross", "Dentiste", "Entretien")
    shown = {i["title"]: i["late_allowed"] for i in schedule["items"] if i["title"] in created}
    assert shown == {"Cross": True, "Dentiste": True, "Entretien": False}
    planned = {c.title: c.late_allowed for c in build_input(session, NOW, TZ).data.commitments}
    assert {k: planned[k] for k in shown} == shown and planned["Chorale"] is True


class TransferTimetable(FullWindowTimetable):
    """Every 15 min: odd slots are direct (0 transfer, 60 min), even slots faster but with
    2 transfers and 25 min of walking (40 min)."""

    def plan(self, request: PlanRequest) -> PlanPage:
        page = super().plan(request)
        return replace(
            page,
            itineraries=tuple(
                j
                for j in page.itineraries
                if request.max_transfers is None or j.transfers <= request.max_transfers
            ),
        )

    def _journey(self, start: datetime) -> Journey:
        index = int((start - at(8, 6)).total_seconds() // 900)
        if index % 2:
            leg = Leg(
                "BUS",
                "a",
                "b",
                start,
                start + timedelta(minutes=60),
                start,
                start + timedelta(minutes=60),
                realtime=False,
            )
            return Journey((leg,), start, leg.end, 0, "fake")
        walk = Leg(
            "WALK",
            "a",
            "s",
            start,
            start + timedelta(minutes=25),
            start,
            start + timedelta(minutes=25),
            realtime=False,
        )
        ride = Leg(
            "TRAM",
            "s",
            "b",
            walk.end,
            walk.end + timedelta(minutes=15),
            walk.end,
            walk.end + timedelta(minutes=15),
            realtime=False,
        )
        return Journey((walk, ride), start, ride.end, 2, "fake")


def test_journey_search_criteria_and_return_trip(session: Session) -> None:
    """B09: criteria (max transfers, max walking) and the way back in one search."""
    seed(session)
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=TransferTimetable())
    base = {
        "origin": "place:home",
        "destination": "place:campus",
        "depart_after": "2026-12-08T09:00",
        "arrive_before": "2026-12-08T11:00",
    }
    fastest = run_operation(ctx, "search_journey", base)["result"]
    assert fastest["best"]["transfers"] == 2
    direct = run_operation(ctx, "search_journey", {**base, "max_transfers": 0})["result"]
    assert direct["best"]["transfers"] == 0
    short_walk = run_operation(ctx, "search_journey", {**base, "max_walk_minutes": 10})["result"]
    assert short_walk["best"]["transfers"] == 0
    both = run_operation(
        ctx,
        "search_journey",
        {**base, "return_depart_after": "2026-12-08T17:00", "max_transfers": 0},
    )["result"]
    back = both["return"]
    assert back["status"] == "ok"
    assert datetime.fromisoformat(back["best"]["departure"]) >= at(8, 17)
    assert back["best"]["transfers"] == 0
    impossible = run_operation(
        ctx,
        "search_journey",
        {**base, "max_transfers": 0, "max_walk_minutes": 0, "arrive_before": "2026-12-08T10:00"},
    )["result"]
    assert impossible["status"] == "no_candidate" and "critères" in impossible["detail"]


def test_single_bound_search_stays_near_the_requested_time(session: Session) -> None:
    """Arrive before 14:00: a fast journey arriving at 10:05 is not a useful answer."""
    seed(session)
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=FullWindowTimetable())
    found = run_operation(
        ctx,
        "search_journey",
        {
            "origin": "place:home",
            "destination": "place:campus",
            "arrive_before": "2026-12-08T14:00",
        },
    )["result"]
    assert found["status"] == "ok"
    assert datetime.fromisoformat(found["best"]["arrival"]) >= at(8, 12)
    later = run_operation(
        ctx,
        "search_journey",
        {
            "origin": "place:home",
            "destination": "place:campus",
            "depart_after": "2026-12-08T06:00",
        },
    )["result"]
    assert datetime.fromisoformat(later["best"]["departure"]) <= at(8, 8)


def test_direct_journey_between_two_activities_without_going_home(session: Session) -> None:
    """From the class to the training: bounds come from the activities, no return home."""
    seed(session)
    concert = ok(
        session,
        "create_event",
        title="Répétition",
        scheduling="fixed",
        start="2026-12-08T14:00",
        duration_minutes=60,
        place_id="campus",
    )["activity"]
    match = ok(
        session,
        "create_event",
        title="Match",
        scheduling="fixed",
        start="2026-12-08T17:00",
        duration_minutes=60,
        place_id="club",
    )["activity"]
    found = ok(
        session,
        "search_journey",
        origin=f"activity:{concert['id']}",
        destination=f"activity:{match['id']}",
        objective="latest_departure",
    )
    assert found["status"] == "ok" and (found["from"], found["to"]) == ("Campus", "Club")
    assert datetime.fromisoformat(found["best"]["departure"]) >= at(8, 15)
    assert datetime.fromisoformat(found["best"]["arrival"]) <= at(8, 17)
    online = ok(
        session,
        "create_event",
        title="Visio",
        scheduling="fixed",
        start="2026-12-08T19:00",
        duration_minutes=30,
        travel_to=False,
        travel_back=False,
    )["activity"]
    nowhere = ok(
        session,
        "search_journey",
        origin=f"activity:{online['id']}",
        destination="place:home",
        depart_after="2026-12-08T19:30",
    )
    assert nowhere == {"status": "place_unknown", "detail": "lieu de « Visio » non précisé"}
    bare = ok(  # a place id without its prefix is still the saved place
        session,
        "search_journey",
        origin="home",
        destination="place:club",
        depart_after="2026-12-08T10:00",
    )
    assert (bare["status"], bare["from"]) == ("ok", "Kot")


def test_wide_window_and_more_alternatives(session: Session) -> None:
    seed(session)
    provider = FullWindowTimetable()
    found = run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=provider),
        "search_journey",
        {
            "origin": "place:home",
            "destination": "place:campus",
            "depart_after": "2026-12-08T06:00",
            "window_minutes": 600,
            "max_alternatives": 8,
        },
    )["result"]
    assert len(found["alternatives"]) == 8
    assert datetime.fromisoformat(found["best"]["departure"]) == at(8, 9, 45)  # the fast one


def test_assistant_reads_where_the_user_is_or_will_be(session: Session) -> None:
    """B08: location through a business operation: activity, journey, planned stay, home."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    in_class = ok(session, "get_location", at="2026-12-08T10:30")
    assert (in_class["source"], in_class["place_id"]) == ("schedule", "campus")
    # On the way to the campus (back home the evening before: decision of 06/12).
    assert ok(session, "get_location", at="2026-12-08T09:50")["source"] == "travel"
    # Back at the residence in the evening (decision of 06/12; before: the last place, the club).
    assert ok(session, "get_location", at="2026-12-08T21:00")["place_id"] == "home"
    ok(
        session,
        "set_planned_location",
        place_id="club",
        start="2026-12-13T00:00",
        end="2026-12-14T00:00",
    )
    stay = ok(session, "get_location", at="2026-12-13T15:00")
    assert (stay["source"], stay["place_id"]) == ("planned_location", "club")
    now = ok(session, "get_location")
    assert now["source"] in ("gps", "schedule", "residence_alternation") and "gps" in now


def test_gps_origin_is_used_without_exposing_coordinates(session: Session) -> None:
    seed(session)
    set_setting(session, "tracker_entity_id", "device_tracker.phone")
    session.add(
        PhonePositionRow(
            entity_id="device_tracker.phone",
            latitude=50.70,
            longitude=4.60,
            accuracy_m=10,
            observed_at=NOW - timedelta(minutes=1),
            received_at=NOW,
        )
    )
    session.flush()
    where = ok(session, "get_location")
    assert (where["source"], where["position"]) == ("gps", "real")
    assert where["gps"]["reliable_now"] is True
    assert "latitude" not in where["gps"] and "longitude" not in where["gps"]
    found = ok(session, "search_journey", origin="gps", destination="place:campus")
    assert (found["status"], found["from"]) == ("ok", "position actuelle")
    # One freshness (10 min) for the position and for « now » (formerly 15 min for « now »).
    soon = ok(session, "get_location", at=(NOW + timedelta(minutes=10)).isoformat())
    later = ok(session, "get_location", at=(NOW + timedelta(minutes=11)).isoformat())
    assert soon["source"] == "gps" and "gps" not in later


def test_journey_from_the_planned_location(session: Session) -> None:
    """``origin="planned"`` starts where ``get_location`` places the user at the departure."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    found = ok(
        session,
        "search_journey",
        origin="planned",
        destination="place:club",
        depart_after="2026-12-08T10:30",
    )
    assert (found["status"], found["from"], found["to"]) == ("ok", "Campus", "Club")
    missing = ok(session, "search_journey", origin="planned", destination="place:club")
    assert missing["status"] == "origin_unknown"
    later = ok(
        session,
        "search_journey",
        origin="gps",
        destination="place:club",
        depart_after="2026-12-08T10:30",
    )
    assert later == {
        "status": "origin_unknown",
        "detail": "la position du téléphone ne sert qu'à un départ immédiat",
    }


def test_transport_preference_round_trip_and_feasible_fallback(session: Session) -> None:
    seed(session)

    class Timetable:
        def plan(self, request: PlanRequest) -> PlanPage:
            departures = [NOW.replace(hour=6, minute=58), NOW.replace(hour=7, minute=14)]
            journeys = []
            for start in departures:
                end = start + timedelta(minutes=25)
                leg = Leg("BUS", "Départ", "Arrivée", start, end, start, end, False, line="E110")
                journeys.append(Journey((leg,), start, end, 0, "test"))
            return PlanPage(tuple(journeys))

    ctx = OpContext(session, NOW, TZ, "test", Timetable())
    rule = {"line": "E110", "boarding": [{"start": "07:00", "end": "07:30"}]}
    made = run_operation(
        ctx, "set_condition", {"wanted": True, "trips": True, "criteria": rule, "note": "matin"}
    )
    assert made["ok"]
    inputs = {
        "origin": "place:home",
        "destination": "place:campus",
        "depart_after": "2026-12-07T06:45",
        "objective": "earliest_arrival",
    }

    def departure(**bounds: str) -> str:
        best = run_operation(ctx, "search_journey", {**inputs, **bounds})["result"]["best"]
        return datetime.fromisoformat(best["departure"]).astimezone(TZ).strftime("%H:%M")

    assert departure() == "07:14"
    assert departure(arrive_before="2026-12-07T07:30") == "06:58"
    (listed,) = [c for c in ok(session, "get_rules")["conditions"] if c["trips"]]
    assert (listed["note"], listed["criteria"], listed["ranges"]) == ("matin", rule, [])
    assert run_operation(ctx, "delete_condition", {"id": listed["id"]})["ok"]
    assert departure() == "06:58"


def test_unreachable_point_is_explained_not_reported_as_a_busy_range(session: Session) -> None:
    class Nothing:
        def plan(self, request: PlanRequest) -> PlanPage:
            return PlanPage(tuple([]))

    seed(session)
    found = run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=Nothing()),
        "search_journey",
        {"origin": "place:home", "destination": "place:club", "depart_after": "2026-12-08T10:00"},
    )["result"]
    assert (
        found["status"] == "no_candidate" and "aucun itinéraire entre ces points" in found["detail"]
    )


def test_confirmed_stop_id_reaches_the_routing_provider(session: Session) -> None:
    seed(session)
    ok(
        session,
        "upsert_place",
        place_id="rail",
        name="Rail",
        latitude=50.8,
        longitude=4.4,
        motis_stop_id="sncb_station",
    )
    calls: list[Coordinates] = []

    def record(request: PlanRequest) -> PlanPage:
        calls.append(request.origin)
        return PlanPage()

    class StopRouting:
        plan = staticmethod(record)

    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="t", routing=StopRouting())
    search = {
        "origin": "place:rail",
        "destination": "place:home",
        "depart_after": "2026-12-08T10:00",
    }
    assert run_operation(ctx, "search_journey", search)["ok"]
    assert calls[-1] == Coordinates(50.8, 4.4, "sncb_station")

    ok(session, "upsert_place", place_id="rail", name="Rue", latitude=50.9, longitude=4.4)
    assert run_operation(ctx, "search_journey", search)["ok"]
    assert calls[-1] == Coordinates(50.9, 4.4)


def test_history_stays_in_base_but_lists_start_with_what_is_current(session: Session) -> None:
    """Activities are never purged: sessions still to confirm are listed for 7 days after
    their window, and ``list_activities`` without a date starts now; a date reads the past."""
    seed(session)

    def coach_session(title: str, days_ago: int) -> None:
        end = NOW - timedelta(days=days_ago)
        session.add(
            ActivityRow(
                kind="training",
                title=title,
                scheduling="flexible",
                status="to_confirm",
                earliest_start_at=end - timedelta(days=7),
                latest_end_at=end,
                source="coach",
            )
        )

    coach_session("Récente", 6)
    coach_session("Ancienne", 8)
    session.flush()
    assert [a["title"] for a in ok(session, "get_summary")["to_confirm"]] == ["Récente"]
    current = {a["title"] for a in ok(session, "list_activities")["activities"]}
    assert "Récente" not in current and "Ancienne" not in current
    past = ok(session, "list_activities", start=(NOW - timedelta(days=30)).isoformat())
    assert {"Récente", "Ancienne"} <= {a["title"] for a in past["activities"]}


def test_aliases_are_added_and_removed_without_restating_the_others(session: Session) -> None:
    """Places, step 5: ``add_aliases`` and ``remove_aliases`` change only the aliases given,
    normalised like the location texts they translate, and keep the others; removing an alias
    the place does not have changes nothing. The result lists the place's aliases afterwards."""
    seed(session)  # campus: « auditoire a »
    added = ok(session, "upsert_place", place_id="campus", add_aliases=[" NiDeVinci ", "Wa"])
    assert added["aliases"] == ["auditoire a", "nidevinci", "wa"]
    again = ok(session, "upsert_place", place_id="campus", add_aliases=["nidevinci"])
    assert again["aliases"] == added["aliases"]
    removed = ok(session, "upsert_place", place_id="campus", remove_aliases=["AUDITOIRE  A", "x"])
    assert removed["aliases"] == ["nidevinci", "wa"]
    assert "aliases" not in ok(session, "upsert_place", place_id="campus", name="Campus")
    taken = err(session, "upsert_place", place_id="club", add_aliases=["WA"])
    assert "alias « wa » déjà utilisé par Campus" in taken
    listed = {p["id"]: p["aliases"] for p in ok(session, "list_places")["places"]}
    assert (listed["campus"], listed["club"]) == (["nidevinci", "wa"], [])


def test_aliases_are_removed_before_they_are_added_and_a_conflict_changes_nothing(
    session: Session,
) -> None:
    """Places, step 5: an alias both removed and added stays, a blank one is ignored and the
    aliases come back in text order; an alias of another place is refused and the place keeps
    the aliases the refused change would have removed."""
    seed(session)  # campus: « auditoire a »
    same = ok(
        session,
        "upsert_place",
        place_id="campus",
        remove_aliases=["Auditoire A"],
        add_aliases=["auditoire  a", "  "],
    )
    assert same["aliases"] == ["auditoire a"]
    club = ok(session, "upsert_place", place_id="club", add_aliases=["Salle1", "salle 10"])
    assert club["aliases"] == ["salle 10", "salle1"]
    taken = err(
        session,
        "upsert_place",
        place_id="campus",
        remove_aliases=["auditoire a"],
        add_aliases=["zz", "salle1"],
    )
    assert "alias « salle1 » déjà utilisé par Club" in taken
    listed = {p["id"]: p["aliases"] for p in ok(session, "list_places")["places"]}
    assert (listed["campus"], listed["club"]) == (["auditoire a"], ["salle 10", "salle1"])


def test_a_place_is_translated_by_its_aliases_before_it_is_written(session: Session) -> None:
    """Every place field takes a place's id, name or alias (rooms of one place included) and
    stores its id; an unknown text is an error that asks the user where it is and says it
    will be saved with that text as an alias (Lia's instructions give the steps), after which
    the same operation succeeds."""
    seed(session)
    event: dict[str, Any] = {"title": "Visite", "scheduling": "fixed", "start": "2026-12-09T15:00"}
    made = ok(session, "create_event", duration_minutes=60, place_id="Auditoire A", **event)
    assert made["activity"]["place_id"] == "campus"
    unknown: dict[str, Any] = {**event, "duration_minutes": 30, "place_id": "Chez Léa"}
    unknown["depart_from"] = "Kot"
    error = err(session, "create_event", **unknown)
    assert error == (
        "lieu inconnu : « Chez Léa ». Où est-ce ? Son adresse, une fois trouvée et confirmée, "
        "sera enregistrée avec « Chez Léa » comme alias, puis la demande reprendra"
    )
    ok(
        session,
        "upsert_place",
        place_id="lea",
        name="Léa",
        latitude=50.6,
        longitude=4.5,
        add_aliases=["Chez Léa"],
    )
    again = ok(session, "create_event", **unknown)["activity"]
    assert (again["place_id"], again["depart_from"]) == ("lea", "home")
    assert "lieu inconnu" in err(
        session,
        "set_planned_location",
        place_id="Nulle part",
        start="2026-12-10T08:00",
        end="2026-12-10T18:00",
    )


def test_free_time_is_the_empty_time_of_the_published_plan(session: Session) -> None:
    """``free_time`` (decisions of 04/12 and 07/12): classes, fixed activities, placed sessions
    (flexible ones too) and journeys are busy; the night is not; a class the user does not
    attend and an informative all-day event leave their time free."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    first, last = "2026-12-08T00:00", "2026-12-09T00:00"
    start, end = at(8, 0), at(9, 0)  # from midnight: the night counts as free

    def check(skipped: set[str]) -> dict[str, Any]:
        items = ok(session, "get_schedule", start=first, end=last)["items"]
        busy = _union(
            [
                (max(datetime.fromisoformat(i["start"]), start),
                 min(datetime.fromisoformat(i["end"]), end))
                for i in items
                if i["id"] not in skipped
            ]
        )  # fmt: skip
        free = ok(session, "free_time", start=first, end=last)
        slots = [
            (datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
            for s in free["free"]
        ]
        bounds = zip([start, *(e for _, e in busy)], [*(b for b, _ in busy), end], strict=True)
        gaps = [(b, e) for b, e in bounds if b < e]
        assert slots == gaps
        assert free["free_minutes"] == sum((e - b for b, e in slots), timedelta()) // timedelta(
            minutes=1
        )
        return {i["id"]: i for i in items}

    items = check(set())
    lecture = next(i for i in items.values() if i["type"] == "class")
    ok(session, "set_class_attendance", activity_id=lecture["activity_id"], attendance="absent")
    created = ok(
        session,
        "create_event",
        title="Anniversaire",
        kind="personal",
        scheduling="fixed",
        start="2026-12-08",
        all_day=True,
        busy=False,
    )
    check({lecture["id"], f"activity:{created['activity']['id']}"})
    assert "intervalle" in err(session, "free_time", start=last, end=first)

    # Arriving after the end of the range at a class that overlaps it (review of 08/12): the
    # range bounds the free time, the class time before the arrival is free.
    nine = ok(session, "get_schedule", start="2026-12-09T00:00", end="2026-12-10T00:00")
    other = next(i for i in nine["items"] if i["type"] == "class")
    begins = datetime.fromisoformat(other["start"])
    ok(
        session,
        "set_class_attendance",
        activity_id=other["activity_id"],
        attendance="partial",
        arrive_at=(begins + timedelta(minutes=60)).isoformat(),
    )
    cut = (begins + timedelta(minutes=30)).isoformat()
    window = ok(session, "free_time", start=begins.isoformat(), end=cut)
    for slot in window["free"]:
        assert begins <= datetime.fromisoformat(slot["start"]) < datetime.fromisoformat(slot["end"])
        assert datetime.fromisoformat(slot["end"]) <= datetime.fromisoformat(cut)
    assert window["free_minutes"] <= 30


def _union(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    merged: list[tuple[datetime, datetime]] = []
    for begins, ends in sorted(spans):
        if merged and begins <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], ends))
        else:
            merged.append((begins, ends))
    return merged


def test_a_departure_alert_says_its_status_for_its_urgency(session: Session) -> None:
    """Home Assistant gives each notification its interruption level (#46); the notification
    of a trip lists its status (late, leave_earlier...) and whether it is a silent update
    (#6), anything else neither."""
    late = TripNotice("departure", "Analyse", "Retard de 3 min", "late", 2)
    notify_trip(
        session, "2026-12-08T10:00:00+01:00", late, NOW, datetime(2026, 12, 8, 10, tzinfo=TZ)
    )
    notify(session, "plan_issue", "Tempo : point à vérifier", "x", "issue:1")
    listed = ok(session, "list_notifications")["notifications"]
    assert {(n["kind"], n["departure_status"], n["silent"], n["tag"]) for n in listed} == {
        ("departure", "late", False, "departure:2026-12-08T10:00:00+01:00"),
        ("plan_issue", None, False, next(n["id"] for n in listed if n["kind"] == "plan_issue")),
    }


def test_a_race_stays_fixed_when_changed(session: Session) -> None:
    """§2: a race never becomes flexible, at its creation (B06 above) or later."""
    seed(session)
    race = session.scalars(select(ActivityRow).where(ActivityRow.kind == "race")).one()
    assert err(session, "update_event", activity_id=str(race.id), scheduling="flexible") == (
        "une compétition est toujours fixe"
    )


@pytest.mark.parametrize(
    ("deadline", "accepted"),
    [("2026-12-06", False), ("2026-12-07", True)],  # yesterday, today (NOW: Monday 07/12)
)
def test_a_deadline_already_past_is_refused(
    session: Session, deadline: str, accepted: bool
) -> None:
    seed(session)
    work: dict[str, Any] = {"kind": "task", "title": "Rapport", "duration_minutes": 30}
    work |= {"splittable": False, "deadline": deadline}
    if accepted:
        ok(session, "create_event", **work)
    else:
        assert err(session, "create_event", **work) == "échéance déjà passée"


def test_a_deadline_before_the_start_of_the_work_is_refused(session: Session) -> None:
    """At its creation and later: the work would have no time at all."""
    seed(session)
    late = {"window_start": "2026-12-10T08:00", "deadline": "2026-12-09"}
    work: dict[str, Any] = {"kind": "task", "title": "Rapport", "duration_minutes": 30}
    work["splittable"] = False
    assert err(session, "create_event", **work, **late) == "échéance avant le début du travail"
    task = ok(session, "create_event", **work, window_start="2026-12-10T08:00")["activity"]
    assert err(session, "update_event", activity_id=task["id"], deadline="2026-12-09") == (
        "échéance avant le début du travail"
    )


@pytest.mark.parametrize("kind", ["training", "personal"])
def test_the_last_report_of_an_activity_other_than_work_counts(session: Session, kind: str) -> None:
    """Owner's decision of 22/12: a training or a personal activity reported again (done,
    partly done or missed) keeps the last report, on the activity and on its session."""
    created = ok(
        session,
        "create_event",
        kind=kind,
        title="Sortie",
        scheduling="flexible",
        window_start="2026-12-07T10:00",
        window_end="2026-12-07T18:00",
        duration_minutes=60,
    )["activity"]
    row = session.get_one(ActivityRow, uuid.UUID(created["id"]))
    row.place(at(7, 11))
    session.flush()
    for outcome in ("missed", "done", "partial", "missed"):
        reported = ok(
            session, "report_activity", at(7, 13), activity_id=created["id"], outcome=outcome
        )
        assert reported["activity"]["status"] == outcome
        assert [s.state for s in row.sessions] == [outcome]


def test_a_cancelled_activity_or_reported_work_is_not_reported_again(session: Session) -> None:
    """A cancelled activity is never reported; reported work is corrected in minutes."""
    seed(session)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    ok(session, "cancel_event", activity_id=str(training.id))
    report = {"activity_id": str(training.id), "outcome": "done"}
    assert err(session, "report_activity", **report) == "activité déjà annulée"
    task = ok(
        session, "create_event", kind="task", title="Courses", duration_minutes=30, splittable=False
    )
    ok(session, "log_work", activity_id=task["activity"]["id"], minutes=30)
    assert err(
        session, "report_activity", activity_id=task["activity"]["id"], outcome="missed"
    ) == ("activité déjà terminée : pour corriger le travail fait, déclarez-le en minutes")


def test_fixed_study_is_refused_with_the_way_to_give_it_a_time(session: Session) -> None:
    """Refused as fixed, study is held at a time by ``start`` alone (#74)."""
    study: dict[str, Any] = {"kind": "study", "duration_minutes": 60, "splittable": False}
    refused = err(session, "create_event", **study, scheduling="fixed", start="2026-12-08T10:00")
    assert "une heure donnée (start) les tient à cette heure" in refused
    held = ok(session, "create_event", **study, start="2026-12-08T10:00")["activity"]
    assert held["kind"] == "study" and held["scheduling"] == "flexible"
