"""Tempo integration for Home Assistant.

Tempo is a self-hosted personal planner managed by natural-language conversation with Lia, the
home's assistant, or Claude. This integration provides calendars, sensors and the
remaining-work list, pushes the phone GPS position, the chosen zones and the ticked calendars, and
surfaces notifications, whose buttons answer Lia; it refreshes at once after a change made through
Lia (event ``lia_reply``). Its calendars take small changes by hand (``calendar.py``)
and its page every change of the plan (``page.py``, issue #77); it exposes no other business form,
button or service. It talks to the private Tempo
backend over the internal network with a bearer token.
"""

from __future__ import annotations

from pathlib import Path

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_TOKEN, CONF_URL, CONF_VERIFY_SSL, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .api import TempoApiClient, TempoAuthError, TempoError
from .calendars import TempoCalendarPusher
from .const import (
    CONF_TRACKER_ENTITY_ID,
    CONF_ZONES,
    DOMAIN,
    LIA_REPLY_EVENT,
    LIA_SERVER_NAME,
    LOGGER,
    PAGE_URL,
    PREVIEW_URL,
)
from .coordinator import TempoConfigEntry, TempoCoordinator, TempoRuntimeData, changes_planning
from .location import TempoLocationPusher
from .notify_bridge import TempoNotificationBridge
from .page import async_add_panel, async_register_commands, async_remove_panel
from .zones import TempoZonePusher

PLATFORMS: list[Platform] = [
    Platform.CALENDAR,
    Platform.SENSOR,
    Platform.TODO,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the page, and the planning preview that it and Lia's card draw."""
    folder = Path(__file__).parent / "frontend"
    await hass.http.async_register_static_paths(
        [
            StaticPathConfig(url, str(folder / url.rpartition("/")[2]), cache_headers=False)
            for url in (PREVIEW_URL, PAGE_URL)
        ]
    )
    async_register_commands(hass)
    # The version in the address: a browser keeps the file for hours, an update shows at once.
    version = (await async_get_integration(hass, DOMAIN)).version
    add_extra_js_url(hass, f"{PREVIEW_URL}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: TempoConfigEntry) -> bool:
    """Set up Tempo from a config entry."""
    session = async_get_clientsession(hass, verify_ssl=entry.data.get(CONF_VERIFY_SSL, True))
    client = TempoApiClient(session, entry.data[CONF_URL], entry.data[CONF_API_TOKEN])
    try:
        status = await client.status()
    except TempoAuthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err
    except TempoError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    coordinator = TempoCoordinator(hass, entry, client)
    entry.runtime_data = TempoRuntimeData(
        client=client, coordinator=coordinator, backend_version=status.get("version")
    )
    await coordinator.async_config_entry_first_refresh()

    tracker = entry.options.get(CONF_TRACKER_ENTITY_ID, entry.data.get(CONF_TRACKER_ENTITY_ID))
    if tracker:
        pusher = TempoLocationPusher(hass, client, tracker, entry.options.get(CONF_ZONES, []))
        entry.runtime_data.location = pusher
        pusher.async_start()
        entry.async_on_unload(pusher.async_stop)

    zones = TempoZonePusher(hass, client, entry.options.get(CONF_ZONES, []))
    entry.runtime_data.zones = zones
    zones.async_start()
    entry.async_on_unload(zones.async_stop)

    calendars = TempoCalendarPusher(hass, entry)
    calendars.async_start()
    entry.async_on_unload(calendars.async_stop)

    @callback
    def _lia_reply(event: Event) -> None:
        """A change or a preview made through Lia with Tempo's server: refresh at once."""
        reply = event.data.get("reply") or {}
        if LIA_SERVER_NAME in event.data.get("servers", ()) and changes_planning(reply):
            entry.async_create_background_task(
                hass, coordinator.async_request_refresh(), "tempo_lia_refresh"
            )

    entry.async_on_unload(hass.bus.async_listen(LIA_REPLY_EVENT, _lia_reply))

    bridge = TempoNotificationBridge(hass, entry, coordinator)
    entry.runtime_data.bridge = bridge
    await bridge.async_start()
    entry.async_on_unload(bridge.async_stop)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_add_panel(hass)
    entry.async_on_unload(lambda: async_remove_panel(hass))

    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate an old config entry (1.1 -> 1.2 only bumps the minor version)."""
    if entry.version > 1:
        # Downgrade from a future major version: refuse rather than guess.
        return False
    if entry.version == 1 and entry.minor_version < 2:
        hass.config_entries.async_update_entry(entry, minor_version=2)
    LOGGER.debug("Tempo entry migrated to %s.%s", entry.version, entry.minor_version)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: TempoConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
