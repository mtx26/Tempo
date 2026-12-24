from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tempo.db.models import ICAL, ActivityRow, AuditEntry, Base, ScheduleVersion, SyncRun
from tempo.sync.ics import Window, from_events
from tempo.sync.ics_repository import apply_ics_sync
from tests.integration.conftest import class_event, class_rows, study_task

pytestmark = pytest.mark.integration

BRUSSELS = ZoneInfo("Europe/Brussels")
WINDOW = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))


def occurrence(
    start: str, end: str, rule_start: str | None = None, *, summary: str, location: str
) -> dict[str, Any]:
    """An event of a series as Home Assistant gives it: known by its original start."""
    event = class_event("analyse-weekly@univ.test", start, end, summary, location)
    original = datetime.strptime(rule_start or start, "%Y%m%dT%H%M%S")  # noqa: DTZ007
    event["recurrence_id"] = original.replace(tzinfo=BRUSSELS).astimezone(UTC).isoformat()
    return event


FIXTURE = [  # a weekly class (one date excluded, one occurrence moved), a Labo, a holiday
    occurrence(
        "20261019T080000", "20261019T100000", summary="Analyse - Cours", location="Auditoire A1"
    ),
    occurrence(
        "20261026T100000",
        "20261026T120000",
        "20261026T080000",
        summary="Analyse - Cours (local change)",
        location="Auditoire B2",
    ),
    occurrence(
        "20261109T080000", "20261109T100000", summary="Analyse - Cours", location="Auditoire A1"
    ),
    class_event("floating@univ.test", "20261022T130000", "20261022T170000", "Labo", None),
    {
        **class_event("holiday@univ.test", "20261101T000000", "20261101T000000", "Conge", None),
        "start": date(2026, 11, 1),
        "end": date(2026, 11, 2),
    },
]
"""The events of the calendar of courses read by Home Assistant."""


def sync(
    session: Session, events: list[dict[str, Any]] = FIXTURE, window: Window = WINDOW
) -> SyncRun:
    imported = from_events(events, BRUSSELS)
    run, _ = apply_ics_sync(
        session, "university", imported, window, now=datetime(2026, 11, 1, tzinfo=UTC)
    )
    return run


def active_events(session: Session, feed: str) -> list[ActivityRow]:
    """Stored occurrences of a feed that are not cancelled."""
    return [r for r in class_rows(session, feed) if r.status != "cancelled"]


def labo(session: Session) -> ActivityRow:
    (row,) = [r for r in class_rows(session) if r.title == "Labo"]
    return row


def test_migrations_match_orm_metadata(engine: Engine) -> None:
    with engine.connect() as conn:
        diffs = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diffs == []


@pytest.mark.parametrize("invalid", ["status", "active"])
def test_an_unknown_status_or_a_second_plan_in_force_is_refused(
    session: Session, invalid: str
) -> None:
    if invalid == "status":
        session.add(study_task("maths", 60, date(2026, 12, 11)))
        session.flush()
        session.scalars(select(ActivityRow)).one().status = "abandoned"
    else:
        session.add(ScheduleVersion(state="active", solver_status="OPTIMAL"))
        session.flush()
        session.add(ScheduleVersion(state="active", solver_status="OPTIMAL"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_first_sync_inserts_every_occurrence(session: Session) -> None:
    run = sync(session)
    expected = len(from_events(FIXTURE, BRUSSELS).events)
    assert run.added == expected
    assert len(class_rows(session)) == expected


def test_identical_resync_changes_nothing(session: Session) -> None:
    sync(session)
    second = sync(session)
    assert (second.added, second.removed, second.changed) == (0, 0, 0)
    assert second.status == "success"


def test_removed_occurrence_is_soft_deleted_and_restored(session: Session) -> None:
    sync(session)
    without_labo = [e for e in FIXTURE if e["summary"] != "Labo"]  # cancelled: no longer given
    run = sync(session, without_labo)
    assert run.removed == 1
    assert all("Labo" not in e.title for e in active_events(session, "university"))
    assert labo(session).status == "cancelled"  # history kept

    restored = sync(session)
    assert (restored.added, restored.restored) == (0, 1)
    assert labo(session).status == "active"


def test_moved_occurrence_is_updated_in_place(session: Session) -> None:
    sync(session)
    moved = [
        {**e, "start": datetime(2026, 10, 22, 14)} if e["summary"] == "Labo" else e for e in FIXTURE
    ]
    run = sync(session, moved)
    assert run.changed == 1
    assert labo(session).earliest_start_at.astimezone(BRUSSELS).hour == 14


def test_sync_writes_an_audit_entry(session: Session) -> None:
    run = sync(session)
    entry = session.scalars(select(AuditEntry).where(AuditEntry.entity_id == str(run.id))).one()
    assert entry.action == "ics_sync"
    assert entry.details["added"] == run.added


def test_timestamps_round_trip_exact_instants_across_dst(session: Session) -> None:
    sync(session)
    rows = class_rows(session, uid="analyse-weekly@univ.test")
    hours = sorted(
        r.earliest_start_at.astimezone(UTC).hour for r in rows if r.earliest_start_at.month == 10
    )
    assert 6 in hours  # 08:00 CEST before the change
    assert all(r.earliest_start_at.tzinfo is not None for r in rows)


def test_study_task_defaults(session: Session) -> None:
    task = study_task("Analyse", 600, date(2027, 1, 15))
    session.add(task)
    session.flush()
    session.refresh(task)
    # Sessions of up to 120 minutes by default, no shortest one (issue #47).
    assert (task.status, task.session_min, task.session_max) == ("active", 30, 120)
    assert task.created_at <= datetime.now(UTC) + timedelta(seconds=5)


@contextmanager
def scratch_database(database_url: str, suffix: str) -> Iterator[str]:
    """An empty database of its own, dropped afterwards; yields its URL."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    name = f"{make_url(database_url).database}_{suffix}"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(database_url).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_migrations_are_reversible(database_url: str) -> None:
    from tempo.db.migrations import upgrade_to_head
    from tests.integration.conftest import downgrade_to_base

    with scratch_database(database_url, "rev") as url:
        upgrade_to_head(url)
        downgrade_to_base(url)
        upgrade_to_head(url)  # fails if downgrade left objects (e.g. enum types) behind


def test_the_time_of_every_residence_change_is_dropped(database_url: str) -> None:
    """Written before 0.23.0, which no longer reads it (issue #8): the upgrade drops it, the
    other settings stay (user's decision of 21/12)."""
    from alembic import command
    from sqlalchemy import create_engine, text

    from tempo.db.migrations import alembic_config, upgrade_to_head

    with scratch_database(database_url, "switch") as url:
        command.upgrade(alembic_config(url), "0041")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES "
                        "('residence_switch_at', '\"12:00\"'), ('kept', '1')"
                    )
                )
            upgrade_to_head(url)
            with engine.connect() as conn:
                keys = conn.scalars(text("SELECT key FROM app_setting")).all()
        finally:
            engine.dispose()
        assert "kept" in keys and "residence_switch_at" not in keys


def test_the_job_and_the_url_of_the_former_ical_feed_are_removed(database_url: str) -> None:
    """The worker no longer reads a feed (issue #62): its job row and its URL go, nothing else;
    the classes it imported stay, as history."""
    from alembic import command
    from sqlalchemy import create_engine, text

    from tempo.db.migrations import alembic_config, upgrade_to_head

    with scratch_database(database_url, "feed") as url:
        command.upgrade(alembic_config(url), "0045")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO job_run (name) VALUES ('ics_sync'), ('replan')"))
                conn.execute(
                    text(
                        "INSERT INTO app_setting (key, value) VALUES "
                        "('ics_url', '{\"value\": \"https://u.example/f.ics\"}'), ('kept', '1')"
                    )
                )
                conn.execute(
                    text(
                        "INSERT INTO activity (id, kind, title, scheduling, status, source, "
                        "source_ref, earliest_start_at, latest_end_at, duration_minutes) VALUES "
                        "(gen_random_uuid(), 'class', 'Analyse', 'fixed', 'active', 'ical', "
                        "'université|a@u|', now(), now() + interval '2 hours', 120)"
                    )
                )
            upgrade_to_head(url)
            with engine.connect() as conn:
                jobs = conn.scalars(text("SELECT name FROM job_run")).all()
                keys = conn.scalars(text("SELECT key FROM app_setting")).all()
                classes = conn.scalar(text("SELECT count(*) FROM activity WHERE source = 'ical'"))
        finally:
            engine.dispose()
        assert jobs == ["replan"] and "kept" in keys and "ics_url" not in keys
        assert classes == 1


def test_the_former_default_of_no_shortest_session_becomes_half_an_hour(database_url: str) -> None:
    """Issue #47 (0048): split work that carried the former default (1 minute) takes 30; a
    shortest session asked for and a longest one under 30 minutes are kept; and back."""
    from alembic import command
    from sqlalchemy import create_engine, text

    from tempo.db.migrations import alembic_config, upgrade_to_head

    bounds = "SELECT title, session_min, session_max FROM activity ORDER BY title"
    with scratch_database(database_url, "sessions") as url:
        command.upgrade(alembic_config(url), "0047")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for title, low, high in (("a", 1, 120), ("b", 1, 20), ("c", 45, 120)):
                    conn.execute(
                        text(
                            "INSERT INTO activity (id, kind, title, scheduling, status, source, "
                            "earliest_start_at, duration_minutes, session_min, session_max) "
                            "VALUES (gen_random_uuid(), 'study', :title, 'flexible', 'active', "
                            "'assistant', now(), 300, :low, :high)"
                        ),
                        {"title": title, "low": low, "high": high},
                    )
            upgrade_to_head(url)
            with engine.connect() as conn:
                after = [tuple(row) for row in conn.execute(text(bounds))]
            command.downgrade(alembic_config(url), "0047")
            with engine.connect() as conn:
                back = [tuple(row) for row in conn.execute(text(bounds))]
        finally:
            engine.dispose()
        assert after == [("a", 30, 120), ("b", 1, 20), ("c", 45, 120)]
        assert back == [("a", 1, 120), ("b", 1, 20), ("c", 45, 120)]


def test_the_pending_proposals_of_a_source_are_marked_handed_over(database_url: str) -> None:
    """Home Assistant already pushed them to the phone: Lia does not get them again (#36);
    a conversation's preview is not a source's."""
    from alembic import command
    from sqlalchemy import create_engine, text

    from tempo.db.migrations import alembic_config, upgrade_to_head

    with scratch_database(database_url, "handed") as url:
        command.upgrade(alembic_config(url), "0042")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for kind, title, status in (
                    ("coach_plan_change", "c", "pending"),
                    ("coach_plan_change", "d", "rejected"),
                    ("plan_changes", "p", "pending"),
                ):
                    conn.execute(
                        text(
                            "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                            "created_at) VALUES (gen_random_uuid(), :kind, :title, '{}', :title, "
                            ":status, now())"
                        ),
                        {"kind": kind, "title": title, "status": status},
                    )
            upgrade_to_head(url)
            with engine.connect() as conn:
                rows = conn.execute(text("SELECT title, handed_at IS NOT NULL FROM proposal"))
                handed: dict[str, bool] = dict(rows.tuples().all())
        finally:
            engine.dispose()
        assert handed == {"c": True, "d": False, "p": False}


def test_a_locked_session_becomes_the_time_of_its_activity(database_url: str) -> None:
    """No more padlock (#43): a locked planned session becomes a strict wanted condition of its
    activity at its local time (source ``time``), edited by the user, an unlocked one nothing;
    the downgrade locks
    the sessions of an activity held by a time again and removes those conditions."""
    from alembic import command
    from sqlalchemy import create_engine, text

    from tempo.db.migrations import alembic_config, upgrade_to_head

    with scratch_database(database_url, "nolock") as url:
        command.upgrade(alembic_config(url), "0044")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for title, locked in (("held", True), ("free", False)):
                    conn.execute(
                        text(
                            "INSERT INTO activity (id, kind, title, scheduling, "
                            "duration_minutes, earliest_start_at) VALUES (gen_random_uuid(), "
                            "'task', :title, 'flexible', 60, '2026-12-09T08:00+01:00')"
                        ),
                        {"title": title},
                    )
                    conn.execute(
                        text(
                            "INSERT INTO plan_item (id, kind, activity_id, start_at, end_at, "
                            "state, locked) SELECT gen_random_uuid(), 'session', id, "
                            "'2026-12-09T15:00+01:00', '2026-12-09T16:00+01:00', 'planned', "
                            ":locked FROM activity WHERE title = :title"
                        ),
                        {"title": title, "locked": locked},
                    )
            upgrade_to_head(url)
            held = (
                "SELECT a.title, s.wanted, s.weight, s.source, s.ranges, a.user_modified "
                "FROM slot s JOIN activity a ON a.id = s.activity_id"
            )
            with engine.connect() as conn:
                conditions = conn.execute(text(held)).tuples().all()
            command.downgrade(alembic_config(url), "0044")
            with engine.connect() as conn:
                relocked = conn.execute(
                    text(
                        "SELECT a.title FROM plan_item p JOIN activity a ON a.id = p.activity_id "
                        "WHERE p.locked"
                    )
                ).scalars()
                of_activities = "SELECT count(*) FROM slot WHERE activity_id IS NOT NULL"
                after = (sorted(relocked), conn.scalar(text(of_activities)))
        finally:
            engine.dispose()
        moment = {"from": "2026-12-09T15:00", "to": "2026-12-09T16:00"}
        assert conditions == [("held", True, None, "time", [moment], True)]
        assert after == (["held"], 0)


def test_event_moved_beyond_window_is_changed_not_removed(session: Session) -> None:
    sync(session)
    moved = [
        {**e, "start": datetime(2027, 1, 5, 13), "end": datetime(2027, 1, 5, 17)}
        if e["summary"] == "Labo"
        else e
        for e in FIXTURE
    ]
    run = sync(session, moved)
    assert (run.removed, run.changed) == (0, 1)


def test_invalid_source_event_does_not_delete_stored_occurrence(session: Session) -> None:
    sync(session)
    broken = [
        {**e, "end": datetime(2026, 10, 22, 12)} if e["summary"] == "Labo" else e for e in FIXTURE
    ]
    run = sync(session, broken)
    assert run.removed == 0
    assert labo(session).status == "active"


def test_empty_feed_is_suspect_and_deletes_nothing(session: Session) -> None:
    sync(session)
    run = sync(session, [])
    assert run.status == "suspect"
    assert run.removed == 0
    assert len(active_events(session, "university")) > 0


def test_audit_lists_changed_occurrences_without_event_text(session: Session) -> None:
    sync(session)
    moved = [
        {**e, "start": datetime(2026, 10, 22, 14)} if e["summary"] == "Labo" else e for e in FIXTURE
    ]
    run = sync(session, moved)
    entry = session.scalars(select(AuditEntry).where(AuditEntry.entity_id == str(run.id))).one()
    (change,) = entry.details["changes"]
    assert change["change"] == "changed"
    assert change["fields"] == ["start_at"]
    assert set(change["previous"]) == {"start_at", "end_at"}  # its old times, published (#38)
    assert "Labo" not in str(entry.details)
    run = sync(
        session,
        [
            {**e, "location": "Auditoire A9"} if e["location"] == "Auditoire A1" else e
            for e in moved
        ],
    )
    entry = session.scalars(select(AuditEntry).where(AuditEntry.entity_id == str(run.id))).one()
    assert {tuple(change["fields"]) for change in entry.details["changes"]} == {("room",)}
    assert "Auditoire" not in str(entry.details)  # a change of room: its name, never its text


def test_concurrent_syncs_of_same_source_do_not_fail(engine: Engine) -> None:
    import threading

    from sqlalchemy import delete

    name = "concurrency-test"
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            with Session(engine) as s:
                barrier.wait()
                imported = from_events(FIXTURE, BRUSSELS)
                apply_ics_sync(s, name, imported, WINDOW, now=datetime(2026, 11, 1, tzinfo=UTC))
                s.commit()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert errors == []
        with Session(engine) as s:
            assert len(active_events(s, name)) == len(from_events(FIXTURE, BRUSSELS).events)
    finally:
        with Session(engine) as s:
            s.execute(delete(AuditEntry).where(AuditEntry.details["source"].astext == name))
            s.execute(delete(SyncRun).where(SyncRun.source == name))
            s.execute(
                delete(ActivityRow).where(
                    ActivityRow.source == ICAL, ActivityRow.source_ref.startswith(f"{name}|")
                )
            )
            s.commit()


def test_concurrent_migrations_on_fresh_database_succeed(database_url: str) -> None:
    """Several replicas (separate processes) upgrading at once must not fail or deadlock."""
    import subprocess
    import sys

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    name = f"{make_url(database_url).database}_mig"
    admin = create_engine(database_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
    code = (
        "import sys; from tempo.db.migrations import upgrade_to_head; upgrade_to_head(sys.argv[1])"
    )
    try:
        procs = [subprocess.Popen([sys.executable, "-c", code, url]) for _ in range(3)]  # noqa: S603
        codes = [p.wait(timeout=120) for p in procs]
        assert codes == [0, 0, 0]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()
