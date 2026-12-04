"""A service authorised by the token (the coach's) writes its own elements through the
operations of the API on a REAL PostgreSQL: source + external identifier, created, updated
without duplicate, deleted, its order and suggested day, protected elements kept."""

import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.db.models import ActivityRow, ConditionRow, NotificationRow, ProposalRow
from tempo.planning.proposals import decide
from tests.integration.conftest import reset

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 8, tzinfo=TZ)  # Monday
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WEEK = {"window_start": "2026-12-07T00:00", "window_end": "2026-12-14T00:00"}


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


@pytest.fixture
def api(database_url: str, sessions: sessionmaker[Session]) -> Iterator[TestClient]:
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.clock = lambda: NOW
    with TestClient(app) as client:
        yield client


def call(api: TestClient, name: str, **arguments: Any) -> Any:
    response = api.post(f"/v1/operations/{name}", json=arguments, headers=AUTH)
    return response.json()["result"] if response.status_code == 200 else response.json()["detail"]


def send(api: TestClient, external_id: str, **fields: Any) -> Any:
    """The coach's session ``external_id``: a training in the week, its fields over these."""
    session = {"source": "coach", "title": "Footing", "kind": "training", "scheduling": "flexible"}
    return call(api, "create_event", external_id=external_id, **session | WEEK | fields)


def conditions(sessions: sessionmaker[Session], activity_id: str) -> list[tuple[bool, Any]]:
    """The coach's conditions of an activity: (wanted, ranges)."""
    with sessions() as s:
        found = s.scalars(
            select(ConditionRow).where(
                ConditionRow.activity_id == uuid.UUID(activity_id), ConditionRow.source == "coach"
            )
        )
        return sorted(((c.wanted, c.ranges) for c in found), key=lambda c: c[0])


def test_a_service_creates_updates_and_deletes_its_elements(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    first = send(api, "m1#1", duration_minutes=60, suggested_day="2026-12-09")
    assert first["outcome"] == "created" and first["activity"]["status"] == "active"
    vma = first["activity"]["id"]
    assert conditions(sessions, vma) == [(True, [{"days": [2]}])]
    # Its duration uncertain: it waits to be confirmed; its order names the session before.
    second = send(
        api,
        "m1#2",
        title="Fractionné",
        suggested_day="2026-12-11",
        suggested_time="18:00",
        after=["m1#1"],
    )
    assert second["outcome"] == "created" and second["activity"]["status"] == "to_confirm"
    interval = second["activity"]["id"]
    assert conditions(sessions, interval) == [
        (False, [{"after": vma}]),
        (True, [{"days": [4]}]),
        (True, [{"days": [4], "start": "18:00"}]),
    ]
    # Sent again: updated in place, never duplicated.
    again = send(api, "m1#1", duration_minutes=75, suggested_day="2026-12-09")
    assert again["outcome"] == "updated" and again["activity"]["id"] == vma
    assert again["activity"]["duration_minutes"] == 75
    same = send(api, "m1#1", duration_minutes=75, suggested_day="2026-12-09")
    assert same["outcome"] == "unchanged"
    with sessions() as s:
        assert len(s.scalars(select(ActivityRow).where(ActivityRow.source == "coach")).all()) == 2
    assert "inconnu" in send(api, "m1#3", duration_minutes=30, after=["m9#9"])
    assert "ical" in send(api, "m1#3", source="ical", duration_minutes=30)
    # Deleted with what names it: the order of the next session goes.
    assert call(api, "delete_event", source="coach", external_id="m1#1")["deleted"] == vma
    assert conditions(sessions, interval) == [
        (True, [{"days": [4]}]),
        (True, [{"days": [4], "start": "18:00"}]),
    ]
    assert "inconnu" in call(api, "delete_event", source="coach", external_id="m1#1")


def test_an_element_the_user_changed_is_kept_and_the_change_proposed(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    created = send(api, "m1#1", duration_minutes=60, suggested_day="2026-12-09")["activity"]
    assert call(api, "update_event", activity_id=created["id"], notes="ma version")
    for _ in range(2):  # the same version sent twice: one proposal
        changed = send(api, "m1#1", duration_minutes=90, suggested_day="2026-12-10")
        assert changed["outcome"] == "proposed"
        assert changed["activity"]["duration_minutes"] == 60
    with sessions() as s:
        proposal = s.scalars(select(ProposalRow)).one()
        assert proposal.kind == "coach_plan_change"
        assert proposal.title == "« coach » a modifié « Footing » (10/12)"
        decide(s, proposal.id, True, actor="assistant", now=NOW, tz=TZ)
        s.commit()
        row = s.get_one(ActivityRow, uuid.UUID(created["id"]))
        assert (row.duration_minutes, row.notes, row.user_modified) == (90, "", False)
    assert conditions(sessions, created["id"]) == [(True, [{"days": [3]}])]
    # Removed by the service after the user changed it again: kept, the user told.
    call(api, "update_event", activity_id=created["id"], notes="ma version")
    assert call(api, "delete_event", source="coach", external_id="m1#1")["kept"] is True
    with sessions() as s:
        assert s.get(ActivityRow, uuid.UUID(created["id"])) is not None
        assert any(n.kind == "coach_plan_conflict" for n in s.scalars(select(NotificationRow)))
