"""Calendar entity tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.calendar import describe_item, item_to_event

from .conftest import BASE, SCHEDULE, calls, mock_backend

ENTITY = "calendar.tempo_planning"  # calendar.tempo on an install before 0.22.0
TRIPS = "calendar.tempo_trips"  # calendar.tempo_trajets in French
TZ = ZoneInfo("Europe/Brussels")
IMPORTED = {
    "type": "class",
    "id": "activity:imported",
    "source": "ical",
    "title": "Physique",
    "start": "2026-11-23T15:00:00+01:00",
    "end": "2026-11-23T17:00:00+01:00",
    "fixed": True,
}


async def test_state_is_next_event(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Each calendar's state is its next upcoming item: the journey in « Trajets », the
    next activity in « Planning » (issue #28)."""
    state = hass.states.get(TRIPS)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["message"] == "Home → Campus Plaine"
    assert state.attributes["start_time"] == "2026-11-23 09:20:00"
    assert state.attributes["description"].startswith("Départ 09:20, arrivée 09:55")
    planning = hass.states.get(ENTITY)
    assert planning is not None and planning.attributes["message"] == "Algèbre"


async def _get_events(
    hass: HomeAssistant, start: datetime, end: datetime, entity: str = ENTITY
) -> list[dict[str, Any]]:
    response = await hass.services.async_call(
        CALENDAR_DOMAIN,
        "get_events",
        {"start_date_time": start, "end_date_time": end},
        target={"entity_id": entity},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    return list(response[entity]["events"])  # type: ignore[index, call-overload]


async def test_get_events_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Every item type becomes an event with uid, location and description."""
    aioclient_mock.mock_calls.clear()
    events = await _get_events(
        hass, datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ)
    )
    assert [e["summary"] for e in events] == ["Algèbre", "Étude : Analyse", "Footing"]
    assert events[0]["location"] == "Campus Plaine"
    assert "Horaire fixe" in events[0]["description"]
    assert "Verrouillé" in events[1]["description"]
    assert "État" not in events[1]["description"]
    assert "Notes : Zone 2" in events[2]["description"]
    assert "Déplaçable" in events[2]["description"]
    fetched = calls(aioclient_mock, "POST", "/v1/operations/get_schedule")
    assert len(fetched) == 1
    assert fetched[0][2]["start"] == "2026-11-23T00:00:00+01:00"


async def test_imported_classes_are_in_no_calendar_and_journeys_only_in_trips(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Issue #28: an imported class (its provenance) is in no calendar of Tempo; no event is
    in both."""
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, schedule=[*SCHEDULE, IMPORTED])
    day = (datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ))
    planning = [e["summary"] for e in await _get_events(hass, *day)]
    trips = [e["summary"] for e in await _get_events(hass, *day, entity=TRIPS)]
    assert trips == ["Home → Campus Plaine"]
    assert "Physique" not in planning + trips and not set(planning) & set(trips)


async def test_get_events_long_range_in_one_request(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """The backend accepts any range: a long one is one request."""
    aioclient_mock.mock_calls.clear()
    await _get_events(hass, datetime(2026, 9, 1, tzinfo=TZ), datetime(2027, 1, 1, tzinfo=TZ))
    fetched = calls(aioclient_mock, "POST", "/v1/operations/get_schedule")
    assert len(fetched) == 1
    assert datetime.fromisoformat(fetched[0][2]["start"]) == datetime(2026, 9, 1, tzinfo=TZ)
    assert datetime.fromisoformat(fetched[0][2]["end"]) == datetime(2027, 1, 1, tzinfo=TZ)


async def test_get_events_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Backend failures surface as HomeAssistantError."""
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/v1/operations/get_schedule", status=500)
    with pytest.raises(HomeAssistantError):
        await _get_events(
            hass, datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ)
        )


def test_item_mapping_helpers() -> None:
    """Malformed items are skipped; impossible travel is explicit."""
    assert item_to_event({"id": "x", "title": "t", "start": "bad", "end": "bad"}) is None
    assert (
        item_to_event(
            {"id": "x", "title": "t", "start": "2026-11-23T10:00:00", "end": "2026-11-23T11:00:00"}
        )
        is None
    ), "naive timestamps are rejected"
    impossible = {"type": "travel", "status": "impossible", "fixed": False}
    text = describe_item({**impossible, "travel_details": "Aucun trajet possible à temps."})
    assert text == "Aucun trajet possible à temps."
    event = item_to_event(SCHEDULE[0])
    assert event is not None
    assert event.uid == "travel-1"


def test_every_item_with_a_state_shows_it() -> None:
    """A task, a training or a class shows its state when it is not the planned one."""
    task = describe_item({"type": "task", "state": "partial", "fixed": False})
    assert "Type : Tâche" in task
    assert "État : fait en partie" in task
    assert "État : manqué" in describe_item({"type": "training", "state": "missed"})
    assert "État : à confirmer" in describe_item({"type": "task", "state": "to_confirm"})
    assert "État" not in describe_item({"type": "class", "state": "active", "fixed": True})
    assert "État" not in describe_item({"type": "study", "state": "planned"})
    assert "État" not in describe_item({"type": "travel", "status": "routed"})


def test_a_journey_is_described_as_in_the_ical_feed() -> None:
    """A journey's description is the backend's text alone (``travel_details``, the iCal
    feed's), without the lines of the other items."""
    details = "Départ 07:15, arrivée 08:00.\n\n07:15 → 08:00  Train IC\n   de Mons à Bruxelles"
    item = {
        "type": "travel",
        "status": "routed",
        "fixed": False,
        "location": "Bruxelles",
        "stale_snapshot": True,
        "travel_details": details,
        "legs": [{"realtime": True}],
    }
    assert describe_item(item) == details
