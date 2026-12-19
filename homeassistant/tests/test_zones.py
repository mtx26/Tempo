"""Zone push tests (issue #34): the zones chosen are Tempo's known places."""

from __future__ import annotations

from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import CONF_TRACKER_ENTITY_ID, CONF_ZONES

from .conftest import BASE, calls, mock_backend, setup_entry

HOME = {"friendly_name": "Maison", "latitude": 50.85, "longitude": 4.35, "radius": 100}
SCHOOL = {"friendly_name": "École", "latitude": 50.81, "longitude": 4.38, "radius": 250.5}


def _pushes(aioclient_mock: AiohttpClientMocker) -> list[object]:
    return [call[2]["zones"] for call in calls(aioclient_mock, "PUT", "/v1/zones")]


async def test_chosen_zones_are_pushed_when_they_change(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Every chosen zone is sent at startup, then again only when one of them really changes."""
    hass.states.async_set("zone.home", "1", HOME)
    hass.states.async_set("zone.ecole", "0", SCHOOL)
    hass.states.async_set("zone.other", "0", SCHOOL)
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(
        mock_config_entry, options={CONF_ZONES: ["zone.ecole", "zone.home"]}
    )
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    school = {"entity_id": "zone.ecole", "name": "École", "latitude": 50.81, "longitude": 4.38}
    home = {"entity_id": "zone.home", "name": "Maison", "latitude": 50.85, "longitude": 4.35}
    assert _pushes(aioclient_mock) == [[{**school, "radius_m": 250.5}, {**home, "radius_m": 100.0}]]

    # Someone enters a zone (its state) or another zone changes: nothing to tell Tempo.
    hass.states.async_set("zone.home", "2", HOME)
    hass.states.async_set("zone.other", "0", {**SCHOOL, "radius": 10})
    await hass.async_block_till_done()
    assert len(_pushes(aioclient_mock)) == 1

    # The zone is enlarged in Home Assistant: Tempo follows.
    hass.states.async_set("zone.home", "2", {**HOME, "radius": 150})
    await hass.async_block_till_done()
    assert _pushes(aioclient_mock)[-1] == [
        {**school, "radius_m": 250.5},
        {**home, "radius_m": 150.0},
    ]

    # A chosen zone removed from Home Assistant is left out: its place stays, unlinked.
    hass.states.async_remove("zone.ecole")
    await hass.async_block_till_done()
    assert _pushes(aioclient_mock)[-1] == [{**home, "radius_m": 150.0}]


async def test_no_zone_chosen_unlinks_them_all(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Without zones in the options the list sent is empty: no place stays linked."""
    hass.states.async_set("zone.home", "1", HOME)
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    assert _pushes(aioclient_mock) == [[]]


async def test_a_failed_push_is_retried_on_the_next_change(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """An unreachable backend does not stop the zones from being sent later."""
    hass.states.async_set("zone.home", "1", HOME)
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, options={CONF_ZONES: ["zone.home"]})
    aioclient_mock.put(f"{BASE}/v1/zones", status=500)  # the first mock registered answers
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    hass.states.async_set("zone.home", "0", HOME)
    await hass.async_block_till_done()
    assert len(_pushes(aioclient_mock)) == 2


async def test_options_choose_the_zones(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """The zones chosen in the options are stored and sent after the reload."""
    hass.states.async_set("zone.home", "1", HOME)
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    chosen = {
        CONF_TRACKER_ENTITY_ID: mock_config_entry.data[CONF_TRACKER_ENTITY_ID],
        CONF_SCAN_INTERVAL: 60,
        CONF_ZONES: ["zone.home"],
    }
    result = await hass.config_entries.options.async_configure(result["flow_id"], chosen)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert mock_config_entry.options[CONF_ZONES] == ["zone.home"]
    assert _pushes(aioclient_mock)[-1] == [
        {
            "entity_id": "zone.home",
            "name": "Maison",
            "latitude": 50.85,
            "longitude": 4.35,
            "radius_m": 100.0,
        }
    ]
