"""Input bounds of the catalogue (ARCHITECTURE.md §4), on a REAL PostgreSQL: dated periods,
flexible windows, durations, residence alternation, text lengths and notes."""

from datetime import date, timedelta
from typing import Any

import pytest
from sqlalchemy.orm import Session

from tempo.ai.apply import activity_values, apply_result
from tempo.ai.text_parser import ParsedActivity, ParseResult
from tempo.assistant.catalog import run_operation
from tempo.const import CALENDAR_FUTURE, MAX_NOTES_CHARS
from tempo.db.models import ActivityRow
from tests.integration.test_operations import ctx, err, ok
from tests.integration.test_planning_service import NOW, TZ, seed

pytestmark = pytest.mark.integration

INVALID = "arguments invalides"


def test_dated_periods_and_durations_have_no_upper_bound(session: Session) -> None:
    """Decision 11: the known calendar (``CALENDAR_FUTURE``) is a synchronisation window, not a
    bound of what the user states; only an end before the start is refused."""
    seed(session)
    beyond = CALENDAR_FUTURE + timedelta(days=60)
    assert "dernier jour invalide" in err(
        session,
        "create_event",
        title="Stage",
        scheduling="fixed",
        all_day=True,
        start="2026-12-10",
        all_day_last_day="2026-12-09",
    )
    ok(
        session,
        "create_event",
        title="Stage",
        scheduling="fixed",
        all_day=True,
        start="2026-12-10",
        all_day_last_day="2027-04-10",
    )
    longest = beyond // timedelta(minutes=1)
    fixed: dict[str, Any] = {"title": "Voyage", "scheduling": "fixed", "start": "2026-12-10T08:00"}
    activity_id = ok(session, "create_event", **fixed, duration_minutes=longest)["activity"]["id"]
    ok(session, "update_event", activity_id=activity_id, duration_minutes=longest + 1)
    period: dict[str, Any] = {"start": "2026-12-08T00:00", "end": "2027-06-08T00:00"}
    ok(session, "set_planned_location", place_id="club", **period)
    assert "période invalide" in err(
        session, "set_planned_location", place_id="club", start=period["end"], end=period["start"]
    )
    access = {"place_id": "home", "access_place_id": "club", "access_minutes": 10, **period}
    ok(session, "set_temporary_access", **access)
    away = {"from": "2026-12-14", "to": "2027-02-14"}
    ok(session, "set_condition", wanted=False, strict=True, ranges=[away])


def test_dated_trip_conditions_have_no_maximum_length(session: Session) -> None:
    seed(session)
    criteria = {"line": "12"}
    year = [{"from": "2026-12-08T00:00", "to": "2027-12-08T00:00"}]
    ok(session, "set_condition", wanted=True, trips=True, criteria=criteria, ranges=year)
    backwards = [{"from": "2026-12-08T00:00", "to": "2026-12-07T05:00"}]
    assert "la période finit avant de commencer" in err(
        session, "set_condition", wanted=True, trips=True, criteria=criteria, ranges=backwards
    )


def test_reported_and_confirmed_minutes_have_no_daily_bound(session: Session) -> None:
    """A day is not a bound of work or of a session: confirm, report and log_work accept more
    than 24 h; the record itself refuses what is impossible (a correction below zero)."""
    seed(session)
    task = ok(
        session,
        "create_event",
        kind="study",
        title="Mémoire",
        duration_minutes=6000,
        splittable=True,
    )
    ok(session, "log_work", activity_id=task["activity"]["id"], minutes=30 * 60)
    assert "correction impossible" in err(
        session, "log_work", activity_id=task["activity"]["id"], minutes=-31 * 60
    )
    raid = ok(
        session,
        "create_event",
        now=NOW - timedelta(days=3),
        title="Raid",
        scheduling="fixed",
        start="2026-12-05T08:00",
        duration_minutes=60,
    )
    report = ok(
        session,
        "report_activity",
        activity_id=raid["activity"]["id"],
        outcome="partial",
        actual_minutes=25 * 60,
    )
    assert report["activity"]["status"] == "partial"
    week = ActivityRow(
        kind="training",
        title="Stage",
        scheduling="flexible",
        status="to_confirm",
        earliest_start_at=NOW,
        latest_end_at=NOW + timedelta(days=7),
        source="coach",
    )
    session.add(week)
    session.flush()
    confirmed = ok(session, "confirm_activity", activity_id=str(week.id), duration_minutes=26 * 60)
    assert confirmed["activity"]["duration_minutes"] == 26 * 60


def test_residence_alternation_has_no_artificial_cap(session: Session) -> None:
    seed(session)
    for place_id, latitude in (("a", 50.1), ("b", 50.2)):
        ok(
            session,
            "upsert_place",
            place_id=place_id,
            name=place_id,
            latitude=latitude,
            longitude=5,
        )
    five = ["home", "campus", "club", "a", "b"]
    stated = ok(session, "set_residence_alternation", residences=five, from_date="2026-12-11")
    assert stated["residence_alternation"]["residences"] == five
    monthly = ok(
        session,
        "set_residence_alternation",
        residences=["home", "club"],
        from_date="2026-12-11",
        period_days=29,
    )
    assert monthly["residence_alternation"]["period_days"] == 29
    assert len(ok(session, "get_residence_schedule", periods=13)["periods"]) == 13


def test_texts_are_bounded_by_their_columns(session: Session) -> None:
    seed(session)
    event: dict[str, Any] = {
        "scheduling": "fixed",
        "start": "2026-12-10T08:00",
        "duration_minutes": 60,
    }
    assert INVALID in err(session, "create_event", title="x" * 301, **event)
    created = ok(session, "create_event", title="x" * 300, **event)
    activity_id = created["activity"]["id"]
    assert INVALID in err(session, "update_event", activity_id=activity_id, title="x" * 301)
    ok(session, "update_event", activity_id=activity_id, title="y" * 300)
    # Study is an activity: its title is bounded by the same column.
    assert INVALID in err(session, "create_event", kind="study", title="x" * 301, splittable=True)
    task = ok(session, "create_event", kind="study", title="x" * 300, splittable=True)["activity"]
    assert INVALID in err(session, "update_event", activity_id=task["id"], title="x" * 301)
    ok(session, "update_event", activity_id=task["id"], title="y" * 300)
    place: dict[str, Any] = {"latitude": 50.6, "longitude": 4.5}
    too_long = run_operation(ctx(session), "upsert_place", {"place_id": "p", "name": "x" * 201})
    assert INVALID in too_long["error"]
    ok(session, "upsert_place", place_id="p", name="x" * 200, motis_stop_id="s" * 300, **place)
    assert INVALID in err(session, "upsert_place", place_id="p", motis_stop_id="s" * 301)
    reminder: dict[str, Any] = {"at": "2026-12-10T08:00"}
    assert INVALID in err(session, "create_reminder", message="x" * 301, **reminder)
    ok(session, "create_reminder", message="x" * 300, **reminder)


def test_notes_have_one_bound_refused_in_the_conversation_and_cut_when_imported(
    session: Session,
) -> None:
    assert MAX_NOTES_CHARS == 10_000
    seed(session)
    event: dict[str, Any] = {
        "title": "Rendez-vous",
        "scheduling": "fixed",
        "start": "2026-12-10T08:00",
        "duration_minutes": 60,
    }
    assert INVALID in err(session, "create_event", **event, notes="n" * (MAX_NOTES_CHARS + 1))
    activity_id = ok(session, "create_event", **event, notes="n" * MAX_NOTES_CHARS)["activity"][
        "id"
    ]
    assert INVALID in err(
        session, "update_event", activity_id=activity_id, notes="n" * (MAX_NOTES_CHARS + 1)
    )
    ok(session, "update_event", activity_id=activity_id, notes="m" * MAX_NOTES_CHARS)
    assert INVALID in err(
        session,
        "create_event",
        kind="study",
        title="Analyse",
        splittable=True,
        notes="n" * (MAX_NOTES_CHARS + 1),
    )
    task = ok(
        session,
        "create_event",
        kind="study",
        title="Analyse",
        splittable=True,
        notes="n" * MAX_NOTES_CHARS,
    )["activity"]
    assert INVALID in err(
        session, "update_event", activity_id=task["id"], notes="n" * (MAX_NOTES_CHARS + 1)
    )
    ok(session, "update_event", activity_id=task["id"], notes="m" * MAX_NOTES_CHARS)
    item = ParsedActivity(
        "training", "t" * 400, date(2026, 12, 10), None, 60, None, "n" * (MAX_NOTES_CHARS * 2)
    )
    values, reason = activity_values(item, TZ, date(2026, 12, 7), set())
    assert reason is None and values is not None
    assert (len(values["title"]), len(values["notes"])) == (300, MAX_NOTES_CHARS)


def test_lists_periods_and_imports_have_no_artificial_cap(session: Session) -> None:
    """Decision 10: only the model's technical limits remain (budget, result cut, history,
    column lengths); lists, the schedule period and the items of an e-mail are not capped."""
    seed(session)
    ok(session, "update_settings", departure_reminder_minutes=[90, 60, 45, 30, 15, 5])
    aliases = [f"salle {index}" for index in range(60)]
    ok(session, "upsert_place", place_id="club", aliases=aliases)
    ok(session, "get_schedule", start="2026-12-07T00:00", end="2027-06-07T00:00")
    trainings = [
        ParsedActivity("training", f"Footing {index}", date(2026, 12, 8), None, 30, None, "")
        for index in range(25)
    ]
    applied = apply_result(
        session,
        ParseResult(activities=trainings),
        tz=TZ,
        today=date(2026, 12, 7),
        source="email",
        source_ref="many",
    )
    assert len(applied.created) == 25 and not applied.rejected
