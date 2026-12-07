"""Tempo's MCP server (``/mcp``, step 7.3.2) with the official ``mcp`` client over real HTTP
(uvicorn + PostgreSQL): the read operations of the catalogue, as ``/v1/operations`` serves them,
to Claude's token only (user's decisions of 07/12)."""

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy.engine import Engine

from tempo.api.app import create_app
from tempo.assistant.catalog import CATALOG
from tempo.config import Settings
from tests.integration.conftest import reset

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
CLAUDE = "K" + TOKEN[1:]
HA = "A" + TOKEN[1:]


@pytest.fixture
def server(database_url: str, engine: Engine) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(
        api_token=TOKEN, ha_token=HA, claude_token=CLAUDE, database_url=database_url
    )
    instance = uvicorn.Server(
        uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not instance.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(timeout=10)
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

    async def scenario() -> None:
        async with connect(server, CLAUDE) as client:
            tools = (await client.list_tools()).tools
            # The read operations, as /v1/operations publishes them (name, words, schema).
            reads = [op for op in published if not op["mutates"]]
            assert [(t.name, t.description, t.input_schema) for t in tools] == [
                (op["name"], op["description"], op["input_schema"]) for op in reads
            ]
            listed = await client.call_tool("list_places", {})
            assert not listed.is_error
            assert listed.structured_content == places
            assert json.loads(listed.content[0].text) == places  # type: ignore[union-attr]
            # A change is not served (step 7.3.2 S2: reads only), a wrong input is an error.
            assert CATALOG["upsert_place"].mutates
            for name, arguments in (("upsert_place", {"place_id": "x"}), ("free_time", {})):
                refused = await client.call_tool(name, arguments)
                assert refused.is_error

    asyncio.run(scenario())


def test_mcp_opens_to_claude_token_only(server: str) -> None:
    probe: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    for token, code in ((None, 401), ("w" * 40, 401), (TOKEN, 403), (HA, 403)):
        headers = {"Accept": "application/json, text/event-stream"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        answer = httpx2.post(f"{server}/mcp", json=probe, headers=headers)
        assert answer.status_code == code, (token, answer.text)
    # Claude's token still opens nothing of the REST API.
    with TestClient(create_app(Settings(api_token=TOKEN, claude_token=CLAUDE))) as rest:
        status = rest.get("/v1/status", headers={"Authorization": f"Bearer {CLAUDE}"})
        assert status.status_code == 403
