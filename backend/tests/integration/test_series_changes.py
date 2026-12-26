"""« This one and the following », and a whole series moved (issue #78), on a REAL PostgreSQL: the
occurrences stay the same rows, each moved as much, and none is lost."""

import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import run_operation
from tempo.db.models import ActivityRow, RecurrenceSeriesRow
from tempo.domain.ops import expand_all_series
from tests.integration.test_history import history, state
from tests.integration.test_operations import ctx, ok, time_of
from tests.integration.test_planning_service import NOW, TZ, at, seed

pytestmark = pytest.mark.integration


def add(session: Session, rule: str = "FREQ=WEEKLY;BYDAY=TU;COUNT=4", **more: Any) -> list[str]:
    """Tuesdays at 14:00 from 8/12, by default; the ids of its occurrences."""
    seed(session)
    event: dict[str, Any] = {"title": "Chorale", "scheduling": "fixed", "duration_minutes": 60}
    free = {"travel_to": False, "travel_back": False}
    made = ok(
        session, "create_event", **event | {"start": "2026-12-08T14:00"} | free | more, rrule=rule
    )
    rows = select(ActivityRow.id).where(ActivityRow.series_id == uuid.UUID(made["series_id"]))
    return [str(i) for i in session.scalars(rows.order_by(ActivityRow.earliest_start_at))]


def shown(session: Session, title: str = "Chorale") -> list[datetime]:
    """When the open occurrences start."""
    session.expire_all()
    rows = select(ActivityRow).where(ActivityRow.series_id.is_not(None))
    open_ = rows.where(ActivityRow.status == "active", ActivityRow.title == title)
    return sorted(r.earliest_start_at.astimezone(TZ) for r in session.scalars(open_))


def change(session: Session, target: str, scope: str = "following", **more: Any) -> dict[str, Any]:
    return ok(session, "update_event", activity_id=target, scope=scope, **more)


def refused(session: Session, now: datetime, **args: Any) -> str:
    outcome = run_operation(ctx(session, now), "update_event", args)
    assert not outcome["ok"], outcome
    return str(outcome["error"])


@pytest.mark.parametrize("scope", ["following", "series"])
def test_another_day_moves_every_occurrence(session: Session, scope: str) -> None:
    ids = add(session)
    change(
        session,
        ids[1 if scope == "following" else 0],
        scope,
        start=f"2026-12-{16 if scope == 'following' else '09'}T14:00",
    )
    first = at(8, 14) if scope == "following" else at(9, 14)
    assert shown(session) == [first, at(16, 14), at(23, 14), at(30, 14)]


def test_a_later_hour_keeps_the_last_occurrence(session: Session) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU;UNTIL=20261229T140000")
    change(session, ids[1], start="2026-12-15T16:00")
    assert shown(session) == [at(8, 14), at(15, 16), at(22, 16), at(29, 16)]


def test_an_occurrence_begun_stays(session: Session) -> None:
    ids = add(session)
    now = datetime(2026, 12, 15, 14, 30, tzinfo=TZ)
    change(session, ids[1], start="2026-12-15T16:00", title="Chant", now=now)
    assert shown(session) == [at(8, 14)]
    # Under way, it keeps its time and gets the rest; those to come move.
    assert shown(session, "Chant") == [at(15, 14), at(22, 16), at(29, 16)]


def test_the_past_ones_are_not_cancelled(session: Session) -> None:
    ids = add(session)
    now = datetime(2026, 12, 17, 9, 0, tzinfo=TZ)
    change(session, ids[0], start="2026-12-08T16:00", now=now)
    assert shown(session) == [at(8, 14), at(15, 14), at(22, 16), at(29, 16)]


def test_the_exceptions_stay(session: Session) -> None:
    ids = add(session)
    ok(session, "cancel_event", activity_id=ids[2])
    ok(session, "update_event", activity_id=ids[1], start="2026-12-17T10:00")  # moved alone
    change(session, ids[1], notes="partition")
    assert shown(session) == [at(8, 14), at(17, 10), at(29, 14)]
    notes = select(ActivityRow.notes).where(ActivityRow.id.in_([uuid.UUID(i) for i in ids]))
    assert sorted(session.scalars(notes)) == ["", "", "partition", "partition"]
    change(session, ids[1], start="2026-12-15T18:00")
    assert shown(session) == [at(8, 14), at(15, 18), at(29, 18)]


def test_the_worker_follows_the_move(session: Session) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU")
    change(session, ids[1], start="2026-12-16T15:00")
    kept = shown(session)
    assert expand_all_series(session, NOW + timedelta(days=60)) > 0
    later = shown(session)
    assert later[: len(kept)] == kept and len(set(later)) == len(later)
    assert {(d.weekday(), d.hour) for d in later[1:]} == {(2, 15)}  # past the clock change too
    assert all(b - a == timedelta(days=7) for a, b in pairwise(later[1:]))


def test_a_series_moved_twice(session: Session) -> None:
    ids = add(session)
    change(session, ids[0], "series", start="2026-12-09T14:00")
    change(session, ids[2], start="2026-12-24T11:00")
    change(session, ids[2], title="Chant")
    assert shown(session) == [at(9, 14), at(16, 14)]
    assert shown(session, "Chant") == [at(24, 11), at(31, 11)]


def test_what_is_moved_to_the_past_is_refused(session: Session) -> None:
    ids = add(session)
    now = datetime(2026, 12, 15, 12, 0, tzinfo=TZ)
    late = {"activity_id": ids[1], "scope": "following", "start": "2026-12-15T09:00"}
    assert "déjà passé" in refused(session, now, **late)
    # For the whole series, today's stays and the following ones move.
    change(session, ids[1], "series", start="2026-12-15T09:00", now=now)
    assert shown(session) == [at(8, 14), at(15, 14), at(22, 9), at(29, 9)]


def test_nothing_to_come_is_said(session: Session) -> None:
    ids = add(session)
    late = datetime(2027, 1, 20, tzinfo=UTC)
    said = refused(session, late, activity_id=ids[0], scope="series", title="Chant")
    assert "à venir" in said


def test_it_is_undone_as_a_whole(session: Session) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU")
    ok(session, "cancel_event", activity_id=ids[3])
    before, times = state(session), shown(session)
    change(session, ids[1], start="2026-12-16T15:00", title="Chant")
    expand_all_series(session, NOW + timedelta(days=30))
    [line, *_] = history(session)
    ok(session, "undo_change", change_id=line["id"])
    assert shown(session) == times and shown(session, "Chant") == []
    assert {k: v for k, v in state(session).items() if k != "plan_item"} == {
        k: v for k, v in before.items() if k != "plan_item"
    }
    assert len(session.scalars(select(RecurrenceSeriesRow)).all()) == 1


def test_a_goal_changes_from_its_period_under_way(session: Session) -> None:
    """Decision of the user, 23/12 (issue #41): the title, the length and the place change the
    period under way too; only the time held is for the periods to come. Asked again from it, the
    change still reaches them."""
    seed(session)
    goal: dict[str, Any] = {
        "title": "Maths",
        "kind": "study",
        "duration_minutes": 60,
        "splittable": False,
    }
    ok(session, "create_event", **goal, per="week")
    rows = select(ActivityRow).where(ActivityRow.series_id.is_not(None))
    ordered = rows.order_by(ActivityRow.earliest_start_at)
    under_way = str(session.scalars(ordered).first().id)  # type: ignore[union-attr]
    change(session, under_way, duration_minutes=90, start="2026-12-15T18:00")
    change(session, under_way, title="Analyse")
    found = list(session.scalars(ordered))
    assert {(r.title, r.duration_minutes) for r in found} == {("Analyse", 90)}
    assert str(found[0].id) == under_way
    assert [r.earliest_start_at.astimezone(TZ) for r in found[:3]] == [
        at(7, 0),
        at(14, 0),
        at(21, 0),
    ]


@pytest.mark.parametrize("scope", ["following", "series"])
def test_a_late_hour_given_once_begun_keeps_the_days(session: Session, scope: str) -> None:
    """The occurrence meant is that of the same day, not the one nearest in hours."""
    ids = add(session, "FREQ=DAILY;COUNT=4", start="2026-12-08T10:00")
    now = datetime(2026, 12, 8, 10, 30, tzinfo=TZ)
    change(session, ids[0], scope, start="2026-12-08T23:00", now=now)
    assert shown(session) == [at(8, 10), at(9, 23), at(10, 23), at(11, 23)]


def test_a_flexible_one_not_begun_in_its_window_changes_too(session: Session) -> None:
    """Its window is open, but its time is still to come."""
    window: dict[str, Any] = {
        "start": None,
        "window_start": "2026-12-08T08:00",
        "window_end": "2026-12-08T22:00",
    }
    ids = add(session, scheduling="flexible", **window)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=TZ)
    change(session, ids[0], start="2026-12-08T17:00", duration_minutes=90, now=now)
    assert [time_of(session, i) for i in ids[:2]] == [
        [[{"from": f"2026-12-{day}T17:00", "to": f"2026-12-{day}T18:30"}]] for day in ("08", "15")
    ]


def test_a_flexible_series_made_fixed_is_no_longer_held(session: Session) -> None:
    window: dict[str, Any] = {
        "start": None,
        "window_start": "2026-12-08T08:00",
        "window_end": "2026-12-08T22:00",
    }
    ids = add(session, scheduling="flexible", **window)
    change(session, ids[0], "series", start="2026-12-08T17:00")
    change(session, ids[0], "series", start="2026-12-08T10:00", scheduling="fixed")
    assert shown(session)[0] == at(8, 10)
    assert [time_of(session, i) for i in ids] == [[]] * 4


def test_the_last_one_still_to_come_changes(session: Session) -> None:
    """Put off alone, or kept at its time by a move to the past, after the end of the rule."""
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU;COUNT=2")
    ok(session, "update_event", activity_id=ids[1], start="2026-12-18T10:00")
    now = datetime(2026, 12, 16, 9, 0, tzinfo=TZ)
    change(session, ids[1], start="2026-12-18T12:00", now=now)
    assert shown(session) == [at(8, 14), at(18, 12)]


def test_the_last_one_kept_at_its_time_still_changes(session: Session) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU;COUNT=2")
    now = datetime(2026, 12, 15, 12, 0, tzinfo=TZ)
    change(session, ids[1], "series", start="2026-12-15T09:00", now=now)
    change(session, ids[1], start="2026-12-15T16:00", now=now)
    assert shown(session) == [at(8, 14), at(15, 16)]


def test_a_begun_one_takes_a_length_and_nothing_else_unasked(session: Session) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU;COUNT=2")
    now = datetime(2026, 12, 8, 14, 30, tzinfo=TZ)
    told = change(session, ids[0], start="2026-12-08T16:00", now=now)
    assert told["occurrences_updated"] == 1  # what follows, told from its own date
    assert datetime.fromisoformat(told["series"]["window_start"]) == at(15, 16)
    row = session.get_one(ActivityRow, uuid.UUID(ids[0]))
    assert not row.user_modified
    change(session, ids[0], duration_minutes=120, now=now)
    assert row.latest_end_at == at(8, 16)
    # Nothing left to move: said, even with something else to change.
    last = datetime(2026, 12, 15, 16, 30, tzinfo=TZ)
    late = {"scope": "following", "start": "2026-12-15T20:00", "title": "Chant"}
    assert "à venir" in refused(session, last, activity_id=ids[1], **late)


@pytest.mark.parametrize("cancelled", ["following", "series"])
def test_one_restored_of_a_cancelled_series_changes_alone(session: Session, cancelled: str) -> None:
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU")
    ok(session, "cancel_event", activity_id=ids[0], scope=cancelled)
    ok(session, "update_event", activity_id=ids[2], restore=True)
    change(session, ids[2], title="Chant")
    expand_all_series(session, NOW + timedelta(days=40))
    assert (shown(session), shown(session, "Chant")) == ([], [at(22, 14)])


def test_a_whole_flexible_series_changes_today_too(session: Session) -> None:
    window: dict[str, Any] = {"start": None, "window_start": "2026-12-08T08:00"}
    ids = add(session, scheduling="flexible", window_end="2026-12-08T22:00", **window)
    now = datetime(2026, 12, 8, 9, 0, tzinfo=TZ)
    for hour in (17, 18):  # asked twice: changed with its series, never apart
        change(session, ids[0], "series", start=f"2026-12-08T{hour}:00", now=now)
        assert [time_of(session, i) for i in ids[:2]] == [
            [[{"from": f"2026-12-{day}T{hour}:00", "to": f"2026-12-{day}T{hour + 1}:00"}]]
            for day in ("08", "15")
        ]
    # Made fixed, it is no longer held either.
    change(session, ids[0], start="2026-12-08T19:00", scheduling="fixed", now=now)
    assert time_of(session, ids[0]) == [] and shown(session)[0] == at(8, 19)


def test_a_length_already_over_is_for_the_following_ones(session: Session) -> None:
    ids = add(session, duration_minutes=120)
    now = datetime(2026, 12, 8, 15, 30, tzinfo=TZ)
    change(session, ids[0], duration_minutes=60, now=now)
    rows = [session.get_one(ActivityRow, uuid.UUID(i)) for i in ids]
    assert [r.duration_minutes for r in rows] == [120, 60, 60, 60]


def test_the_day_moved_is_that_of_the_one_chosen(session: Session) -> None:
    """Tuesday, under way, given Wednesday: as near to Thursday, it moves one day on. Told from
    the first one moved, not from one changed alone."""
    ids = add(session, "FREQ=WEEKLY;BYDAY=TU,TH;COUNT=4")
    ok(session, "update_event", activity_id=ids[1], start="2026-12-10T09:00")
    now = datetime(2026, 12, 8, 14, 30, tzinfo=TZ)
    told = change(session, ids[0], start="2026-12-09T15:00", now=now)
    assert shown(session) == [at(8, 14), at(10, 9), at(16, 15), at(18, 15)]
    assert datetime.fromisoformat(told["series"]["window_start"]) == at(16, 15)
