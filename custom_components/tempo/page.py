"""The Tempo page of Home Assistant's sidebar (issue #77): its panel, and the websocket commands
that pass its requests on to the backend, whose rules and refusals apply. Whoever may control the
« Planning » calendar may use it. The browser never gets the backend's address nor its token."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import probatio
from homeassistant.auth.permissions.const import POLICY_CONTROL
from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import TempoApiError, TempoError, TempoTimeoutError
from .const import DOMAIN, PAGE_ELEMENT, PAGE_PATH, PAGE_URL
from .coordinator import TempoCoordinator
from .gestures import avoid_session

READS = ("get_schedule", "list_activities", "get_history")
CHANGES = ("create_event", "update_event", "cancel_event", "undo_change")

type Command = Callable[[TempoCoordinator, dict[str, Any]], Awaitable[dict[str, Any]]]


async def async_add_panel(hass: HomeAssistant) -> None:
    """Show the page in the sidebar (one page, whatever the number of entries)."""
    if frontend.async_panel_exists(hass, PAGE_PATH):
        return
    version = (await async_get_integration(hass, DOMAIN)).version
    await panel_custom.async_register_panel(
        hass,
        frontend_url_path=PAGE_PATH,
        webcomponent_name=PAGE_ELEMENT,
        sidebar_title="Tempo",
        sidebar_icon="mdi:calendar-clock",
        module_url=f"{PAGE_URL}?v={version}",
    )


@callback
def async_remove_panel(hass: HomeAssistant) -> None:
    """Remove the page from the sidebar."""
    frontend.async_remove_panel(hass, PAGE_PATH)


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    """Register the commands of the page."""
    for command in (ws_page, ws_read, ws_submit, ws_avoid, ws_decide):
        websocket_api.async_register_command(hass, command)


async def _answer(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
    command: Command,
    *,
    changes: bool = True,
) -> None:
    """Run a command and send its result, or why it failed: ``refused`` (the backend's words),
    ``unknown`` (no answer in time: a change may still be applied) or ``unavailable``."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        connection.send_error(msg["id"], "unavailable", "Tempo is not loaded")
        return
    entry = entries[0]
    planning = er.async_get(hass).async_get_entity_id(
        CALENDAR_DOMAIN, DOMAIN, f"{entry.entry_id}_calendar"
    )
    if not connection.user.permissions.check_entity(planning or "", POLICY_CONTROL):
        raise Unauthorized(entity_id=planning)
    coordinator: TempoCoordinator = entry.runtime_data.coordinator
    try:
        connection.send_result(msg["id"], await command(coordinator, msg))
    except TempoApiError as err:
        connection.send_error(msg["id"], "refused", err.detail)
    except TempoTimeoutError as err:
        connection.send_error(msg["id"], "unknown", str(err))
    except TempoError as err:
        connection.send_error(msg["id"], "unavailable", str(err))
    finally:
        if changes:
            await coordinator.async_request_refresh()


@websocket_api.websocket_command({probatio.Required("type"): "tempo/page"})
@websocket_api.async_response
async def ws_page(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """What the forms need: the known places, the days planned, and whether a plan can be
    computed now."""

    async def command(coordinator: TempoCoordinator, _: dict[str, Any]) -> dict[str, Any]:
        client = coordinator.client
        report = await client.diagnostics()
        return {
            "places": [{"id": p["id"], "name": p["name"]} for p in await client.places()],
            "horizon_days": (await client.context())["horizon_days"],
            "journeys": bool(report["motis"]["operational"]),
        }

    await _answer(hass, connection, msg, command, changes=False)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): "tempo/read",
        probatio.Required("operation"): probatio.In(READS),
        probatio.Optional("arguments", default={}): dict,
    }
)
@websocket_api.async_response
async def ws_read(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The planning, an activity or the history."""

    async def command(coordinator: TempoCoordinator, msg: dict[str, Any]) -> dict[str, Any]:
        return await coordinator.client.result(msg["operation"], msg["arguments"])

    await _answer(hass, connection, msg, command, changes=False)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): "tempo/submit",
        probatio.Required("name"): probatio.In(CHANGES),
        probatio.Required("arguments"): dict,
    }
)
@websocket_api.async_response
async def ws_submit(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """A change: applied at once, or its preview."""

    async def command(coordinator: TempoCoordinator, msg: dict[str, Any]) -> dict[str, Any]:
        asked = {"name": msg["name"], "arguments": msg["arguments"]}
        return await coordinator.client.submit([asked])

    await _answer(hass, connection, msg, command)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): "tempo/avoid",
        probatio.Required("activity_id"): str,
        probatio.Required("start"): cv.datetime,
        probatio.Required("end"): cv.datetime,
    }
)
@websocket_api.async_response
async def ws_avoid(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """A session shown at a time: « not at that time »."""

    async def command(coordinator: TempoCoordinator, msg: dict[str, Any]) -> dict[str, Any]:
        start, end = dt_util.as_local(msg["start"]), dt_util.as_local(msg["end"])
        client = coordinator.client
        return await client.submit(await avoid_session(client, msg["activity_id"], start, end))

    await _answer(hass, connection, msg, command)


@websocket_api.websocket_command(
    {
        probatio.Required("type"): "tempo/decide",
        probatio.Required("proposal_id"): str,
        probatio.Required("approve"): bool,
    }
)
@websocket_api.async_response
async def ws_decide(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The preview applied, or given up."""

    async def command(coordinator: TempoCoordinator, msg: dict[str, Any]) -> dict[str, Any]:
        return await coordinator.client.decide(msg["proposal_id"], msg["approve"])

    await _answer(hass, connection, msg, command)
