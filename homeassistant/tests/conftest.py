"""Shared fixtures for Tempo tests (the backend HTTP API is always mocked)."""

from __future__ import annotations

from collections.abc import Generator
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL, UrlManager
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import CONF_TRACKER_ENTITY_ID, DOMAIN

BASE = "http://tempo-api:8000"
TOKEN = "super-secret-token"
TRACKER = "device_tracker.phone"
NOW = datetime(2026, 11, 23, 7, 0, tzinfo=UTC)  # 08:00 Europe/Brussels

SUMMARY: dict[str, Any] = {
    "now": "2026-11-23T08:00:00+01:00",
    "plan_status": "partial",
    "planned_at": "2026-11-23T07:55:00+01:00",
    "issues": ["Analyse: 30 min could not be planned before the soft target"],
    "warnings": ["Realtime data unavailable for STIB"],
    "unplanned_minutes": 30,
    "missed_blocks": 2,
    "questions": ["Où a lieu « TP » ?"],
    "next_event": {
        "type": "class",
        "id": "class-1",
        "title": "Algèbre",
        "start": "2026-11-23T10:00:00+01:00",
        "end": "2026-11-23T12:00:00+01:00",
        "location": "Campus Plaine",
        "fixed": True,
    },
    "next_departure": {
        "type": "travel",
        "id": "travel-1",
        "title": "Home → Campus Plaine",
        "start": "2026-11-23T09:20:00+01:00",
        "end": "2026-11-23T09:55:00+01:00",
        "fixed": False,
        "status": "routed",
        "departure": "2026-11-23T09:20:00+01:00",
        "arrival": "2026-11-23T09:55:00+01:00",
        "travel_details": (
            "Départ 09:20, arrivée 09:55 à Campus Plaine.\n\n"
            "09:20 → 09:30  Rejoindre Gare Centrale, 10 min\n"
            "09:32 → 09:55  Bus 71\n   de Gare Centrale à Campus Plaine"
        ),
        "legs": [
            {
                "mode": "WALK",
                "line": None,
                "agency": None,
                "from": "Home",
                "to": "Gare Centrale",
                "start": "2026-11-23T09:20:00+01:00",
                "end": "2026-11-23T09:30:00+01:00",
                "realtime": False,
            },
            {
                "mode": "BUS",
                "line": "71",
                "agency": "STIB",
                "from": "Gare Centrale",
                "to": "Campus Plaine",
                "start": "2026-11-23T09:32:00+01:00",
                "end": "2026-11-23T09:55:00+01:00",
                "realtime": True,
            },
        ],
    },
    "departure_check": {
        "status": "leave_earlier",
        "leave_at": "2026-11-23T09:10:00+01:00",
        "departure": "2026-11-23T09:10:00+01:00",
        "minutes_late": 0,
        "reason": "Bus 71 delayed",
        "warnings": [],
        "checked_at": "2026-11-23T07:59:00+01:00",
        "event_title": "Algèbre",
    },
    "remaining_study_minutes": 600,
    "today_study_minutes": 90,
    "pending_proposals": 1,
    "to_confirm": [
        {
            "id": "act-2",
            "kind": "training",
            "title": "Fractionné 10x400",
        },
        {
            "id": "act-3",
            "kind": "race",
            "title": "Cross de Bruxelles",
        },
    ],
}

SCHEDULE: list[dict[str, Any]] = [
    SUMMARY["next_departure"],
    SUMMARY["next_event"],
    {
        "type": "study",
        "id": "study-1",
        "title": "Étude : Analyse",
        "start": "2026-11-23T13:00:00+01:00",
        "end": "2026-11-23T14:30:00+01:00",
        "location": "Bibliothèque",
        "fixed": False,
        "block_id": "block-1",
        "activity_id": "task-1",
        "state": "planned",
    },
    {
        "type": "training",
        "id": "training-1",
        "title": "Footing",
        "start": "2026-11-23T18:00:00+01:00",
        "end": "2026-11-23T19:00:00+01:00",
        "fixed": False,
        "activity_id": "act-1",
        "notes": "Zone 2",
    },
]

TASKS: list[dict[str, Any]] = [
    {
        "id": "task-1",
        "kind": "study",
        "title": "Analyse",
        "duration_minutes": 600,
        "done_minutes": 90,
        "remaining_minutes": 510,
        "window_end": "2026-12-06T00:00:00+01:00",
        "status": "active",
    },
    {
        "id": "task-2",
        "kind": "task",
        "title": "Physique",
        "duration_minutes": 120,
        "done_minutes": 0,
        "remaining_minutes": 120,
        "window_end": "2026-12-11T00:00:00+01:00",
        "status": "active",
    },
    {
        "id": "act-1",
        "kind": "training",
        "title": "Footing",
        "duration_minutes": 60,
        "done_minutes": None,
        "remaining_minutes": None,
        "window_end": "2026-11-23T22:00:00+01:00",
        "status": "active",
    },
]

PROPOSALS: list[dict[str, Any]] = [
    {
        "id": "prop-1",
        "kind": "move_fixed",
        "title": "Déplacer l'entraînement accepté",
        "details": "Le cours a changé, déplacer Footing à 19:00 ?",
        "status": "pending",
        "created_at": "2026-11-23T07:00:00+01:00",
    }
]

NOTIFICATIONS: list[dict[str, Any]] = [
    {
        "id": "notif-1",
        "kind": "ical_change",
        "title": "Cours modifié",
        "message": "Algèbre commence maintenant à 10:00.",
        "created_at": "2026-11-23T06:00:00+01:00",
        "tag": "notif-1",
        "acknowledged": False,
    }
]

SETTINGS: dict[str, Any] = {
    "residences": ["home"],
    "tracker_entity_id": TRACKER,
    "horizon_days": 14,
    "buffer_minutes": 10,
    "planned_locations": [
        {
            "place_id": "parents",
            "start": "2026-12-20T10:00:00+01:00",
            "end": "2026-12-27T18:00:00+01:00",
        }
    ],
    "session_preferences": {"break_minutes": 15},
}

PLACES: list[dict[str, Any]] = [
    {"id": "campus", "name": "Campus Plaine", "latitude": 50.82, "longitude": 4.4, "aliases": []},
    {"id": "home", "name": "Kot", "latitude": 50.84, "longitude": 4.36, "aliases": ["kot"]},
    {"id": "parents", "name": "Parents", "latitude": 50.5, "longitude": 4.0, "aliases": []},
]


DIAGNOSTICS: dict[str, Any] = {
    "motis": {"operational": True},
    "problems": ["Horaires temps réel TEC indisponibles"],
}


CHANGES = f"{BASE}/v1/changes"
"""URL of the changes made by hand."""


def op(name: str) -> str:
    """URL of an operation of the backend catalogue."""
    return f"{BASE}/v1/operations/{name}"


def mock_result(aioclient_mock: AiohttpClientMocker, name: str, result: Any) -> None:
    """Register a successful operation."""
    aioclient_mock.post(op(name), json={"ok": True, "result": deepcopy(result)})


def mock_backend(
    aioclient_mock: AiohttpClientMocker,
    *,
    summary: dict[str, Any] | None = None,
    schedule: list[dict[str, Any]] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    proposals: list[dict[str, Any]] | None = None,
    notifications: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
    places: list[dict[str, Any]] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> None:
    """Register the read operations plus the technical writes."""
    aioclient_mock.get(
        f"{BASE}/v1/status",
        json={
            "version": "0.6.0",
            "timezone": "Europe/Brussels",
            "calendar_paths": {
                "planning": "/calendar/feed-secret/planning.ics",
                "trajets": "/calendar/feed-secret/trajets.ics",
                "entrainements": "/calendar/feed-secret/entrainements.ics",
            },
        },
    )
    mock_result(aioclient_mock, "get_summary", summary or SUMMARY)
    mock_result(
        aioclient_mock, "get_schedule", {"items": SCHEDULE if schedule is None else schedule}
    )
    mock_result(
        aioclient_mock, "list_activities", {"activities": TASKS if tasks is None else tasks}
    )
    mock_result(
        aioclient_mock,
        "list_proposals",
        {"proposals": PROPOSALS if proposals is None else proposals},
    )
    mock_result(
        aioclient_mock,
        "list_notifications",
        {"notifications": NOTIFICATIONS if notifications is None else notifications},
    )
    mock_result(aioclient_mock, "get_context", SETTINGS if settings is None else settings)
    mock_result(aioclient_mock, "list_places", {"places": PLACES if places is None else places})
    aioclient_mock.get(
        f"{BASE}/v1/diagnostics", json=DIAGNOSTICS if diagnostics is None else diagnostics
    )
    mock_result(aioclient_mock, "acknowledge_notification", {"acknowledged": "x"})
    mock_result(aioclient_mock, "update_settings", {"updated": []})
    aioclient_mock.post(f"{BASE}/v1/location", status=204)
    aioclient_mock.put(f"{BASE}/v1/zones", json={"changed": []})
    aioclient_mock.put(f"{BASE}/v1/calendars", json={})


def calls(aioclient_mock: AiohttpClientMocker, method: str, path: str) -> list[tuple[Any, ...]]:
    """Return the recorded calls for a method and exact path."""
    return [
        call
        for call in aioclient_mock.mock_calls
        if call[0].lower() == method.lower() and call[1].path == path
    ]


@pytest.fixture(autouse=True)
async def core_components(hass: HomeAssistant) -> None:
    """Set up the core component (always loaded in a real instance).

    The frontend and its HTTP server are taken as loaded (the test environment has no frontend
    build): the preview's registration is recorded on ``hass.http`` and the frontend's module list.
    """
    assert await async_setup_component(hass, "homeassistant", {})
    hass.config.components.update({"frontend", "http", "panel_custom"})
    hass.http = Mock(async_register_static_paths=AsyncMock())
    hass.data[DATA_EXTRA_MODULE_URL] = UrlManager(lambda *_: None, [])


@pytest.fixture(autouse=True)
def frozen_now(freezer: FrozenDateTimeFactory) -> Generator[FrozenDateTimeFactory]:
    """Freeze time at a known instant."""
    freezer.move_to(NOW)
    yield freezer


@pytest.fixture
def mock_config_entry() -> MockConfigEntry:
    """Return a Tempo config entry."""
    return MockConfigEntry(
        domain=DOMAIN,
        title="Tempo",
        unique_id=BASE,
        data={
            CONF_URL: BASE,
            CONF_API_TOKEN: TOKEN,
            CONF_VERIFY_SSL: True,
            CONF_TRACKER_ENTITY_ID: TRACKER,
        },
    )


def phone(hass: HomeAssistant, name: str = "iPhone", tracker: str | None = None) -> str:
    """A phone of the Home Assistant app (a device of ``mobile_app``, registered as ``name``),
    with its ``tracker`` entity if given; its device id."""
    app = MockConfigEntry(domain="mobile_app", title=name)
    app.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=app.entry_id, identifiers={("mobile_app", name)}, name=name
    )
    if tracker is not None:
        er.async_get(hass).async_get_or_create(
            "device_tracker",
            "mobile_app",
            name,
            suggested_object_id=tracker.partition(".")[2],
            config_entry=app,
            device_id=device.id,
        )
    return device.id


async def poll(hass: HomeAssistant) -> None:
    """Fire the coordinator's next scheduled refresh."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done(wait_background_tasks=True)


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Add and set up an entry."""
    await hass.config.async_set_time_zone("Europe/Brussels")
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
async def init_integration(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> MockConfigEntry:
    """Set up the integration with the default mocked backend."""
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    return mock_config_entry
