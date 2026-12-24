"""Tempo's MCP server (``/mcp``, step 7.3.2) with the official ``mcp`` client over real HTTP
(uvicorn + PostgreSQL): the read operations of the catalogue, as ``/v1/operations`` serves them,
to Claude's token only (user's decisions of 07/12)."""

import asyncio
import json
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.api.app import create_app
from tempo.application.requests import (
    DecideIn,
    ProposeIn,
    active_requests,
    confirm,
    decide_request,
    prepare,
)
from tempo.assistant.catalog import CATALOG, OpContext
from tempo.config import Settings
from tempo.db.models import PlaceRow, ScheduleVersion
from tests.integration.conftest import reset, residences
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
CLAUDE = "K" + TOKEN[1:]
HA = "A" + TOKEN[1:]


@contextmanager
def serve(app: FastAPI) -> Iterator[str]:
    """``app`` over real HTTP (uvicorn on a free port), stopped at the end."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    instance = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not instance.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        instance.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def server(database_url: str, engine: Engine) -> Iterator[str]:
    settings = Settings(
        api_token=TOKEN, ha_token=HA, claude_token=CLAUDE, database_url=database_url
    )
    app = create_app(settings)
    app.state.routing = FakeRouting()  # journeys of a previewed plan, without MOTIS
    with serve(app) as base:
        yield base
    reset(engine)


def connect(base: str, token: str) -> Client:
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30)
    return Client(streamable_http_client(f"{base}/mcp", http_client=http))


def test_claude_reads_tempo_through_mcp(server: str) -> None:
    with httpx2.Client(base_url=server, headers={"Authorization": f"Bearer {TOKEN}"}) as rest:
        published = rest.get("/v1/operations").json()
        rest.post(
            "/v1/operations/upsert_place",
            json={"place_id": "campus", "name": "Campus", "latitude": 50.85, "longitude": 4.35},
        ).raise_for_status()
        places = rest.post("/v1/operations/list_places", json={}).json()["result"]
        rest_error = rest.post("/v1/operations/free_time", json={}).json()["detail"]

    async def scenario() -> None:
        async with connect(server, CLAUDE) as client:
            tools = (await client.list_tools()).tools
            # The read operations, as /v1/operations publishes them (name, words, schema).
            reads = [op for op in published if not op["mutates"]]
            served = [t for t in tools if t.name not in {"propose_changes", "confirm_changes"}]
            assert [(t.name, t.description, t.input_schema) for t in served] == [
                (op["name"], op["description"], op["input_schema"]) for op in reads
            ]
            # The changes of a request, each with the arguments of its operation (#74).
            (propose,) = (t for t in tools if t.name == "propose_changes")
            offered = {
                change["properties"]["name"]["const"]: change["properties"]["arguments"]
                for change in propose.input_schema["$defs"]["Change"]["oneOf"]
            }
            changes = {op["name"] for op in published if op["mutates"]} - {"plan_now"}
            assert set(offered) == changes
            create = next(op for op in published if op["name"] == "create_event")["input_schema"]
            assert offered["create_event"]["properties"] == create["properties"]
            guessed = await client.call_tool(
                "propose_changes", {"changes": [{"name": "add_study", "arguments": {}}]}
            )
            assert guessed.is_error
            assert "opération inconnue : add_study" in guessed.content[0].text  # type: ignore[union-attr]
            assert "create_event" in guessed.content[0].text  # type: ignore[union-attr]
            listed = await client.call_tool("list_places", {})
            assert not listed.is_error
            assert listed.structured_content == places
            assert json.loads(listed.content[0].text) == places  # type: ignore[union-attr]
            # A change is not served as such (it is proposed), a wrong input is an error.
            assert CATALOG["upsert_place"].mutates
            for name in ("upsert_place", "decide_proposal", "plan_now"):
                refused = await client.call_tool(name, {})
                assert refused.is_error
            # A wrong input gives the message of /v1/operations.
            wrong = await client.call_tool("free_time", {})
            assert wrong.is_error
            assert wrong.content[0].text == rest_error  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_mcp_opens_to_claude_token_only(server: str) -> None:
    probe: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    cases: list[tuple[bytes | None, int]] = [
        (None, 401),
        (b"Bearer " + b"w" * 40, 401),
        (b"Bearer \xff\xfe", 401),
        (f"Basic {CLAUDE}".encode(), 401),
        (f"Bearer {TOKEN}".encode(), 403),
        (f"Bearer {HA}".encode(), 403),
    ]
    for authorization, code in cases:
        headers = {b"Accept": b"application/json, text/event-stream"}
        if authorization is not None:
            headers[b"Authorization"] = authorization
        answer = httpx2.post(f"{server}/mcp", json=probe, headers=headers)
        assert answer.status_code == code, (authorization, answer.text)
    # Claude's token still opens nothing of the REST API.
    with TestClient(create_app(Settings(api_token=TOKEN, claude_token=CLAUDE))) as rest:
        status = rest.get("/v1/status", headers={"Authorization": f"Bearer {CLAUDE}"})
        assert status.status_code == 403


def test_an_empty_claude_token_opens_nothing() -> None:
    """An empty secret names no client: no request reaches /mcp (review of 462b9d6)."""
    probe: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    with TestClient(create_app(Settings(api_token=TOKEN, claude_token=""))) as client:
        for authorization in ("Bearer ", "Bearer"):
            answer = client.post(
                "/mcp",
                json=probe,
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": authorization,
                },
            )
            assert answer.status_code == 401, (authorization, answer.text)


def test_a_read_after_claude_s_preview_makes_it_lapse(server: str, engine: Engine) -> None:
    """#44 (user's decision of 21/12): Tempo does not see Claude's messages, so a text Claude
    reads after its preview (an agenda title) cannot confirm it: any other call of Claude's
    makes the preview lapse. Prepared and shown again, it is confirmed."""
    with Session(engine) as session:  # a residence, for a plan to preview
        session.add(PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612))
        session.flush()
        residences(session, "home")
        session.commit()
    place = {"place_id": "campus", "name": "Campus", "latitude": 50.85, "longitude": 4.35}
    change = {"changes": [{"name": "upsert_place", "arguments": place}]}

    async def scenario() -> None:
        async with connect(server, CLAUDE) as client:
            first = await client.call_tool("propose_changes", change)
            proposal = (first.structured_content or {})["proposal_id"]
            assert not (await client.call_tool("list_places", {})).is_error
            trapped = await client.call_tool(
                "confirm_changes", {"proposal_id": proposal, "approve": True}
            )
            assert trapped.is_error
            assert "prépare-la et montre-la de nouveau" in trapped.content[0].text  # type: ignore[union-attr]
            again = await client.call_tool("propose_changes", change)
            done = await client.call_tool(
                "confirm_changes",
                {"proposal_id": (again.structured_content or {})["proposal_id"], "approve": True},
            )
            assert (done.structured_content or {})["status"] == "completed", done.content

    asyncio.run(scenario())
    with Session(engine) as session:
        assert sorted(session.scalars(select(PlaceRow.id))) == ["campus", "home"]


def test_claude_changes_wait_for_the_user_s_yes_given_to_claude(
    server: str, engine: Engine
) -> None:
    """User's decisions of 08/12: Claude's changes are never applied directly; they wait as a
    preview, confirmed where the request was made (to Claude, after the user's yes), valid
    15 min; Claude decides only its own requests."""
    with Session(engine) as session:  # a residence, for a plan to preview
        session.add(PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612))
        session.flush()
        residences(session, "home")
        session.commit()
    place = {"place_id": "campus", "name": "Campus", "latitude": 50.85, "longitude": 4.35}
    rest = httpx2.Client(base_url=server, headers={"Authorization": f"Bearer {TOKEN}"})

    def plan_versions() -> int:
        with Session(engine) as session:
            return len(list(session.scalars(select(ScheduleVersion))))

    def places() -> list[Any]:
        return list(rest.post("/v1/operations/list_places", json={}).json()["result"]["places"])

    async def scenario() -> None:
        async with connect(server, CLAUDE) as client:
            assert "confirm_changes" in (client.instructions or "")
            names = {tool.name for tool in (await client.list_tools()).tools}
            assert {"propose_changes", "confirm_changes"} <= names
            assert not names & {name for name, op in CATALOG.items() if op.mutates}

            preview = await client.call_tool(
                "propose_changes", {"changes": [{"name": "upsert_place", "arguments": place}]}
            )
            assert not preview.is_error, preview.content
            waiting = preview.structured_content or {}
            assert waiting["status"] == "pending_confirmation", waiting
            assert "Campus" in waiting["text"]
            assert [p["id"] for p in places()] == ["home"]  # nothing applied before the yes

            refused = await client.call_tool(
                "confirm_changes", {"proposal_id": waiting["proposal_id"], "approve": False}
            )
            assert (refused.structured_content or {})["status"] == "rejected"
            assert [p["id"] for p in places()] == ["home"]

            again = await client.call_tool(
                "propose_changes", {"changes": [{"name": "upsert_place", "arguments": place}]}
            )
            proposal = (again.structured_content or {})["proposal_id"]
            done = await client.call_tool(
                "confirm_changes", {"proposal_id": proposal, "approve": True}
            )
            assert (done.structured_content or {})["status"] == "completed", done.content
            assert [p["id"] for p in places()] == ["campus", "home"]

            # Decided once; an unknown request (or another owner's) is not Claude's to decide.
            for proposal_id in (proposal, "00000000-0000-0000-0000-000000000000"):
                other = await client.call_tool(
                    "confirm_changes", {"proposal_id": proposal_id, "approve": True}
                )
                assert other.is_error
            # Only changes: no re-plan (one without options would be applied), no consultation,
            # no decision; told, not an internal error.
            for name, arguments in (
                ("plan_now", {}),
                ("plan_now", {"mode": "global"}),
                ("list_places", {}),
                ("decide_proposal", {"proposal_id": proposal, "approve": True}),
            ):
                kept = await client.call_tool(
                    "propose_changes", {"changes": [{"name": name, "arguments": arguments}]}
                )
                assert kept.is_error, name
                assert "Internal Server Error" not in kept.content[0].text  # type: ignore[union-attr]
            # A new request joins the one waiting: the first is replaced, decided no more.
            first = await client.call_tool(
                "propose_changes",
                {"changes": [{"name": "upsert_place", "arguments": {**place, "name": "Gare"}}]},
            )
            second = await client.call_tool(
                "propose_changes",
                {"changes": [{"name": "upsert_place", "arguments": {**place, "name": "Unif"}}]},
            )
            replaced = (first.structured_content or {})["proposal_id"]
            joined = second.structured_content or {}
            assert joined["proposal_id"] != replaced and "Gare" in joined["text"]
            stale = await client.call_tool(
                "confirm_changes", {"proposal_id": replaced, "approve": True}
            )
            assert stale.is_error
            # Home Assistant shows the request as Claude's, to be confirmed with Claude.
            listed = rest.post("/v1/operations/list_proposals", json={}).json()["result"]
            assert [p.get("requested_by") for p in listed["proposals"]] == ["claude"]
            # (a request of Lia carries no requested_by: test_assistant_characterization)
            # A re-plan the user asks for waits too, even alone and local (08/12).
            await client.call_tool(
                "confirm_changes", {"proposal_id": joined["proposal_id"], "approve": False}
            )
            versions = plan_versions()
            replaced = None
            for plan in ({}, {"mode": "global"}, {}):
                replan = await client.call_tool("propose_changes", {"plan": plan})
                waiting = replan.structured_content or {}
                assert waiting.get("status") == "pending_confirmation", replan.content
                assert waiting["proposal_id"] != replaced  # a new preview joins the waiting one
                replaced = waiting["proposal_id"]
                assert plan_versions() == versions
            assert waiting["text"].startswith("Aperçu à confirmer. Recalcul de tout le planning.")
            applied = await client.call_tool(
                "confirm_changes", {"proposal_id": waiting["proposal_id"], "approve": True}
            )
            assert (applied.structured_content or {})["status"] == "completed", applied.content
            assert plan_versions() > versions
            for body in ({"plan": {"dry_run": True}}, {}):
                assert (await client.call_tool("propose_changes", body)).is_error
            # A change that fails stops the batch: nothing waits, the error is told.
            failed = await client.call_tool(
                "propose_changes",
                {"changes": [{"name": "delete_place", "arguments": {"place_id": "nowhere"}}]},
            )
            assert failed.is_error

    try:
        asyncio.run(scenario())
    finally:
        rest.close()


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    yield engine
    reset(engine)


def test_a_decision_taken_meanwhile_is_seen(clean: Engine) -> None:
    """Two decisions on one request at once (review of cd580cb): the second sees the first
    under the row's lock; a refusal is never followed by an application."""
    with Session(clean) as session:
        session.add(PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612))
        session.flush()
        residences(session, "home")
        session.commit()
    place = {"place_id": "gare", "name": "Gare", "latitude": 50.85, "longitude": 4.36}

    def context(session: Session) -> OpContext:
        now = datetime.now(UTC)
        tz = ZoneInfo("Europe/Brussels")
        return OpContext(session, now, tz, "claude", FakeRouting(), user_id="claude")

    with Session(clean) as session, session.begin():
        changes = {"changes": [{"name": "upsert_place", "arguments": place}]}
        reply = prepare(context(session), ProposeIn.model_validate(changes))
    assert reply.proposal_id is not None, reply.text
    proposal = uuid.UUID(reply.proposal_id)
    with Session(clean) as late, late.begin():
        seen = context(late)
        (row,) = active_requests(seen)  # read before the refusal
        with Session(clean) as first, first.begin():
            refusal = DecideIn(proposal_id=proposal, approve=False)
            assert confirm(context(first), refusal)[0] == "rejected"
        status, _ = decide_request(seen, row, DecideIn(proposal_id=proposal, approve=True))
        assert status == "interrupted"
    with Session(clean) as session:
        assert session.get(PlaceRow, "gare") is None
