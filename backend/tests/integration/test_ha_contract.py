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
from types import SimpleNamespace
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
from tests.integration.test_llm_settings import FakeModels
from tests.test_engine import Timetable

HA_REPO = os.environ.get("TEMPO_TEST_HA_REPO")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not HA_REPO, reason="TEMPO_TEST_HA_REPO not set: contract not tested"),
]
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"

# The keys the integration reads in the answers of the backend (``.get`` on a missing key gives
# a silent empty entity: a renamed key must fail here). Source: custom_components/tempo/.
SUMMARY_KEYS = {  # get_summary: sensor.py (_int, _plan_attrs, _issues_attrs, _to_confirm),
    # coordinator.py (TempoData.summary), notify_bridge.py (none)
    "plan_status", "planned_at", "unplanned_minutes", "missed_blocks", "warnings", "questions",
    "issues", "to_confirm", "remaining_study_minutes", "today_study_minutes",
    "pending_proposals", "next_event", "next_departure",
    "departure_check",  # null here (no departure to check): its own keys are not covered
}  # fmt: skip
NEXT_EVENT_KEYS = {  # sensor.py _next_event_value, _next_event_attrs
    "title", "start", "end", "type", "location", "fixed", "id",
}  # fmt: skip
NEXT_DEPARTURE_KEYS = {  # sensor.py _departure_value, _departure_attrs (``location`` is only a
    # fallback without legs and is not published)
    "title", "departure", "start", "arrival", "end", "status", "legs",
}  # fmt: skip
LEG_KEYS = {  # sensor.py _departure_attrs, calendar.py describe_legs
    "from", "to", "start", "end", "mode", "line", "agency", "realtime",
}  # fmt: skip
ITEM_KEYS = {  # get_schedule, every item: calendar.py describe_item and item_to_event
    "type", "id", "title", "start", "end", "fixed",
}  # fmt: skip
NON_TRAVEL_ITEM_KEYS = {  # the same, items other than travel (a travel item does not carry them)
    "locked", "state", "location", "block_id", "notes",
}  # fmt: skip
TRAVEL_ITEM_KEYS = {  # calendar.py describe_item (``travel_details`` is a fallback of the other
    # keys, present on schedule items only)
    "travel_details", "status", "stale_snapshot", "legs",
}  # fmt: skip
TASK_KEYS = {  # list_activities: todo.py task_to_item, coordinator.py
    "id", "title", "kind", "duration_minutes", "remaining_minutes", "done_minutes", "window_end",
}  # fmt: skip
PROPOSAL_KEYS = {  # list_proposals: coordinator.py pending_proposals, sensor.py
    # _proposal_attrs, notify_bridge.py
    "id", "status", "kind", "title", "created_at",
}  # fmt: skip
TO_CONFIRM_KEYS = {"id", "title", "kind"}  # summary.to_confirm: sensor.py _to_confirm_attrs
NOTIFICATION_KEYS = {  # list_notifications: notify_bridge.py _surface_notification
    # (``acknowledged`` is also read, but ``unread_only`` answers do not carry it: the integration
    # defaults it to false)
    "id", "tag", "title", "message",
}  # fmt: skip
CONTEXT_KEYS = {  # get_context: sensor.py _residences_value, _settings_attrs
    "residences", "horizon_days", "buffer_minutes", "planned_locations", "session_preferences",
    "tracker_entity_id",
}  # fmt: skip
STAY_KEYS = {"place_id"}  # context.planned_locations: sensor.py _settings_attrs
PLACE_KEYS = {"id", "name"}  # list_places: sensor.py _place_name, _settings_attrs
LLM_KEYS = {"enabled", "model", "default", "models"}  # GET/PUT /v1/llm: config_flow.py


def has_keys(found: dict[str, Any], keys: set[str]) -> None:
    assert keys <= found.keys(), f"keys read by the integration but absent: {keys - found.keys()}"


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
    APP[:] = [app]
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
APP: list[Any] = []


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
            unread = await client.notifications()
            for notification in unread:
                has_keys(notification, NOTIFICATION_KEYS)
                assert not notification.get("acknowledged")
            # The bridge acknowledges once the notification is delivered: it leaves the unread.
            plan_issue = next(n for n in unread if n["title"] == "Point du plan")
            assert await client.ack_notification(plan_issue["id"]) is None
            assert [n["title"] for n in await client.notifications()] == ["Partez pour Concert"]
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
            published = await client.summary()
            has_keys(published, SUMMARY_KEYS)
            has_keys(published["next_event"], NEXT_EVENT_KEYS)
            has_keys(published["next_departure"], NEXT_DEPARTURE_KEYS)
            for leg in published["next_departure"]["legs"]:
                has_keys(leg, LEG_KEYS)
            for item in items:
                has_keys(item, ITEM_KEYS)
                if item["type"] != "travel":
                    has_keys(item, NON_TRAVEL_ITEM_KEYS)
                else:
                    has_keys(item, TRAVEL_ITEM_KEYS)
                    for leg in item["legs"]:
                        has_keys(leg, LEG_KEYS)
            next_departure = published["next_departure"]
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

            # Proposals and trainings to confirm, as the coach service creates them: a change of
            # the service on an element the user modified is proposed, a training without its
            # duration waits for confirmation.
            monday = datetime.now(brussels).date() + timedelta(days=7)
            monday -= timedelta(days=monday.weekday())
            week = {
                "window_start": f"{monday}T00:00",
                "window_end": f"{monday + timedelta(days=7)}T00:00",
            }
            coach = {"source": "coach", "kind": "training", "scheduling": "flexible", **week}
            footing = {**coach, "external_id": "m1#1", "title": "Footing", "duration_minutes": 60}
            created = (await op("create_event", footing))["result"]["activity"]
            await op("update_event", {"activity_id": created["id"], "notes": "ma version"})
            changed = await op("create_event", {**footing, "duration_minutes": 45})
            assert changed["result"]["outcome"] == "proposed"
            await op("create_event", {**coach, "external_id": "m1#2", "title": "Sortie longue"})
            (proposal,) = await client.proposals()
            has_keys(proposal, PROPOSAL_KEYS)
            assert proposal["status"] == "pending"
            published = await client.summary()
            assert published["pending_proposals"] == 1
            (to_confirm,) = published["to_confirm"]
            has_keys(to_confirm, TO_CONFIRM_KEYS)
            assert to_confirm["title"] == "Sortie longue"
            for task in await client.tasks():
                has_keys(task, TASK_KEYS)
            context = await client.context()
            has_keys(context, CONTEXT_KEYS)
            for stay in context["planned_locations"]:
                has_keys(stay, STAY_KEYS)
            for place in await client.places():
                has_keys(place, PLACE_KEYS)

            # LLM model of the options: without Gemini the state says so and a choice is a
            # conflict (409); with it the model is probed, saved, and the default comes back
            # with None.
            assert await client.llm() == {
                "enabled": False,
                "model": None,
                "default": "gemini-3.5-flash-lite",
                "models": [],
            }
            with pytest.raises(api_module.TempoConflictError):
                await client.set_llm_model("gemini-3.5-flash")
            APP[0].state.gemini = SimpleNamespace(models=FakeModels())
            state = await client.llm()
            has_keys(state, LLM_KEYS)
            assert state["enabled"] and state["model"] == "gemini-3.5-flash-lite"
            assert "gemini-3.5-flash" in state["models"]
            chosen = await client.set_llm_model("gemini-3.5-flash")
            assert chosen["model"] == "gemini-3.5-flash" and chosen["default"] == state["default"]
            assert (await client.llm())["model"] == "gemini-3.5-flash"
            with pytest.raises(api_module.TempoApiError, match="inaccessible") as probe:
                await client.set_llm_model("gemini-2.5-flash")
            assert probe.value.status == 422
            assert (await client.set_llm_model(None))["model"] == "gemini-3.5-flash-lite"

    asyncio.run(scenario())
