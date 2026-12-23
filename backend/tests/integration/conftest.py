"""PostgreSQL integration fixtures.

Requires ``TEMPO_TEST_DATABASE_URL`` (see scripts/dev_postgres.py). Without it, every test in
this package is SKIPPED with an explicit reason — never silently passed.
"""

import os
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from tempo.const import (
    CALENDAR_FUTURE,
    ICS_MARGIN,
    ICS_PAST,
    MIN_SESSION_MINUTES,
    PREFERRED_WEIGHT,
    SESSION_MINUTES,
)
from tempo.db.migrations import alembic_config, upgrade_to_head
from tempo.db.models import ICAL, ActivityRow, Base, ConditionRow
from tempo.db.store import place_directory, set_base_locations
from tempo.domain.models import FixedEvent
from tempo.planning.service import calculate, lock_replan, read_until
from tempo.sync.ics import from_events
from tempo.sync.ics_repository import occurrence_row, sync_feed
from tempo.timeutil import end_of_day
from tempo.transport.location import rotation
from tempo.worker.jobs import Sessions

NIGHT = [{"end": "06:00"}, {"start": "22:00"}]
"""The night the schema (revision 0037) writes in an empty database (former activity hours)."""

BASE_URL = os.environ.get("TEMPO_TEST_DATABASE_URL")


def downgrade_to_base(database_url: str) -> None:
    """Drop the whole schema: test-only helper, deliberately absent from production code."""
    command.downgrade(alembic_config(database_url), "base")


pytestmark = pytest.mark.integration


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    if not BASE_URL:
        pytest.skip("TEMPO_TEST_DATABASE_URL not set: PostgreSQL integration tests not run")
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    name = f"tempo_test_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(BASE_URL).set(database=name).render_as_string(hide_password=False)
    try:
        yield url
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(scope="session")
def engine(database_url: str) -> Iterator[Engine]:
    upgrade_to_head(database_url)
    eng = create_engine(database_url)
    reset(eng)  # whatever the order, a test starts from this state (see ``reset``)
    yield eng
    eng.dispose()


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    """Each test runs in a transaction that is rolled back afterwards (isolation)."""
    with engine.connect() as conn:
        trans = conn.begin()
        with Session(bind=conn, join_transaction_mode="create_savepoint") as s:
            yield s
        trans.rollback()


def reset(engine: Engine) -> None:
    """Every table emptied: only the night stays, as the migrations leave a new database but
    for the data they load (the UMONS buildings of 0033: ``test_migration_data``)."""
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))
        conn.execute(
            insert(ConditionRow).values(id=uuid.uuid4(), wanted=False, ranges=NIGHT, note="Nuit")
        )


def residences(
    session: Session,
    *places: str,
    first_day: date = date(2026, 1, 2),
    period_days: int = 7,
) -> None:
    """The residences in rotation order, the first one from ``first_day``
    (``set_residence_alternation``)."""
    directory = place_directory(session)
    found = [directory.get(place) for place in places]
    assert None not in found, places
    set_base_locations(session, rotation([p for p in found if p], first_day, period_days))


def study_hours(session: Session, start: str = "08:00", end: str = "20:00") -> None:
    """The study preferably between these hours every day (study windows of the former
    schema, as migration 0025 converts them)."""
    session.add(
        ConditionRow(
            wanted=True,
            weight=PREFERRED_WEIGHT,
            category="study",
            ranges=[{"start": start, "end": end}],
        )
    )


def study_task(
    subject: str,
    minutes: int | None,
    deadline: date | None = None,
    *,
    since: datetime | None = None,
    **values: object,
) -> ActivityRow:
    """Study work (an activity of the category study, split in the default sessions, up to 120
    minutes) of ``minutes`` (None: to confirm) until the end of its ``deadline`` day (None:
    none)."""
    tz = ZoneInfo("Europe/Brussels")
    return ActivityRow(
        kind="study",
        title=subject,
        duration_minutes=minutes,
        session_min=MIN_SESSION_MINUTES,
        session_max=SESSION_MINUTES,
        earliest_start_at=since or datetime(2026, 1, 1, tzinfo=tz),
        latest_end_at=None if deadline is None else end_of_day(deadline, tz),
        status="active" if minutes else "to_confirm",
        **values,
    )


def add_class(
    session: Session,
    uid: str,
    start: datetime,
    end: datetime,
    title: str = "Analyse",
    location: str | None = "Auditoire A.1",
    *,
    feed: str = "université",
) -> ActivityRow:
    """A class of the university calendar as the sync writes it (one iCal occurrence)."""
    event = FixedEvent(uid, start, end, title, location)
    row = occurrence_row(feed, event, start, place_directory(session))
    session.add(row)
    return row


def class_event(
    uid: str,
    start: str,
    end: str,
    summary: str = "Analyse",
    location: str | None = "Auditoire A.1",
    *,
    every: timedelta | None = None,
    count: int | None = None,
) -> dict[str, Any]:
    """An event of a Home Assistant calendar (``PUT /v1/calendars``): ``start`` and ``end`` as
    ``YYYYMMDDTHHMMSS``, local wall-clock time. ``every`` makes it a series (``count``
    occurrences, none: unbounded) that ``sync_classes`` unfolds as Home Assistant does."""
    moment = datetime.strptime
    return {
        "uid": uid,
        "recurrence_id": None,
        "start": moment(start, "%Y%m%dT%H%M%S"),
        "end": moment(end, "%Y%m%dT%H%M%S"),
        "summary": summary,
        "location": location,
        "every": every,
        "count": count,
    }


def _unfolded(
    events: list[dict[str, Any]], read: tuple[datetime, datetime], tz: ZoneInfo
) -> list[dict[str, Any]]:
    """The events of the read window, a series by its occurrences, each known by its original
    start (its ``recurrence_id``), as Home Assistant gives them."""
    found: list[dict[str, Any]] = []
    for event in events:
        every, count = event.get("every"), event.get("count")
        base = {k: v for k, v in event.items() if k not in ("every", "count")}
        for step in range(1 if every is None else (count or 10_000)):
            shift = timedelta() if every is None else every * step  # wall-clock arithmetic
            start, end = base["start"] + shift, base["end"] + shift
            local = [  # wall-clock time of the calendar; a date is its midnight
                m.replace(tzinfo=tz) if isinstance(m, datetime) else datetime.combine(m, time(), tz)
                for m in (start, end)
            ]
            if local[0] >= read[1]:
                break
            if local[1] > read[0]:
                known = None if every is None else start.replace(tzinfo=tz).astimezone(UTC)
                found.append(
                    {
                        **base,
                        "start": start,
                        "end": end,
                        "recurrence_id": known and known.isoformat(),
                    }
                )
    return found


def sync_classes(
    sessions: Sessions,
    events: list[dict[str, Any]],
    now: datetime,
    tz: ZoneInfo,
    *,
    source_name: str = "université",
) -> dict[str, int]:
    """Reconcile a calendar of courses as ``PUT /v1/calendars`` does for one of them (the
    window of the read, the plan's read-until, the commit) and return what changed."""
    window = (now - ICS_PAST, now + CALENDAR_FUTURE)
    imported = from_events(_unfolded(events, (window[0], window[1] + ICS_MARGIN), tz), tz)
    with sessions() as session:
        lock_replan(session)
        until = read_until(session, now, tz)
        label = "Horaire universitaire"
        run = sync_feed(session, source_name, label, imported, window, now=now, tz=tz, until=until)
        session.commit()
        return {
            "added": run.added,
            "removed": run.removed,
            "changed": run.changed,
            "restored": run.restored,
        }


def class_rows(
    session: Session, feed: str | None = None, uid: str | None = None
) -> list[ActivityRow]:
    """The classes stored (activities of the source ``ical``), of one feed or one UID, by
    start."""
    query = select(ActivityRow).where(ActivityRow.source == ICAL)
    if feed is not None:
        query = query.where(ActivityRow.source_ref.startswith(f"{feed}|"))
    if uid is not None:
        query = query.where(ActivityRow.source_ref.contains(f"|{uid}|"))
    return list(session.scalars(query.order_by(ActivityRow.earliest_start_at)))


def class_ids(session: Session) -> dict[str, str]:
    """The classes stored, by UID: their reference (``activity:<id>``)."""
    return {(r.source_ref or "").split("|")[1]: f"activity:{r.id}" for r in class_rows(session)}


def one_class(session: Session, uid: str) -> ActivityRow:
    """The one class stored of this UID."""
    (row,) = class_rows(session, uid=uid)
    return row


@pytest.fixture
def replans(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    """How many re-plans the conversation computed (each one is a full computation of the
    solver; an agreed preview publishes its plan without one)."""
    count: Counter[str] = Counter()

    def counted(*args: Any, **kwargs: Any) -> Any:
        count["replan"] += 1
        return calculate(*args, **kwargs)

    monkeypatch.setattr("tempo.assistant.catalog.calculate", counted)
    return count
