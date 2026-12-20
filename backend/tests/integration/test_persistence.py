from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from tempo.db.migrations import alembic_config, downgrade_to, upgrade_to_head
from tempo.db.models import ICAL, ActivityRow, AuditEntry, Base, SyncRun
from tempo.sync.ics import Window, parse_ics
from tempo.sync.ics_repository import apply_ics_sync
from tests.integration.conftest import class_rows, downgrade_to_base, study_task

pytestmark = pytest.mark.integration

BRUSSELS = ZoneInfo("Europe/Brussels")
FIXTURE = (Path(__file__).parent.parent / "fixtures" / "university.ics").read_bytes()
WINDOW = (datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 12, 31, tzinfo=UTC))


PARSE_MARGIN = timedelta(days=60)


def sync(session: Session, data: bytes = FIXTURE, window: Window = WINDOW) -> SyncRun:
    imported = parse_ics(data, window[0], window[1] + PARSE_MARGIN, default_tz=BRUSSELS)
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


def test_first_sync_inserts_every_occurrence(session: Session) -> None:
    run = sync(session)
    expected = len(parse_ics(FIXTURE, *WINDOW, default_tz=BRUSSELS).events)
    assert run.added == expected
    assert len(class_rows(session)) == expected


def test_identical_resync_changes_nothing(session: Session) -> None:
    sync(session)
    second = sync(session)
    assert (second.added, second.removed, second.changed) == (0, 0, 0)
    assert second.status == "success"


def test_removed_occurrence_is_soft_deleted_and_restored(session: Session) -> None:
    sync(session)
    without_labo = FIXTURE.replace(b"SUMMARY:Labo", b"SUMMARY:Labo\r\nSTATUS:CANCELLED")
    run = sync(session, without_labo)
    assert run.removed == 1
    assert all("Labo" not in e.title for e in active_events(session, "university"))
    assert labo(session).status == "cancelled"  # history kept

    restored = sync(session)
    assert (restored.added, restored.restored) == (0, 1)
    assert labo(session).status == "active"


def test_moved_occurrence_is_updated_in_place(session: Session) -> None:
    sync(session)
    moved = FIXTURE.replace(b"DTSTART:20261022T130000", b"DTSTART:20261022T140000")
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
    # Sessions of 60 to 120 minutes by default (decision of the user, 07/12).
    assert (task.status, task.session_min, task.session_max) == ("active", 60, 120)
    assert task.created_at <= datetime.now(UTC) + timedelta(seconds=5)


@contextmanager
def scratch_database(database_url: str, suffix: str) -> Iterator[str]:
    """URL of an empty database of the test's own (to run migrations on), dropped after it."""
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
    with scratch_database(database_url, "rev") as url:
        upgrade_to_head(url)
        downgrade_to_base(url)
        upgrade_to_head(url)  # fails if downgrade left objects (e.g. enum types) behind


def columns(engine: Engine, table: str) -> set[str]:
    return {column["name"] for column in inspect(engine).get_columns(table)}


OPEN_QUESTION = text(
    "INSERT INTO notification (id, kind, title, message, dedupe_key, created_at) "
    "VALUES (gen_random_uuid(), 'question', 'Lieu inconnu', 'Où est « Salle Z » ?', "
    "'location:z', now())"
)
"""A question open before 0042 (schema 0041)."""


def test_0042_keeps_notifications_and_proposals_across_downgrade(database_url: str) -> None:
    """0042 adds what a question is about (``notification.subject``) and when a proposal was
    handed over (``proposal.handed_at``); its downgrade drops both and keeps every row."""
    with scratch_database(database_url, "0042") as url:
        command.upgrade(alembic_config(url), "0041")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                conn.execute(OPEN_QUESTION)
                conn.execute(
                    text(
                        "INSERT INTO proposal (id, kind, title, details, dedupe_key, created_at) "
                        "VALUES (gen_random_uuid(), 'coach_plan_change', 'Course modifiée', "
                        "'{}', 'coach_plan_change:a:b', now())"
                    )
                )
            upgrade_to_head(url)
            with engine.begin() as conn:
                conn.execute(text("""UPDATE notification SET subject = '{"type": "location"}'"""))
                conn.execute(text("UPDATE proposal SET handed_at = now()"))

            downgrade_to(url, "0041")
            assert "subject" not in columns(engine, "notification")
            assert "handed_at" not in columns(engine, "proposal")
            with engine.connect() as conn:
                assert conn.scalars(text("SELECT dedupe_key FROM notification")).all() == [
                    "location:z"
                ]
                assert conn.scalars(text("SELECT dedupe_key FROM proposal")).all() == [
                    "coach_plan_change:a:b"
                ]

            upgrade_to_head(url)
            with engine.connect() as conn:
                assert conn.execute(text("SELECT dedupe_key, subject FROM notification")).all() == [
                    ("location:z", None)
                ]
                assert conn.scalars(text("SELECT dedupe_key FROM proposal")).all() == [
                    "coach_plan_change:a:b"
                ]
        finally:
            engine.dispose()


def test_0042_marks_the_pending_proposals_of_sources_as_handed(database_url: str) -> None:
    """Home Assistant 0.23 already pushed every pending proposal of a source to the phone: the
    upgrade marks them handed, so they are not sent again (user's decision, #36). Nothing else
    is marked: decided proposals, the conversation's own, and the open questions."""
    with scratch_database(database_url, "0042h") as url:
        command.upgrade(alembic_config(url), "0041")
        engine = create_engine(url)
        try:
            with engine.begin() as conn:
                for kind, status, user in [
                    ("coach_plan_change", "pending", None),
                    ("coach_plan_change", "approved", None),
                    ("coach_plan_change", "obsolete", None),
                    ("plan_changes", "pending", "user"),
                    ("conversation_draft", "pending", "user"),
                ]:
                    conn.execute(
                        text(
                            "INSERT INTO proposal (id, kind, title, details, dedupe_key, status, "
                            "created_at, user_id) VALUES (gen_random_uuid(), :kind, 'Changement', "
                            "'{}', :key, :status, now(), :user)"
                        ),
                        {"kind": kind, "status": status, "key": f"{kind}:{status}", "user": user},
                    )
                conn.execute(OPEN_QUESTION)
            upgrade_to_head(url)
            with engine.connect() as conn:
                handed = conn.scalars(
                    text("SELECT dedupe_key FROM proposal WHERE handed_at IS NOT NULL")
                ).all()
                subjects = conn.scalars(text("SELECT subject FROM notification")).all()
        finally:
            engine.dispose()
    assert handed == ["coach_plan_change:pending"]
    assert subjects == [None]


def test_event_moved_beyond_window_is_changed_not_removed(session: Session) -> None:
    sync(session)
    moved = FIXTURE.replace(b"DTSTART:20261022T130000", b"DTSTART:20270105T130000").replace(
        b"DTEND:20261022T170000", b"DTEND:20270105T170000"
    )
    run = sync(session, moved)
    assert (run.removed, run.changed) == (0, 1)


def test_invalid_source_event_does_not_delete_stored_occurrence(session: Session) -> None:
    sync(session)
    broken = FIXTURE.replace(b"DTEND:20261022T170000", b"DTEND:20261022T120000")
    run = sync(session, broken)
    assert run.removed == 0
    assert labo(session).status == "active"


def test_empty_feed_is_suspect_and_deletes_nothing(session: Session) -> None:
    sync(session)
    empty = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:x\r\nEND:VCALENDAR\r\n"
    run = sync(session, empty)
    assert run.status == "suspect"
    assert run.removed == 0
    assert len(active_events(session, "university")) > 0


def test_audit_lists_changed_occurrences_without_event_text(session: Session) -> None:
    sync(session)
    moved = FIXTURE.replace(b"DTSTART:20261022T130000", b"DTSTART:20261022T140000")
    run = sync(session, moved)
    entry = session.scalars(select(AuditEntry).where(AuditEntry.entity_id == str(run.id))).one()
    (change,) = entry.details["changes"]
    assert change["change"] == "changed"
    assert change["fields"] == ["start_at"]
    assert "Labo" not in str(entry.details)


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
                imported = parse_ics(FIXTURE, *WINDOW, default_tz=BRUSSELS)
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
            assert len(active_events(s, name)) == len(
                parse_ics(FIXTURE, *WINDOW, default_tz=BRUSSELS).events
            )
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

    code = (
        "import sys; from tempo.db.migrations import upgrade_to_head; upgrade_to_head(sys.argv[1])"
    )
    with scratch_database(database_url, "mig") as url:
        procs = [subprocess.Popen([sys.executable, "-c", code, url]) for _ in range(3)]  # noqa: S603
        try:
            codes = [p.wait(timeout=120) for p in procs]
            assert codes == [0, 0, 0]
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
