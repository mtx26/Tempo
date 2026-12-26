"""The Tempo page: its panel, and the commands it sends through Home Assistant."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import probatio
import pytest
from homeassistant.auth.permissions import PolicyPermissions
from homeassistant.components import frontend, websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import PAGE_PATH

from .conftest import CHANGES, PLACES, calls, mock_backend, mock_result

DONE = {"status": "completed", "change_id": "c", "text": "Dentiste ajouté."}
SESSION = {
    "activity_id": "task-1",
    "start": "2026-11-23T12:00:00+00:00",  # 13:00 in Home Assistant's time zone
    "end": "2026-11-23T13:30:00+00:00",
}


async def _send(
    hass: HomeAssistant, message: dict[str, Any], *, entities: bool | dict[str, Any] = True
) -> Mock:
    """The command run as the frontend's connection does, for a user with this policy."""
    handler, schema = hass.data[websocket_api.DOMAIN][message["type"]]
    connection = Mock()
    connection.user.permissions = PolicyPermissions({"entities": entities}, Mock())
    sent = {"id": 1, **message}
    handler(hass, connection, schema(sent) if schema else sent)  # none: only a type
    await hass.async_block_till_done(wait_background_tasks=True)
    return connection


def _submitted(aioclient_mock: AiohttpClientMocker) -> list[Any]:
    return [call[2] for call in calls(aioclient_mock, "post", "/v1/changes")]


async def test_the_page_is_in_the_sidebar_while_tempo_is_loaded(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    panel = hass.data[frontend.DATA_PANELS][PAGE_PATH]
    assert (panel.sidebar_title, panel.require_admin) == ("Tempo", False)
    assert panel.config["_panel_custom"]["name"] == "tempo-page"
    assert await hass.config_entries.async_unload(init_integration.entry_id)
    assert not frontend.async_panel_exists(hass, PAGE_PATH)
    connection = await _send(hass, {"type": "tempo/page"})
    assert connection.send_error.call_args.args[1] == "unavailable"


async def test_the_page_opens_with_what_its_forms_need(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    connection = await _send(hass, {"type": "tempo/page"})
    places = [{"id": p["id"], "name": p["name"]} for p in PLACES]  # never their position
    answer = {"places": places, "journeys": True}
    connection.send_result.assert_called_once_with(1, answer)


async def test_the_page_reads_only_what_it_shows(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    mock_result(aioclient_mock, "get_history", {"entries": [], "more": False})
    read = {"type": "tempo/read", "operation": "get_history", "arguments": {"limit": 5}}
    connection = await _send(hass, read)
    connection.send_result.assert_called_once_with(1, {"entries": [], "more": False})
    assert calls(aioclient_mock, "post", "/v1/operations/get_history")[0][2] == {"limit": 5}
    with pytest.raises(probatio.Invalid):
        await _send(hass, {"type": "tempo/read", "operation": "get_location"})
    with pytest.raises(probatio.Invalid):
        await _send(hass, {"type": "tempo/submit", "name": "update_settings", "arguments": {}})


async def test_a_change_is_sent_then_tempo_is_read_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    aioclient_mock.post(CHANGES, json=DONE)
    reads = len(calls(aioclient_mock, "post", "/v1/operations/get_summary"))
    change = {"name": "create_event", "arguments": {"title": "Dentiste"}}
    connection = await _send(hass, {"type": "tempo/submit", **change})
    connection.send_result.assert_called_once_with(1, DONE)
    assert _submitted(aioclient_mock) == [{"changes": [change], "at_once": False}]
    assert len(calls(aioclient_mock, "post", "/v1/operations/get_summary")) > reads


async def test_a_session_is_avoided_at_the_time_shown(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    held = {"source": "time", "activity_id": "task-1"}
    mock_result(aioclient_mock, "get_rules", {"conditions": [held]})
    aioclient_mock.post(CHANGES, json=DONE)
    await _send(hass, {"type": "tempo/avoid", **SESSION})
    [sent] = _submitted(aioclient_mock)
    freed, avoided = sent["changes"]
    assert freed["arguments"] == {"activity_id": "task-1", "clear_time": True}
    slot = {"from": "2026-11-23T13:00", "to": "2026-11-23T14:30"}
    assert avoided["arguments"]["ranges"] == [slot] and sent["at_once"] is False


async def test_a_preview_is_confirmed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    aioclient_mock.post(f"{CHANGES}/p1", json=DONE)
    await _send(hass, {"type": "tempo/confirm", "proposal_id": "p1"})
    assert len(calls(aioclient_mock, "post", "/v1/changes/p1")) == 1


async def test_only_who_controls_the_planning_uses_the_page(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    aioclient_mock.post(CHANGES, json=DONE)
    change = {"type": "tempo/submit", "name": "create_event", "arguments": {}}
    reader = {"entity_ids": {"calendar.tempo_planning": {"read": True}}}
    connection = await _send(hass, change, entities=reader)
    refused = connection.async_handle_exception.call_args.args[1]
    assert isinstance(refused, Unauthorized) and _submitted(aioclient_mock) == []
    owner = {"entity_ids": {"calendar.tempo_planning": True}}
    assert (await _send(hass, change, entities=owner)).send_result.called


@pytest.mark.parametrize(
    ("answer", "code", "message"),
    [
        ({"status": 422, "json": {"detail": "lieu inconnu"}}, "refused", "lieu inconnu"),
        ({"exc": TimeoutError()}, "unknown", "timeout"),
        ({"status": 500}, "unavailable", "server error 500"),
    ],
)
async def test_a_failure_says_which(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    answer: dict[str, Any],
    code: str,
    message: str,
) -> None:
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock)
    aioclient_mock.post(CHANGES, **answer)
    change = {"type": "tempo/submit", "name": "create_event", "arguments": {}}
    (await _send(hass, change)).send_error.assert_called_once_with(1, code, message)


NODE = shutil.which("node")


@pytest.mark.skipif(NODE is None, reason="needs Node.js")
def test_the_page_s_script() -> None:
    script = Path(__file__).with_name("page.test.mjs")
    run = subprocess.run(  # noqa: S603
        [str(NODE), "--test", str(script)], capture_output=True, text=True
    )
    assert run.returncode == 0, run.stdout
