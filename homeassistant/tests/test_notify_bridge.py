"""Notification bridge tests."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification
from homeassistant.core import (
    Context,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import CONF_NOTIFY_SERVICE, CONF_PROPOSAL_PAGE

from .conftest import PROPOSALS, SUMMARY, calls, mock_backend, poll, setup_entry


async def test_persistent_notification_once_and_ack(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
) -> None:
    """A backend notification is shown once and acknowledged."""
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    assert "tempo_notif-1" in notifications
    assert notifications["tempo_notif-1"]["title"] == "Cours modifié"
    acks = calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")
    assert [a[2] for a in acks] == [{"id": "notif-1"}]

    # User dismisses it; the backend still lists it (ack lost): not shown again, ack retried.
    persistent_notification.async_dismiss(hass, "tempo_notif-1")
    await poll(hass)
    assert "tempo_notif-1" not in notifications
    acks = calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")
    assert len(acks) == 2


async def test_departure_state_never_creates_a_second_notification(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
) -> None:
    """Departure alerts come from the backend notifications only (one source, no duplicate):
    the departure state shown by the sensors never raises its own notification."""
    notifications = persistent_notification._async_get_or_create_notifications(hass)
    summary = deepcopy(SUMMARY)
    summary["departure_check"]["status"] = "leave_now"
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, summary=summary)
    await poll(hass)
    assert set(notifications) == {"tempo_notif-1"}


async def test_a_trip_alert_replaces_the_previous_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """The alerts and reminders of one trip share the backend's tag: the new one replaces the
    one shown, as a persistent notification and on the phone, where it is pushed as usual."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    trip = "departure:2026-11-23T10:00:00+01:00"
    alert = {
        "id": "alert-1",
        "kind": "departure",
        "title": "Partez plus tôt pour Analyse",
        "message": "Début : 10:00 — Départ : 09:10",
        "created_at": "2026-11-23T08:30:00+01:00",
        "due_at": "2026-11-23T10:00:00+01:00",
        "tag": trip,
    }
    mock_backend(aioclient_mock, notifications=[alert])
    await setup_entry(hass, entry)
    shown = persistent_notification._async_get_or_create_notifications(hass)
    tag = f"tempo_{trip}"
    assert shown[tag]["title"] == "Partez plus tôt pour Analyse"

    reminder = {
        **alert,
        "id": "reminder-2",
        "kind": "departure_reminder",
        "title": "Départ à 09:10 pour Analyse",
        "message": "Analyse : début 10:00, départ conseillé 09:10.",
    }
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, notifications=[reminder])  # the alert acknowledged
    await poll(hass)
    assert [key for key in shown if key.startswith("tempo_departure")] == [tag]
    assert shown[tag]["title"] == "Départ à 09:10 pour Analyse"
    # On the phone: one live notification, updated in place (tag limited to [A-Za-z0-9_-]).
    live = {"tag": "tempo_departure_2026-11-23T10_00_00_01_00", "live_update": True}
    trip_calls = [c for c in notify_calls if c.data["data"]["tag"] == live["tag"]]
    pushed = [c.data["title"] for c in trip_calls]
    assert pushed == ["Partez plus tôt pour Analyse", "Départ à 09:10 pour Analyse"]
    assert all(live.items() <= c.data["data"].items() for c in trip_calls)
    acks = calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")
    assert [a[2] for a in acks] == [{"id": "reminder-2"}]


async def test_proposal_pushed_once_without_actions(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A pending proposal outside a conversation with Lia is pushed once, without button, and
    an action event that is not one of Tempo's buttons says nothing to anyone."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)

    assert all("actions" not in c.data["data"] for c in notify_calls)
    proposal_calls = [c for c in notify_calls if "proposal" in c.data["data"].get("tag", "")]
    assert len(proposal_calls) == 1
    assert "Répondez à Tempo" in proposal_calls[0].data["message"]

    await poll(hass)
    assert len([c for c in notify_calls if "proposal" in c.data["data"].get("tag", "")]) == 1

    hass.bus.async_fire("mobile_app_notification_action", {"action": "TEMPO_APPROVE_prop-1"})
    await hass.async_block_till_done()
    assert calls(aioclient_mock, "POST", "/v1/proposals/prop-1/approve") == []


async def test_a_tap_on_a_proposal_opens_the_chosen_page(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """With the option, a tap on the notification of a change to confirm opens that page (the
    dashboard of Lia's card); the other notifications open the app as before."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={
            CONF_NOTIFY_SERVICE: "script.notifier",
            CONF_PROPOSAL_PAGE: "/lovelace/lia",
        },
    )
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    data = {c.data["data"]["tag"]: c.data["data"] for c in notify_calls}
    assert data["tempo_proposal_prop-1"] == {
        "tag": "tempo_proposal_prop-1",
        "clickAction": "/lovelace/lia",
        "url": "/lovelace/lia",
    }
    assert data["tempo_notif-1"] == {"tag": "tempo_notif-1"}

    claude = [*PROPOSALS, {**PROPOSALS[0], "id": "prop-2", "requested_by": "claude"}]
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, proposals=claude)
    await poll(hass)
    pushed = [
        c.data["data"] for c in notify_calls if c.data["data"]["tag"] == "tempo_proposal_prop-2"
    ]
    assert pushed == [{"tag": "tempo_proposal_prop-2"}]  # decided with Claude: the app opens

    # Opened on the conversation where it is answered (the user's choice of 08/12).
    asked = [*PROPOSALS, {**PROPOSALS[0], "id": "prop-3", "conversation_id": "lia-0a"}]
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, proposals=asked)
    await poll(hass)
    [pushed_3] = [c.data["data"] for c in notify_calls if c.data["data"]["tag"] == "lia-0a"]
    assert pushed_3["clickAction"] == pushed_3["url"] == "/lovelace/lia?conversation=lia-0a"


async def test_no_notify_service_no_push(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Without notify service, only persistent notifications are created."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    mock_backend(aioclient_mock)
    await setup_entry(hass, mock_config_entry)
    assert notify_calls == []


async def test_failed_mobile_delivery_is_retried_before_ack(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    attempts: dict[str, int] = {}

    async def deliver(call: ServiceCall) -> None:
        tag = call.data["data"]["tag"]
        attempts[tag] = attempts.get(tag, 0) + 1
        if attempts[tag] == 1:
            raise HomeAssistantError("temporarily unavailable")

    hass.services.async_register("script", "notifier", deliver)
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    assert not calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")

    await poll(hass)
    await poll(hass)
    assert attempts == {"tempo_notif-1": 2, "tempo_proposal_prop-1": 2}
    assert calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")


async def test_a_request_of_claude_is_confirmed_with_claude(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """A request prepared with Claude stays shown, its notification says it is confirmed in the
    conversation with Claude, not with Tempo (user's decision of 08/12)."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    claude = {**PROPOSALS[0], "id": "prop-c", "kind": "plan_changes", "requested_by": "claude"}
    mock_backend(aioclient_mock, proposals=[claude])
    await setup_entry(hass, entry)

    (pushed,) = [c for c in notify_calls if "proposal" in c.data["data"].get("tag", "")]
    assert "Claude" in pushed.data["message"]
    assert "Répondez à Tempo" not in pushed.data["message"]


async def test_the_live_notification_of_a_trip_ends_once_it_has_started(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Request of 10/12: the live notification of a trip is cleared on the phone once its
    commitment has started, and only then."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    start = dt_util.utcnow() + timedelta(minutes=30)
    alert = {
        "id": "alert-1",
        "kind": "departure",
        "title": "Analyse à 10h00",
        "message": "Pars maintenant · Bus E110 de 9h40",
        "created_at": "2026-11-23T08:30:00+01:00",
        "due_at": start.isoformat(),
        "tag": "departure:activity-1",
    }
    mock_backend(aioclient_mock, notifications=[alert])
    await setup_entry(hass, entry)
    (tag,) = {c.data["data"]["tag"] for c in notify_calls if c.data["data"].get("live_update")}
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, notifications=[])
    await poll(hass)
    trip = [c.data["message"] for c in notify_calls if c.data["data"]["tag"] == tag]
    assert trip == ["Pars maintenant · Bus E110 de 9h40"]  # not ended before the start
    freezer.move_to(start + timedelta(minutes=1))
    await poll(hass)
    await poll(hass)
    ends = [c.data for c in notify_calls if c.data["message"] == "clear_notification"]
    assert ends == [
        {
            "title": "",
            "message": "clear_notification",
            "sujet": "tempo",
            "urgence": "info",
            "data": {"tag": tag},
        }
    ]


async def test_a_live_notification_still_ends_after_a_restart(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The live notifications to end are saved: after a restart of Home Assistant, the one of a
    trip whose commitment has started is still ended on the phone."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    started = (dt_util.utcnow() - timedelta(minutes=5)).isoformat()
    coming = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    hass_storage[f"tempo.live.{entry.entry_id}"] = {
        "version": 1,
        "data": {"tempo_departure_a": started, "tempo_departure_b": coming},
    }
    mock_backend(aioclient_mock, notifications=[])
    await setup_entry(hass, entry)
    ends = [
        c.data["data"]["tag"] for c in notify_calls if c.data["message"] == "clear_notification"
    ]
    assert ends == ["tempo_departure_a"]
    assert hass_storage[f"tempo.live.{entry.entry_id}"]["data"] == {"tempo_departure_b": coming}


def _with_phone(entry: MockConfigEntry) -> MockConfigEntry:
    return MockConfigEntry(
        domain=entry.domain,
        unique_id=entry.unique_id,
        data=dict(entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )


async def test_on_board_the_last_ride_ends_the_live_notification(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Request of 10/12: on board the last ride of a trip (``departure_end``), its live
    notification ends on the phone and in Home Assistant."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = _with_phone(mock_config_entry)
    end = {
        "id": "end-1",
        "kind": "departure_end",
        "title": "Analyse à 10h00",
        "message": "Dans le Tram",
        "created_at": "2026-11-23T09:40:00+01:00",
        "due_at": (dt_util.utcnow() + timedelta(minutes=20)).isoformat(),
        "tag": "departure:activity-1",
    }
    mock_backend(aioclient_mock, summary=_no_check(), notifications=[end], proposals=[])
    await setup_entry(hass, entry)
    sent = [c.data for c in notify_calls]
    assert sent == [
        {
            "title": "",
            "message": "clear_notification",
            "sujet": "tempo",
            "urgence": "info",
            "data": {"tag": "tempo_departure_activity-1"},
        }
    ]
    assert not persistent_notification._async_get_or_create_notifications(hass)
    acks = calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")
    assert [a[2] for a in acks] == [{"id": "end-1"}]


def _no_check() -> dict[str, Any]:
    summary = deepcopy(SUMMARY)
    summary["departure_check"] = None
    return summary


async def test_the_phone_position_is_asked_for_around_a_departure(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Request of 10/12: from 30 min before a checked departure, the phone is asked for its
    position every 2 min (the iPhone sends it rarely by itself); not earlier, nor on board
    (request of 11/12), nor without a departure check."""
    notify_calls = async_mock_service(hass, "script", "notifier")

    def asked() -> int:
        return sum(c.data["message"] == "request_location_update" for c in notify_calls)

    summary = deepcopy(SUMMARY)
    summary["departure_check"]["leave_at"] = (dt_util.utcnow() + timedelta(minutes=40)).isoformat()
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, _with_phone(mock_config_entry))
    assert asked() == 0  # 40 min before the departure
    freezer.tick(timedelta(minutes=11))
    await poll(hass)
    assert asked() == 1
    freezer.tick(timedelta(minutes=1))
    await poll(hass)
    assert asked() == 1  # at most every 2 min
    freezer.tick(timedelta(minutes=1))
    await poll(hass)
    assert asked() == 2
    aioclient_mock.clear_requests()
    summary["departure_check"]["status"] = "on_board"
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    freezer.tick(timedelta(minutes=5))
    await poll(hass)
    assert asked() == 2  # on board: no request (request of 11/12)
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, summary=_no_check(), notifications=[])
    freezer.tick(timedelta(minutes=5))
    await poll(hass)
    assert asked() == 2  # no departure check: no request


QUESTION = {
    "id": "q-1",
    "kind": "attendance",
    "title": "Analyse à 14h00",
    "message": "Tu as quitté Campus. Tu vas encore au cours ?",
    "created_at": "2026-11-23T07:50:00+01:00",
    "tag": "q-1",
}
TAG = "lia-tempo-q-1"


async def _with_lia(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    *,
    proposals_after: list[dict[str, Any]] | None = None,
) -> tuple[list[ServiceCall], list[ServiceCall]]:
    """Tempo with a phone and a question, Lia's agent answering « Lia répond. »; after her
    reply, the backend lists ``proposals_after``."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    er.async_get(hass).async_get_or_create("conversation", "lia", "lia_assistant")
    said: list[ServiceCall] = []

    async def process(call: ServiceCall) -> ServiceResponse:
        said.append(call)
        if proposals_after is not None:
            aioclient_mock.clear_requests()
            mock_backend(aioclient_mock, notifications=[QUESTION], proposals=proposals_after)
        return {"response": {"speech": {"plain": {"speech": "Lia répond."}}}}

    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    mock_backend(aioclient_mock, notifications=[QUESTION], proposals=[])
    await setup_entry(hass, entry)
    hass.services.async_register(
        "conversation", "process", process, supports_response=SupportsResponse.ONLY
    )
    return notify_calls, said


async def test_a_question_is_answered_on_the_phone_to_lia(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """User's request of 11/12: « tu vas au cours ? » has « J'y vais », « Je n'y vais pas » and
    « Répondre »; the answer is said to Lia with the question, in a conversation of its own, and
    her reply replaces the question."""
    notify_calls, said = await _with_lia(hass, aioclient_mock, mock_config_entry)
    [asked] = [c.data for c in notify_calls if c.data["data"]["tag"] == "lia-tempo-q-1"]
    assert asked["title"] == "Analyse à 14h00"
    assert [a["action"] for a in asked["data"]["actions"]] == [
        "TEMPO_GO_q-1",
        "TEMPO_SKIP_q-1",
        "TEMPO_ASK_q-1",
    ]
    assert asked["data"]["actions"][2]["behavior"] == "textInput"

    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": "TEMPO_ASK_q-1", "reply_text": "seulement à 15h"},
        context=Context(user_id="user-1"),
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    [call] = said
    # Delivered, the question was acknowledged: it is searched among the read ones too.
    lookups = calls(aioclient_mock, "POST", "/v1/operations/list_notifications")
    assert {"unread_only": False, "limit": 50} in [c[2] for c in lookups]
    assert call.data["conversation_id"] == TAG
    assert call.data["text"] == (
        "Tempo me demande : « Analyse à 14h00 : Tu as quitté Campus. Tu vas encore au cours ? »"
        " Ma réponse : seulement à 15h"
    )
    assert call.context.user_id == "user-1"
    reply = notify_calls[-1].data
    assert reply["message"] == "Lia répond." and reply["data"]["tag"] == TAG
    # Nothing to confirm: the conversation goes on with « Répondre ».
    assert [a["action"] for a in reply["data"]["actions"]] == [f"TEMPO_SAY_{TAG}"]


async def test_a_change_lia_leaves_to_confirm_is_confirmed_on_the_phone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """« Je n'y vais pas »: Lia shows the change to confirm; her reply carries « Accepter » and
    « Refuser » (no second notification for the change), said to her in the same
    conversation."""
    absence = {**PROPOSALS[0], "id": "prop-9", "conversation_id": TAG}
    notify_calls, said = await _with_lia(
        hass, aioclient_mock, mock_config_entry, proposals_after=[absence]
    )
    hass.bus.async_fire("mobile_app_notification_action", {"action": "TEMPO_SKIP_q-1"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert said[0].data["text"].endswith("Ma réponse : Je n'y vais pas")
    reply = notify_calls[-1].data
    assert [a["action"] for a in reply["data"]["actions"]] == [
        f"TEMPO_YES_{TAG}",
        f"TEMPO_NO_{TAG}",
        f"TEMPO_SAY_{TAG}",
    ]
    await poll(hass)
    assert [c for c in notify_calls if c.data["data"]["tag"] == TAG][-1] is notify_calls[-1]

    hass.bus.async_fire("mobile_app_notification_action", {"action": f"TEMPO_YES_{TAG}"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert said[1].data["text"] == "Accepter"
    assert said[1].data["conversation_id"] == TAG


async def test_a_change_asked_to_lia_has_its_buttons(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """A change to confirm asked in a conversation with Lia: one notification for that
    conversation, with « Accepter », « Refuser » and « Répondre »."""
    notify_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    mock_backend(aioclient_mock, proposals=[{**PROPOSALS[0], "conversation_id": "lia-0a"}])
    await setup_entry(hass, entry)
    [pushed] = [c.data["data"] for c in notify_calls if c.data["data"]["tag"] == "lia-0a"]
    assert [a["action"] for a in pushed["actions"]] == [
        "TEMPO_YES_lia-0a",
        "TEMPO_NO_lia-0a",
        "TEMPO_SAY_lia-0a",
    ]


async def test_lia_failing_is_said_on_the_phone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Lia fails to answer: the phone says so in place of the question."""
    notify_calls, _ = await _with_lia(hass, aioclient_mock, mock_config_entry)

    async def broken(call: ServiceCall) -> ServiceResponse:
        raise HomeAssistantError("down")

    hass.services.async_register(
        "conversation", "process", broken, supports_response=SupportsResponse.ONLY
    )
    hass.bus.async_fire("mobile_app_notification_action", {"action": "TEMPO_GO_q-1"})
    await hass.async_block_till_done(wait_background_tasks=True)
    last = notify_calls[-1].data
    assert last["data"]["tag"] == TAG and last["message"].startswith("Lia ne peut pas répondre")


async def test_a_notification_script_delivers_tempo_data_unchanged(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """The home's notification script only delivers (infrastructure#9): Tempo gives its
    subject and the urgency of each kind, and keeps its tag and live notification in ``data``
    as it is; a compromised trip is urgent, a departure important, a point to check info."""
    script_calls = async_mock_service(hass, "script", "notifier")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "script.notifier"},
    )
    trip = "departure:2026-11-23T10:00:00+01:00"
    alert = {
        "id": "alert-1",
        "kind": "departure",
        "title": "Départ à 09:10 pour Analyse",
        "message": "Analyse : début 10:00, départ conseillé 09:10.",
        "created_at": "2026-11-23T08:30:00+01:00",
        "due_at": "2026-11-23T10:00:00+01:00",
        "tag": trip,
        "departure_status": "leave_now",
    }
    late = {**alert, "id": "alert-2", "tag": "departure:other", "departure_status": "late"}
    point = {**alert, "id": "issue-1", "kind": "plan_issue", "tag": "issue-1", "due_at": None}
    point.pop("departure_status")
    mock_backend(aioclient_mock, notifications=[alert, late, point])
    await setup_entry(hass, entry)
    sent = {c.data["data"]["tag"]: c.data for c in script_calls}
    departure = sent["tempo_departure_2026-11-23T10_00_00_01_00"]
    assert (departure["sujet"], departure["urgence"]) == ("tempo", "important")
    assert departure["title"] == "Départ à 09:10 pour Analyse"
    assert departure["data"] == {
        "tag": "tempo_departure_2026-11-23T10_00_00_01_00",
        "live_update": True,
        "notification_icon": "mdi:bus-clock",
    }
    assert sent["tempo_departure_other"]["urgence"] == "urgent"
    assert sent["tempo_issue-1"]["urgence"] == "info"


async def test_a_notify_service_is_no_longer_used(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """infrastructure#9: the script is the only door to the phone; an option still naming a
    notify service delivers nothing to it and says so."""
    notify_calls = async_mock_service(hass, "notify", "mobile_app_phone")
    entry = MockConfigEntry(
        domain=mock_config_entry.domain,
        unique_id=mock_config_entry.unique_id,
        data=dict(mock_config_entry.data),
        options={CONF_NOTIFY_SERVICE: "notify.mobile_app_phone"},
    )
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    assert notify_calls == []
    assert "no longer notifies through notify.mobile_app_phone" in caplog.text
