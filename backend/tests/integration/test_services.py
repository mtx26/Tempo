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
from tempo.db.models import ActivityRow, ConditionRow, NotificationRow, PlaceRow, ProposalRow
from tempo.planning.proposals import decide
from tempo.planning.service import build_input
from tests.integration.conftest import reset, residences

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


def window(activity: dict[str, Any]) -> tuple[int, int, int, int]:
    """The local day and hour its window starts and ends."""
    start, end = (
        datetime.fromisoformat(activity[key]).astimezone(TZ)
        for key in ("window_start", "window_end")
    )
    return start.day, start.hour, end.day, end.hour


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
    # Unknown or already deleted: nothing to do.
    assert call(api, "delete_event", source="coach", external_id="m1#1") == {"outcome": "absent"}


def test_an_element_the_user_changed_is_kept_and_the_change_proposed(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    created = send(api, "m1#1", duration_minutes=60, suggested_day="2026-12-09")["activity"]
    assert call(api, "update_event", activity_id=created["id"], notes="ma version")
    for outcome in ("proposed", "unchanged"):  # the same version sent twice: one proposal
        changed = send(api, "m1#1", duration_minutes=90, suggested_day="2026-12-10")
        assert changed["outcome"] == outcome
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


def test_a_session_to_confirm_names_its_activity(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    """#36: the question of an element waiting for its duration names its activity."""
    footing = send(api, "m1#2", suggested_day="2026-12-10")["activity"]
    with sessions() as s:
        told = s.scalars(select(NotificationRow)).one()
    assert (told.kind, told.message) == (
        "coach_plan_confirm",
        "Durée (et heure de départ pour une compétition) à préciser avant planification : "
        "Footing (10/12)",
    )
    assert told.subject == {"type": "duration", "activity": footing["id"]}


def test_a_confirmed_element_sent_again_unchanged_stays_as_the_user_confirmed_it(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    """Only a change of the service is proposed (never the user's own changes), and its
    approval writes the whole version, its order included."""
    vma = send(api, "m1#1", duration_minutes=60)["activity"]
    footing = send(api, "m1#2", suggested_day="2026-12-10")["activity"]
    with sessions() as s:
        told = s.scalars(select(NotificationRow)).one()
        assert (told.kind, told.title) == ("coach_plan_confirm", "Séances à confirmer")
        assert told.message.endswith(": Footing (10/12)")
    assert call(api, "confirm_activity", activity_id=footing["id"], duration_minutes=45)
    again = send(api, "m1#2", suggested_day="2026-12-10")
    assert again["outcome"] == "unchanged" and again["activity"]["status"] == "active"
    changed = send(api, "m1#2", suggested_day="2026-12-11", after=["m1#1"])
    assert changed["outcome"] == "proposed"
    with sessions() as s:
        proposal = s.scalars(select(ProposalRow)).one()
        decide(s, proposal.id, True, actor="assistant", now=NOW, tz=TZ)
        s.commit()
        row = s.get_one(ActivityRow, uuid.UUID(footing["id"]))
        assert (row.status, row.duration_minutes, row.user_modified) == ("to_confirm", None, False)
    assert conditions(sessions, footing["id"]) == [
        (False, [{"after": vma["id"]}]),
        (True, [{"days": [4]}]),
    ]


def test_an_approved_version_without_a_suggested_day_drops_the_suggested_day(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    created = send(api, "m1#1", duration_minutes=60, suggested_day="2026-12-09")["activity"]
    call(api, "update_event", activity_id=created["id"], notes="ma version")
    assert send(api, "m1#1", duration_minutes=60)["outcome"] == "proposed"
    with sessions() as s:
        decide(s, s.scalars(select(ProposalRow)).one().id, True, actor="a", now=NOW, tz=TZ)
        s.commit()
    assert conditions(sessions, created["id"]) == []


@pytest.mark.parametrize("protection", ["locked", "done", "cancelled"])
def test_a_locked_done_or_cancelled_element_is_kept(
    api: TestClient, sessions: sessionmaker[Session], protection: str
) -> None:
    created = send(api, "m1#1", duration_minutes=60)["activity"]
    with sessions() as s:
        row = s.get_one(ActivityRow, uuid.UUID(created["id"]))
        if protection == "locked":
            row.place(datetime(2026, 12, 8, 18, tzinfo=TZ), locked=True)
        else:
            row.status = protection
        s.commit()
    changed = send(api, "m1#1", duration_minutes=90)
    assert changed["outcome"] == "proposed"
    assert changed["activity"]["duration_minutes"] == 60
    assert call(api, "delete_event", source="coach", external_id="m1#1")["kept"] is True


def test_work_of_a_service(api: TestClient, sessions: sessionmaker[Session]) -> None:
    """Study or a task sent by a service: its element too, to confirm without its duration."""
    task = {"source": "coach", "kind": "task", "title": "Carnet", "splittable": False}
    first = call(api, "create_event", external_id="t1", duration_minutes=30, **task)
    assert first["outcome"] == "created" and first["activity"]["status"] == "active"
    again = call(api, "create_event", external_id="t1", duration_minutes=45, **task)
    assert again["outcome"] == "updated" and again["activity"]["id"] == first["activity"]["id"]
    unknown = call(api, "create_event", external_id="t2", **task)
    assert unknown["outcome"] == "created" and unknown["activity"]["status"] == "to_confirm"
    with sessions() as s:
        row = s.get_one(ActivityRow, uuid.UUID(first["activity"]["id"]))
        assert (row.source, row.source_ref, row.duration_minutes) == ("coach", "t1", 45)
        told = s.scalars(select(NotificationRow)).one()
        assert told.kind == "coach_plan_confirm" and told.message.endswith(": Carnet")


def test_fixed_events_and_races_of_a_service(
    api: TestClient, sessions: sessionmaker[Session]
) -> None:
    """Fixed with their times; a race without its start waits to be confirmed in the window of
    its day, the user told (as the coach's plan)."""
    fixed = {"source": "coach", "scheduling": "fixed"}
    meeting = call(
        api,
        "create_event",
        external_id="r0",
        title="Réunion",
        start="2026-12-08T19:00",
        end="2026-12-08T20:00",
        **fixed,
    )["activity"]
    assert (meeting["scheduling"], meeting["status"]) == ("fixed", "active")
    race = {"kind": "race", "title": "Cross", **fixed}
    timed = call(
        api, "create_event", external_id="r1", start="2026-12-12T10:00", duration_minutes=40, **race
    )["activity"]
    assert (timed["status"], window(timed)) == ("active", (12, 10, 12, 10))
    # The body coachbox sends (coach.py, ``element``): no start, no duration, its day.
    body = {
        "source": "coach",
        "external_id": "2026-12-07#3",
        "kind": "race",
        "title": "Cross régional",
        "notes": "Départ à confirmer",
        "scheduling": "fixed",
        "window_start": "2026-12-13T00:00",
        "window_end": "2026-12-14T00:00",
    }
    waiting = call(api, "create_event", **body)
    assert waiting["outcome"] == "created"
    assert (waiting["activity"]["status"], waiting["activity"]["duration_minutes"]) == (
        "to_confirm",
        None,
    )
    assert window(waiting["activity"]) == (13, 0, 14, 0)
    assert call(api, "create_event", **body)["outcome"] == "unchanged"
    confirmed = call(
        api,
        "confirm_activity",
        activity_id=waiting["activity"]["id"],
        duration_minutes=50,
        start="2026-12-13T10:30",
    )["activity"]
    assert (confirmed["status"], window(confirmed)) == ("active", (13, 10, 13, 11))
    no_window = {k: v for k, v in body.items() if not k.startswith("window")}
    assert "fenêtre" in call(api, "create_event", **no_window | {"external_id": "r4"})
    with sessions() as s:
        told = s.scalars(select(NotificationRow)).one()
    assert told.kind == "coach_plan_confirm" and told.message.endswith(": Cross régional")


@pytest.mark.parametrize(
    ("fields", "refused"),
    [
        ({"source": "coach"}, "ensemble"),
        ({"external_id": "x"}, "ensemble"),
        ({"suggested_day": "2026-12-09"}, "suggested_day"),
        ({"after": ["x"]}, "after"),
        ({"source": "coach", "external_id": "x", "suggested_time": "18:00"}, "suggested_time"),
        ({"source": "coach", "external_id": "x", "rrule": "FREQ=DAILY;COUNT=2"}, "rrule"),
        ({"source": "coach", "external_id": "x", "per": "week"}, "per"),
        ({"source": "coach", "external_id": "x", "locked": True}, "verrouill"),
    ],
)
def test_the_fields_of_a_service_go_together(
    api: TestClient, fields: dict[str, Any], refused: str
) -> None:
    footing = {"title": "Footing", "kind": "training", "scheduling": "flexible"}
    assert refused in call(api, "create_event", duration_minutes=30, **footing | WEEK | fields)


MOODLEBOX = "Mb4Qz8Lr2Wx6Tn0Kc5Vh9Jd3Fs7Pg1YeRa"


def test_moodlebox_writes_its_deadlines_as_tasks_and_marks_them_handed_in(
    database_url: str, sessions: sessionmaker[Session]
) -> None:
    """moodlebox, a service like coachbox with its own token (user's decision of 19/12): a
    deadline is a task of source ``moodle``; without an estimate it is kept but not planned,
    nor told as a session to confirm (#35); sent again with ``completed`` once handed in, the
    same task is done."""
    settings = Settings(api_token=TOKEN, moodlebox_token=MOODLEBOX, database_url=database_url)
    app = create_app(settings)
    app.state.clock = lambda: NOW
    with sessions() as s:
        s.add(PlaceRow(id="home", name="Maison", latitude=50.668, longitude=4.612))
        s.flush()
        residences(s, "home")
        s.commit()
    auth = {"Authorization": f"Bearer {MOODLEBOX}"}
    task = {"source": "moodle", "kind": "task", "title": "Rapport de TP", "splittable": True}
    task |= {"external_id": "assign-42", "deadline": "2026-12-11"}
    with TestClient(app) as client:
        created = client.post("/v1/operations/create_event", json=task, headers=auth)
        assert created.status_code == 200, created.text
        result = created.json()["result"]
        assert result["outcome"] == "created"
        activity = result["activity"]
        assert (activity["status"], activity["duration_minutes"]) == ("to_confirm", None)
        with sessions() as s:  # kept, never planned until estimated, nor told
            planned = build_input(s, NOW, TZ).data.activities
            assert activity["id"] not in {request.activity_id for request in planned}
            assert s.scalars(select(NotificationRow)).all() == []
        moved = client.post(
            "/v1/operations/create_event", json={**task, "deadline": "2026-12-12"}, headers=auth
        )
        assert moved.json()["result"]["outcome"] == "updated"
        with sessions() as s:  # a new version still to confirm, still not told
            assert s.scalars(select(NotificationRow)).all() == []
        coach = client.post(
            "/v1/operations/create_event", json={**task, "source": "coach"}, headers=auth
        )
        assert coach.status_code == 403  # only its own source
        done = client.post(
            "/v1/operations/create_event", json={**task, "completed": True}, headers=auth
        )
        assert done.status_code == 200, done.text
        assert done.json()["result"]["outcome"] == "completed"
        assert done.json()["result"]["activity"]["id"] == activity["id"]  # in place
        with sessions() as s:
            row = s.get_one(ActivityRow, uuid.UUID(activity["id"]))
            assert (row.source, row.source_ref, row.status) == ("moodle", "assign-42", "done")
        again = client.post(
            "/v1/operations/create_event", json={**task, "completed": True}, headers=auth
        )
        assert again.json()["result"]["outcome"] == "unchanged"
        listed = client.post("/v1/operations/list_activities", json={}, headers=auth)
        assert listed.status_code == 403  # nothing else
    assert "service" in call_without_source_completed(database_url)


def call_without_source_completed(database_url: str) -> str:
    """``completed`` belongs to a service's element: the conversation uses update_event."""
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.clock = lambda: NOW
    body = {"kind": "task", "title": "Rapport", "splittable": False, "completed": True}
    with TestClient(app) as client:
        refused = client.post("/v1/operations/create_event", json=body, headers=AUTH)
    assert refused.status_code == 422
    detail: str = refused.json()["detail"]
    return detail
