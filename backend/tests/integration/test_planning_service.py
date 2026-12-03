"""Planning service on a REAL PostgreSQL: inputs, versions, proposals, notifications."""

import uuid
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.const import PREFERRED_WEIGHT
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    FixedEventRow,
    NotificationRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    ScheduleVersion,
    StudyTaskRow,
)
from tempo.db.store import set_setting
from tempo.domain.models import EventStatus
from tempo.domain.ops import daylight
from tempo.planning.service import PlanningNotConfiguredError, replan
from tempo.sync.ics_repository import get_or_create_source
from tests.integration.conftest import study_hours
from tests.test_engine import FakeRouting

TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)  # Monday


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def study_rows(session: Session, version: ScheduleVersion | None = None) -> list[PlanItemRow]:
    """Study sessions of the published plan; ``version``: those it published (still to come)."""
    query = select(PlanItemRow).where(PlanItemRow.kind == "study")
    if version is not None:
        query = query.where(PlanItemRow.version_id == version.id)
    return list(session.scalars(query.order_by(PlanItemRow.start_at)))


def published_trips(session: Session) -> list[dict[str, Any]]:
    """Journeys of the published plan, as stored."""
    rows = session.scalars(
        select(PlanItemRow).where(PlanItemRow.kind == "travel").order_by(PlanItemRow.start_at)
    )
    return [row.trip for row in rows]


def seed(session: Session) -> StudyTaskRow:
    session.add_all(
        [
            PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
            PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
            PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60),
        ]
    )
    session.flush()
    session.add(PlaceAliasRow(alias="auditoire a.1", place_id="campus"))
    set_setting(
        session,
        "residence_alternation",
        {"residences": ["home"], "first_day": "2026-01-02", "switch_at": "12:00", "period_days": 7},
    )
    set_setting(session, "horizon_days", 6)
    study_hours(session)
    source = get_or_create_source(session, "université")
    for d in (7, 8, 9):
        session.add(
            FixedEventRow(
                source_id=source.id,
                uid=f"class-{d}",
                start_at=at(d, 10),
                end_at=at(d, 12),
                summary="Analyse",
                location="Auditoire A.1",
                status=EventStatus.CONFIRMED,
                first_seen_at=NOW,
                updated_at=NOW,
            )
        )
    task = StudyTaskRow(subject="maths", effort_minutes=300, target_date=date(2026, 12, 11))
    session.add(task)
    training = ActivityRow(
        id=uuid.uuid4(),
        kind="training",
        title="Fractionné",
        notes="6 x 800 m",
        duration_minutes=60,
        earliest_start_at=at(8, 0),
        latest_end_at=at(9, 23),
        place_id="club",
    )
    session.add(training)
    session.add(  # its time given on Tuesday (migration 0025)
        ConditionRow(
            wanted=True,
            weight=PREFERRED_WEIGHT,
            activity_id=training.id,
            ranges=[{"days": [1], "start": "14:00", "end": "15:00"}],
        )
    )
    session.add(
        ActivityRow(
            kind="race",
            title="10 km",
            duration_minutes=60,
            earliest_start_at=at(12, 10),
            latest_end_at=at(12, 11),
            place_id="club",
        )
    )
    session.flush()
    daylight(session, training, TZ)  # outdoor: its daylight conditions
    session.flush()
    return task


def test_missing_home_is_reported_not_guessed(session: Session) -> None:
    with pytest.raises(PlanningNotConfiguredError):
        replan(session, FakeRouting(), NOW, TZ, reason="test")


def test_replan_persists_an_active_version_with_blocks_travel_and_training(
    session: Session,
) -> None:
    task = seed(session)
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert version.state == "active"
    assert version.summary["status"] == "complete", version.summary["issues"]
    blocks = study_rows(session, version)
    assert sum((b.end_at - b.start_at).total_seconds() // 60 for b in blocks) == 300
    assert all(b.task_id == task.id for b in blocks)
    travel = published_trips(session)
    assert any(t["destination"] == "campus" and t["status"] == "routed" for t in travel)
    training = session.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    assert training.start_at == at(8, 14)
    race_trips = [
        t for t in travel if t["destination"] == "club" and t["end"].startswith("2026-12-12")
    ]
    assert race_trips


def test_second_replan_supersedes_and_keeps_blocks_stable(session: Session) -> None:
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    starts_1 = {b.start_at for b in study_rows(session, first)}
    second = replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
    session.refresh(first)
    assert first.state == "superseded" and second.state == "active"
    starts_2 = {b.start_at for b in study_rows(session, second)}
    assert starts_1 == starts_2


def test_locked_block_conflict_is_notified_once_and_stays(session: Session) -> None:
    task = seed(session)
    locked = PlanItemRow(
        kind="study",
        task_id=task.id,
        start_at=at(9, 11),
        end_at=at(9, 12, 30),
        state="planned",
        locked=True,
    )
    session.add(locked)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")

    def conflicts() -> list[NotificationRow]:
        query = select(NotificationRow).where(NotificationRow.kind == "fixed_conflict")
        return list(session.scalars(query))

    (conflict,) = conflicts()
    assert conflict.dedupe_key.startswith(f"conflict:block:{locked.id}:")
    assert list(session.scalars(select(ProposalRow))) == []
    session.refresh(locked)
    assert locked.locked and locked.start_at == at(9, 11)
    assert version.state == "active"
    replan(session, FakeRouting(), NOW, TZ, reason="again")
    assert len(conflicts()) == 1  # de-duplicated


def test_unknown_location_is_notified_once(session: Session) -> None:
    seed(session)
    source = get_or_create_source(session, "université")
    session.add(
        FixedEventRow(
            source_id=source.id,
            uid="tp",
            start_at=at(10, 14),
            end_at=at(10, 16),
            summary="TP",
            location="Salle inconnue",
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.flush()
    replan(session, FakeRouting(), NOW, TZ, reason="a")
    replan(session, FakeRouting(), NOW, TZ, reason="b")
    notes = [n for n in session.scalars(select(NotificationRow)) if "Salle inconnue" in n.message]
    assert len(notes) == 1


def test_cancelled_and_deleted_events_do_not_block(session: Session) -> None:
    seed(session)
    for event in session.scalars(select(FixedEventRow)):
        event.status = EventStatus.CANCELLED
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert version.state == "active"
    assert not any(t["destination"] == "campus" for t in published_trips(session))


def test_past_undone_blocks_are_missed_notified_and_replanned(session: Session) -> None:
    task = seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    blocks = study_rows(session, first)
    later = max(b.end_at for b in blocks[:1]) + timedelta(minutes=1)
    second = replan(session, FakeRouting(), later, TZ, reason="later")
    session.refresh(blocks[0])
    assert blocks[0].state == "missed"
    assert second.summary["missed_blocks"] >= 1
    assert any(n.kind == "missed_block" for n in session.scalars(select(NotificationRow)))
    fresh = study_rows(session, second)
    assert task.effort_minutes is not None
    remaining = task.effort_minutes - task.completed_minutes
    assert sum((b.end_at - b.start_at).total_seconds() // 60 for b in fresh) == remaining
    assert all(b.start_at >= later for b in fresh)


def test_superseded_versions_never_produce_false_missed_sessions(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="a")
    replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="b")
    third = replan(session, FakeRouting(), NOW + timedelta(minutes=10), TZ, reason="c")
    blocks = study_rows(session, third)
    later = min(b.end_at for b in blocks) + timedelta(minutes=1)
    fourth = replan(session, FakeRouting(), later, TZ, reason="d")
    past_in_active = sum(1 for b in blocks if b.end_at <= later)
    assert fourth.summary["missed_blocks"] == past_in_active == 1
    notes = [n for n in session.scalars(select(NotificationRow)) if n.kind == "missed_block"]
    assert len(notes) == 1


def test_session_under_way_is_kept_as_is(session: Session) -> None:
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    block = min(study_rows(session, first), key=lambda b: b.start_at)
    during = block.start_at + timedelta(minutes=10)
    second = replan(session, FakeRouting(), during, TZ, reason="during")
    kept = [b for b in study_rows(session, second) if b.start_at == block.start_at]
    assert len(kept) == 1 and kept[0].end_at == block.end_at and not kept[0].locked
    assert second.summary["missed_blocks"] == 0
    total = sum((b.end_at - b.start_at).total_seconds() // 60 for b in study_rows(session, second))
    assert total == 300  # effort neither lost nor duplicated


def test_far_deadline_is_spread_not_declared_impossible(session: Session) -> None:
    seed(session)  # horizon_days = 6 from 2026-12-07
    far = StudyTaskRow(subject="mémoire", effort_minutes=3600, target_date=date(2027, 3, 7))
    session.add(far)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="far")
    assert version.summary["deadline_misses"] == []
    assert not any(n.kind == "deadline" for n in session.scalars(select(NotificationRow)))
    share = version.summary["spread"][str(far.id)]
    # C13: the share follows the study capacity (classes known in the horizon reduce it)
    assert share == 270
    planned = sum(
        (b.end_at - b.start_at).total_seconds() // 60
        for b in study_rows(session, version)
        if b.task_id == far.id
    )
    assert planned == share  # beyond the work only by its rounding to the grid (none here)


def test_a_far_share_never_leaves_a_remainder_shorter_than_a_session(session: Session) -> None:
    """Review of R1 (M1): 40 min due after the horizon are planned now in full (rounded to the
    grid), not a 30-min share leaving 10 min that would never be planned."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    far = StudyTaskRow(subject="lecture", effort_minutes=40, target_date=date(2027, 3, 7))
    session.add(far)
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="far")
    assert version.summary["spread"][str(far.id)] == 40
    planned = sum(
        (b.end_at - b.start_at) // timedelta(minutes=1)
        for b in study_rows(session, version)
        if b.task_id == far.id
    )
    assert planned == 45


def test_work_shorter_than_a_session_is_neither_planned_nor_reported(session: Session) -> None:
    """20 min left on a task due this week, or after the horizon behind a task that already
    lacks time: nothing planned, no unplanned work, no deadline miss, no pace alert for it."""
    seed(session)  # horizon_days = 6 from 2026-12-07
    near = StudyTaskRow(subject="relecture", effort_minutes=20, target_date=date(2026, 12, 9))
    # More than the free time of the horizon (7 days of 06:00-22:00, the night aside).
    big = StudyTaskRow(subject="mémoire", effort_minutes=9000, target_date=date(2026, 12, 20))
    small = StudyTaskRow(subject="annexe", effort_minutes=20, target_date=date(2026, 12, 27))
    session.add_all([near, big, small])
    source = get_or_create_source(session, "université")
    for day in range(14, 28):  # no study time after the horizon (all but the night)
        session.add(
            FixedEventRow(
                source_id=source.id,
                uid=f"busy-{day}",
                start_at=at(day, 6),
                end_at=at(day, 22),
                summary="Stage",
                status=EventStatus.CONFIRMED,
                first_seen_at=NOW,
                updated_at=NOW,
            )
        )
    session.flush()
    version = replan(session, FakeRouting(), NOW, TZ, reason="short")
    short = {near.id, small.id}
    assert not [b for b in study_rows(session, version) if b.task_id in short]
    reported = {*version.summary["unplanned_minutes"], *version.summary["deadline_misses"]}
    assert not {str(t) for t in short} & reported
    pace = [n for n in session.scalars(select(NotificationRow)) if n.dedupe_key.startswith("pace:")]
    assert pace and not [n for n in pace if "annexe" in n.message]  # the big task's only
