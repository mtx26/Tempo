"""Characterisation of the published plan through its habitual entry points (catalogue
``get_schedule`` / ``get_summary``, the iCal feed, ``replan``, the worker's iCal sync).

Safety net of the refonte towards architecture E (ARCHITECTURE.md §13): the assertions are
observable invariants (no overlap, journeys between two different places, nothing after a
deadline, pinned items kept, plan status), never an exact solver horizon nor an internal
identifier. Defects known today are written as the EXPECTED behaviour and marked
``xfail(strict=True)`` with the step that fixes them: a fix turns them into a failure to be
removed on purpose.
"""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from fastapi.testclient import TestClient
from icalendar import Calendar
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.db.models import (
    ActivityRow,
    AvailabilityRow,
    Base,
    FixedEventRow,
    NotificationRow,
    PhonePositionRow,
    PlaceRow,
    ProposalRow,
    StudyTaskRow,
)
from tempo.db.store import active_version, set_setting
from tempo.domain.models import EventStatus
from tempo.planning.proposals import decide
from tempo.planning.service import replan
from tempo.sync.ics_repository import get_or_create_source
from tempo.worker.jobs import ics_sync
from tests.integration.conftest import cache_profiles
from tests.integration.test_operations import ok
from tests.integration.test_planning_service import NOW, TZ, at, seed, study_rows
from tests.integration.test_worker import configure, ics
from tests.test_engine import FakeRouting, Timetable

pytestmark = pytest.mark.integration
API_TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
FEED_TOKEN = "Zp4Rk8Wn2Qx6Tb1Mv5Jc9Hd3Ls7Gf0YaEu"
WEEK = {"start": at(7, 0).isoformat(), "end": at(14, 0).isoformat()}


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


def local(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(TZ)


def schedule(
    session: Session, now: datetime = NOW, start: datetime | None = None, days: int = 7
) -> list[dict[str, Any]]:
    first = start or now.replace(hour=0, minute=0)
    items: list[dict[str, Any]] = ok(
        session,
        "get_schedule",
        now=now,
        start=first.isoformat(),
        end=(first + timedelta(days=days)).isoformat(),
    )["items"]
    return items


def shape(items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """What the user sees, without identifiers: kind, title or route, times, status."""
    rows: list[tuple[Any, ...]] = []
    for item in items:
        if item["type"] == "travel":
            rows.append(
                (
                    "travel",
                    item["origin"],
                    item["destination"],
                    local(item["start"]),
                    local(item["end"]),
                    item["status"],
                )
            )
        else:
            rows.append(
                (
                    item["type"],
                    item["title"],
                    local(item["start"]),
                    local(item["end"]),
                    item["locked"],
                )
                if "locked" in item
                else (item["type"], item["title"], local(item["start"]), local(item["end"]))
            )
    return sorted(rows, key=repr)


def assert_coherent(items: list[dict[str, Any]]) -> None:
    """Invariants of any published plan: nothing but a journey overlaps another item that
    takes the user's time; a journey links two DIFFERENT places."""
    busy = [i for i in items if i["type"] != "travel" and i.get("busy", True) is not False]
    busy = [i for i in busy if not i.get("all_day")]
    ordered = sorted(busy, key=lambda i: local(i["start"]))
    for first, second in pairwise(ordered):
        assert local(first["end"]) <= local(second["start"]), (first["title"], second["title"])
    for trip in (i for i in items if i["type"] == "travel"):
        assert trip["origin"] != trip["destination"]
        assert local(trip["end"]) > local(trip["start"])


def feed(database_url: str, now: datetime) -> list[Any]:
    app = create_app(
        Settings(
            api_token=SecretStr(API_TOKEN),
            database_url=SecretStr(database_url),
            calendar_token=SecretStr(FEED_TOKEN),
        )
    )
    app.state.clock = lambda: now
    with TestClient(app) as api:
        response = api.get(f"/calendar/{FEED_TOKEN}.ics")
    assert response.status_code == 200
    return list(Calendar.from_ical(response.content).walk("VEVENT"))


def bare_week(
    session: Session, *, class_at: tuple[int, int] = (10, 12), minutes: int | None = None
) -> None:
    """Home, campus, one class on Wednesday 9 December: the smallest plan with a journey."""
    session.add_all(
        [
            PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
            PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
        ]
    )
    session.flush()
    set_setting(
        session,
        "residence_alternation",
        {"residences": ["home"], "first_day": "2026-01-02", "switch_at": "12:00", "period_days": 7},
    )
    set_setting(session, "horizon_days", 4)
    for weekday in range(7):
        session.add(AvailabilityRow(weekday=weekday, start_minute=8 * 60, end_minute=20 * 60))
    session.add(
        FixedEventRow(
            source_id=get_or_create_source(session, "université").id,
            uid="class",
            start_at=at(9, class_at[0]),
            end_at=at(9, class_at[0]) + timedelta(minutes=minutes)
            if minutes
            else at(9, class_at[1]),
            summary="Analyse",
            location="Campus",
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.flush()


# --- a. the published plan, end to end, then an unchanged recalculation ----


def test_published_plan_is_readable_end_to_end(session: Session) -> None:
    """get_schedule / get_summary after a recalculation: classes, trainings, races, study that
    adds up to the effort, journeys between different places, nothing overlapping."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    items = schedule(session)
    assert {"class", "training", "race", "study", "travel"} <= {i["type"] for i in items}
    assert_coherent(items)
    study = [i for i in items if i["type"] == "study"]
    assert sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study) == 300
    deadline = at(11, 23, 59)
    assert all(local(i["end"]) <= deadline for i in study)  # nothing after the target date
    summary = ok(session, "get_summary")
    assert summary["plan_status"] == "complete" and summary["unplanned_minutes"] == 0
    assert summary["remaining_study_minutes"] == 300
    classes = [i for i in items if i["type"] == "class"]
    trips = [i for i in items if i["type"] == "travel" and i["destination"] == "campus"]
    for lesson in classes:  # a journey reaches every class before it starts
        assert any(local(t["end"]) <= local(lesson["start"]) for t in trips)


def test_unchanged_recalculation_republishes_the_same_plan_and_raises_nothing(
    session: Session,
) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    before = shape(schedule(session))
    summary = ok(session, "get_summary")
    notifications = {
        (n.id, n.dedupe_key, n.created_at, n.acknowledged_at, n.resolved_at)
        for n in session.scalars(select(NotificationRow))
    }
    proposals = {p.id for p in session.scalars(select(ProposalRow))}
    again = replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
    assert again.state == "active"
    assert shape(schedule(session, NOW + timedelta(minutes=5))) == before
    after = ok(session, "get_summary", now=NOW + timedelta(minutes=5))
    for key in ("plan_status", "issues", "unplanned_minutes", "questions", "pending_approval"):
        assert after[key] == summary[key], key
    assert {
        (n.id, n.dedupe_key, n.created_at, n.acknowledged_at, n.resolved_at)
        for n in session.scalars(select(NotificationRow))
    } == notifications  # nothing new, nothing reopened
    assert {p.id for p in session.scalars(select(ProposalRow))} == proposals


def test_unchanged_recalculation_keeps_the_calendar_feed(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    with sessions() as s:
        seed(s)
        replan(s, FakeRouting(), NOW, TZ, reason="first")
        s.commit()
    first = feed(database_url, NOW)
    with sessions() as s:
        replan(s, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
        s.commit()
    second = feed(database_url, NOW + timedelta(minutes=5))

    def content(events: list[Any]) -> list[tuple[str, Any, Any]]:
        return sorted((str(e["SUMMARY"]), e.decoded("DTSTART"), e.decoded("DTEND")) for e in events)

    assert first and content(first) == content(second)


@pytest.mark.parametrize("title", ["BUS", "Étude : maths"], ids=["journey", "study session"])
def test_calendar_uid_survives_an_unchanged_recalculation(
    sessions: sessionmaker[Session], database_url: str, title: str
) -> None:
    """The UID of a calendar event (iCal feed, Home Assistant) must not change when nothing
    changed, otherwise the phone shows every item deleted and recreated."""
    with sessions() as s:
        seed(s)
        replan(s, FakeRouting(), NOW, TZ, reason="first")
        s.commit()
    first = {str(e["UID"]): e for e in feed(database_url, NOW)}
    with sessions() as s:
        replan(s, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
        s.commit()
    second = {str(e["UID"]) for e in feed(database_url, NOW + timedelta(minutes=5))}
    kept = [uid for uid, e in first.items() if str(e["SUMMARY"]) == title]
    assert kept and set(kept) <= second, f"UID of « {title} » changed without any change"


def test_missed_study_sessions_stay_readable_after_a_recalculation(session: Session) -> None:
    """A past session that was not done stays in the schedule (as missed), also once the next
    recalculation has published a new version."""
    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="first")
    session_start = min(b.start_at for b in study_rows(session, first))
    later = session_start + timedelta(hours=3)
    replan(session, FakeRouting(), later, TZ, reason="later")
    items = schedule(session, later, start=NOW.replace(hour=0), days=3)
    past = [i for i in items if i["type"] == "study" and local(i["end"]) <= later]
    assert past, "the session that was missed disappeared from the schedule"


def test_switching_planner_reopens_nothing_and_keeps_identifiers(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 6d: a plan published by the former planner, recalculated by the new one, raises
    the same points (no notification new or reopened) and keeps the identifiers of the items
    it leaves unchanged."""
    from tempo.planning import engine, service

    seed(session)
    session.add(  # a class in a room no place resolves: a point raised to keep
        FixedEventRow(
            source_id=get_or_create_source(session, "université").id,
            uid="room",
            start_at=at(10, 14),
            end_at=at(10, 15),
            summary="Labo",
            location="Salle polyvalente B",
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.flush()
    monkeypatch.setattr(service, "plan", engine.run_planning)
    replan(session, FakeRouting(), NOW, TZ, reason="former")
    before = {shape([i])[0]: i["id"] for i in schedule(session)}
    notifications = {
        (n.id, n.dedupe_key, n.created_at, n.acknowledged_at, n.resolved_at)
        for n in session.scalars(select(NotificationRow))
    }
    assert notifications
    monkeypatch.undo()
    later = NOW + timedelta(minutes=5)
    assert replan(session, FakeRouting(), later, TZ, reason="new").state == "active"
    after = {shape([i])[0]: i["id"] for i in schedule(session, later)}
    assert {k: after[k] for k in before.keys() & after.keys()} == {
        k: before[k] for k in before.keys() & after.keys()
    }
    assert len(before.keys() & after.keys()) > len(before) // 2
    assert {
        (n.id, n.dedupe_key, n.created_at, n.acknowledged_at, n.resolved_at)
        for n in session.scalars(select(NotificationRow))
    } == notifications


def test_pace_alert_is_not_reopened_by_every_recalculation(session: Session) -> None:
    seed(session)
    ok(
        session,
        "create_task",
        title="Mémoire",
        estimated_minutes=6000,
        splittable=True,
        target_date="2026-12-27",
    )
    for day in range(14, 28):  # a full timetable after the horizon
        session.add(
            FixedEventRow(
                source_id=get_or_create_source(session, "université").id,
                uid=f"busy-{day}",
                start_at=at(day, 8),
                end_at=at(day, 20),
                summary="Stage",
                status=EventStatus.CONFIRMED,
                first_seen_at=NOW,
                updated_at=NOW,
            )
        )
    session.flush()
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    alerts = [
        n for n in session.scalars(select(NotificationRow)) if n.dedupe_key.startswith("pace:")
    ]
    assert alerts, "scenario must raise a pace alert"
    for alert in alerts:
        alert.acknowledged_at = NOW  # the user has read it
    session.flush()
    replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
    for alert in alerts:
        session.refresh(alert)
        assert alert.resolved_at is None and alert.acknowledged_at == NOW


# --- b. daylight-saving days ----


@pytest.mark.parametrize(
    ("day", "label"),
    [(date(2026, 10, 25), "end of summer time"), (date(2027, 3, 28), "start of summer time")],
)
def test_class_and_sessions_keep_their_local_time_on_a_clock_change_day(
    sessions: sessionmaker[Session], day: date, label: str
) -> None:
    """Brussels clocks change at 02:00/03:00: a class imported from iCal at 10:00 local, a
    training wished at 14:00 local and the study sessions stay at the right local time, and
    the day's items do not overlap (``label`` names the change)."""
    configure(sessions)
    before = datetime(day.year, day.month, day.day, tzinfo=TZ) - timedelta(days=1)
    now = before + timedelta(hours=6)
    stamp = f"{day:%Y%m%d}"
    feed_ics = ics(("dst@u", f"{stamp}T100000", f"{stamp}T120000", "Auditoire A.1"))
    with sessions() as s:
        s.add(
            ActivityRow(
                kind="training",
                title="Fractionné",
                duration_minutes=60,
                earliest_start_at=datetime(day.year, day.month, day.day, tzinfo=TZ),
                latest_end_at=datetime(day.year, day.month, day.day, 23, 59, tzinfo=TZ),
                preferred_start_at=datetime(day.year, day.month, day.day, 14, tzinfo=TZ),
            )
        )
        s.add(
            StudyTaskRow(subject="maths", effort_minutes=300, target_date=day + timedelta(days=3))
        )
        for weekday in range(7):
            s.add(AvailabilityRow(weekday=weekday, start_minute=8 * 60, end_minute=20 * 60))
        s.commit()
    assert ics_sync(sessions, feed_ics, now, TZ)["added"] == 1
    with sessions() as s:
        replan(s, FakeRouting(), now, TZ, reason=label)
        s.commit()
        items = schedule(s, now, start=before, days=5)
    lesson = next(i for i in items if i["type"] == "class")
    assert (local(lesson["start"]).hour, local(lesson["start"]).minute) == (10, 0), label
    assert (local(lesson["end"]).hour, local(lesson["end"]).minute) == (12, 0), label
    assert local(lesson["start"]).date() == day
    training = next(i for i in items if i["type"] == "training")
    assert local(training["start"]).hour == 14 and local(training["start"]).date() == day
    study = [i for i in items if i["type"] == "study"]
    assert sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study) == 300
    assert all(
        local(i["start"]).hour >= 8
        and local(i["end"]) <= local(i["start"]).replace(hour=20, minute=0)
        for i in study
    )
    assert_coherent(items)


def test_recurring_event_keeps_its_wall_clock_time_across_the_clock_change(
    session: Session,
) -> None:
    seed(session)
    made = ok(
        session,
        "create_event",
        title="Chorale",
        scheduling="fixed",
        start="2026-10-18T19:00",
        duration_minutes=60,
        remote=True,
        rrule="FREQ=WEEKLY;BYDAY=SU;COUNT=4",
        now=datetime(2026, 10, 12, 8, tzinfo=TZ),
    )
    assert made["occurrences_created"] == 4
    starts = sorted(
        r.earliest_start_at
        for r in session.scalars(select(ActivityRow).where(ActivityRow.title == "Chorale"))
    )
    assert [s.astimezone(TZ).strftime("%d/%m %H:%M") for s in starts] == [
        "18/10 19:00",
        "25/10 19:00",
        "01/11 19:00",
        "08/11 19:00",
    ]
    assert starts[0].astimezone(UTC).hour == 17 and starts[1].astimezone(UTC).hour == 18


# --- g. MOTIS outage during a recalculation ----


def test_routing_outage_keeps_the_previous_journeys_marked_then_refreshes(
    session: Session,
) -> None:
    """Step 6: the journeys kept are those of the stored timetable (travel profiles), marked
    ``unconfirmed``, no longer the published itineraries marked ``stale``."""
    seed(session)
    cache_profiles(session, FakeRouting(), NOW, TZ)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    routed = [i for i in schedule(session) if i["type"] == "travel"]
    assert routed and {i["status"] for i in routed} == {"routed"}
    later = NOW + timedelta(minutes=1)
    down = replan(session, FakeRouting(fail=True), later, TZ, reason="outage")
    assert down.state == "active"
    kept = [i for i in schedule(session, later) if i["type"] == "travel"]
    assert {i["status"] for i in kept} == {"unconfirmed"}  # the itinerary kept, marked
    assert sorted((i["origin"], i["destination"], i["start"]) for i in kept) == sorted(
        (i["origin"], i["destination"], i["start"]) for i in routed
    )
    summary = ok(session, "get_summary", now=later)
    assert summary["plan_status"] == "partial" and summary["unconfirmed_journeys"] > 0
    assert any(n.kind == "routing_outage" for n in session.scalars(select(NotificationRow)))
    study = [i for i in schedule(session, later) if i["type"] == "study"]
    assert sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study) == 300
    back = replan(session, FakeRouting(), NOW + timedelta(minutes=20), TZ, reason="refresh")
    assert back.state == "active"
    refreshed = [i for i in schedule(session, NOW + timedelta(minutes=20)) if i["type"] == "travel"]
    assert {i["status"] for i in refreshed} == {"routed"}
    assert ok(session, "get_summary", now=NOW + timedelta(minutes=20))["plan_status"] == "complete"
    assert active_version(session) == back


# --- h. a fresh GPS position starts the immediate journey ----


def _phone(
    session: Session, *, lat: float, lon: float, observed: datetime, accuracy: float = 15
) -> None:
    set_setting(session, "tracker_entity_id", "device_tracker.phone")
    session.add(
        PhonePositionRow(
            entity_id="device_tracker.phone",
            latitude=lat,
            longitude=lon,
            accuracy_m=accuracy,
            observed_at=observed,
            received_at=observed,
        )
    )
    session.flush()


@pytest.mark.parametrize(
    ("where", "age_minutes", "origin"),
    [
        ((50.70, 4.60), 1, "gps"),  # fresh and away from the planned origin: leaves from there
        ((50.70, 4.60), 30, "home"),  # too old: the planned origin
        ((50.668, 4.612), 1, "home"),  # at the planned origin: nothing changes
    ],
)
def test_immediate_journey_leaves_from_the_real_position_only_when_fresh(
    session: Session, where: tuple[float, float], age_minutes: int, origin: str
) -> None:
    bare_week(session)
    now = at(9, 8, 30)  # the class starts at 10:00: inside the 2 h look-ahead
    _phone(session, lat=where[0], lon=where[1], observed=now - timedelta(minutes=age_minutes))
    replan(session, FakeRouting(), now, TZ, reason="gps")
    trips = [
        i
        for i in schedule(session, now, start=at(9, 0), days=1)
        if i["type"] == "travel" and i["destination"] == "campus"
    ]
    assert len(trips) == 1 and trips[0]["origin"] == origin
    assert local(trips[0]["start"]) >= now and local(trips[0]["end"]) <= at(9, 10)


# --- i. class tolerance ----


@pytest.mark.parametrize(
    ("class_hours", "tolerance", "trains", "arrival_end"),
    [
        # Only one useful train: using the tolerance avoids a two-hour wait (8 min late).
        ((10, 12), 10, [(7, 5), (9, 28), (12, 30)], (10, 8)),
        # A train at 8:50 reaches the class on time: the tolerance is not used.
        ((10, 12), 10, [(8, 50), (9, 28), (12, 30)], (10, 0)),
        # No tolerance configured: the official start is kept.
        ((10, 12), 0, [(7, 5), (9, 28), (12, 30)], (9, 35)),
    ],
)
def test_class_tolerance_is_used_only_to_save_real_time(
    session: Session,
    class_hours: tuple[int, int],
    tolerance: int,
    trains: list[tuple[int, int]],
    arrival_end: tuple[int, int],
) -> None:
    bare_week(session, class_at=class_hours)
    set_setting(session, "class_tolerance_minutes", tolerance)
    timetable = Timetable([at(9, h, m) for h, m in trains])
    replan(session, timetable, NOW, TZ, reason="tolerance")
    (trip,) = [
        i
        for i in schedule(session, start=at(9, 0), days=1)
        if i["type"] == "travel" and i["destination"] == "campus"
    ]
    end = local(trip["end"])
    assert end <= at(9, class_hours[0]) + timedelta(minutes=tolerance)  # never beyond it
    if tolerance:
        assert (end.hour, end.minute) == arrival_end
    else:
        assert end <= at(9, class_hours[0])


def test_a_class_shorter_than_twice_the_tolerance_is_reached_on_time(session: Session) -> None:
    """Current rule (engine: the tolerance needs a class longer than twice its value; the
    validator would accept it): a 15 min class gets no tolerance even with one useful train."""
    bare_week(session, minutes=15)
    set_setting(session, "class_tolerance_minutes", 10)
    timetable = Timetable([at(9, 7, 5), at(9, 9, 28), at(9, 12, 30)])
    replan(session, timetable, NOW, TZ, reason="short class")
    (trip,) = [
        i
        for i in schedule(session, start=at(9, 0), days=1)
        if i["type"] == "travel" and i["destination"] == "campus"
    ]
    assert local(trip["end"]) <= at(9, 10)


# --- j. a direct journey between two located activities ----


def test_journey_between_two_located_activities_is_direct(session: Session) -> None:
    seed(session)
    for name in ("Répétition", "Match"):
        ok(
            session,
            "create_event",
            title=name,
            scheduling="fixed",
            start="2026-12-08T14:00" if name == "Répétition" else "2026-12-08T17:00",
            duration_minutes=60,
            place_id="campus" if name == "Répétition" else "club",
        )
    replan(session, FakeRouting(), NOW, TZ, reason="direct")
    items = schedule(session, start=at(8, 0), days=1)
    assert_coherent(items)
    trips = [i for i in items if i["type"] == "travel"]
    direct = [
        t
        for t in trips
        if (t["origin"], t["destination"]) == ("campus", "club")
        and at(8, 15) <= local(t["start"])
        and local(t["end"]) <= at(8, 17)
    ]
    assert direct, [(t["origin"], t["destination"], t["start"]) for t in trips]
    between = [t for t in trips if local(t["start"]) >= at(8, 15) and local(t["end"]) <= at(8, 17)]
    assert all(t["destination"] != "home" and t["origin"] != "home" for t in between)


# --- f. a block displaced the same day: proposal, held slot, observable plan after approval ----


def _displaced_block(session: Session) -> tuple[ProposalRow, datetime]:
    seed(session)
    today = NOW + timedelta(days=1)  # Tuesday 8 December, 06:00
    first = replan(session, FakeRouting(), today, TZ, reason="first")
    block = min(study_rows(session, first), key=lambda b: b.start_at)
    assert block.start_at.astimezone(TZ).date() == today.date()
    session.add(  # a new class lands on today's session
        FixedEventRow(
            source_id=get_or_create_source(session, "université").id,
            uid="late-class",
            start_at=block.start_at,
            end_at=block.end_at,
            summary="Séminaire",
            location="Auditoire A.1",
            status=EventStatus.CONFIRMED,
            first_seen_at=today,
            updated_at=today,
        )
    )
    session.flush()
    later = today + timedelta(minutes=5)
    replan(session, FakeRouting(), later, TZ, reason="class added")
    proposal = session.scalars(select(ProposalRow).where(ProposalRow.kind == "move_block")).one()
    return proposal, later


def test_displaced_session_is_proposed_its_slot_is_held_and_applied_on_approval(
    session: Session,
) -> None:
    proposal, now = _displaced_block(session)
    target = datetime.fromisoformat(proposal.details["to_start"])
    target_end = datetime.fromisoformat(proposal.details["to_end"])
    minutes = proposal.details["minutes"]
    study = [i for i in schedule(session, now, start=at(8, 0), days=6) if i["type"] == "study"]
    total = sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study)
    # While the user decides: the displaced session is not in the plan, its alternative slot
    # is reserved (no other session takes it), the effort is held, not lost.
    assert all(not (local(i["start"]) < target_end and target < local(i["end"])) for i in study)
    assert total == 300 - minutes
    assert ok(session, "get_summary", now=now)["plan_status"] == "pending_approval"
    replan(session, FakeRouting(), now + timedelta(minutes=1), TZ, reason="meanwhile")
    meanwhile = [
        i
        for i in schedule(session, now + timedelta(minutes=1), start=at(8, 0), days=6)
        if i["type"] == "study"
    ]
    assert all(not (local(i["start"]) < target_end and target < local(i["end"])) for i in meanwhile)
    decided = decide(session, proposal.id, True, actor="test", now=now)
    assert decided["status"] == "approved"
    for moment in (now, now + timedelta(minutes=10)):  # right after, and once recalculated
        study = [
            i for i in schedule(session, moment, start=at(8, 0), days=6) if i["type"] == "study"
        ]
        assert any(local(i["start"]) == target and local(i["end"]) == target_end for i in study)
        assert (
            sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study) == 300
        )
        assert_coherent(schedule(session, moment, start=at(8, 0), days=6))
        replan(session, FakeRouting(), now + timedelta(minutes=10), TZ, reason="after approval")


def test_refused_displacement_does_not_place_the_session_again_today(session: Session) -> None:
    proposal, now = _displaced_block(session)
    decide(session, proposal.id, False, actor="test", now=now)
    replan(session, FakeRouting(), now + timedelta(minutes=1), TZ, reason="refused")
    study = [
        i
        for i in schedule(session, now + timedelta(minutes=1), start=at(8, 0), days=6)
        if i["type"] == "study"
    ]
    assert all(local(i["start"]).date() != at(8, 0).date() for i in study)  # from tomorrow
    assert sum((local(i["end"]) - local(i["start"])).total_seconds() // 60 for i in study) == 300


def test_set_lock_accepts_the_activity_identifier_returned_by_the_schedule(
    session: Session,
) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    training = next(i for i in schedule(session) if i["type"] == "training")
    locked = ok(session, "set_lock", target_id=training["id"], locked=True)  # "activity:<id>"
    assert locked["activity"]["locked"] is True


def test_set_lock_accepts_a_study_session_identifier_with_or_without_its_prefix(
    session: Session,
) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    block = next(b for b in study_rows(session) if b.end_at > NOW)
    assert ok(session, "set_lock", target_id=str(block.id), locked=True)["locked"] is True
    assert ok(session, "set_lock", target_id=f"block:{block.id}", locked=False)["locked"] is False


def test_locked_training_under_a_new_class_is_kept_until_the_user_agrees_to_unlock_it(
    session: Session,
) -> None:
    """A lock is protected: the class does not move it, a proposal asks, the answer frees it
    and the next plan no longer overlaps."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    training = next(i for i in schedule(session) if i["type"] == "training")
    ok(session, "set_lock", target_id=training["activity_id"], locked=True)
    session.add(
        FixedEventRow(
            source_id=get_or_create_source(session, "université").id,
            uid="clash",
            start_at=local(training["start"]) - timedelta(minutes=15),
            end_at=local(training["end"]) + timedelta(minutes=15),
            summary="TP",
            location="Auditoire A.1",
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.flush()
    replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="clash")
    kept = next(i for i in schedule(session) if i["type"] == "training")
    assert kept["locked"] is True and kept["start"] == training["start"]  # nothing moved it
    (proposal,) = session.scalars(select(ProposalRow).where(ProposalRow.status == "pending"))
    assert proposal.kind == "unlock_activity"
    listed = ok(session, "list_proposals")["proposals"]
    assert [p["kind"] for p in listed] == ["unlock_activity"]
    decide(session, proposal.id, True, actor="test", now=NOW)
    replan(session, FakeRouting(), NOW + timedelta(minutes=10), TZ, reason="unlocked")
    freed = next(i for i in schedule(session) if i["type"] == "training")
    assert freed["locked"] is False
    assert_coherent(schedule(session))
    assert ok(session, "list_proposals")["proposals"] == []


# --- activities without a deadline at the lowest priority ----


def _outing(session: Session, priority: int) -> str:
    seed(session)
    ok(session, "update_settings", activity_hours={"start": "18:00", "end": "21:00"})
    created = ok(
        session,
        "create_event",
        title="Sortie",
        scheduling="flexible",
        duration_minutes=30,
        window_start="2026-12-09T08:00",
        window_end="2026-12-09T09:00",
        remote=True,
        priority=priority,
    )["activity"]
    replan(session, FakeRouting(), NOW, TZ, reason="outing")
    return str(created["id"])


def test_a_normal_priority_outing_possible_only_outside_activity_hours_is_placed(
    session: Session,
) -> None:
    """Activity hours are a preference, not a wall: the outing is placed outside them."""
    _outing(session, priority=2)
    placed = [i for i in schedule(session) if i["title"] == "Sortie"]
    assert len(placed) == 1
    assert at(9, 8) <= local(placed[0]["start"]) and local(placed[0]["end"]) <= at(9, 9)


def test_a_lowest_priority_outing_possible_only_outside_activity_hours_is_placed(
    session: Session,
) -> None:
    _outing(session, priority=1)
    placed = [i for i in schedule(session) if i["title"] == "Sortie"]
    assert len(placed) == 1, "the outing was dropped instead of placed outside the hours"


# --- k. no itinerary reaches the class in time ----


@pytest.mark.parametrize(
    "departures",
    [[(10, 30)], []],
    ids=["only after the class starts", "no service at all"],
)
def test_no_itinerary_in_time_is_published_impossible_and_the_plan_partial(
    session: Session, departures: list[tuple[int, int]]
) -> None:
    """Current observable outcome when routing answers but nothing arrives before the class:
    the journey is published ``impossible`` (no legs, no invented itinerary) and the plan is
    ``partial`` with the connection named in its issues. Not an outage: nothing is ``stale``."""
    bare_week(session)
    version = replan(
        session, Timetable([at(9, h, m) for h, m in departures]), NOW, TZ, reason="late"
    )
    assert version.state == "active"
    (trip,) = [i for i in schedule(session) if i["type"] == "travel"]
    assert (trip["origin"], trip["destination"], trip["status"]) == ("home", "campus", "impossible")
    assert trip["legs"] == [] and trip["departure"] is None and trip["arrival"] is None
    assert local(trip["end"]) > at(9, 10)  # the gap before the class is blocked, not dropped
    summary = ok(session, "get_summary")
    assert summary["plan_status"] == "partial"
    assert any(i.startswith("impossible connection Kot -> Campus") for i in summary["issues"])
    assert summary["unconfirmed_journeys"] == 1
