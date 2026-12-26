"""Contract test: the REAL Home Assistant integration client (``custom_components/tempo/api.py``
at the root of the repository) against the REAL backend (uvicorn + PostgreSQL).

Requires TEMPO_TEST_DATABASE_URL. Catches any drift between the client and the backend (paths,
payloads, statuses).
"""

import asyncio
import importlib.util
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
from tempo.db.store import TripNotice, notify, notify_trip
from tempo.planning.engine import OutcomeStatus
from tempo.planning.service import replan
from tempo.transport.departure import DepartureStatus
from tests.integration.conftest import reset
from tests.test_engine import Timetable

COMPONENT = Path(__file__).resolve().parents[3] / "custom_components" / "tempo"
pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"

# The keys the integration reads in the answers of the backend (``.get`` on a missing key gives
# a silent empty entity: a renamed key must fail here). Source: custom_components/tempo/.
SUMMARY_KEYS = {  # get_summary: sensor.py (_int, _plan_attrs, _issues_attrs, _to_confirm),
    # coordinator.py (TempoData.summary), notify_bridge.py (inbox)
    "plan_status", "planned_at", "unplanned_minutes", "missed_blocks", "warnings", "questions",
    "issues", "to_confirm", "remaining_study_minutes", "today_study_minutes",
    "pending_proposals", "next_event", "next_departure", "inbox",
    "departure_check",  # null here (no departure to check): its own keys are not covered
}  # fmt: skip
NEXT_EVENT_KEYS = {  # sensor.py _next_event_value, _next_event_attrs
    "title", "start", "end", "type", "location", "fixed", "id",
}  # fmt: skip
NEXT_DEPARTURE_KEYS = {  # sensor.py _departure_value, _departure_attrs (``location`` is only a
    # fallback without legs and is not published)
    "title", "departure", "start", "arrival", "end", "status", "legs",
}  # fmt: skip
LEG_KEYS = {  # sensor.py _departure_attrs
    "from", "to", "start", "end", "mode", "line", "agency", "realtime",
}  # fmt: skip
ITEM_KEYS = {  # get_schedule, every item: calendar.py describe_item and item_to_event
    "type", "id", "title", "start", "end", "fixed",
}  # fmt: skip
NON_TRAVEL_ITEM_KEYS = {  # the same, items other than travel (a travel item does not carry them)
    "state", "location", "block_id", "notes",
}  # fmt: skip
TRAVEL_ITEM_KEYS = {  # calendar.py describe_item: a journey's description is ``travel_details``
    # alone (the iCal feed's text)
    "travel_details",
}  # fmt: skip
TASK_KEYS = {  # list_activities: todo.py task_to_item, coordinator.py
    "id", "title", "kind", "duration_minutes", "remaining_minutes", "done_minutes", "window_end",
}  # fmt: skip
PROPOSAL_KEYS = {  # list_proposals: coordinator.py pending_proposals, sensor.py
    # _proposal_attrs, notify_bridge.py
    "id", "status", "kind", "title", "created_at", "conversation_id",
}  # fmt: skip
TO_CONFIRM_KEYS = {"id", "title", "kind"}  # summary.to_confirm: sensor.py _to_confirm_attrs
NOTIFICATION_KEYS = {  # list_notifications: notify_bridge.py _surface_notification
    # (``acknowledged`` is also read, but ``unread_only`` answers do not carry it: the integration
    # defaults it to false)
    "id", "tag", "title", "message", "lia", "departure_status", "silent", "question",
}  # fmt: skip
CONTEXT_KEYS = {  # get_context: sensor.py _residences_value, _settings_attrs
    "residences", "horizon_days", "buffer_minutes", "planned_locations", "session_preferences",
    "tracker_entity_id",
}  # fmt: skip
STAY_KEYS = {"place_id"}  # context.planned_locations: sensor.py _settings_attrs
PLACE_KEYS = {"id", "name"}  # list_places: sensor.py _place_name, _settings_attrs


def has_keys(found: dict[str, Any], keys: set[str]) -> None:
    assert keys <= found.keys(), f"keys read by the integration but absent: {keys - found.keys()}"


def load_client_module() -> Any:
    package = types.ModuleType("tempo_ha")
    package.__path__ = [str(COMPONENT)]
    sys.modules["tempo_ha"] = package
    for name in ("const", "api"):
        spec = importlib.util.spec_from_file_location(f"tempo_ha.{name}", COMPONENT / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"tempo_ha.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["tempo_ha.api"]


def test_every_status_the_backend_gives_is_a_state_of_the_integration() -> None:
    """An enum sensor shows a value missing from its options as « unknown »: every departure and
    plan status the backend publishes must be one of the integration's states."""
    load_client_module()
    const = sys.modules["tempo_ha.const"]
    assert {s.value for s in DepartureStatus} | {"none"} <= set(const.DEPARTURE_STATUSES)
    assert {s.value for s in OutcomeStatus} | {"none"} <= set(const.PLAN_STATUSES)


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
            # coordinator.py: the service problems sensor.
            assert isinstance((await client.diagnostics())["problems"], list)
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
            # the calendars ticked in the options, as the integration reads them (issue #25; a
            # class in 10 days: not a change told)
            now = datetime.now(UTC)
            lesson = {
                "uid": "c1@uni",
                "recurrence_id": None,
                "summary": "Algèbre",
                "start": (now + timedelta(days=10)).isoformat(),
                "end": (now + timedelta(days=10, hours=2)).isoformat(),
                "location": None,
            }
            courses = {"entity_id": "calendar.horaire", "name": "Horaire", "role": "class",
                       "available": True, "events": [lesson]}  # fmt: skip
            await client.put_calendars(now - timedelta(days=1), now + timedelta(days=67), [courses])
            with pytest.raises(api_module.TempoApiError):  # read over less than the margin
                await client.put_calendars(now, now + timedelta(days=1), [courses])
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
            # calendar.py: what its form sends (issue #77)
            first = (now + timedelta(days=40)).date()
            days = {"all_day": True, "all_day_last_day": (first + timedelta(days=1)).isoformat()}
            added = {"title": "Congé", "kind": "personal", "scheduling": "fixed", "notes": ""}


            async def by_hand(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                changes = [{"name": name, "arguments": arguments}]
                return dict(await client.submit(changes, at_once=True))

            await by_hand("create_event", {**added, "start": first.isoformat(), **days})
            (leave,) = await client.schedule(now + timedelta(days=38), now + timedelta(days=44))
            assert leave["all_day"] and leave["state"] == "active"
            target = {"activity_id": leave["activity_id"], "scope": "occurrence"}
            moved = (first + timedelta(days=1)).isoformat()
            made = await by_hand(
                "update_event", {**target, "start": moved, "duration_minutes": 1440}
            )
            assert made["status"] == "completed" and "Congé" in made["text"]
            with pytest.raises(api_module.TempoApiError) as refused:
                await by_hand("update_event", {**target, "place_id": "Inconnu"})
            assert refused.value.detail.startswith("lieu inconnu")
            await by_hand("cancel_event", target)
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
            # The tag the integration relays: one per trip for its notification, the id
            # otherwise.
            trip = f"departure:{start.isoformat()}"
            with Session(engine) as session:
                leave = TripNotice("departure", "Partez pour Concert", "Départ", "leave_now", 1)
                notify_trip(session, start.isoformat(), leave, datetime.now(UTC), start)
                notify(session, "plan_issue", "Point du plan", "À vérifier", "issue:contrat")
                session.commit()
            tags = {n["title"]: (n["tag"], n["id"]) for n in await client.notifications()}
            assert tags["Partez pour Concert"][0] == trip
            assert tags["Point du plan"][0] == tags["Point du plan"][1]
            unread = await client.notifications()
            for notification in unread:
                has_keys(notification, NOTIFICATION_KEYS)
                assert not notification.get("acknowledged")
            # Acknowledged (by the bridge once delivered, by Tempo once handed to Lia), a
            # notification leaves the unread.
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

    asyncio.run(scenario())
