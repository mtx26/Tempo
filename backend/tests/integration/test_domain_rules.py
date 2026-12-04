"""Domain rules on a REAL PostgreSQL: strict deadlines in local time, nothing deleted silently,
protected study blocks kept in place, audited entities (ARCHITECTURE.md §2, §5, §8)."""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import run_operation
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ConditionRow,
    PlaceAliasRow,
    PlanItemRow,
)
from tempo.db.store import active_version
from tempo.domain.ops import delete_activity
from tempo.planning.service import replan
from tests.integration.conftest import class_ids
from tests.integration.test_operations import ctx, err, ok
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def place(session: Session, place_id: str, label: str, **extra: object) -> None:
    arguments = {"place_id": place_id, "name": label, "latitude": 50.8, "longitude": 4.3, **extra}
    assert run_operation(ctx(session), "upsert_place", arguments)["ok"]


def test_task_session_ends_at_local_midnight_and_is_never_extended(
    session: Session,
) -> None:
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="task",
        title="Dossier",
        duration_minutes=1200,
        place_id="campus",
        splittable=False,
        deadline="2026-12-07",
    )["activity"]
    row = session.get_one(ActivityRow, uuid.UUID(task["id"]))
    # Local end of 7 December (23:00 UTC in winter), never UTC midnight, never extended.
    assert row.latest_end_at == datetime(2026, 12, 8, tzinfo=TZ)
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    assert task["id"] in version.summary["deadline_misses"]
    assert version.summary["status"] == "partial"


def test_place_in_use_is_never_deleted_silently(session: Session) -> None:
    seed(session)
    ok(
        session,
        "create_event",
        title="Labo",
        scheduling="fixed",
        start="2026-12-09T14:00",
        duration_minutes=60,
        place_id="club",
    )
    message = err(session, "delete_place", place_id="club")
    assert "Labo" in message
    assert "résidence" in err(session, "delete_place", place_id="home")
    place(session, "libre", "Libre", aliases=["x"])
    ok(session, "delete_place", place_id="libre")


def test_upsert_without_aliases_keeps_them(session: Session) -> None:
    seed(session)
    place(session, "campus", "Campus")
    assert session.get(PlaceAliasRow, "auditoire a") is not None


def test_planned_locations_are_not_capped(session: Session) -> None:
    seed(session)
    for day in range(60):
        start = NOW + timedelta(days=day, hours=12)
        stated = ok(
            session,
            "set_planned_location",
            place_id="club",
            start=start.isoformat(),
            end=(start + timedelta(hours=1)).isoformat(),
        )
    assert len(stated["planned_locations"]) == 60


def test_locking_and_unlocking_a_block_keeps_it(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    version = active_version(session)
    assert version is not None
    block = session.scalars(
        select(PlanItemRow)
        .where(PlanItemRow.kind == "session")
        .where(PlanItemRow.version_id == version.id)
    ).first()
    assert block is not None
    ok(session, "set_lock", target_id=f"block:{block.id}", locked=True)
    assert block.locked and block.state == "planned"
    ok(session, "set_lock", target_id=f"block:{block.id}", locked=False)
    assert session.get(PlanItemRow, block.id) is not None
    assert not block.locked and block.state == "planned"  # the same session, never deleted


def test_flexible_to_fixed_needs_a_time(session: Session) -> None:
    seed(session)
    created = ok(
        session,
        "create_event",
        title="Cinéma",
        scheduling="flexible",
        duration_minutes=120,
        window_start="2026-12-10T18:00",
        window_end="2026-12-10T23:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    assert "heure" in err(session, "update_event", activity_id=created["id"], scheduling="fixed")
    moved = ok(
        session,
        "update_event",
        activity_id=created["id"],
        scheduling="fixed",
        start="2026-12-10T20:00",
    )["activity"]
    assert moved["window_start"].startswith("2026-12-10T20:00")
    assert moved["window_end"].startswith("2026-12-10T22:00")


def test_block_report_with_impossible_minutes_is_refused(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    block = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "session")).first()
    assert block is not None
    assert "durée invalide" in err(session, "log_work", block_id=str(block.id), minutes=-5)


def test_mutations_are_audited_with_their_entity(session: Session) -> None:
    seed(session)
    task = ok(
        session, "create_event", kind="study", title="Chimie", duration_minutes=60, splittable=True
    )["activity"]
    entry = session.scalars(select(AuditEntry).where(AuditEntry.action == "op:create_event")).one()
    assert (entry.entity, entry.entity_id) == ("activity", task["id"])
    assert session.get(ActivityRow, uuid.UUID(task["id"])) is not None


def test_flexible_activity_under_way_is_never_moved(session: Session) -> None:
    seed(session)
    created = ok(
        session,
        "create_event",
        title="Footing",
        kind="training",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-07T07:00",
        window_end="2026-12-07T22:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(created["id"]))
    assert row is not None and row.start_at is not None
    started = row.start_at
    # Half-way through the session a re-plan must keep it exactly where it is.
    replan(session, FakeRouting(), started + timedelta(minutes=30), TZ, reason="t")
    assert row.start_at == started


def test_conflicts_between_any_categories_are_surfaced(session: Session) -> None:
    from tempo.db.models import NotificationRow, ProposalRow

    seed(session)
    ok(
        session,
        "create_event",
        title="Dentiste",
        scheduling="fixed",
        start="2026-12-12T09:00",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
    )
    ok(
        session,
        "create_event",
        kind="race",
        title="Cross",
        scheduling="fixed",
        start="2026-12-12T09:30",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
    )
    outing = ok(
        session,
        "create_event",
        title="Brunch",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-12T11:00",
        window_end="2026-12-12T13:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    ok(session, "set_lock", target_id=outing["id"], locked=True)
    ok(
        session,
        "create_event",
        title="Réunion",
        scheduling="fixed",
        start="2026-12-12T11:00",
        duration_minutes=120,
        travel_to=False,
        travel_back=False,
    )
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    conflicts = [
        n.message for n in session.scalars(select(NotificationRow)) if "conflict" in n.kind
    ]
    assert any("Dentiste" in m and "Cross" in m for m in conflicts)
    assert any("Brunch" in m and "Réunion" in m for m in conflicts)  # a lock: notified too
    assert list(session.scalars(select(ProposalRow))) == []


def test_the_night_is_strict_and_a_wanted_condition_a_preference(session: Session) -> None:
    """The night (the former activity hours, approved change) is an avoided strict condition
    for everything: a session that fits only at night is not placed; preferred hours (wanted
    soft) are followed when possible."""
    seed(session)
    assert "arguments invalides" in err(
        session, "update_settings", activity_hours={"start": "08:00", "end": "20:00"}
    )
    (night,) = [c for c in ok(session, "get_rules")["conditions"] if c["note"] == "Nuit"]
    assert (night["wanted"], night["strict"], night["category"], night["ranges"]) == (
        False,
        True,
        None,
        [{"end": "06:00"}, {"start": "22:00"}],
    )
    late = ok(
        session,
        "create_event",
        title="Veille",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-09T22:00",
        window_end="2026-12-10T01:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    ok(session, "set_condition", wanted=True, ranges=[{"start": "18:00", "end": "21:00"}])
    created = ok(
        session,
        "create_event",
        title="Lecture",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-09T08:00",
        window_end="2026-12-09T23:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    version = replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(created["id"]))
    assert row is not None and row.start_at is not None
    assert 18 <= row.start_at.astimezone(TZ).hour < 21
    assert late["id"] in version.summary["unplaced_activities"]


def test_coach_mail_day_is_a_suggestion_within_its_week(session: Session) -> None:
    from datetime import date, time

    from tempo.ai.apply import apply_result
    from tempo.ai.text_parser import ParsedActivity, ParseResult

    seed(session)
    wednesday = date(2026, 12, 9)
    parsed = ParseResult(
        activities=[ParsedActivity("training", "Fractionné", wednesday, time(18), 60, None, "")]
    )
    applied = apply_result(
        session, parsed, tz=TZ, today=NOW.date(), source="email", source_ref="m1"
    )
    assert applied.created
    row = session.scalars(select(ActivityRow).where(ActivityRow.source == "email")).one()
    coach = session.scalars(
        select(ConditionRow).where(
            ConditionRow.activity_id == row.id, ConditionRow.source == "coach"
        )
    )
    assert sorted((c.ranges for c in coach), key=lambda r: len(r[0])) == [
        [{"days": [2]}],
        [{"days": [2], "start": "18:00", "end": "19:00"}],
    ]
    assert row.earliest_start_at == datetime(2026, 12, 7, tzinfo=TZ)  # Monday of that week
    assert row.latest_end_at == datetime(2026, 12, 14, tzinfo=TZ)


def test_an_outdoor_training_avoids_the_dark(session: Session) -> None:
    seed(session)
    created = ok(
        session,
        "create_event",
        title="Footing",
        kind="training",
        scheduling="flexible",
        duration_minutes=60,
        window_start="2026-12-10T06:00",
        window_end="2026-12-10T23:00",
        travel_to=False,
        travel_back=False,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="t")
    row = session.get(ActivityRow, uuid.UUID(created["id"]))
    assert row is not None and row.start_at is not None
    start = row.start_at.astimezone(TZ)
    assert (start.hour, start.minute) >= (8, 30)  # after sunrise (about 08:35)
    assert start + timedelta(minutes=60) <= start.replace(hour=16, minute=40)  # before sunset


def test_a_personal_event_with_a_place_has_its_journeys_without_a_question(
    session: Session,
) -> None:
    """Step T2: journeys are automatic for any activity with a place (no forced question);
    the user's own means are said with travel_to, travel_back."""
    from tempo.assistant.catalog import OpContext

    seed(session)
    place(session, "friend", "Chez une amie")
    event = {
        "title": "Souper",
        "kind": "personal",
        "scheduling": "fixed",
        "start": "2026-12-12T18:00",
        "duration_minutes": 240,
        "place_id": "friend",
    }
    assistant = OpContext(session=session, now=NOW, tz=TZ, actor="assistant")
    made = run_operation(assistant, "create_event", event)
    assert made["ok"] and not {"travel_to", "travel_back"} & made["result"]["activity"].keys()
    own = run_operation(assistant, "create_event", {**event, "travel_back": False})
    assert own["ok"] and own["result"]["activity"]["travel_back"] is False


def test_class_tolerance_is_a_setting_used_by_the_planning(session: Session) -> None:
    from tempo.planning.service import build_input

    seed(session)
    assert ok(session, "get_context")["class_tolerance_minutes"] == 10
    ok(session, "update_settings", class_tolerance_minutes=5)
    assert ok(session, "get_context")["class_tolerance_minutes"] == 5
    assert build_input(session, NOW, TZ).data.class_tolerance == timedelta(minutes=5)
    ok(session, "update_settings", class_tolerance_minutes=45)  # no upper bound (decision 11)
    assert "class_tolerance_minutes" in err(session, "update_settings", class_tolerance_minutes=-1)


def test_class_attendance_absent_or_partial(session: Session) -> None:
    """One class occurrence: skipped (no journey, time free) or attended partly (journeys from
    the stated times, lateness not tolerated); 'full' restores it."""
    from tempo.planning.service import build_input

    seed(session)
    session.flush()
    classes = class_ids(session)

    def commitments() -> dict[str, tuple[datetime, datetime]]:
        data = build_input(session, NOW, TZ).data
        return {c.ref: (c.start, c.end) for c in data.commitments if c.ref in classes.values()}

    ok(session, "set_class_attendance", activity_id=classes["class-7"], attendance="absent")
    ok(
        session,
        "set_class_attendance",
        activity_id=classes["class-8"],
        attendance="partial",
        leave_at="2026-12-08T11:00",
    )
    found = commitments()
    assert classes["class-7"] not in found
    tolerated = {c.ref: c.late_allowed for c in build_input(session, NOW, TZ).data.commitments}
    assert not tolerated[classes["class-8"]] and tolerated[classes["class-9"]]
    assert found[classes["class-8"]] == (
        datetime(2026, 12, 8, 10, tzinfo=TZ),
        datetime(2026, 12, 8, 11, tzinfo=TZ),
    )
    assert "dans le cours" in err(
        session,
        "set_class_attendance",
        activity_id=classes["class-9"],
        attendance="partial",
        leave_at="2026-12-09T13:00",
    )
    assert "arrive_at ou leave_at" in err(
        session, "set_class_attendance", activity_id=classes["class-9"], attendance="partial"
    )
    schedule = ok(session, "get_schedule", start="2026-12-07T00:00", end="2026-12-09T00:00")
    marks = {i["id"]: i.get("attendance") for i in schedule["items"] if i["type"] == "class"}
    assert marks[classes["class-7"]] == {"absent": True}
    ok(session, "set_class_attendance", activity_id=classes["class-7"], attendance="full")
    assert classes["class-7"] in commitments()


def test_deleting_an_activity_removes_the_order_ranges_pointing_to_it(session: Session) -> None:
    """The one way to delete an activity (the coach's re-sent plan, ``delete_activity``): the
    {after: id} ranges of the other conditions that point to it go, and a condition left
    without range with them (D1 review)."""
    seed(session)
    first, second, third = (
        ActivityRow(
            kind="training",
            title=title,
            duration_minutes=60,
            earliest_start_at=NOW,
            latest_end_at=NOW + timedelta(days=3),
        )
        for title in ("A", "B", "C")
    )
    session.add_all([first, second, third])
    session.flush()
    only = ConditionRow(
        wanted=False, activity_id=second.id, source="coach", ranges=[{"after": str(first.id)}]
    )
    both = ConditionRow(
        wanted=False,
        activity_id=third.id,
        source="coach",
        ranges=[{"after": str(first.id)}, {"after": str(second.id)}],
    )
    session.add_all([only, both])
    session.flush()
    delete_activity(session, first)
    session.flush()
    session.expire_all()
    assert session.get(ConditionRow, only.id) is None
    kept = session.get(ConditionRow, both.id)
    assert kept is not None and kept.ranges == [{"after": str(second.id)}]
