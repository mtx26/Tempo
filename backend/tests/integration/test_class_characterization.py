"""University classes (iCal) through their entry points, on a REAL PostgreSQL: the sync, the
schedule, the declared attendance, the exam question, a reminder and a journey to a class, the
conflict labels (ARCHITECTURE.md §6), and the exceptions of a series of personal activities
(§5). Written before step D3 of refonte U stored the classes as activities: every identifier
is read from the schedule, never built."""

from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.models import (
    ActivityRow,
    ClassAttendanceRow,
    ConditionRow,
    NotificationRow,
    PlaceRow,
)
from tempo.db.store import place_directory, residence_alternation
from tempo.planning.service import build_input, replan
from tempo.planning.views import schedule_items
from tempo.worker.jobs import ics_sync, reminders_job, series_job
from tests.integration.conftest import class_rows, reset, residences
from tests.integration.test_planning_service import published_trips
from tests.integration.test_worker import configure
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)  # Monday


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def vevent(
    uid: str,
    start: str,
    end: str,
    *,
    summary: str = "Analyse",
    location: str = "Auditoire A.1",
    extra: tuple[str, ...] = (),
) -> list[str]:
    return [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        "DTSTAMP:20261201T000000Z",
        f"SUMMARY:{summary}",
        f"LOCATION:{location}",
        f"DTSTART;TZID=Europe/Brussels:{start}",
        f"DTEND;TZID=Europe/Brussels:{end}",
        *extra,
        "END:VEVENT",
    ]


def feed(*events: list[str]) -> bytes:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Tempo tests//EN"]
    lines += [line for event in events for line in event]
    return "\r\n".join([*lines, "END:VCALENDAR"]).encode()


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def op(s: Session, name: str, /, now: datetime = NOW, **args: Any) -> dict[str, Any]:
    context = OpContext(session=s, now=now, tz=TZ, actor="test", routing=FakeRouting())
    outcome = run_operation(context, name, args)
    assert outcome["ok"], outcome
    result: dict[str, Any] = outcome["result"]
    return result


def classes(s: Session) -> list[dict[str, Any]]:
    """The classes of the schedule over the next two weeks, by start."""
    items = schedule_items(s, NOW - timedelta(days=1), NOW + timedelta(days=14), tz=TZ, as_of=NOW)
    return [i for i in items if i["type"] == "class"]


def shown(s: Session) -> list[tuple[str, datetime, datetime, str | None, str | None]]:
    return [
        (
            i["title"],
            datetime.fromisoformat(i["start"]),
            datetime.fromisoformat(i["end"]),
            i["location"],
            i["place_id"],
        )
        for i in classes(s)
    ]


def class_commitments(s: Session, now: datetime = NOW) -> dict[str, Any]:
    """The commitments of the next calculation that are classes, by reference."""
    loaded = build_input(s, now, TZ)
    refs = {i["id"] for i in classes(s)}
    return {c.ref: c for c in loaded.data.commitments if c.ref in refs}


ANALYSE = vevent("a@u", "20261208T100000", "20261208T120000")
LABO = vevent("b@u", "20261209T140000", "20261209T160000", summary="Labo", location="Salle 12")


def test_a_class_follows_its_feed_and_keeps_its_identity(
    sessions: sessionmaker[Session],
) -> None:
    """Added, unchanged, moved in place, removed (out of the schedule), restored with the same
    identity; its location translated by the aliases before it is written (its place, shown
    by name; none for an unknown room)."""
    configure(sessions)
    counts = ics_sync(sessions, feed(ANALYSE, LABO), NOW, TZ)
    assert counts == {"added": 2, "removed": 0, "changed": 0, "restored": 0}
    with sessions() as s:
        assert shown(s) == [
            ("Analyse", at(8, 10), at(8, 12), "Campus", "campus"),
            ("Labo", at(9, 14), at(9, 16), None, None),
        ]
        first = classes(s)
        assert all(i["fixed"] and "attendance" not in i for i in first)
        assert {r.kind for r in class_rows(s)} == {"class"}  # its category; ``ical``: its source
        assert not op(s, "list_activities")["activities"]
        context = OpContext(session=s, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        made = run_operation(context, "create_event", {"kind": "class", "title": "Cours"})
        assert not made["ok"]  # only the synchronisation writes classes
        ids = {i["title"]: i["id"] for i in first}
    assert sum(ics_sync(sessions, feed(ANALYSE, LABO), NOW + timedelta(hours=1), TZ).values()) == 0

    later = vevent("b@u", "20261209T150000", "20261209T170000", summary="Labo", location="Salle 12")
    assert ics_sync(sessions, feed(ANALYSE, later), NOW + timedelta(hours=2), TZ)["changed"] == 1
    with sessions() as s:
        assert shown(s)[1] == ("Labo", at(9, 15), at(9, 17), None, None)
        assert {i["title"]: i["id"] for i in classes(s)} == ids

    assert ics_sync(sessions, feed(ANALYSE), NOW + timedelta(hours=3), TZ)["removed"] == 1
    with sessions() as s:
        assert [i["title"] for i in classes(s)] == ["Analyse"]
        assert set(class_commitments(s)) == {ids["Analyse"]}

    assert ics_sync(sessions, feed(ANALYSE, later), NOW + timedelta(hours=4), TZ)["restored"] == 1
    with sessions() as s:
        assert {i["title"]: i["id"] for i in classes(s)} == ids

    cancelled = vevent(
        "b@u",
        "20261209T150000",
        "20261209T170000",
        summary="Labo",
        location="Salle 12",
        extra=("STATUS:CANCELLED",),
    )
    assert ics_sync(sessions, feed(ANALYSE, cancelled), NOW + timedelta(hours=5), TZ) == {
        "added": 0,
        "removed": 1,
        "changed": 0,
        "restored": 0,
    }
    with sessions() as s:
        assert [i["title"] for i in classes(s)] == ["Analyse"]


def test_an_unknown_location_is_asked_once_and_placed_by_the_next_sync_after_its_alias(
    sessions: sessionmaker[Session],
) -> None:
    """A location no alias translates: the class has no place (time blocked, no journey, the
    plan valid), its question is asked once per text, due at its first class; once the user
    saves the place with that alias, the next sync places the classes and resolves it."""
    configure(sessions)
    labs = [
        LABO,
        vevent("c@u", "20261210T140000", "20261210T160000", summary="TP", location="Salle 12"),
    ]
    ics_sync(sessions, feed(ANALYSE, *labs), NOW, TZ)
    ics_sync(sessions, feed(ANALYSE, *labs), NOW + timedelta(hours=1), TZ)
    with sessions() as s:
        (asked,) = s.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
        assert "« Labo » (lieu indiqué : « Salle 12 »)" in asked.message
        assert asked.due_at == at(9, 14) and asked.resolved_at is None
        version = replan(s, FakeRouting(), NOW, TZ, reason="t")
        assert version.state == "active"
        # The evening return to the residence (decision of 06/12).
        assert [t["destination"] for t in published_trips(s)] == ["campus", "home"]
        reasons = {
            i["title"]: i.get("no_journey")
            for i in op(s, "get_schedule", start=at(8, 0).isoformat(), end=at(11, 0).isoformat())[
                "items"
            ]
        }
        assert reasons["Labo"] == reasons["TP"] == "sans lieu : pas de trajet"
        op(
            s,
            "upsert_place",
            place_id="labo",
            name="Labo",
            latitude=50.81,
            longitude=4.38,
            add_aliases=["Salle 12"],
        )
        s.commit()
    told = changes_told(sessions)
    assert ics_sync(sessions, feed(ANALYSE, *labs), NOW + timedelta(hours=2), TZ)["changed"] == 2
    with sessions() as s:
        assert [i["place_id"] for i in classes(s)] == ["campus", "labo", "labo"]
        assert s.get(NotificationRow, asked.id).resolved_at is not None  # type: ignore[union-attr]
    assert changes_told(sessions) == told + 1  # every change is told (issue #38)
    found = "lieu inconnu → Labo"
    assert last_told(sessions).startswith(
        f"« Labo » du 09/12 14:00 : {found} ; « TP » du 10/12 14:00 : {found}. "
    )


def test_a_change_of_place_alone_is_told_once(sessions: sessionmaker[Session]) -> None:
    """Issue #22: a class moved to another known place, at the same times, is told (it was
    not); the same feed again tells nothing more."""
    configure(sessions)
    with sessions() as s:
        op(s, "upsert_place", place_id="labo", name="Labo", latitude=50.86, longitude=4.38)
        op(s, "upsert_place", place_id="labo", add_aliases=["Salle 12"])
        s.commit()
    ics_sync(sessions, feed(ANALYSE), NOW, TZ)
    told = changes_told(sessions)
    elsewhere = vevent("a@u", "20261208T100000", "20261208T120000", location="Salle 12")
    assert ics_sync(sessions, feed(elsewhere), NOW + timedelta(hours=1), TZ)["changed"] == 1
    ics_sync(sessions, feed(elsewhere), NOW + timedelta(hours=2), TZ)
    assert changes_told(sessions) == told + 1
    assert last_told(sessions).startswith(
        "« Analyse » du 08/12 10:00 : Campus → Labo, Auditoire A.1 → Salle 12. "
    )


def test_every_change_of_a_class_is_told_with_what_differs(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #38: any change of a class of the coming days is told, with what differs only, old
    → new: its title alone, its room alone in one building (the same place). The same feed
    again tells nothing more. A class added or removed is told with its times and place."""
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE), NOW, TZ)
    assert last_told(sessions).startswith("« Analyse » ajouté : 08/12 10:00-12:00, Campus. ")
    told = changes_told(sessions)
    renamed = vevent("a@u", "20261208T100000", "20261208T120000", summary="Analyse II")
    assert ics_sync(sessions, feed(renamed), NOW + timedelta(hours=1), TZ)["changed"] == 1
    assert last_told(sessions).startswith(
        "« Analyse II » du 08/12 10:00 : « Analyse » → « Analyse II ». "
    )
    other_room = vevent(
        "a@u", "20261208T100000", "20261208T120000", summary="Analyse II", location="Auditoire A.2"
    )
    assert ics_sync(sessions, feed(other_room), NOW + timedelta(hours=2), TZ)["changed"] == 1
    assert last_told(sessions).startswith(
        "« Analyse II » du 08/12 10:00 : Auditoire A.1 → Auditoire A.2. "
    )
    with sessions() as s:
        assert [(row.place_id, row.room) for row in class_rows(s)] == [("campus", "Auditoire A.2")]
    ics_sync(sessions, feed(other_room), NOW + timedelta(hours=3), TZ)
    assert changes_told(sessions) == told + 2
    ics_sync(sessions, feed(LABO), NOW + timedelta(hours=4), TZ)
    assert last_told(sessions).startswith(
        "« Labo » ajouté : 09/12 14:00-16:00 ; "
        "« Analyse II » du 08/12 10:00-12:00, Campus supprimé. "
    )


def test_an_occurrence_its_series_only_renumbers_is_not_told(
    sessions: sessionmaker[Session],
) -> None:
    """A single class that becomes the first of a series keeps its row under a new
    RECURRENCE-ID: nothing the user sees differs, nothing is told (the occurrence added a week
    later is beyond the days told)."""
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE), NOW, TZ)
    told = changes_told(sessions)
    weekly = vevent(
        "a@u", "20261208T100000", "20261208T120000", extra=("RRULE:FREQ=WEEKLY;COUNT=2",)
    )
    counts = ics_sync(sessions, feed(weekly), NOW + timedelta(hours=1), TZ)
    assert (counts["changed"], counts["added"]) == (1, 1)
    assert changes_told(sessions) == told


def test_a_room_read_for_the_first_time_is_no_change(sessions: sessionmaker[Session]) -> None:
    """Classes stored before their room was kept (``received`` NULL, issue #38): the next sync
    records the rooms and reports none as changed, not even in what it tells of a class that
    moves at that sync."""
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE, LABO), NOW, TZ)
    with sessions.begin() as s:
        for row in class_rows(s):
            row.received = None
    moved = vevent("a@u", "20261208T130000", "20261208T150000")
    counts = ics_sync(sessions, feed(moved, LABO), NOW + timedelta(hours=1), TZ)
    assert sum(counts.values()) == counts["changed"] == 1
    assert last_told(sessions).startswith(
        "« Analyse » du 08/12 13:00 : 08/12 10:00-12:00 → 08/12 13:00-15:00. "
    )
    with sessions() as s:
        assert [row.room for row in class_rows(s)] == ["Auditoire A.1", "Salle 12"]


def changes_told(sessions: sessionmaker[Session]) -> int:
    """The notifications « Horaire universitaire modifié »."""
    with sessions() as s:
        found = s.scalars(select(NotificationRow).where(NotificationRow.kind == "ics_changed"))
        return len(found.all())


def last_told(sessions: sessionmaker[Session]) -> str:
    """The message of the last of them."""
    with sessions() as s:
        return s.scalars(
            select(NotificationRow.message)
            .where(NotificationRow.kind == "ics_changed")
            .order_by(NotificationRow.created_at)
        ).all()[-1]


def test_a_room_is_placed_by_its_building(sessions: sessionmaker[Session]) -> None:
    """Only the building of an iCal room counts, its code before the first dot (an alias): one
    room, or several of one building, give its place; two buildings, a question. In
    conversation a place's text is translated as it is, never cut."""
    configure(sessions)  # « Auditoire A » is an alias of the campus
    rooms = [
        vevent(
            "r1@u",
            "20261210T080000",
            "20261210T100000",
            summary="Algo",
            location="NiDeVinci.Vaughan",
        ),
        vevent(
            "r2@u",
            "20261210T140000",
            "20261210T160000",
            summary="Réseaux",
            location="NiDeVinci.Vaughan, NiDeVinci.Russel",
        ),
        vevent(
            "r3@u",
            "20261211T080000",
            "20261211T100000",
            summary="Labo",
            location="NiDeVinci.Vaughan; Auditoire A.1",
        ),
    ]
    with sessions() as s:
        op(
            s,
            "upsert_place",
            place_id="nimy",
            name="Nimy",
            latitude=50.47,
            longitude=3.96,
            add_aliases=["NiDeVinci"],
        )
        s.commit()
    ics_sync(sessions, feed(*rooms), NOW, TZ)
    with sessions() as s:
        assert {i["title"]: i["place_id"] for i in classes(s)} == {
            "Algo": "nimy",
            "Réseaux": "nimy",
            "Labo": None,
        }
        (asked,) = s.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
        assert "« Labo » (lieu indiqué : « NiDeVinci, Auditoire A »)" in asked.message
        context = OpContext(session=s, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        for place, made in (("NiDeVinci", True), ("NiDeVinci.Vaughan", False)):
            meeting = {
                "title": "Réunion",
                "scheduling": "fixed",
                "start": "2026-12-12T10:00",
                "duration_minutes": 60,
                "place_id": place,
            }
            outcome = run_operation(context, "create_event", meeting)
            assert outcome["ok"] is made, outcome
        assert "lieu inconnu" in outcome["error"]


def test_declared_attendance_shapes_the_class_and_the_residence_change(
    sessions: sessionmaker[Session],
) -> None:
    """Absent: no commitment, shown as absent; partial: the stated times, no lateness
    tolerated; the residence changes after the last class attended on a change day."""
    configure(sessions)
    with sessions() as s:  # Tuesday 8 a change day, its moment after the last class attended
        s.add(PlaceRow(id="dad", name="Papa", latitude=50.60, longitude=4.70))
        s.flush()
        residences(s, "home", "dad", first_day=date(2026, 12, 1))
        s.commit()
    tuesday = vevent("t@u", "20261208T080000", "20261208T120000", summary="Algèbre")
    ics_sync(sessions, feed(ANALYSE, LABO, tuesday), NOW, TZ)
    with sessions() as s:
        ids = {i["title"]: i["id"] for i in classes(s)}
        before = class_commitments(s)
        assert {ref: c.late_allowed for ref, c in before.items()} == dict.fromkeys(
            ids.values(), True
        )
        op(s, "set_class_attendance", activity_id=ids["Labo"], attendance="absent")
        op(
            s,
            "set_class_attendance",
            activity_id=ids["Analyse"],
            attendance="partial",
            arrive_at="2026-12-08T10:30",
            leave_at="2026-12-08T11:00",
        )
        s.commit()
        found = class_commitments(s)
        assert ids["Labo"] not in found
        assert (found[ids["Analyse"]].start, found[ids["Analyse"]].end) == (
            at(8, 10, 30),
            at(8, 11),
        )
        assert not found[ids["Analyse"]].late_allowed and found[ids["Algèbre"]].late_allowed
        marks = {i["title"]: i.get("attendance") for i in classes(s)}
        assert marks["Labo"] == {"absent": True}
        assert marks["Analyse"] == {
            "arrive_at": at(8, 10, 30).isoformat(),
            "leave_at": at(8, 11).isoformat(),
        }
        alternation = residence_alternation(s, place_directory(s), TZ, NOW)
        assert alternation is not None and alternation.switches[at(8, 0).date()] == at(8, 12)
        op(s, "set_class_attendance", activity_id=ids["Algèbre"], attendance="absent")
        alternation = residence_alternation(s, place_directory(s), TZ, NOW)
        assert alternation is not None and alternation.switches[at(8, 0).date()] == at(8, 11)
        op(s, "set_class_attendance", activity_id=ids["Labo"], attendance="full")
        assert ids["Labo"] in class_commitments(s)


def test_a_statement_replaces_the_previous_one_and_those_of_classes_over(
    sessions: sessionmaker[Session],
) -> None:
    """Partial, absent, partial again, full: one statement per class at most, the last one
    (each in its own transaction); the statements of classes already over go with the next
    one made."""
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE, LABO), NOW, TZ)
    with sessions() as s:
        ids = {i["title"]: i["activity_id"] for i in classes(s)}
    partial = {"arrive_at": at(8, 10, 30).isoformat(), "leave_at": at(8, 12).isoformat()}
    steps: list[tuple[dict[str, Any], dict[str, Any] | None]] = [
        ({"attendance": "partial", "arrive_at": "2026-12-08T10:30"}, partial),
        ({"attendance": "absent"}, {"absent": True}),
        ({"attendance": "partial", "arrive_at": "2026-12-08T10:30"}, partial),
        ({"attendance": "full"}, None),
    ]
    for args, stated in steps:
        with sessions() as s:
            op(s, "set_class_attendance", activity_id=f"activity:{ids['Analyse']}", **args)
            s.commit()
        with sessions() as s:
            marks = {i["title"]: i.get("attendance") for i in classes(s)}
            assert marks["Analyse"] == stated
            assert len(s.scalars(select(ClassAttendanceRow)).all()) == (stated is not None)
    with sessions() as s:
        op(s, "set_class_attendance", activity_id=f"activity:{ids['Analyse']}", attendance="absent")
        s.commit()
    with sessions() as s:  # once Analyse is over
        op(
            s,
            "set_class_attendance",
            now=at(8, 13),
            activity_id=f"activity:{ids['Labo']}",
            attendance="absent",
        )
        s.commit()
    with sessions() as s:
        assert [str(r.activity_id) for r in s.scalars(select(ClassAttendanceRow))] == [ids["Labo"]]


def test_the_exam_question_is_asked_once_and_its_answer_covers_the_series(
    sessions: sessionmaker[Session],
) -> None:
    """A title that may be an exam: the question once per series, no lateness tolerated and
    named an exam meanwhile; the answer covers every occurrence, those added later too. An exam
    title is never tolerated, an ordinary one always."""
    configure(sessions)

    def series(count: int) -> list[str]:
        return vevent(
            "t@u",
            "20261208T080000",
            "20261208T100000",
            summary="Contrôle continu",
            extra=(f"RRULE:FREQ=DAILY;COUNT={count}",),
        )

    exam = vevent("e@u", "20261208T140000", "20261208T160000", summary="Examen d'analyse")
    plain = vevent("p@u", "20261209T140000", "20261209T160000", summary="Analyse")
    ics_sync(sessions, feed(series(2), exam, plain), NOW, TZ)
    with sessions() as s:
        loaded = build_input(s, NOW, TZ)
        question = (
            "« Contrôle continu » est-il un examen ? (réponse valable pour toutes ses séances ; "
            "en attendant, je garde toute la marge d'arrivée)"
        )
        assert loaded.questions == {question: at(8, 8)}
        kinds = {
            (c.title, c.start): (c.kind.value, c.late_allowed)
            for c in class_commitments(s).values()
        }
        assert kinds == {
            ("Contrôle continu", at(8, 8)): ("exam", False),
            ("Contrôle continu", at(9, 8)): ("exam", False),
            ("Examen d'analyse", at(8, 14)): ("exam", False),
            ("Analyse", at(9, 14)): ("class", True),
        }
        replan(s, FakeRouting(), NOW, TZ, reason="t")
        replan(s, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="t")
        s.commit()
        asked = s.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
        assert [n.message for n in asked] == [question]
        control = next(i["id"] for i in classes(s) if i["title"] == "Contrôle continu")
        answered = op(s, "set_exam", activity_id=control, exam=False)
        assert answered == {"title": "Contrôle continu", "exam": False}
        s.commit()
    ics_sync(sessions, feed(series(3), exam, plain), NOW + timedelta(hours=1), TZ)
    with sessions() as s:
        assert build_input(s, NOW, TZ).questions == {}
        controls = [c for c in class_commitments(s).values() if c.title == "Contrôle continu"]
        assert sorted((c.start, c.kind.value, c.late_allowed) for c in controls) == [
            (at(day, 8), "class", True) for day in (8, 9, 10)
        ]
        op(s, "set_exam", activity_id=control, exam=True)
        controls = [c for c in class_commitments(s).values() if c.title == "Contrôle continu"]
        assert {(c.kind.value, c.late_allowed) for c in controls} == {("exam", False)}
        assert build_input(s, NOW, TZ).questions == {}


def test_the_journeys_of_a_class_change_alone_or_for_its_series(
    sessions: sessionmaker[Session],
) -> None:
    """Only the journeys of a class change (``update_event``, step T2), on one occurrence, on
    the following ones or on all of its series (feed and UID); an occurrence the sync adds later
    takes those of the latest one."""
    configure(sessions)
    weekly = vevent("w@u", "20261208T100000", "20261208T120000", extra=("RRULE:FREQ=WEEKLY",))
    ics_sync(sessions, feed(weekly), NOW, TZ)
    with sessions() as s:
        rows = class_rows(s, uid="w@u")
        context = OpContext(session=s, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        refused = run_operation(
            context, "update_event", {"activity_id": str(rows[0].id), "title": "Autre"}
        )
        assert (
            not refused["ok"] and "l'agenda fait autorité ; seuls les trajets" in refused["error"]
        )
        op(s, "update_event", activity_id=str(rows[0].id), travel_to=False)
        op(s, "update_event", activity_id=str(rows[1].id), scope="following", depart_from="home")
        op(s, "update_event", activity_id=str(rows[2].id), scope="series", travel_back=False)
        s.commit()
        first = len(rows)
    with sessions() as s:
        rows = class_rows(s, uid="w@u")
        assert [(r.travel_to, r.travel_back, r.depart_place_id) for r in rows[:3]] == [
            (False, False, None),
            (True, False, "home"),
            (True, False, "home"),
        ]
    ics_sync(sessions, feed(weekly), NOW + timedelta(days=35), TZ)
    with sessions() as s:
        rows = class_rows(s, uid="w@u")
        assert len(rows) > first
        added = {(r.travel_to, r.travel_back, r.depart_place_id) for r in rows[first:]}
        assert added == {(True, False, "home")}


def test_a_reminder_follows_its_class(sessions: sessionmaker[Session]) -> None:
    """A reminder before a class fires before its current start and goes with the class."""
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE), NOW, TZ)
    with sessions() as s:
        target = classes(s)[0]["id"]
        op(s, "create_reminder", message="Prendre la calculatrice", target_id=target)
        s.commit()
    later = vevent("a@u", "20261208T130000", "20261208T150000")
    ics_sync(sessions, feed(later), NOW + timedelta(hours=1), TZ)
    assert reminders_job(sessions, at(8, 10), TZ) == 0  # its former time
    assert reminders_job(sessions, at(8, 13), TZ) == 1
    with sessions() as s:
        fired = s.scalars(select(NotificationRow).where(NotificationRow.kind == "reminder")).one()
        assert fired.message == "Prendre la calculatrice"
    ics_sync(sessions, feed(LABO), NOW + timedelta(hours=2), TZ)
    with sessions() as s:
        op(s, "create_reminder", message="Blouse", target_id=classes(s)[0]["id"])
        s.commit()
    ics_sync(sessions, feed(), NOW + timedelta(hours=3), TZ)  # suspect: nothing removed
    ics_sync(sessions, feed(ANALYSE), NOW + timedelta(hours=4), TZ)  # the Labo removed
    assert reminders_job(sessions, at(9, 14), TZ) == 0
    with sessions() as s:
        reminders = op(s, "list_reminders")
        assert [r["message"] for r in reminders["reminders"]] == []


def test_a_journey_reaches_the_class_at_its_place(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    ics_sync(sessions, feed(ANALYSE), NOW, TZ)
    with sessions() as s:
        replan(s, FakeRouting(), NOW, TZ, reason="t")
        s.commit()
        trips = [t for t in published_trips(s) if t["destination"] == "campus"]
        assert len(trips) == 1
        assert datetime.fromisoformat(trips[0]["end"]) <= at(8, 10)
        assert trips[0]["event_title"] == "Analyse"


def test_a_conflict_names_the_class_or_the_exam(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    with sessions() as s:
        op(
            s,
            "create_event",
            kind="personal",
            title="Dentiste",
            scheduling="fixed",
            start="2026-12-08T10:30",
            duration_minutes=30,
            travel_to=False,
            travel_back=False,
        )
        s.commit()
    doubt = vevent("d@u", "20261209T100000", "20261209T120000", summary="Test de chimie")
    ics_sync(sessions, feed(ANALYSE, doubt), NOW, TZ)
    with sessions() as s:
        op(
            s,
            "create_event",
            kind="personal",
            title="Banque",
            scheduling="fixed",
            start="2026-12-09T11:00",
            duration_minutes=30,
            travel_to=False,
            travel_back=False,
        )
        replan(s, FakeRouting(), NOW, TZ, reason="t")
        s.commit()
        texts = sorted(
            n.message
            for n in s.scalars(
                select(NotificationRow).where(NotificationRow.kind == "fixed_conflict")
            )
        )
        assert [t.split(" (")[0] for t in texts] == [
            "L'examen 'Test de chimie' chevauche l'activité 'Banque'",
            "Le cours 'Analyse' chevauche l'activité 'Dentiste'",
        ]


def test_the_exceptions_of_a_series_survive_its_expansion(sessions: sessionmaker[Session]) -> None:
    """An occurrence cancelled or changed alone is never recreated nor overwritten: not by the
    expansion of the series, not by a change of the whole series."""
    configure(sessions)
    with sessions() as s:
        op(
            s,
            "create_event",
            kind="personal",
            title="Solfège",
            scheduling="fixed",
            start="2026-12-08T18:00",
            duration_minutes=60,
            travel_to=False,
            travel_back=False,
            rrule="FREQ=WEEKLY",
        )
        rows = list(
            s.scalars(
                select(ActivityRow)
                .where(ActivityRow.series_id.is_not(None))
                .order_by(ActivityRow.earliest_start_at)
            )
        )
        op(s, "cancel_event", activity_id=str(rows[1].id))
        op(s, "update_event", activity_id=str(rows[2].id), title="Solfège (exception)")
        op(s, "update_event", activity_id=str(rows[0].id), scope="series", duration_minutes=45)
        s.commit()
        first = len(rows)
    assert series_job(sessions, NOW + timedelta(days=21)) == 3
    with sessions() as s:
        ordered = list(
            s.scalars(
                select(ActivityRow)
                .where(ActivityRow.series_id.is_not(None))
                .order_by(ActivityRow.earliest_start_at)
            )
        )
        assert len(ordered) == first + 3
        assert [(r.title, r.status, r.duration_minutes) for r in ordered[:4]] == [
            ("Solfège", "active", 45),
            ("Solfège", "cancelled", 60),
            ("Solfège (exception)", "active", 60),
            ("Solfège", "active", 45),
        ]
        assert {(r.title, r.duration_minutes) for r in ordered[first:]} == {("Solfège", 45)}


def test_an_occurrence_given_a_time_then_freed_no_longer_follows_its_series(
    sessions: sessionmaker[Session],
) -> None:
    """Decision of the review of D3: an occurrence the user touched (``user_modified``), even
    only given a time then freed (its condition removed), keeps its fields when the whole
    series changes."""
    configure(sessions)
    with sessions() as s:
        op(
            s,
            "create_event",
            kind="personal",
            title="Marche",
            scheduling="flexible",
            window_start="2026-12-08T14:00",
            window_end="2026-12-08T18:00",
            duration_minutes=60,
            rrule="FREQ=WEEKLY;COUNT=3",
        )
        rows = list(
            s.scalars(
                select(ActivityRow)
                .where(ActivityRow.title == "Marche")
                .order_by(ActivityRow.earliest_start_at)
            )
        )
        start = rows[1].earliest_start_at.isoformat()
        op(s, "update_event", activity_id=str(rows[1].id), scope="occurrence", start=start)
        (time,) = s.scalars(select(ConditionRow).where(ConditionRow.source == "time"))
        op(s, "delete_condition", id=str(time.id))
        op(s, "update_event", activity_id=str(rows[0].id), scope="series", duration_minutes=45)
        s.commit()
    with sessions() as s:
        found = s.scalars(
            select(ActivityRow)
            .where(ActivityRow.title == "Marche")
            .order_by(ActivityRow.earliest_start_at)
        ).all()
        assert [r.duration_minutes for r in found] == [45, 60, 45]
