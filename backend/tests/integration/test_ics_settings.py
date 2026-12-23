"""University iCal URL saved from Home Assistant (``/v1/ics``): returned only by ``/v1/ics``
(shown in clear in the options, 08/12), never logged nor exposed to the operation catalogue or
the audit; the worker reads it from the database and synchronises a new URL at its next round."""

import json
import logging
from collections.abc import Iterator
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import tempo.worker.__main__ as worker
from tempo.api.app import create_app
from tempo.assistant.catalog import CATALOG
from tempo.config import Settings
from tempo.const import ICS_URL_SETTING
from tempo.db.models import AuditEntry
from tempo.db.store import get_setting
from tempo.worker.jobs import fetch_ics
from tests.integration.conftest import class_rows, reset
from tests.integration.test_worker import ICS_FEED, NOW, TZ, configure
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "k3yInTheUrl0f7heFeed"
URL = f"https://uni.example/ical/{SECRET}.ics"


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def api(database_url: str) -> TestClient:
    settings = Settings(api_token=SecretStr(TOKEN), database_url=SecretStr(database_url))
    return TestClient(create_app(settings))


def test_the_url_is_saved_returned_only_by_its_route_and_can_be_erased(
    sessions: sessionmaker[Session], database_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="tempo")
    with api(database_url) as client:
        assert client.get("/v1/ics").status_code == 401
        assert client.put("/v1/ics", json={"url": URL}).status_code == 401
        empty = {"configured": False, "url": None, "sync": None}
        assert client.get("/v1/ics", headers=AUTH).json() == empty
        saved = client.put("/v1/ics", headers=AUTH, json={"url": URL})
        assert saved.status_code == 200
        assert saved.json() == {"configured": True, "url": URL, "sync": None}
        assert client.get("/v1/ics", headers=AUTH).json()["url"] == URL
        seen = []
        # Every read of the catalogue (get_context, get_rules, get_history...): never the URL.
        assert {"get_context", "get_rules", "get_history"} <= set(CATALOG)
        for name, op in CATALOG.items():
            if not op.mutates:
                seen.append(client.post(f"/v1/operations/{name}", headers=AUTH, json={}).text)
        # Not a setting of the catalogue: update_settings cannot write it.
        other = {ICS_URL_SETTING: "https://other.example/feed.ics"}
        refused = client.post("/v1/operations/update_settings", headers=AUTH, json=other)
        assert refused.status_code == 422
    with sessions() as s:
        assert get_setting(s, ICS_URL_SETTING) == URL
        entries = [
            (a.actor, a.action, a.entity, a.entity_id, a.details)
            for a in s.scalars(select(AuditEntry))
        ]
        assert ("home_assistant", "update", "setting", ICS_URL_SETTING, {}) in entries
        seen.append(json.dumps(entries))
    assert all(SECRET not in text for text in seen)
    assert SECRET not in caplog.text
    with api(database_url) as client:
        erased = client.put("/v1/ics", headers=AUTH, json={"url": None})
        assert erased.json() == {"configured": False, "url": None, "sync": None}
    with sessions() as s:
        assert get_setting(s, ICS_URL_SETTING) is None


@pytest.mark.parametrize(
    "request_body",
    [
        {"json": {"url": f"webcal://uni.example/ical/{SECRET}.ics"}},
        {"json": {"url": f"uni.example/ical/{SECRET}.ics"}},
        {"json": {"url": ""}},
        {"json": {"url": URL, "token": SECRET}},
        {"json": {"url": [URL]}},
        {"json": URL},
        {"content": f'{{"url": "{URL}"', "headers": {"Content-Type": "application/json"}},
        {"content": URL},
    ],
)
def test_a_refused_url_is_never_quoted(
    sessions: sessionmaker[Session],
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    request_body: dict[str, Any],
) -> None:
    caplog.set_level(logging.DEBUG, logger="tempo")
    body = dict(request_body)
    headers = AUTH | body.pop("headers", {})
    with api(database_url) as client:
        response = client.put("/v1/ics", headers=headers, **body)
    assert response.status_code == 422
    assert SECRET not in response.text and SECRET not in caplog.text
    with sessions() as s:
        assert get_setting(s, ICS_URL_SETTING) is None


def test_a_new_url_is_synchronised_at_the_next_worker_round(
    sessions: sessionmaker[Session],
    database_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG, logger="tempo")
    configure(sessions)
    downloads: list[str] = []
    answer = {"status": 200}

    def serve(request: httpx2.Request) -> httpx2.Response:
        downloads.append(str(request.url))
        return httpx2.Response(answer["status"], content=ICS_FEED)

    # The test host is not resolvable: accept it, keep every other fetch_ics guard.
    monkeypatch.setattr(
        worker, "fetch_ics", lambda http, url: fetch_ics(http, url, host_check=lambda _: True)
    )
    routing = FakeRouting()
    with (
        api(database_url) as client,
        httpx2.Client(transport=httpx2.MockTransport(serve)) as http,
    ):

        def tick(due_ics: bool, previous: str | None) -> str | None:
            return worker.tick(sessions, http, routing, TZ, NOW, due_ics, False, previous)

        assert tick(True, None) is None and downloads == []  # no URL: nothing downloaded
        client.put("/v1/ics", headers=AUTH, json={"url": URL})
        url = tick(False, None)  # a new URL: synchronised before the iCal interval elapses
        assert url == URL and downloads == [URL]
        with sessions() as s:
            assert len(class_rows(s)) == 3
        sync = client.get("/v1/ics", headers=AUTH).json()["sync"]
        assert sync["name"] == "ics_sync" and sync["status"] == "ok"
        assert sync["last_error"] is None and sync["last_success"] is not None
        assert tick(False, url) == URL and len(downloads) == 1  # same URL: waits its interval
        answer["status"] = 500
        assert tick(True, url) == URL and len(downloads) == 2
        failed = client.get("/v1/ics", headers=AUTH).json()
        assert failed["configured"] is True
        assert failed["sync"]["status"] == "error" and failed["sync"]["last_error"] == "JobError"
        client.put("/v1/ics", headers=AUTH, json={"url": None})
        assert tick(True, url) is None and len(downloads) == 2  # erased: no more downloads
    assert SECRET not in caplog.text


def test_a_database_outage_keeps_the_previous_url_and_the_round_goes_on() -> None:
    """The URL is read outside the jobs: an outage must not stop the worker loop, each job
    records its own failure as before."""
    down = sessionmaker(create_engine("postgresql+psycopg://tempo@127.0.0.1:1/tempo"))
    with httpx2.Client(transport=httpx2.MockTransport(lambda _: httpx2.Response(500))) as http:
        assert worker.tick(down, http, FakeRouting(), TZ, NOW, True, True, URL) == URL
