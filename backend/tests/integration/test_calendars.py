"""Calendars of Home Assistant pushed by its integration (issue #25, ``PUT /v1/calendars``): the
user ticks them once in HA; a course calendar gives classes, another one fixed commitments that
take time. The reconciliation is the iCal one (``sync.ics_repository``), by calendar."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.api.calendars import CalendarIn
from tempo.assistant.catalog import OpContext, run_operation
from tempo.config import Settings
from tempo.const import ICS_URL_SETTING
from tempo.db.models import ICAL, ActivityRow, NotificationRow, PlaceRow, occurrence_ref
from tempo.db.store import get_setting, replan_request, set_setting
from tempo.planning.views import class_changes
from tempo.sync.ics import from_events
from tempo.worker.jobs import ics_sync
from tests.integration.conftest import reset, residences
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
COURSES, WORK = "calendar.horaire", "calendar.travail"
TZ = ZoneInfo("Europe/Brussels")


@pytest.fixture
def api(database_url: str, engine: Engine) -> Iterator[TestClient]:
    with Session(engine) as s:
        s.add(PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612))
        s.flush()
        residences(s, "home")
        s.commit()
    with TestClient(create_app(Settings(api_token=TOKEN, database_url=database_url))) as client:
        yield client
    reset(engine)


def event(uid: str | None, hours: int, *, minutes: int = 90, **more: Any) -> dict[str, Any]:
    start = NOW + timedelta(hours=hours)
    return {
        "uid": uid,
        "recurrence_id": None,
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        "summary": f"Événement {uid}",
        "location": None,
        **more,
    }


def calendar(entity_id: str, role: str, *events: dict[str, Any], available: bool = True) -> Any:
    name = entity_id.split(".", 1)[1].capitalize()
    return {"entity_id": entity_id, "name": name, "role": role, "available": available,
            "events": list(events)}  # fmt: skip


def push(api: TestClient, *calendars: dict[str, Any]) -> dict[str, Any]:
    body = {
        "read_from": (NOW - timedelta(days=1)).isoformat(),
        "read_to": (NOW + timedelta(days=67)).isoformat(),
        "calendars": list(calendars),
    }
    response = api.put("/v1/calendars", headers=AUTH, json=body)
    assert response.status_code == 200, response.text
    told: dict[str, Any] = response.json()
    return told


def stored(engine: Engine) -> dict[str, tuple[str, str, str]]:
    """Every occurrence of a pushed calendar: its identity -> category, scheduling, state."""
    with Session(engine) as session:
        rows = session.scalars(select(ActivityRow).where(ActivityRow.source == ICAL))
        return {r.source_ref or "": (r.kind, r.scheduling, r.status) for r in rows}


def test_a_course_calendar_gives_classes_another_one_fixed_commitments(
    api: TestClient, engine: Engine
) -> None:
    """Each event takes its calendar's category; an all-day one is shown, never time taken; one
    without UID or of no duration is not kept (as in the iCal import)."""
    all_day = {**event("jour", 30), "start": f"{(NOW + timedelta(days=2)).date()}",
               "end": f"{(NOW + timedelta(days=3)).date()}"}  # fmt: skip
    told = push(
        api,
        calendar(COURSES, "class", event("math", 20), all_day, event("marque", 26, minutes=0)),
        calendar(WORK, "busy", event("garde", 22), event(None, 24)),
    )
    assert stored(engine) == {
        occurrence_ref(COURSES, "math", None): ("class", "fixed", "active"),
        occurrence_ref(COURSES, "jour", None): ("personal", "fixed", "active"),
        occurrence_ref(WORK, "garde", None): ("personal", "fixed", "active"),
    }
    assert told[COURSES]["added"] == 2 and told[WORK]["added"] == 1, told
    with Session(engine) as session:
        assert replan_request(session) is not None  # the planner takes them into account
        day = session.scalars(select(ActivityRow).where(ActivityRow.all_day)).one()
        assert day.title == "Événement jour" and not day.blocks_time()


def test_a_calendar_follows_its_events_and_keeps_them_when_unavailable(
    api: TestClient, engine: Engine
) -> None:
    """A moved event is changed in place, a vanished one cancelled; an unavailable calendar, or
    an empty one while it had events (a truncated read), removes nothing."""
    push(api, calendar(WORK, "busy", event("a", 20), event("b", 30)))
    told = push(api, calendar(WORK, "busy", event("a", 21)))
    assert told[WORK] | {"status": None} == {
        "status": None, "added": 0, "removed": 1, "changed": 1, "restored": 0
    }  # fmt: skip
    assert stored(engine)[occurrence_ref(WORK, "b", None)][2] == "cancelled"
    assert push(api, calendar(WORK, "busy", available=False)) == {WORK: None}
    assert push(api, calendar(WORK, "busy"))[WORK]["status"] == "suspect"
    assert stored(engine)[occurrence_ref(WORK, "a", None)][2] == "active"
    with Session(engine) as session:  # each change told to the user, as for the iCal feed
        assert session.scalars(select(NotificationRow.title)).all()


def test_an_unticked_calendar_leaves_tempo_the_ical_feed_does_not(
    api: TestClient, engine: Engine
) -> None:
    """A calendar no longer pushed loses its events; the feed the worker imports (its name is
    not a calendar of HA) stays as long as no calendar of courses replaces it."""
    push(api, calendar(WORK, "busy", event("g", 22)))
    with Session(engine) as session:
        session.add(
            ActivityRow(
                kind="class",
                scheduling="fixed",
                source=ICAL,
                source_ref=occurrence_ref("université", "ical", None),
                status="active",
                title="Cours importé",
                earliest_start_at=NOW + timedelta(hours=40),
                latest_end_at=NOW + timedelta(hours=42),
                duration_minutes=120,
                created_at=NOW,
            )
        )
        session.commit()
    push(api)
    states = {ref: state for ref, (_, _, state) in stored(engine).items()}
    assert states == {
        occurrence_ref(WORK, "g", None): "cancelled",
        occurrence_ref("université", "ical", None): "active",
    }


def lesson(uid: str, hours: int, **more: Any) -> ActivityRow:
    """A class the worker imported from the iCal URL."""
    return ActivityRow(
        kind="class",
        scheduling="fixed",
        source=ICAL,
        source_ref=occurrence_ref("université", uid, None),
        status="active",
        title=f"Événement {uid}",
        earliest_start_at=NOW + timedelta(hours=hours),
        latest_end_at=NOW + timedelta(hours=hours, minutes=90),
        duration_minutes=90,
        created_at=NOW,
        **more,
    )


def with_ical(engine: Engine, *lessons: ActivityRow) -> None:
    with Session(engine) as session:
        session.add_all(lessons)
        set_setting(session, ICS_URL_SETTING, "https://example.test/feed.ics")
        session.commit()


def test_a_course_calendar_takes_over_the_ical_feed(api: TestClient, engine: Engine) -> None:
    """The classes the worker imported from the iCal URL and the calendar names (same UID, same
    start, over the whole read) become its own, the user's answers kept; the others leave; the
    URL is erased, so the worker stops (issue #25, the switch)."""

    with Session(engine) as session:
        kept = lesson("math", 20, user_modified=True, late_allowed=False)  # an exam
        session.add_all([kept, lesson("vieux", 40), lesson("bouge", 44), lesson("loin", 63 * 24)])
        set_setting(session, ICS_URL_SETTING, "https://example.test/feed.ics")
        session.commit()
        kept_id = kept.id
    named = (event("math", 20), event("bouge", 46), event("neuf", 50), event("loin", 63 * 24))
    told = push(api, calendar(COURSES, "class", *named))
    assert (told[COURSES]["added"], told[COURSES]["restored"]) == (2, 0)  # taken, not restored
    states = {ref: state for ref, (_, _, state) in stored(engine).items()}
    assert states == {
        occurrence_ref(COURSES, "math", None): "active",
        occurrence_ref(COURSES, "bouge", None): "active",
        occurrence_ref(COURSES, "neuf", None): "active",
        occurrence_ref(COURSES, "loin", None): "active",  # in the margin of the read
        occurrence_ref("université", "vieux", None): "cancelled",
        occurrence_ref("université", "bouge", None): "cancelled",  # moved meanwhile: a new one
    }
    with Session(engine) as session:
        math = session.get(ActivityRow, kept_id)
        assert math is not None and math.source_ref == occurrence_ref(COURSES, "math", None)
        assert math.user_modified and math.late_allowed is False
        assert get_setting(session, ICS_URL_SETTING) is None
        titles = set(session.scalars(select(NotificationRow.title)))
        assert "Horaire « université » modifié" in titles  # « vieux » and « bouge » removed
        assert not any(COURSES in title for title in titles)  # a class taken is never removed


@pytest.mark.parametrize("events", [(), (event("autre", 22),)])
def test_a_course_calendar_that_names_no_class_changes_nothing(
    api: TestClient, engine: Engine, events: tuple[dict[str, Any], ...]
) -> None:
    """An empty read or a wrong calendar while the iCal feed has classes: reported, nothing
    replaced nor imported, the URL kept."""
    with_ical(engine, lesson("math", 20))
    assert push(api, calendar(COURSES, "class", *events)) == {COURSES: {"status": "unrecognised"}}
    assert stored(engine) == {
        occurrence_ref("université", "math", None): ("class", "fixed", "active")
    }
    with Session(engine) as session:
        assert get_setting(session, ICS_URL_SETTING) is not None
        titles = session.scalars(select(NotificationRow.title)).all()
        assert titles == ["Agendas de cours : horaire non reconnu"]


def test_the_course_calendars_of_a_push_take_over_together(api: TestClient, engine: Engine) -> None:
    """The switch is judged once for all the course calendars: each keeps the classes it names,
    whatever their order, and one that names none is imported all the same."""
    with_ical(engine, lesson("math", 20), lesson("physique", 30))
    told = push(
        api,
        calendar("calendar.a", "class", event("math", 20)),
        calendar("calendar.b", "class", event("autre", 24)),
        calendar("calendar.c", "class", event("physique", 30)),
    )
    assert {feed: result["status"] for feed, result in told.items()} == dict.fromkeys(
        ("calendar.a", "calendar.b", "calendar.c"), "success"
    )
    assert stored(engine) == {
        occurrence_ref("calendar.a", "math", None): ("class", "fixed", "active"),
        occurrence_ref("calendar.b", "autre", None): ("class", "fixed", "active"),
        occurrence_ref("calendar.c", "physique", None): ("class", "fixed", "active"),
    }


def test_an_imported_event_changes_in_its_calendar(api: TestClient, engine: Engine) -> None:
    """The calendar is the authority of each of its events, as of a class: in conversation,
    only its journeys change, so the next read never undoes what the user agreed to."""
    push(api, calendar(WORK, "busy", event("garde", 22)))
    with Session(engine) as session:
        row = session.scalars(select(ActivityRow).where(ActivityRow.source == ICAL)).one()
        ctx = OpContext(session=session, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        renamed = run_operation(ctx, "update_event", {"activity_id": str(row.id), "title": "x"})
        cancelled = run_operation(ctx, "cancel_event", {"activity_id": str(row.id)})
        assert [renamed["ok"], cancelled["ok"]] == [False, False]
        assert "l'agenda fait autorité" in cancelled["error"]
        kept = run_operation(ctx, "update_event", {"activity_id": str(row.id), "travel_to": False})
        assert kept["ok"], kept
        session.commit()
    push(api, calendar(WORK, "busy", event("garde", 23)))
    with Session(engine) as session:
        row = session.scalars(select(ActivityRow).where(ActivityRow.source == ICAL)).one()
        assert (row.title, row.status, row.travel_to) == ("Événement garde", "active", False)


def test_without_classes_over_the_read_a_course_calendar_takes_over_at_once(
    api: TestClient, engine: Engine
) -> None:
    """Holidays: nothing to recognise, the URL is erased all the same (the worker stops)."""
    with_ical(engine)
    push(api, calendar(COURSES, "class", event("math", 20)))
    assert stored(engine) == {occurrence_ref(COURSES, "math", None): ("class", "fixed", "active")}
    with Session(engine) as session:
        assert get_setting(session, ICS_URL_SETTING) is None


def test_the_worker_drops_a_feed_whose_url_was_replaced(engine: Engine) -> None:
    """A download under way when the switch erased its URL imports nothing."""
    feed = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//t//\r\nBEGIN:VEVENT\r\nUID:math\r\n"
        f"DTSTART:{(NOW + timedelta(hours=20)):%Y%m%dT%H%M%SZ}\r\n"
        f"DTEND:{(NOW + timedelta(hours=22)):%Y%m%dT%H%M%SZ}\r\nSUMMARY:Math\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()
    sessions = sessionmaker(engine)
    assert ics_sync(sessions, feed, NOW, TZ, url="https://example.test/feed.ics") == {}
    assert stored(engine) == {}
    assert ics_sync(sessions, feed, NOW, TZ)["added"] == 1  # without a URL to check: imported


def test_a_wrong_event_is_reported_alone() -> None:
    """A UID over MAX_UID or a start and end of two kinds is reported; the others are kept."""
    events = [
        event("x" * 600, 20),
        {**event("mixed", 22), "end": f"{(NOW + timedelta(days=2)).date()}"},
        event("ok", 24),
    ]
    pushed = CalendarIn.model_validate(calendar(WORK, "busy", *events))
    imported = from_events([e.model_dump() for e in pushed.events], TZ)
    assert [e.uid for e in imported.events] == ["ok"]
    assert len(imported.skipped) == 2 and imported.invalid_uids == {"x" * 80, "mixed"}


def test_other_commitments_are_not_class_changes_and_keep_their_place_text(
    api: TestClient, engine: Engine
) -> None:
    """The tablet's class changes are classes only; the place of another commitment is asked as
    written (never cut at its first dot like a room), never for an all-day event."""
    all_day = {**event("conge", 30, location="Av. du Parc 12"),
               "start": f"{(NOW + timedelta(days=2)).date()}",
               "end": f"{(NOW + timedelta(days=3)).date()}"}  # fmt: skip
    push(
        api,
        calendar(COURSES, "class", event("math", 20)),
        calendar(WORK, "busy", event("garde", 22, location="Av. du Parc 12"), all_day),
    )
    push(
        api,
        calendar(COURSES, "class", event("math", 21)),
        calendar(WORK, "busy", event("garde", 23, location="Av. du Parc 12"), all_day),
    )
    with Session(engine) as session:
        assert [c["title"] for c in class_changes(session, NOW)] == ["Événement math"]
        asked = session.scalars(
            select(NotificationRow.message).where(NotificationRow.kind == "question")
        ).all()
        assert len(asked) == 1 and "« Av. du Parc 12 »" in asked[0]


def test_a_calendar_moved_to_other_commitments_leaves_the_rules_of_classes(
    api: TestClient, engine: Engine
) -> None:
    push(api, calendar(WORK, "class", event("examen", 20)))
    push(api, calendar(WORK, "busy", event("examen", 20)))
    with Session(engine) as session:
        row = session.scalars(select(ActivityRow).where(ActivityRow.source == ICAL)).one()
        assert (row.kind, row.late_allowed) == ("personal", True)


def test_a_calendar_is_one_of_home_assistant(api: TestClient) -> None:
    body = {
        "read_from": NOW.isoformat(),
        "read_to": (NOW + timedelta(days=67)).isoformat(),
        "calendars": [calendar("calendar.horaire", "class") | {"entity_id": "université"}],
    }
    assert api.put("/v1/calendars", headers=AUTH, json=body).status_code == 422
