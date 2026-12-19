"""Architecture-review gaps on a REAL PostgreSQL: protected-activity conflicts, coach changes as
proposals, configurable departure reminders, conversational approve/reject/done."""

import uuid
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
from tempo.config import Settings
from tempo.db.models import (
    ActivityRow,
    NotificationRow,
    PhonePositionRow,
    ProposalRow,
)
from tempo.db.store import set_setting
from tempo.planning.service import replan
from tempo.worker.jobs import departure_job
from tests.integration.conftest import add_class, reset
from tests.integration.test_planning_service import published_trips, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def test_class_over_locked_training_or_race_is_surfaced(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        seed(s)
        training = s.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
        training.place(at(8, 18), locked=True)
        add_class(s, "late-tp", at(8, 17, 30), at(8, 19), "TP")
        add_class(s, "race-day", at(12, 9), at(12, 12), "TP")
        replan(s, FakeRouting(), NOW, TZ, reason="conflicts")
        s.commit()
        assert list(s.scalars(select(ProposalRow))) == []
        kinds = sorted(n.kind for n in s.scalars(select(NotificationRow)))
        assert {"fixed_conflict", "race_conflict"} <= set(kinds)


def test_coach_change_on_protected_session_becomes_a_proposal(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    pytest.importorskip("lia", reason="conversation through Lia (TEMPO_TEST_LIA_REPO)")
    from tests.integration.lia_pilot import converse
    from tests.integration.test_assistant import ScriptedModels, assistant, decision_turn

    session = {
        "source": "coach",
        "external_id": "m1#2",
        "kind": "training",
        "title": "Endurance fondamentale",
        "scheduling": "flexible",
        "window_start": "2026-12-07T00:00",
        "window_end": "2026-12-14T00:00",
        "suggested_day": "2026-12-11",
    }
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.clock = lambda: NOW
    with TestClient(app) as api:

        def send(minutes: int) -> Any:
            body = session | {"duration_minutes": minutes}
            return api.post("/v1/operations/create_event", json=body, headers=AUTH).json()

        row_id = uuid.UUID(send(75)["result"]["activity"]["id"])
        with sessions() as s:
            row = s.get_one(ActivityRow, row_id)
            row.notes, row.user_modified = "ma version", True
            s.commit()
        assert send(65)["result"]["outcome"] == "proposed"
        with sessions() as s:
            proposal = s.scalars(select(ProposalRow)).one()
            assert proposal.kind == "coach_plan_change"
            kept = s.get(ActivityRow, row_id)
            assert kept is not None and kept.notes == "ma version"  # not overwritten
        app.state.assistant = assistant(ScriptedModels(*decision_turn(str(proposal.id))))
        decided = converse(api, {"text": "oui, prends sa version"})
        assert decided["status"] == "completed", decided
    with sessions() as s:
        updated = s.get(ActivityRow, row_id)
        assert updated is not None and updated.duration_minutes == 65
        assert not updated.user_modified and "ma version" not in updated.notes


def test_departure_reminders_fire_once_per_threshold(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        seed(s)
        set_setting(s, "tracker_entity_id", "device_tracker.phone")
        set_setting(s, "reminder_minutes", [60, 15])
        replan(s, FakeRouting(), NOW, TZ, reason="r")
        s.commit()
        trip = next(t for t in published_trips(s) if t["destination"] == "campus")
    leave = datetime.fromisoformat(trip["start"])

    def check(minutes_before: int) -> None:
        now = (leave - timedelta(minutes=minutes_before)).astimezone(UTC)
        with sessions() as s:
            s.merge(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=50.668,
                    longitude=4.612,
                    accuracy_m=10,
                    observed_at=now,
                    received_at=now,
                )
            )
            s.commit()
        departure_job(sessions, FakeRouting(), now, TZ)

    for minutes in (50, 40, 10, 5):
        check(minutes)
    with sessions() as s:
        reminders = [
            n.message for n in s.scalars(select(NotificationRow)) if n.kind == "departure_reminder"
        ]
    # The departure time in the title (short notifications, 10/12).
    assert len(reminders) == 2 and all(r.startswith("Pars à ") for r in reminders)
