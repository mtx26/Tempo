"""PostgreSQL integration fixtures.

Requires ``TEMPO_TEST_DATABASE_URL`` (see scripts/dev_postgres.py). Without it, every test in
this package is SKIPPED with an explicit reason — never silently passed.
"""

import os
import uuid
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

from tempo.application.conversation import LiveTurn, ProtocolTurn
from tempo.const import MIN_SESSION_MINUTES, PREFERRED_WEIGHT, SESSION_MINUTES, SWITCH_AT_SETTING
from tempo.db.migrations import alembic_config, upgrade_to_head
from tempo.db.models import ICAL, ActivityRow, Base, ConditionRow
from tempo.db.store import place_directory, set_base_locations, set_setting
from tempo.domain.models import FixedEvent
from tempo.sync.ics_repository import class_row
from tempo.timeutil import end_of_day
from tempo.transport.location import rotation

NIGHT = [{"end": "06:00"}, {"start": "22:00"}]
"""The night migration 0025 writes in an empty database (the former default activity hours)."""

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
    switch_at: str | None = None,
) -> None:
    """The residences in rotation order, the first one from ``first_day``
    (``set_residence_alternation``), and the time of every change (None: after the last class,
    as the former setting stated them together)."""
    directory = place_directory(session)
    found = [directory.get(place) for place in places]
    assert None not in found, places
    set_base_locations(session, rotation([p for p in found if p], first_day, period_days))
    set_setting(session, SWITCH_AT_SETTING, switch_at)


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
    """Study work (an activity of the category study, split in the default sessions, 60 to 120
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
    row = class_row(feed, event, start, place_directory(session))
    session.add(row)
    return row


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


LIA = "lia"
PILOTS: dict[str, Any] = {"live": LiveTurn, "protocol": ProtocolTurn}
"""How the loop drives a turn: in Tempo, or call by call as Lia does (``requests.turn_call``);
with ``TEMPO_TEST_LIA_REPO``, also by Lia's own loop (``lia_pilot``)."""
if os.environ.get("TEMPO_TEST_LIA_REPO"):
    PILOTS[LIA] = LIA
PILOT: list[Any] = [LiveTurn]
"""The way of the running test (``pilot``), read by the tests' ``assistant()``."""


@pytest.fixture(params=list(PILOTS))
def pilot(request: pytest.FixtureRequest) -> Iterator[str]:
    """Run a conversation test with both ways of driving a turn (08/12, Lia out of Tempo)."""
    PILOT[0] = PILOTS[request.param]
    yield request.param
    PILOT[0] = LiveTurn
