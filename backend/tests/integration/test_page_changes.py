"""A change made by hand in Home Assistant's page (issue #77) on a REAL PostgreSQL: applied at once
with the plan computed once, unless something else moves or Tempo chose a time."""

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.api.app import create_app
from tempo.application.requests import (
    Change,
    DecideIn,
    ProposeIn,
    Reply,
    active_requests,
    apply_together,
    prepare,
    settle,
    submit,
)
from tempo.assistant.catalog import OpContext, OpError
from tempo.config import Settings
from tempo.const import PAGE
from tempo.db.models import ActivityRow, PlanItemRow
from tempo.planning.service import replan
from tempo.transport.routing import RoutingUnavailableError
from tests.integration.conftest import reset
from tests.integration.test_history import do, history, state
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration

FREE = {  # the race's day, in the evening: nothing else is there
    "title": "Dentiste",
    "scheduling": "fixed",
    "start": "2026-12-12T20:00",
    "duration_minutes": 30,
    "travel_to": False,
    "travel_back": False,
}


def page(session: Session, routing: Any = None) -> OpContext:
    return OpContext(session, NOW, TZ, "ha", routing or FakeRouting(), user_id=PAGE)


def make(session: Session, name: str, /, **arguments: Any) -> tuple[Reply, uuid.UUID | None]:
    return submit(page(session), [Change(name=name, arguments=arguments)])


@pytest.fixture
def planned(session: Session) -> Session:
    seed(session)
    assert replan(session, FakeRouting(), NOW, TZ, reason="test").state == "active"
    return session


def study(session: Session) -> PlanItemRow:
    """A session of study still to come."""
    return session.scalars(
        select(PlanItemRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(ActivityRow.kind == "study", PlanItemRow.state == "planned")
        .order_by(PlanItemRow.start_at)
    ).first()  # type: ignore[return-value]


def test_a_simple_change_is_applied_at_once(planned: Session) -> None:
    reply, change = make(planned, "create_event", **FREE)
    assert (reply.status, reply.asks) == ("completed", False)
    [line, *older] = history(planned)
    assert (line["id"], line["undoable"], line["actor"]) == (str(change), True, "ha")
    assert "Dentiste" in line["text"] and not older


def test_it_asks_when_a_session_moves(planned: Session) -> None:
    held = study(planned)
    start = held.start_at.astimezone(TZ)
    before = state(planned)
    reply, change = make(planned, "create_event", **FREE | {"start": f"{start:%Y-%m-%dT%H:%M}"})
    assert (reply.status, reply.asks, change) == ("pending_confirmation", True, None)
    assert state(planned) == before and reply.display[0]["data"]["days"]
    assert reply.proposal_id
    decision = DecideIn(proposal_id=uuid.UUID(reply.proposal_id), approve=True)
    done, change = settle(page(planned), decision)
    assert done.status == "completed" and history(planned)[0]["id"] == str(change)


def test_a_preview_refused_changes_nothing(planned: Session) -> None:
    before = state(planned)
    reply, _ = make(planned, "create_event", title="Bricolage", kind="task", duration_minutes=60)
    assert reply.proposal_id
    decision = DecideIn(proposal_id=uuid.UUID(reply.proposal_id), approve=False)
    done, change = settle(page(planned), decision)
    assert (done.status, change, state(planned)) == ("rejected", None, before)
    with pytest.raises(OpError, match="n'attend pas ou plus"):
        settle(page(planned), decision)


def test_it_asks_when_tempo_chose_the_time(planned: Session) -> None:
    reply, _ = make(planned, "create_event", title="Bricolage", kind="task", duration_minutes=60)
    assert reply.asks and not reply.problems


def test_it_asks_for_a_new_problem(planned: Session) -> None:
    # At the time of the race.
    reply, _ = make(planned, "create_event", **FREE | {"start": "2026-12-12T10:00"})
    assert reply.asks and reply.problems


def test_a_title_changed_does_not_ask(planned: Session) -> None:
    training = planned.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
    reply, change = make(planned, "update_event", activity_id=str(training.id), title="Côtes")
    assert (reply.status, reply.asks) == ("completed", False) and change


def test_an_undo_follows_the_same_rule(planned: Session) -> None:
    before = state(planned)
    _, added = make(planned, "create_event", **FREE)
    reply, _ = make(planned, "undo_change", change_id=str(added))
    assert reply.status == "completed"
    assert state(planned)["activity"] == before["activity"]
    assert history(planned)[0]["undone_by"] == "ha"
    task = do(planned, "create_event", title="Bricolage", kind="task", duration_minutes=60)
    replan(planned, FakeRouting(), NOW, TZ, reason="test")
    do(planned, "cancel_event", activity_id=task["activity"]["id"])
    replan(planned, FakeRouting(), NOW, TZ, reason="test")
    reply, _ = make(planned, "undo_change", change_id=history(planned)[0]["id"])
    assert reply.asks  # its session is placed again


def test_a_new_request_replaces_the_page_s_own(planned: Session) -> None:
    claude = OpContext(planned, NOW, TZ, "claude", FakeRouting(), user_id="claude")
    prepare(claude, ProposeIn(changes=[Change(name="create_event", arguments=FREE)]))
    task = {"kind": "task", "duration_minutes": 60}
    first, _ = make(planned, "create_event", title="Premier", **task)
    second, _ = make(planned, "create_event", title="Second", **task)
    assert "Second" in second.text and "Premier" not in second.text
    [waiting] = active_requests(page(planned))
    assert str(waiting.id) == second.proposal_id != first.proposal_id
    assert len(active_requests(claude)) == 1
    # Open on the user's screen, it is not told elsewhere; Claude's is.
    [told] = do(planned, "list_proposals")["proposals"]
    assert told["requested_by"] == "claude"


def test_a_refusal_changes_nothing(planned: Session) -> None:
    before = state(planned)
    with pytest.raises(OpError, match=r"^un événement fixe a besoin d'un début"):
        make(planned, "create_event", title="Dentiste", scheduling="fixed")
    assert state(planned) == before


def test_no_plan_no_change(planned: Session) -> None:
    class Down(FakeRouting):
        def route(self, *args: Any, **kwargs: Any) -> Any:
            raise RoutingUnavailableError("down")

    before = state(planned)
    away = FREE | {"place_id": "club", "travel_to": True, "travel_back": True}
    with pytest.raises(OpError, match="routage indisponible"):
        submit(page(planned, Down()), [Change(name="create_event", arguments=away)])
    assert state(planned) == before


def test_two_operations_are_one_line(planned: Session) -> None:
    before = state(planned)
    held = study(planned)
    start, end = (t.astimezone(TZ) for t in (held.start_at, held.end_at))
    slot = {"from": f"{start:%Y-%m-%dT%H:%M}", "to": f"{end:%Y-%m-%dT%H:%M}"}
    activity = str(held.activity_id)
    condition = {"activity_id": activity, "wanted": False, "strict": True, "ranges": [slot]}
    gesture = [
        Change(name="update_event", arguments={"activity_id": activity, "notes": "au calme"}),
        Change(name="set_condition", arguments=condition),
    ]
    change = apply_together(page(planned), gesture)
    [line] = history(planned)
    assert line["id"] == str(change)
    make(planned, "undo_change", change_id=str(change))
    assert state(planned)["slot"] == before["slot"]


# --- the routes ---

TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def api(database_url: str, engine: Engine) -> Iterator[TestClient]:
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    app.state.clock = lambda: NOW
    with TestClient(app) as client, Session(engine) as session:
        seed(session)
        session.commit()
        app.state.routing = FakeRouting()
        yield client
    reset(engine)


def test_the_routes_make_show_and_decide(api: TestClient) -> None:
    assert api.post("/v1/changes", json={}).status_code == 401
    simple = {"changes": [{"name": "create_event", "arguments": FREE}]}
    made = api.post("/v1/changes", json=simple | {"at_once": True}, headers=AUTH).json()
    assert made["status"] == "completed" and "Dentiste" in made["text"]
    undo = {"changes": [{"name": "undo_change", "arguments": {"change_id": made["change_id"]}}]}
    shown = api.post("/v1/changes", json=undo, headers=AUTH).json()  # the first plan: it asks
    assert shown["status"] == "pending_confirmation" and shown["days"]
    path = f"/v1/changes/{shown['proposal_id']}"
    assert api.post(path, json={"approve": True}, headers=AUTH).json()["status"] == "completed"
    again = api.post(path, json={"approve": True}, headers=AUTH)
    assert again.status_code == 422 and "n'attend pas ou plus" in again.json()["detail"]
    wrong = {"changes": [{"name": "create_event", "arguments": {"title": ""}}]}
    refused = api.post("/v1/changes", json=wrong, headers=AUTH)
    assert refused.status_code == 422 and "title" in refused.json()["detail"]
