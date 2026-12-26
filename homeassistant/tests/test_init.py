"""Setup, unload and coordinator error handling."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

import custom_components.tempo as tempo
from custom_components.tempo.const import DOMAIN, PAGE_URL, PREVIEW_URL

from .conftest import BASE, TOKEN, calls, mock_backend, poll, setup_entry


async def test_setup_and_unload(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """The entry loads, polls every endpoint with the token and unloads cleanly."""
    assert init_integration.state is ConfigEntryState.LOADED
    for name in ("get_summary", "get_schedule", "list_activities", "list_proposals", "get_context"):
        found = calls(aioclient_mock, "POST", f"/v1/operations/{name}")
        assert found, name
        assert found[0][3]["Authorization"] == f"Bearer {TOKEN}"
    notif = calls(aioclient_mock, "POST", "/v1/operations/list_notifications")
    assert notif[0][2]["unread_only"] is True
    schedule = calls(aioclient_mock, "POST", "/v1/operations/get_schedule")[0][2]
    assert schedule["start"].startswith("2026-11-22T08:00:00")
    assert schedule["end"].startswith("2026-12-07T08:00:00")

    # async_entries_for_config_entry exists on every supported HA version (async_get_device
    # is deprecated since 2026.10).
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), init_integration.entry_id)
    assert len(devices) == 1
    device = devices[0]
    assert (DOMAIN, init_integration.entry_id) in device.identifiers
    assert device.name == "Tempo"
    assert device.sw_version == "0.6.0"
    assert device.entry_type is dr.DeviceEntryType.SERVICE

    assert await hass.config_entries.async_unload(init_integration.entry_id)
    await hass.async_block_till_done()
    assert init_integration.state is ConfigEntryState.NOT_LOADED
    # No business service actions: everything goes through the conversation.
    assert hass.services.async_services_for_domain(DOMAIN) == {}


async def test_setup_auth_failed_starts_reauth(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """A rejected token at setup triggers the reauth flow."""
    aioclient_mock.get(f"{BASE}/v1/status", status=401)
    await hass.config.async_set_time_zone("Europe/Brussels")
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"]["source"] == SOURCE_REAUTH for flow in flows)


async def test_setup_not_ready(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """An unreachable backend makes the entry retry later."""
    aioclient_mock.get(f"{BASE}/v1/status", status=502)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert mock_config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_coordinator_auth_failure_triggers_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
) -> None:
    """A 401 during polling starts reauth."""
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/v1/operations/get_summary", status=401)
    mock_backend(aioclient_mock)
    await poll(hass)
    flows = hass.config_entries.flow.async_progress()
    assert any(flow["context"]["source"] == SOURCE_REAUTH for flow in flows)


async def test_coordinator_update_failed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
) -> None:
    """A server error makes entities unavailable until the backend recovers."""
    assert hass.states.get("sensor.tempo_plan_status").state == "partial"
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/v1/operations/get_summary", status=500)
    mock_backend(aioclient_mock)
    await poll(hass)
    assert hass.states.get("sensor.tempo_plan_status").state == STATE_UNAVAILABLE

    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock)
    await poll(hass)
    assert hass.states.get("sensor.tempo_plan_status").state == "partial"


async def test_setup_without_tracker(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An entry without tracker still loads (no position push)."""
    mock_backend(aioclient_mock)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=BASE,
        data={"url": BASE, "api_token": TOKEN, "verify_ssl": True},
    )
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.location is None


@pytest.mark.parametrize(
    ("data", "refreshed"),
    [
        ({"servers": ["tempo"], "reply": {"reply": "Fait.", "changed": True}}, True),
        ({"servers": ["tempo"], "reply": {"reply": "Aperçu.", "proposal_id": "p1"}}, True),
        ({"servers": ["tempo"], "reply": {"reply": "09:10.", "changed": False}}, False),
        ({"servers": ["coachbox"], "reply": {"reply": "Fait.", "changed": True}}, False),
        ({}, False),
    ],
)
async def test_lia_s_reply_refreshes_after_a_change(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    data: dict[str, Any],
    refreshed: bool,
) -> None:
    """Lia (the home's generic assistant) fires ``lia_reply`` with the servers of its turn: after
    a change or a preview by Tempo's server, Tempo refreshes, as after its own agent."""
    before = len(calls(aioclient_mock, "POST", "/v1/operations/get_summary"))
    hass.bus.async_fire("lia_reply", data)
    await hass.async_block_till_done(wait_background_tasks=True)
    after = len(calls(aioclient_mock, "POST", "/v1/operations/get_summary"))
    assert (after > before) is refreshed


async def test_lia_s_reply_is_ignored_once_unloaded(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    before = len(calls(aioclient_mock, "POST", "/v1/operations/get_summary"))
    hass.bus.async_fire("lia_reply", {"servers": ["tempo"], "reply": {"changed": True}})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(calls(aioclient_mock, "POST", "/v1/operations/get_summary")) == before


PREVIEW_FILE = Path(tempo.__file__).parent / "frontend" / "tempo-plan-preview.js"


def test_the_planning_preview_ships_with_the_integration() -> None:
    assert PREVIEW_FILE.is_file()


async def test_the_planning_preview_is_served_and_loaded_by_the_frontend(
    hass: HomeAssistant,
) -> None:
    """Lia's card draws Tempo's proposals with this element (block ``tempo-plan-preview``)."""
    assert await async_setup_component(hass, DOMAIN, {})

    (paths,) = hass.http.async_register_static_paths.await_args.args  # type: ignore[union-attr]
    preview, page = paths
    assert (preview.url_path, preview.path) == (PREVIEW_URL, str(PREVIEW_FILE))
    assert page.url_path == PAGE_URL and page.path == str(PREVIEW_FILE.with_name("tempo-page.js"))
    # Its address changes with each release: the browser's copy of the old preview is not used.
    version = (await async_get_integration(hass, DOMAIN)).version
    assert version and f"{PREVIEW_URL}?v={version}" in hass.data[DATA_EXTRA_MODULE_URL].urls
