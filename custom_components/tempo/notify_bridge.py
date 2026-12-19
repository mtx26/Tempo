"""Surface Tempo notifications, proposals and departure alerts in Home Assistant.

A notification never changes anything by itself: its buttons only answer Lia, the home's
assistant, as if the user wrote to her (user's request of 11/12), and Lia changes Tempo through
the conversation like any other message:

* a question « tu vas au cours ? » (``attendance``) has « J'y vais », « Je n'y vais pas » and
  « Répondre » (a text): the answer goes to Lia with the question, in a conversation of its own
  (``lia-tempo-<notification>``);
* a change to confirm asked in a conversation with Lia (``lia-``), and each reply of Lia to an
  answer given on the phone, has « Accepter », « Refuser » (when a change waits for the user)
  and « Répondre »: said to Lia in that conversation;
* Lia's reply replaces the notification answered (one per conversation, its ``tag``).

* every new unread backend notification becomes a persistent notification, is pushed to the
  optional notify service, and is then acknowledged in the backend so it is not shown twice;
  both carry the backend's ``tag`` (``tempo_<tag>``): a notification replaces the one shown
  with the same tag (the alerts and reminders of one trip share theirs, the backend decides);
* pending proposals are pushed once to the optional notify service, with a hint to answer
  the assistant; with the option ``proposal_page``, a tap opens that page (the dashboard of
  Lia's card, where the conversation is shown) with ``conversation=`` the conversation where the
  request is answered, except for Claude's requests (decided with Claude).

Departure alerts and reminders are ordinary backend notifications (one source, deduplicated
there): the bridge never builds its own. On the phone, those of a trip are one live
notification (``live_update``: a Live Activity on iOS, a Live Update on Android), updated in
place by each new one and ended once the commitment has started (user's request of 10/12);
the live notifications still to end are saved (``Store``), so a restart of Home Assistant
still ends them.

The option names the home's notification script (``script.xxx``, the only door to the phone,
infrastructure#9; a ``notify.xxx`` service is no longer used): it takes ``title``,
``message``, ``sujet``, ``urgence`` and ``data``, and only delivers (its own rules: quiet hours,
interruption level, group). Tempo keeps every decision of its notifications (when, text,
buttons, tags, live notifications, urgency: ``urgency``): ``data`` reaches the phone as it is,
and Tempo never sends the same notification twice.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast
from urllib.parse import urlencode

from homeassistant.components import persistent_notification
from homeassistant.core import Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import TempoError
from .const import (
    CONF_NOTIFY_SERVICE,
    CONF_PROPOSAL_PAGE,
    LOCATION_REQUEST_BEFORE,
    LOCATION_REQUEST_INTERVAL,
    LOGGER,
    NOTIFY_DOMAINS,
)
from .coordinator import TempoConfigEntry, TempoCoordinator, TempoData
from .sensor import departure_time

PROPOSAL_HINT = "Répondez à Tempo, par exemple « accepte la proposition » ou « refuse »."
CLAUDE_HINT = (
    "Demande préparée avec Claude : confirmez-la ou refusez-la dans votre conversation avec Claude."
)


LIA_CONVERSATION = "lia-"
"""The conversations of Lia (the ids its card makes): their changes are confirmed with Lia."""
ACTION_EVENT = "mobile_app_notification_action"
ACTION_PREFIX = "TEMPO_"
QUESTION_ACTIONS = {"GO": "J'y vais", "SKIP": "Je n'y vais pas"}
"""The answers of a question (``attendance``), said to Lia after the question."""
CONFIRM_ACTIONS = {"YES": "Accepter", "NO": "Refuser"}
"""The answers of a change to confirm, said to Lia as they are."""
UNAVAILABLE = "Lia ne peut pas répondre pour le moment. Réponds-lui dans sa carte."
SUBJECT = "tempo"
"""The subject given to a notification script: Tempo is the only sender of its notifications."""
URGENT_DEPARTURES = frozenset({"leave_earlier", "at_risk", "late", "impossible"})
"""Departure alerts of an earlier departure or a compromised trip (``departure_status``)."""
IMPORTANT = frozenset(
    {"departure", "departure_reminder", "attendance", "reminder", "ics_changed", "transport"}
)
"""Departure, attendance at a class, reminder, changed class, news of a journey."""


def urgency(notification: dict[str, Any]) -> str:
    """How urgent a notification is for the script (infrastructure#9): ``urgent`` for a
    compromised trip or an earlier departure, ``important`` for the kinds of ``IMPORTANT``,
    ``info`` for the others (a point of the plan to check, an iCal warning, a question...). An
    update in place carries the urgency of its own notification."""
    kind = notification.get("kind")
    if kind == "departure" and notification.get("departure_status") in URGENT_DEPARTURES:
        return "urgent"
    return "important" if kind in IMPORTANT else "info"


TRIP_PREFIX = "departure:"
"""Backend tag of the alerts and reminders of one trip (their ``due_at``: its start)."""


def phone_tag(tag: str) -> str:
    """The tag as the companion app takes it: letters, digits, ``-`` and ``_``, at most 64."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", tag)[:64]


def question_conversation(notification_id: str) -> str:
    """The conversation with Lia where a question is answered."""
    return f"{LIA_CONVERSATION}tempo-{notification_id}"


def _actions(key: str, answers: dict[str, str], reply: str = "SAY") -> list[dict[str, str]]:
    """The buttons of a notification answered to Lia, then « Répondre » (a text)."""
    buttons = [
        {"action": f"{ACTION_PREFIX}{verb}_{key}", "title": t} for verb, t in answers.items()
    ]
    text = {"action": f"{ACTION_PREFIX}{reply}_{key}", "title": "Répondre", "behavior": "textInput"}
    return [*buttons, text]


class TempoNotificationBridge:
    """Bridge between backend notifications/proposals and HA notifications."""

    def __init__(
        self, hass: HomeAssistant, entry: TempoConfigEntry, coordinator: TempoCoordinator
    ) -> None:
        """Initialize the bridge."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._surfaced: dict[str, bool] = {}
        self._in_flight: set[str] = set()
        self._notified_proposals: set[str] = set()
        self._answering: set[str] = set()
        """Conversations with an answer given on the phone: Lia's reply is notified with it."""
        self._location_requested = datetime.min.replace(tzinfo=dt_util.UTC)
        self._live: dict[str, str] = {}
        """Live notifications on the phone (phone tag) and the start that ends them (ISO)."""
        self._store: Store[dict[str, str]] = Store(hass, 1, f"tempo.live.{entry.entry_id}")
        self._unsubs: list[Callable[[], None]] = []

    @property
    def notify_service(self) -> str | None:
        """Return the configured notification script (``script.xxx``)."""
        value = self._entry.options.get(CONF_NOTIFY_SERVICE)
        return value if isinstance(value, str) and value.startswith(NOTIFY_DOMAINS) else None

    async def async_start(self) -> None:
        """Load the live notifications to end, listen to coordinator updates, process."""
        configured = self._entry.options.get(CONF_NOTIFY_SERVICE)
        if configured and self.notify_service is None:
            LOGGER.warning(
                "Tempo no longer notifies through %s: choose the home's notification script "
                "(script.xxx) in the integration options",
                configured,
            )
        self._live = await self._store.async_load() or {}
        self._unsubs.append(self._coordinator.async_add_listener(self._async_process))
        self._unsubs.append(self._hass.bus.async_listen(ACTION_EVENT, self._async_action))
        self._async_process()

    @callback
    def async_stop(self) -> None:
        """Remove listeners."""
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def _async_process(self) -> None:
        data = self._coordinator.data
        if data is None:
            return
        unread = {str(n["id"]) for n in data.notifications if n.get("id") is not None}
        pending = {str(p["id"]) for p in data.proposals if p.get("id") is not None}
        self._surfaced = {key: sent for key, sent in self._surfaced.items() if key in unread}
        self._notified_proposals.intersection_update(pending)
        for notification in data.notifications:
            self._surface_notification(notification)
        self._end_started_trips()
        self._request_location(data)
        for proposal in data.proposals:
            if proposal.get("status", "pending") == "pending":
                self._notify_proposal(proposal)

    def _surface_notification(self, notification: dict[str, Any]) -> None:
        if notification.get("acknowledged") or notification.get("id") is None:
            return
        notification_id = str(notification["id"])
        title = str(notification.get("title") or "Tempo")
        message = str(notification.get("message") or "")
        tag = f"tempo_{notification['tag']}"
        data: dict[str, Any] = {"tag": phone_tag(tag)}
        due = notification.get("due_at")
        if notification.get("kind") == "departure_end":  # on board the last ride: ended
            persistent_notification.async_dismiss(self._hass, tag)
            self._surfaced.setdefault(notification_id, False)
            title, message, due = "", "clear_notification", None
        elif str(notification["tag"]).startswith(TRIP_PREFIX) and due:
            data |= {"live_update": True, "notification_icon": "mdi:bus-clock"}
        elif notification.get("kind") == "attendance":  # answered to Lia (user's request, 11/12)
            due, data = (
                None,
                {
                    "tag": phone_tag(question_conversation(notification_id)),
                    "actions": _actions(notification_id, QUESTION_ACTIONS, "ASK"),
                },
            )
        else:
            due = None
        if notification_id not in self._surfaced:
            persistent_notification.async_create(
                self._hass, message, title=title, notification_id=tag
            )
            self._surfaced[notification_id] = False
        if tag not in self._in_flight:
            self._in_flight.add(tag)
            self._hass.async_create_task(
                self._async_deliver(
                    notification_id, title, message, tag, data, due, urgency(notification)
                ),
                eager_start=True,
            )

    async def _async_deliver(
        self,
        notification_id: str,
        title: str,
        message: str,
        tag: str,
        data: dict[str, Any],
        due: str | None,
        urgence: str,
    ) -> None:
        try:
            service = self.notify_service
            if service is not None and not self._surfaced.get(notification_id):
                await self._async_call_notify(service, title, message, data, urgence)
                self._surfaced[notification_id] = True
                if due is not None:
                    self._live[data["tag"]] = due
                    await self._store.async_save(self._live)
                elif self._live.pop(data["tag"], None) is not None:
                    await self._store.async_save(self._live)
            await self._coordinator.client.ack_notification(notification_id)
        except (HomeAssistantError, TempoError) as err:
            LOGGER.warning("Tempo notification delivery will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    @callback
    def _request_location(self, data: TempoData) -> None:
        """During a trip, from ``LOCATION_REQUEST_BEFORE`` its departure, ask the phone for its
        position every ``LOCATION_REQUEST_INTERVAL`` (the iPhone sends it rarely by itself):
        the departure check sees a missed ride, or the user on board (user's request of
        10/12). On board, no more requests: the positions the phone sends itself still update
        the ride (user's request of 11/12)."""
        service, now = self.notify_service, dt_util.utcnow()
        departure, check = departure_time(data), (data.summary or {}).get("departure_check")
        if (
            service is None
            or not check
            or check.get("status") == "on_board"
            or departure is None
            or now < departure - LOCATION_REQUEST_BEFORE
            or now - self._location_requested < LOCATION_REQUEST_INTERVAL
        ):
            return
        self._location_requested = now
        self._hass.async_create_task(self._async_request_location(service), eager_start=True)

    async def _async_request_location(self, service: str) -> None:
        try:
            await self._async_call_notify(service, "", "request_location_update", {})
        except HomeAssistantError as err:
            LOGGER.warning("Tempo location request failed (%s)", type(err).__name__)

    @callback
    def _end_started_trips(self) -> None:
        """End the live notification of a trip once its commitment has started."""
        if (service := self.notify_service) is None:
            return
        now = dt_util.utcnow()
        for tag, start in list(self._live.items()):
            if datetime.fromisoformat(start) <= now and tag not in self._in_flight:
                self._in_flight.add(tag)
                self._hass.async_create_task(self._async_end(service, tag), eager_start=True)

    async def _async_end(self, service: str, tag: str) -> None:
        try:
            await self._async_call_notify(service, "", "clear_notification", {"tag": tag})
            self._live.pop(tag, None)
            await self._store.async_save(self._live)
        except HomeAssistantError as err:
            LOGGER.warning("Tempo live notification end will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    def _notify_proposal(self, proposal: dict[str, Any]) -> None:
        if (service := self.notify_service) is None or proposal.get("id") is None:
            return
        proposal_id = str(proposal["id"])
        conversation = proposal.get("conversation_id")
        lia = (
            conversation
            if isinstance(conversation, str) and conversation.startswith(LIA_CONVERSATION)
            else None
        )
        # One notification per conversation with Lia: the reply to an answer given on the
        # phone carries the change to confirm (``_async_answer``).
        tag = phone_tag(lia) if lia else f"tempo_proposal_{proposal_id}"
        if (
            proposal_id in self._notified_proposals
            or tag in self._in_flight
            or conversation in self._answering
        ):
            return
        title = f"Tempo : {proposal.get('title') or 'modification à approuver'}"
        # Confirmed where it was asked (user's decision of 08/12): Claude's with Claude.
        claude = proposal.get("requested_by") == "claude"
        hint = CLAUDE_HINT if claude else PROPOSAL_HINT
        data: dict[str, Any] = {"tag": tag} | ({} if claude else self._page(conversation))
        if lia:
            data["actions"] = _actions(lia, CONFIRM_ACTIONS)
        self._in_flight.add(tag)
        self._hass.async_create_task(
            self._async_deliver_proposal(service, proposal_id, title, hint, data),
            eager_start=True,
        )

    def _page(self, conversation: Any) -> dict[str, str]:
        """What a tap opens, with the option: the page of Lia's card (``clickAction``: the
        Android app; ``url``: the iOS app), on the conversation where it is answered (user's
        choice of 08/12)."""
        page = self._entry.options.get(CONF_PROPOSAL_PAGE)
        if not page:
            return {}
        if conversation:
            page += ("&" if "?" in page else "?") + urlencode({"conversation": conversation})
        return {"clickAction": page, "url": page}

    @callback
    def _async_action(self, event: Event) -> None:
        """A button of a notification answered to Lia (``_actions``)."""
        action = str(event.data.get("action") or "")
        verb, _, key = action.removeprefix(ACTION_PREFIX).partition("_")
        if not action.startswith(ACTION_PREFIX) or not key:
            return
        answer = (QUESTION_ACTIONS | CONFIRM_ACTIONS).get(verb) or (
            str(event.data.get("reply_text") or "").strip() if verb in ("ASK", "SAY") else ""
        )
        if not answer:
            return
        self._hass.async_create_task(
            self._async_answer(verb, key, answer, event.context.user_id), eager_start=True
        )

    async def _async_answer(self, verb: str, key: str, answer: str, user: str | None) -> None:
        """Say the answer to Lia, then notify her reply in place of the notification answered,
        with the change it leaves to confirm, if any."""
        if (service := self.notify_service) is None:
            return
        question = verb in ("GO", "SKIP", "ASK")
        conversation = question_conversation(key) if question else key
        title, text = "Lia", answer
        self._answering.add(conversation)
        try:
            if question:
                # Delivered, the question is acknowledged: searched among the read ones too.
                asked = await self._coordinator.client.result(
                    "list_notifications", {"unread_only": False, "limit": 50}
                )
                found = next((n for n in asked["notifications"] if str(n.get("id")) == key), None)
                if found is None:
                    LOGGER.warning("Tempo question %s answered on the phone was not found", key)
                    return
                title = str(found.get("title") or "Tempo")
                text = (
                    f"Tempo me demande : « {title} : {found.get('message')} » Ma réponse : {answer}"
                )
            spoken = await self._async_ask_lia(text, conversation, user)
            await self._coordinator.async_refresh()
            pending = next(
                (
                    p
                    for p in (self._coordinator.data.proposals if self._coordinator.data else [])
                    if p.get("conversation_id") == conversation
                    and p.get("status", "pending") == "pending"
                ),
                None,
            )
            data: dict[str, Any] = {
                "tag": phone_tag(conversation),
                "actions": _actions(conversation, CONFIRM_ACTIONS if pending else {}),
            } | self._page(conversation)
            await self._async_call_notify(service, title, spoken or UNAVAILABLE, data)
            if pending is not None:
                self._notified_proposals.add(str(pending["id"]))
        except (HomeAssistantError, TempoError) as err:
            LOGGER.warning("Tempo answer to Lia failed (%s)", type(err).__name__)
            try:  # said on the phone, in place of the notification answered
                data = {"tag": phone_tag(conversation)} | self._page(conversation)
                await self._async_call_notify(service, title, UNAVAILABLE, data)
            except HomeAssistantError:
                LOGGER.warning("Tempo could not tell the phone that Lia did not answer")
        finally:
            self._answering.discard(conversation)

    async def _async_ask_lia(self, text: str, conversation: str, user: str | None) -> str | None:
        """Lia's reply to ``text`` in ``conversation`` (her Assist agent); None without Lia."""
        agent = next(
            (
                e.entity_id
                for e in er.async_get(self._hass).entities.values()
                if e.platform == "lia" and e.domain == "conversation"
            ),
            None,
        )
        if agent is None:
            LOGGER.warning("Lia's conversation agent was not found: the answer was not sent")
            return None
        result = await self._hass.services.async_call(
            "conversation",
            "process",
            {"agent_id": agent, "text": text, "conversation_id": conversation, "language": "fr"},
            blocking=True,
            return_response=True,
            context=Context(user_id=user),
        )
        response: dict[str, Any] = cast(dict[str, Any], result or {})
        speech = (response.get("response") or {}).get("speech") or {}
        return str((speech.get("plain") or {}).get("speech") or "").strip() or None

    async def _async_deliver_proposal(
        self, service: str, proposal_id: str, title: str, hint: str, data: dict[str, Any]
    ) -> None:
        tag = data["tag"]
        try:
            await self._async_call_notify(service, title, hint, data)
            self._notified_proposals.add(proposal_id)
        except HomeAssistantError as err:
            LOGGER.warning("Tempo proposal delivery will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    async def _async_call_notify(
        self, service: str, title: str, message: str, data: dict[str, Any], urgence: str = "info"
    ) -> None:
        """Deliver through the home's notification script (``urgence``: ``urgency``; the
        technical messages, proposals and Lia's replies are ``info``)."""
        domain, _, name = service.partition(".")
        payload = {
            "title": title,
            "message": message,
            "sujet": SUBJECT,
            "urgence": urgence,
            "data": data,
        }
        await self._hass.services.async_call(domain, name, payload, blocking=True)
