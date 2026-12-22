"""Notification bridge tests."""

from __future__ import annotations

from copy import deepcopy
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components import persistent_notification
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_capture_events
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import CONF_PHONES

from .conftest import PROPOSALS, SUMMARY, TRACKER, calls, mock_backend, phone, poll, setup_entry


def _with_phones(
    hass: HomeAssistant, entry: MockConfigEntry, *names: str
) -> tuple[MockConfigEntry, list[ServiceCall]]:
    """The entry notifying phones of the app (``iPhone`` by default, the tracker's phone), and
    the calls of their notify services, in order."""
    sent: list[ServiceCall] = []

    async def record(call: ServiceCall) -> None:
        sent.append(call)

    devices = []
    for name in names or ("iPhone",):
        devices.append(phone(hass, name, tracker=TRACKER if name == "iPhone" else None))
        hass.services.async_register("notify", f"mobile_app_{name.lower()}", record)
    chosen = MockConfigEntry(
        domain=entry.domain,
        unique_id=entry.unique_id,
        data=dict(entry.data),
        options={CONF_PHONES: devices},
    )
    return chosen, sent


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
    entry, notify_calls = _with_phones(hass, mock_config_entry)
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


async def test_only_a_request_of_claude_is_pushed(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """A source's proposal goes to Lia's inbox and a request prepared with Lia is confirmed in
    her conversation (#36): neither is pushed; Claude's is, once."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
    lia = {**PROPOSALS[0], "id": "prop-2", "conversation_id": "lia-0a"}
    claude = {**PROPOSALS[0], "id": "prop-3", "requested_by": "claude"}
    mock_backend(aioclient_mock, proposals=[PROPOSALS[0], lia, claude])
    await setup_entry(hass, entry)
    await poll(hass)
    pushed = [c.data["data"] for c in notify_calls if "proposal" in c.data["data"]["tag"]]
    assert pushed == [
        {
            "tag": "tempo_proposal_prop-3",
            "group": "tempo",
            "push": {"interruption-level": "passive"},
        }
    ]


async def test_no_phone_no_push(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Without a phone chosen, only persistent notifications are created."""
    _, notify_calls = _with_phones(hass, mock_config_entry)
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

    entry, _ = _with_phones(hass, mock_config_entry)
    hass.services.async_register("notify", "mobile_app_iphone", deliver)
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    assert not calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")

    await poll(hass)
    await poll(hass)
    assert attempts == {"tempo_notif-1": 2}
    assert calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")


async def test_a_request_of_claude_is_confirmed_with_claude(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """A request prepared with Claude stays shown, its notification says it is confirmed in the
    conversation with Claude, not with Tempo (user's decision of 08/12)."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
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
    entry, notify_calls = _with_phones(hass, mock_config_entry)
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
    assert ends == [{"title": "", "message": "clear_notification", "data": {"tag": tag}}]


async def test_a_live_notification_still_ends_after_a_restart(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    hass_storage: dict[str, Any],
) -> None:
    """The live notifications to end are saved: after a restart of Home Assistant, the one of a
    trip whose commitment has started is still ended on the phone."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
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


async def test_on_board_the_last_ride_ends_the_live_notification(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Request of 10/12: on board the last ride of a trip (``departure_end``), its live
    notification ends on the phone and in Home Assistant."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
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
    (request of 11/12), nor without a departure check. Only the tracked phone is asked, not
    another phone that gets the notifications."""
    entry, notify_calls = _with_phones(hass, mock_config_entry, "iPhone", "Relais")

    def asked() -> int:
        asked = [c.service for c in notify_calls if c.data["message"] == "request_location_update"]
        assert set(asked) <= {"mobile_app_iphone"}
        return len(asked)

    summary = deepcopy(SUMMARY)
    summary["departure_check"]["leave_at"] = (dt_util.utcnow() + timedelta(minutes=40)).isoformat()
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, entry)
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


@pytest.mark.parametrize(
    ("status", "leave_in"), [("late", 57), ("unknown_position", None), ("leave_now", -6)]
)
async def test_the_phone_position_is_asked_for_until_the_trip_ends(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    status: str,
    leave_in: int | None,
) -> None:
    """Issue #4 (user's decision of 22/12): past the planned departure, the phone is still
    asked for its position while the trip is checked, so that a bus really missed is said;
    the window starts from the planned departure (``departure``) even when the advice moved
    the departure later (another bus) or gave none, or the next trip is already shown."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
    now = dt_util.utcnow()
    summary = deepcopy(SUMMARY)
    summary["departure_check"] |= {
        "status": status,
        "leave_at": None if leave_in is None else (now + timedelta(minutes=leave_in)).isoformat(),
        "departure": (now - timedelta(minutes=6)).isoformat(),
    }
    summary["next_departure"]["departure"] = (now + timedelta(hours=3)).isoformat()
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, entry)
    assert [c.data["message"] for c in notify_calls] == ["request_location_update"]


QUESTION = {
    "id": "q-1",
    "kind": "attendance",
    "title": "Analyse à 14h00",
    "message": "Tu as quitté Campus. Tu vas encore au cours ?",
    "created_at": "2026-11-23T07:50:00+01:00",
    "tag": "q-1",
    "lia": True,
}


async def test_questions_and_problems_go_to_lia(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """User's decision of 21/12 (#36): what asks something of the user goes to Lia first. The
    bridge neither shows nor sends nor acknowledges it, and asks Lia to review while the
    backend has some to hand over; information still goes to the phone."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
    fired = async_capture_events(hass, "lia_inbox")
    mock_backend(aioclient_mock, summary={**SUMMARY, "inbox": 1}, notifications=[QUESTION])
    await setup_entry(hass, entry)
    shown = persistent_notification._async_get_or_create_notifications(hass)
    assert "tempo_q-1" not in shown and notify_calls == []
    assert calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification") == []
    assert len(fired) == 1
    await poll(hass)
    assert len(fired) == 2  # again while it waits: Lia reviews it once (her integration)
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, summary={**SUMMARY, "inbox": 0}, notifications=[])
    await poll(hass)
    assert len(fired) == 2


async def test_each_phone_gets_the_app_format(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """#46: each chosen phone gets the Home Assistant app's own format: Tempo's group, the tag,
    and the interruption level of each kind (a compromised trip time-sensitive, a departure
    active, a routing outage passive); nothing of the home's (quiet hours, urgency cap)."""
    entry, sent_calls = _with_phones(hass, mock_config_entry, "iPhone", "Relais")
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
    outage = {**alert, "id": "out-1", "kind": "routing_outage", "tag": "out-1", "due_at": None}
    outage.pop("departure_status")
    mock_backend(aioclient_mock, notifications=[alert, late, outage])
    await setup_entry(hass, entry)
    sent = {(c.service, c.data["data"]["tag"]): c.data for c in sent_calls}
    tag = "tempo_departure_2026-11-23T10_00_00_01_00"
    for service in ("mobile_app_iphone", "mobile_app_relais"):
        departure = sent[service, tag]
        assert departure == {
            "title": "Départ à 09:10 pour Analyse",
            "message": "Analyse : début 10:00, départ conseillé 09:10.",
            "data": {
                "tag": tag,
                "group": "tempo",
                "push": {"interruption-level": "active"},
                "live_update": True,
                "notification_icon": "mdi:bus-clock",
            },
        }
    levels = {
        t: c["data"]["push"]["interruption-level"]
        for (service, t), c in sent.items()
        if service == "mobile_app_iphone"
    }
    assert levels["tempo_departure_other"] == "time-sensitive"
    assert levels["tempo_out-1"] == "passive"


async def test_a_silent_update_of_a_trip_is_delivered_without_sound(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """#6 (user's decision of 22/12): an update of a trip's notification that is no more
    urgent comes under a new id with ``silent``: delivered, in place, as ``passive``, whatever
    its kind or status."""
    entry, sent_calls = _with_phones(hass, mock_config_entry)
    update = {
        "id": "trip-2",
        "kind": "departure",
        "title": "Analyse à 10h00",
        "message": "Pars maintenant · Bus 7 de 9h16",
        "created_at": "2026-11-23T09:10:00+01:00",
        "due_at": "2026-11-23T10:00:00+01:00",
        "tag": "departure:2026-11-23T10:00:00+01:00",
        "departure_status": "late",
        "silent": True,
    }
    mock_backend(aioclient_mock, notifications=[update])
    await setup_entry(hass, entry)
    (call,) = sent_calls
    assert call.data["message"] == "Pars maintenant · Bus 7 de 9h16"
    assert call.data["data"]["push"] == {"interruption-level": "passive"}


TRIP_QUESTION = {
    "id": "trip-3",
    "kind": "departure",
    "title": "Analyse à 10h00",
    "message": "Retard de 52 min : pars à 9h04\nTu n'es pas parti. Tu vas au cours ?",
    "created_at": "2026-11-23T09:10:00+01:00",
    "due_at": "2026-11-23T10:00:00+01:00",
    "tag": "departure:2026-11-23T10:00:00+01:00",
    "departure_status": "late",
    "silent": False,
    "question": {
        "thread": "lia-tempo-q1",
        "text": "Tu n'es pas parti. Tu vas au cours ?",
        "choices": ["J'y vais", "Je n'y vais pas"],
    },
}


async def test_a_trip_that_asks_a_question_carries_lia_s_buttons(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """#6 (user's decision of 22/12): a trip's notification that asks « Tu vas au cours ? »
    carries its choices as buttons that answer in the question's Lia thread (``lia.buttons``),
    under the trip's tag. A phone that failed gets the same buttons again: another call would
    use up those the other phone has."""
    entry, sent = _with_phones(hass, mock_config_entry, "iPhone", "Relais")
    asked: list[ServiceCall] = []

    async def buttons(call: ServiceCall) -> ServiceResponse:
        asked.append(call)
        return {
            "actions": [
                {"action": f"LIA_n{len(asked)}_{i}_{call.data['thread']}", "title": a["title"]}
                for i, a in enumerate(call.data["actions"])
            ]
        }

    hass.services.async_register("lia", "buttons", buttons, supports_response=SupportsResponse.ONLY)
    failed: list[str] = []

    async def relay(call: ServiceCall) -> None:
        if not failed:
            failed.append(call.service)
            raise HomeAssistantError("temporarily unavailable")
        sent.append(call)

    hass.services.async_register("notify", "mobile_app_relais", relay)
    mock_backend(aioclient_mock, notifications=[TRIP_QUESTION])
    await setup_entry(hass, entry)
    await poll(hass)
    assert [dict(call.data) for call in asked] == [
        {
            "thread": "lia-tempo-q1",
            "actions": [{"title": "J'y vais"}, {"title": "Je n'y vais pas"}],
            "message": "Tu n'es pas parti. Tu vas au cours ?",
            "subject": "tempo",
            "title": "Analyse à 10h00",
        }
    ]
    assert failed == ["mobile_app_relais"]
    actions = [
        {"action": "LIA_n1_0_lia-tempo-q1", "title": "J'y vais"},
        {"action": "LIA_n1_1_lia-tempo-q1", "title": "Je n'y vais pas"},
    ]
    assert sorted(c.service for c in sent) == ["mobile_app_iphone", "mobile_app_relais"]
    for call in sent:
        assert call.data["data"]["tag"] == "tempo_departure_2026-11-23T10_00_00_01_00"
        assert call.data["data"]["actions"] == actions


@pytest.mark.parametrize("lia", [None, HomeAssistantError, ValueError])
async def test_without_lia_a_trip_that_asks_a_question_is_sent_without_buttons(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    lia: type[Exception] | None,
) -> None:
    """Lia's integration not loaded, or failing whatever its error: the trip's notification is
    sent all the same, its text asking the question, without buttons."""
    entry, sent = _with_phones(hass, mock_config_entry)
    if lia is not None:

        async def buttons(call: ServiceCall) -> ServiceResponse:
            raise lia("Lia failed")

        hass.services.async_register(
            "lia", "buttons", buttons, supports_response=SupportsResponse.ONLY
        )
    mock_backend(aioclient_mock, notifications=[TRIP_QUESTION])
    await setup_entry(hass, entry)
    (call,) = sent
    assert call.data["message"] == TRIP_QUESTION["message"]
    assert "actions" not in call.data["data"]


async def test_a_phone_is_notified_under_the_name_it_registered_with(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """The app names a phone's notify service after the name the phone registered with: a
    name given by the user in Home Assistant changes nothing."""
    entry, notify_calls = _with_phones(hass, mock_config_entry)
    (device_id,) = entry.options[CONF_PHONES]
    dr.async_get(hass).async_update_device(device_id, name_by_user="Mon téléphone")
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    assert {c.service for c in notify_calls} == {"mobile_app_iphone"}


async def test_each_phone_gets_a_notification_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """A phone that fails gets the notification again at the next poll, the others never
    twice; a chosen device without a notify service (another integration's, a phone without
    push) is left out. Delivered to every phone, the notification is acknowledged."""
    entry, sent = _with_phones(hass, mock_config_entry, "iPhone", "Relais")
    silent = phone(hass, "Tablette")  # no notify service
    entry = MockConfigEntry(
        domain=entry.domain,
        unique_id=entry.unique_id,
        data=dict(entry.data),
        options={CONF_PHONES: [*entry.options[CONF_PHONES], silent]},
    )
    failed: list[str] = []

    async def relay(call: ServiceCall) -> None:
        if not failed:
            failed.append(call.service)
            raise HomeAssistantError("temporarily unavailable")
        sent.append(call)

    hass.services.async_register("notify", "mobile_app_relais", relay)
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)
    assert not calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")
    await poll(hass)
    await poll(hass)
    assert failed == ["mobile_app_relais"]
    delivered = [c.service for c in sent if c.data["data"]["tag"] == "tempo_notif-1"]
    assert sorted(delivered) == ["mobile_app_iphone", "mobile_app_relais"]
    assert calls(aioclient_mock, "POST", "/v1/operations/acknowledge_notification")


async def test_the_tracked_phone_alone_is_asked_for_its_position(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The position request goes to the phone of the tracker, whether or not it is chosen for
    the notifications; a tracker of another integration (no phone of the app) is not asked."""
    _, notify_calls = _with_phones(hass, mock_config_entry)  # the tracker's phone, not chosen
    summary = deepcopy(SUMMARY)
    summary["departure_check"]["leave_at"] = (dt_util.utcnow() + timedelta(minutes=10)).isoformat()
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, mock_config_entry)
    assert [c.data["message"] for c in notify_calls] == ["request_location_update"]


async def test_a_tracker_of_another_integration_is_not_asked(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tracker that is no phone of the app gets no position request, and no error."""
    other = MockConfigEntry(domain="traccar")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("traccar", "1")}, name="Traceur"
    )
    er.async_get(hass).async_get_or_create(
        "device_tracker",
        "traccar",
        "1",
        suggested_object_id=TRACKER.partition(".")[2],
        config_entry=other,
        device_id=device.id,
    )
    entry, notify_calls = _with_phones(hass, mock_config_entry, "Relais")
    summary = deepcopy(SUMMARY)
    summary["departure_check"]["leave_at"] = (dt_util.utcnow() + timedelta(minutes=10)).isoformat()
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, entry)
    assert "request_location_update" not in [c.data["message"] for c in notify_calls]
    assert "location request failed" not in caplog.text
