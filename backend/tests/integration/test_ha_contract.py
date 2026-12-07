"""Contract test: the REAL Home Assistant integration client (``../tempo-homeassistant``
``custom_components/tempo/api.py``) against the REAL backend (uvicorn + PostgreSQL).

Requires TEMPO_TEST_DATABASE_URL and TEMPO_TEST_HA_REPO (path of the integration repository);
SKIPPED otherwise. Catches any drift between the two repositories (paths, payloads, statuses).
"""

import asyncio
import importlib.util
import os
import socket
import sys
import threading
import time
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import uvicorn
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.db.store import notify
from tempo.planning.service import replan
from tests.integration.conftest import reset
from tests.test_engine import Timetable

HA_REPO = os.environ.get("TEMPO_TEST_HA_REPO")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not HA_REPO, reason="TEMPO_TEST_HA_REPO not set: contract not tested"),
]
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"


def load_client_module() -> Any:
    assert HA_REPO is not None
    folder = Path(HA_REPO) / "custom_components" / "tempo"
    package = types.ModuleType("tempo_ha")
    package.__path__ = [str(folder)]
    sys.modules["tempo_ha"] = package
    for name in ("const", "api"):
        spec = importlib.util.spec_from_file_location(f"tempo_ha.{name}", folder / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"tempo_ha.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["tempo_ha.api"]


@pytest.fixture
def server(database_url: str, engine: Engine) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    app = create_app(Settings(api_token=TOKEN, database_url=database_url))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not instance.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(timeout=10)
    reset(engine)


ENGINE: list[Engine] = []


def test_every_client_call_matches_the_backend(server: str, engine: Engine) -> None:
    ENGINE[:] = [engine]
    api_module = load_client_module()
    import aiohttp

    async def scenario() -> None:
        async with aiohttp.ClientSession() as http:
            bad = api_module.TempoApiClient(http, server, "x" * 40)
            with pytest.raises(api_module.TempoAuthError):
                await bad.status()
            client = api_module.TempoApiClient(http, server, TOKEN)
            assert (await client.health())["status"] == "ok"
            assert "version" in await client.status()
            op = client.operation
            await op(
                "upsert_place",
                {"place_id": "home", "name": "Kot", "latitude": 50.67, "longitude": 4.61},
            )
            await op(
                "upsert_place",
                {
                    "place_id": "club",
                    "name": "Club",
                    "latitude": 50.7,
                    "longitude": 4.6,
                    "add_aliases": ["Stade"],
                },
            )
            assert {p["id"] for p in await client.places()} == {"home", "club"}
            study = {"start": "08:00", "end": "20:00"}
            await op("set_condition", {"wanted": True, "category": "study", "ranges": [study]})
            rules = await op("get_rules", {})
            assert [c["ranges"] for c in rules["result"]["conditions"]][-1] == [study]
            await op(
                "set_residence_alternation", {"residences": ["home"], "from_date": "2026-01-02"}
            )
            # technical setting pushed by the options flow
            await client.update_settings({"tracker_entity_id": "device_tracker.phone"})
            settings = await client.context()
            assert settings["residences"] == ["home"]
            assert settings["tracker_entity_id"] == "device_tracker.phone"
            # iCal URL of the options: write-only, a refusal never quotes it.
            assert await client.ics() == {"configured": False, "sync": None}
            assert (await client.set_ics_url("https://uni.example/k3y.ics"))["configured"]
            with pytest.raises(api_module.TempoApiError) as refused:
                await client.set_ics_url("webcal://uni.example/k3y.ics")
            assert "k3y" not in str(refused.value)
            assert (await client.set_ics_url(None)) == {"configured": False, "sync": None}
            soon = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
            task = (
                await op(
                    "create_event",
                    {
                        "kind": "study",
                        "title": "maths",
                        "duration_minutes": 120,
                        "splittable": True,
                        "deadline": soon,
                    },
                )
            )["result"]["activity"]
            await op("log_work", {"activity_id": task["id"], "minutes": 30})
            tasks = await client.tasks()  # the open study and tasks
            assert [t["id"] for t in tasks] == [task["id"]]
            assert tasks[0]["remaining_minutes"] == 90 and tasks[0]["window_end"] is not None
            # 14:00 in two days, whatever the time the test runs: the evening at home declared
            # below then begins the same day, after the concert.
            brussels = ZoneInfo("Europe/Brussels")
            day = datetime.now(brussels).date() + timedelta(days=2)
            start = datetime(day.year, day.month, day.day, 14, tzinfo=brussels)
            concert = await op(
                "create_event",
                {
                    "title": "Concert",
                    "scheduling": "fixed",
                    "start": start.isoformat(),
                    "duration_minutes": 90,
                    "place_id": "club",
                },
            )
            await client.post_location(
                {
                    "entity_id": "device_tracker.phone",
                    "latitude": 50.67,
                    "longitude": 4.61,
                    "accuracy_m": 12.0,
                    "observed_at": datetime.now(UTC).isoformat(),
                }
            )
            items = await client.schedule(datetime.now(UTC), datetime.now(UTC) + timedelta(days=7))
            assert any(i["type"] == "personal" and i["title"] == "Concert" for i in items)
            summary = await client.summary()
            assert summary["remaining_study_minutes"] == 90
            assert await client.proposals() == []
            # The tag the integration relays: one per trip for its alerts, the id otherwise.
            trip = f"departure:{start.isoformat()}"
            with Session(engine) as session:
                notify(session, "departure", "Partez pour Concert", "Départ", f"{trip}:leave_now")
                notify(session, "plan_issue", "Point du plan", "À vérifier", "issue:contrat")
                session.commit()
            tags = {n["title"]: (n["tag"], n["id"]) for n in await client.notifications()}
            assert tags["Partez pour Concert"][0] == trip
            assert tags["Point du plan"][0] == tags["Point du plan"][1]
            assert summary["to_confirm"] == []

            # The HA calendar and departure sensor consume these same published bounds. Journeys
            # link commitments directly: the evening at home is declared, hence the way back.
            outbound_at, return_at = (
                start - timedelta(hours=1),
                start + timedelta(hours=2, minutes=30),
            )
            evening = {"start": start + timedelta(hours=4), "end": start + timedelta(days=1)}
            await op(
                "set_planned_location",
                {"place_id": "home", **{k: v.isoformat() for k, v in evening.items()}},
            )
            with Session(engine) as session:
                replan(
                    session,
                    Timetable([outbound_at, return_at]),
                    datetime.now(UTC),
                    ZoneInfo("Europe/Brussels"),
                    reason="ha-contract",
                )
                session.commit()
            items = await client.schedule(start, start + timedelta(days=1))
            (back,) = [i for i in items if i["type"] == "travel"]
            times = (back["start"], back["departure"], back["legs"][0]["start"])
            assert {datetime.fromisoformat(t) for t in times} == {return_at}
            assert datetime.fromisoformat(back["end"]) == return_at + timedelta(minutes=30)
            next_departure = (await client.summary())["next_departure"]
            departure = (next_departure["start"], next_departure["departure"])
            assert {datetime.fromisoformat(t) for t in departure} == {outbound_at}

            # Conversation without Gemini: the error is reported, nothing changes.
            question = await client.conversation("combien d'heures d'étude il me reste ?", "c1")
            assert question["used_llm"] is False and question["changed"] is False
            assert question["error"] == "llm_unavailable"
            with pytest.raises(api_module.TempoNotFoundError):
                await op("no_such_operation", {})
            with pytest.raises(api_module.TempoApiError):
                await op("create_event", {"kind": "study", "title": ""})
            with pytest.raises(api_module.TempoApiError):
                await op("delete_place", {"place_id": "home"})  # still the home place
            with pytest.raises(api_module.TempoApiError, match="Concert"):
                await op("delete_place", {"place_id": "club"})  # still used: never silent
            await op("cancel_event", {"activity_id": concert["result"]["activity"]["id"]})
            await op("delete_place", {"place_id": "club"})

    asyncio.run(scenario())
