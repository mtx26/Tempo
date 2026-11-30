"""End to end: PostgreSQL + planning service + REAL MOTIS (Brussels test region).

Requires TEMPO_TEST_DATABASE_URL and TEMPO_TEST_MOTIS_URL; SKIPPED otherwise. Invariants only.
"""

import os
from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.db.models import (
    AvailabilityRow,
    Base,
    FixedEventRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    PlannedLocationRow,
    StudyTaskRow,
)
from tempo.db.store import set_setting
from tempo.domain.models import EventStatus
from tempo.planning.service import replan
from tempo.sync.ics_repository import get_or_create_source
from tempo.transport.motis import MotisClient
from tests.integration.test_planning_service import published_trips

MOTIS_URL = os.environ.get("TEMPO_TEST_MOTIS_URL")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not MOTIS_URL, reason="TEMPO_TEST_MOTIS_URL not set: real MOTIS not used"),
]
TZ = ZoneInfo("Europe/Brussels")


@pytest.fixture
def session(engine: Engine) -> Iterator[Session]:
    with Session(engine) as s:
        yield s
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


def test_week_planned_with_real_public_transport(session: Session) -> None:
    assert MOTIS_URL is not None
    now = datetime.now(UTC)
    day = (now.astimezone(TZ) + timedelta(days=1)).date()
    session.add_all(
        [
            PlaceRow(id="home", name="Bruxelles-Central", latitude=50.8455, longitude=4.3571),
            PlaceRow(id="ulb", name="ULB Solbosch", latitude=50.8126, longitude=4.3817),
        ]
    )
    session.flush()
    session.add(PlaceAliasRow(alias="ulb - auditoire janson", place_id="ulb"))
    set_setting(
        session,
        "residence_alternation",
        {"residences": ["home"], "first_day": "2026-01-02", "switch_at": "12:00", "period_days": 7},
    )
    set_setting(session, "horizon_days", 2)
    for weekday in range(7):
        session.add(AvailabilityRow(weekday=weekday, start_minute=480, end_minute=1200))
    source = get_or_create_source(session, "université")
    start = datetime.combine(day, time(10), tzinfo=TZ)
    session.add(
        FixedEventRow(
            source_id=source.id,
            uid="janson",
            start_at=start,
            end_at=start + timedelta(hours=2),
            summary="Analyse",
            location="ULB - Auditoire Janson",
            status=EventStatus.CONFIRMED,
            first_seen_at=now,
            updated_at=now,
        )
    )
    task = StudyTaskRow(subject="maths", effort_minutes=180, target_date=day + timedelta(days=1))
    session.add(task)
    # Journeys link commitments directly: the declared evening at home gives the way back.
    evening = start + timedelta(hours=6)
    session.add(
        PlannedLocationRow(place_id="home", start_at=evening, end_at=evening + timedelta(hours=12))
    )
    session.flush()

    version = replan(session, MotisClient(MOTIS_URL, timeout_seconds=60), now, TZ, reason="e2e")
    summary = version.summary
    assert version.state == "active", summary
    assert summary["violations"] == []
    travel = published_trips(session)
    outbound = [t for t in travel if t["destination"] == "ulb"]
    back = [t for t in travel if t["origin"] == "ulb"]
    assert outbound and outbound[0]["status"] == "routed", summary["issues"]
    assert back and back[0]["status"] == "routed"
    trip = outbound[0]
    # A class: 10 min tolerance + 10 min margin -> arrival at the official start at the latest.
    assert datetime.fromisoformat(trip["arrival"]) <= start
    assert datetime.fromisoformat(trip["event_start"]) == start  # official start shown (C18)
    assert trip["legs"] and any(leg["mode"] != "WALK" for leg in trip["legs"])
    blocks = list(
        session.scalars(
            select(PlanItemRow)
            .where(PlanItemRow.kind == "study")
            .where(PlanItemRow.version_id == version.id)
        )
    )
    assert back[0]["start"] == back[0]["departure"]
    busy = [
        (datetime.fromisoformat(t["start"]), datetime.fromisoformat(t["end"]))
        for t in (trip, back[0])
    ]
    busy.append((start, start + timedelta(hours=2)))
    for block in blocks:
        assert all(block.end_at <= low or block.start_at >= high for low, high in busy)
    assert sum((b.end_at - b.start_at).total_seconds() // 60 for b in blocks) == 180
