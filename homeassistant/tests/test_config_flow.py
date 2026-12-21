"""Config, reauth and options flow tests."""

from __future__ import annotations

from typing import Any

import aiohttp
import pytest
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_API_TOKEN, CONF_SCAN_INTERVAL, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry, async_mock_service
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.config_flow import _calendar_url
from custom_components.tempo.const import (
    CONF_BUSY_CALENDARS,
    CONF_CALENDAR_BASE_URL,
    CONF_COURSE_CALENDARS,
    CONF_NOTIFY_SERVICE,
    CONF_PROPOSAL_PAGE,
    CONF_TRACKER_ENTITY_ID,
    DOMAIN,
)

from .conftest import BASE, TOKEN, TRACKER, calls, mock_backend

USER_INPUT = {CONF_URL: "HTTP://Tempo-API:8000/", CONF_API_TOKEN: TOKEN, CONF_VERIFY_SSL: True}


async def _start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    return str(result["flow_id"])


async def test_full_flow(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """URL + token are validated, then the tracker is stored and pushed to the backend."""
    mock_backend(aioclient_mock)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "tracker"

    status_calls = calls(aioclient_mock, "GET", "/v1/status")
    assert status_calls[0][3]["Authorization"] == f"Bearer {TOKEN}"

    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_TRACKER_ENTITY_ID: TRACKER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "settings"
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Tempo"
    assert result["data"] == {
        CONF_URL: BASE,
        CONF_API_TOKEN: TOKEN,
        CONF_VERIFY_SSL: True,
        CONF_TRACKER_ENTITY_ID: TRACKER,
    }
    assert result["result"].unique_id == BASE
    patches = calls(aioclient_mock, "POST", "/v1/operations/update_settings")
    assert patches[0][2] == {"tracker_entity_id": TRACKER}


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"status": 401}, "invalid_auth"),
        ({"status": 403}, "invalid_auth"),
        ({"status": 503}, "cannot_connect"),
        ({"exc": aiohttp.ClientConnectionError()}, "cannot_connect"),
        ({"exc": TimeoutError()}, "cannot_connect"),
        ({"status": 418}, "unknown"),
    ],
)
async def test_user_errors(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    kwargs: dict[str, object],
    error: str,
) -> None:
    """Errors are shown and the flow can recover."""
    aioclient_mock.get(f"{BASE}/v1/status", **kwargs)  # type: ignore[arg-type]
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}

    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["step_id"] == "tracker"


async def test_invalid_url(hass: HomeAssistant) -> None:
    """A non-http URL is rejected without network access."""
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {**USER_INPUT, CONF_URL: "ftp://tempo"}
    )
    assert result["errors"] == {CONF_URL: "invalid_url"}


async def test_tracker_step_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """A backend failure while storing the tracker is reported."""
    aioclient_mock.get(f"{BASE}/v1/status", json={"version": "1", "timezone": "UTC"})
    aioclient_mock.post(f"{BASE}/v1/operations/update_settings", status=500)
    flow_id = await _start(hass)
    await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_TRACKER_ENTITY_ID: TRACKER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_duplicate(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """The same normalized URL cannot be configured twice."""
    mock_config_entry.add_to_hass(hass)
    flow_id = await _start(hass)
    result = await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert aioclient_mock.call_count == 0


async def test_reauth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Reauth replaces the token after validation."""
    mock_config_entry.add_to_hass(hass)
    result = await mock_config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    aioclient_mock.get(f"{BASE}/v1/status", status=401)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: "bad"}
    )
    assert result["errors"] == {"base": "invalid_auth"}

    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_API_TOKEN: "new-token"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert mock_config_entry.data[CONF_API_TOKEN] == "new-token"
    await hass.async_block_till_done()


async def test_options_flow(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Options change the tracker (pushed to the backend), interval and notify service."""
    async_mock_service(hass, "script", "notifier")
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    assert result["type"] is FlowResultType.FORM

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_TRACKER_ENTITY_ID: "device_tracker.other",
            CONF_SCAN_INTERVAL: 120,
            CONF_NOTIFY_SERVICE: "notify.unknown",
        },
    )
    assert result["errors"] == {CONF_NOTIFY_SERVICE: "invalid_notify_service"}

    chosen = {
        CONF_TRACKER_ENTITY_ID: "device_tracker.other",
        CONF_SCAN_INTERVAL: 120,
        CONF_NOTIFY_SERVICE: "script.notifier",
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**chosen, CONF_PROPOSAL_PAGE: "lovelace/lia"}
    )
    assert result["errors"] == {CONF_PROPOSAL_PAGE: "invalid_page"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**chosen, CONF_PROPOSAL_PAGE: " /lovelace/lia "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options == {**chosen, CONF_PROPOSAL_PAGE: "/lovelace/lia"}
    assert calls(aioclient_mock, "POST", "/v1/operations/update_settings")[-1][2] == {
        "tracker_entity_id": "device_tracker.other"
    }
    # Reloaded with the new interval.
    coordinator = init_integration.runtime_data.coordinator
    assert coordinator.update_interval is not None
    assert coordinator.update_interval.total_seconds() == 120


OPTIONS = {CONF_TRACKER_ENTITY_ID: TRACKER, CONF_SCAN_INTERVAL: 60}


def _suggested(result: Any, key: str) -> Any:
    """Value pre-filled in a form field (None: empty field)."""
    (marker,) = [m for m in result["data_schema"].schema if m == key]
    return (marker.description or {}).get("suggested_value")


async def test_options_tick_the_calendars_tempo_reads(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Issue #25: the calendars of classes and of other commitments are stored in the options
    (the integration pushes them, ``calendars.py``), never sent as a setting. Neither the
    university iCal URL nor calendars of deadlines are asked any more."""
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    assert "ics_url" not in result["data_schema"].schema
    assert "deadline_calendars" not in result["data_schema"].schema
    assert list(result["description_placeholders"]) == ["calendar_url"]
    chosen = {
        **OPTIONS,
        CONF_COURSE_CALENDARS: ["calendar.horaire"],
        CONF_BUSY_CALENDARS: ["calendar.travail", "calendar.famille"],
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], chosen)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options == {
        **chosen,
        CONF_BUSY_CALENDARS: ["calendar.famille", "calendar.travail"],
    }
    assert not calls(aioclient_mock, "POST", "/v1/operations/update_settings")
    assert not calls(aioclient_mock, "PUT", "/v1/ics")
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    assert _suggested(result, CONF_COURSE_CALENDARS) == ["calendar.horaire"]
    assert _suggested(result, CONF_BUSY_CALENDARS) == ["calendar.famille", "calendar.travail"]


async def test_a_calendar_in_two_lists_is_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """A calendar is read one way only: the form says so and nothing is saved nor sent."""
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    both = ["calendar.horaire"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {**OPTIONS, CONF_COURSE_CALENDARS: both, CONF_BUSY_CALENDARS: [*both, "calendar.autre"]},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "calendar_in_two_lists"}
    assert _suggested(result, CONF_BUSY_CALENDARS) == [*both, "calendar.autre"]  # kept, to fix it
    assert not calls(aioclient_mock, "POST", "/v1/operations/update_settings")
    assert init_integration.options == {}


async def _to_settings(hass: HomeAssistant) -> str:
    flow_id = await _start(hass)
    await hass.config_entries.flow.async_configure(flow_id, USER_INPUT)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {CONF_TRACKER_ENTITY_ID: TRACKER}
    )
    assert result["step_id"] == "settings"
    return flow_id


async def test_first_setup_chooses_notify_and_home(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The first configuration sets the notify service."""
    mock_backend(aioclient_mock)
    aioclient_mock.post(f"{BASE}/v1/operations/upsert_place", json={"ok": True, "result": {}})
    async_mock_service(hass, "script", "notifier")
    flow_id = await _to_settings(hass)
    result = await hass.config_entries.flow.async_configure(
        flow_id,
        {CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {CONF_NOTIFY_SERVICE: "script.notifier"}


async def test_options_show_the_phone_calendar_url(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """The subscription URL is shown in the options form, never as an entity."""
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    # Without the public address, nothing to tap: the path to complete.
    assert result["description_placeholders"]["calendar_url"] == (
        "- Planning : `<public address>/calendar/feed-secret/planning.ics`\n"
        "- Trajets : `<public address>/calendar/feed-secret/trajets.ics`"
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_TRACKER_ENTITY_ID: TRACKER,
            CONF_SCAN_INTERVAL: 60,
            CONF_CALENDAR_BASE_URL: "https://tempo.example.com/",
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert init_integration.options[CONF_CALENDAR_BASE_URL] == "https://tempo.example.com"
    result = await hass.config_entries.options.async_init(init_integration.entry_id)
    # One tap opens the backend's webcal redirection (the iPhone offers to subscribe); the https
    # address is there to copy.
    host = "https://tempo.example.com/calendar/feed-secret"
    assert result["description_placeholders"]["calendar_url"] == (
        f"- Planning : [Ajouter au téléphone]({host}/planning.webcal) — `{host}/planning.ics`\n"
        f"- Trajets : [Ajouter au téléphone]({host}/trajets.webcal) — `{host}/trajets.ics`"
    )
    # Feeds not configured, or the backend unreachable: a dash, not an empty list item.
    assert _calendar_url("https://tempo.example.com", None) == "—"
