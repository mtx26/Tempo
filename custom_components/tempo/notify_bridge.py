"""Surface Tempo notifications, Claude's requests and departure alerts in Home Assistant.

* every new unread backend notification that only informs becomes a persistent notification,
  is pushed to the chosen phones, and is then acknowledged in the backend so it is not shown
  twice; both carry the backend's ``tag`` (``tempo_<tag>``): a notification replaces the
  one shown with the same tag (the alerts and reminders of one trip share theirs, the backend
  decides);
* a notification that asks something of the user (``lia``: a question, a conflict, a problem
  of the plan) and a source's proposal go to Lia first (user's decision of 21/12, #36): the
  bridge neither shows nor acknowledges them, and fires ``lia_inbox`` while the backend has
  some to hand over (``inbox`` of the summary). Lia reviews them and sends what is left for
  the user, with the buttons Tempo writes;
* a request prepared with Claude is pushed once, with a hint to confirm it with Claude; one
  prepared with Lia is confirmed in her conversation.

Departure alerts and reminders are ordinary backend notifications (one source, deduplicated
there): the bridge never builds its own. On the phone, those of a trip are one live
notification (``live_update``: a Live Activity on iOS, a Live Update on Android), updated in
place by each new one and ended once the commitment has started (user's request of 10/12);
the live notifications still to end are saved (``Store``), so a restart of Home Assistant
still ends them.

The option names the phones to notify, devices of the Home Assistant app (#46): each gets the
app's own format through its ``notify.mobile_app_<name>`` service (``title``, ``message``,
``data``: ``tag``, ``group``, ``push.interruption-level``). Tempo keeps every decision of its
notifications (when, text, tags, live notifications, interruption level:
``interruption_level``) and none of the home's (quiet hours, a cap on urgency): a phone that
relays to others applies its own. Tempo never sends the same notification twice.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .api import TempoError
from .const import (
    CONF_PHONES,
    CONF_TRACKER_ENTITY_ID,
    LIA_DOMAIN,
    LOCATION_REQUEST_BEFORE,
    LOCATION_REQUEST_INTERVAL,
    LOGGER,
)
from .coordinator import TempoConfigEntry, TempoCoordinator, TempoData
from .entity import parse_dt
from .sensor import departure_time

CLAUDE_HINT = (
    "Demande préparée avec Claude : confirmez-la ou refusez-la dans votre conversation avec Claude."
)
INBOX_EVENT = "lia_inbox"
"""Asks Lia to review Tempo's questions and problems (Lia's integration listens to it)."""
GROUP = "tempo"
"""The group of Tempo's notifications on the phone (``data.group``)."""
URGENT_DEPARTURES = frozenset({"leave_earlier", "at_risk", "late", "impossible"})
"""Departure alerts of an earlier departure or a compromised trip (``departure_status``)."""
IMPORTANT = frozenset({"departure", "departure_reminder", "reminder", "ics_changed", "transport"})
"""Departure, reminder, changed class, news of a journey."""
PASSIVE = "passive"


def interruption_level(notification: dict[str, Any]) -> str:
    """How a notification interrupts on the phone (``push.interruption-level``):
    ``time-sensitive`` for a compromised trip or an earlier departure, ``active`` for the kinds
    of ``IMPORTANT``, ``passive`` for the others (a routing outage, Claude's request...) and for
    an update the backend says is no more urgent (``silent``: delivered without sound, #6)."""
    if notification.get("silent"):
        return PASSIVE
    kind = notification.get("kind")
    if kind == "departure" and notification.get("departure_status") in URGENT_DEPARTURES:
        return "time-sensitive"
    return "active" if kind in IMPORTANT else PASSIVE


def phone_service(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The notify service of a phone of the Home Assistant app, named as the app names it after
    the name the phone registered with (the device's own name, not a name the user gave); none
    for a device without one (another integration's, a phone without push)."""
    device = None if device_id is None else dr.async_get(hass).async_get(device_id)
    service = None if device is None else slugify(f"mobile_app_{device.name}")
    return service if service and hass.services.has_service("notify", service) else None


TRIP_PREFIX = "departure:"
"""Backend tag of the notification of a trip (its ``due_at``: the trip's start)."""


def phone_tag(tag: str) -> str:
    """The tag as the companion app takes it: letters, digits, ``-`` and ``_``, at most 64."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", tag)[:64]


class TempoNotificationBridge:
    """Bridge between backend notifications/proposals and HA notifications."""

    def __init__(
        self, hass: HomeAssistant, entry: TempoConfigEntry, coordinator: TempoCoordinator
    ) -> None:
        """Initialize the bridge."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._surfaced: dict[str, set[str]] = {}
        """Notifications shown, and the phones that already have each one."""
        self._in_flight: set[str] = set()
        self._buttons: dict[str, list[dict[str, Any]]] = {}
        """The buttons Lia gave a notification that asks a question, kept for its retries: each
        call of ``lia.buttons`` uses up the ones given before."""
        self._notified_proposals: dict[str, set[str]] = {}
        """Claude's requests pushed, and the phones that already have each one."""
        self._location_requested = datetime.min.replace(tzinfo=dt_util.UTC)
        self._live: dict[str, str] = {}
        """Live notifications on the phone (phone tag) and the start that ends them (ISO)."""
        self._store: Store[dict[str, str]] = Store(hass, 1, f"tempo.live.{entry.entry_id}")
        self._unsubs: list[Callable[[], None]] = []

    @property
    def phones(self) -> list[str]:
        """The notify services of the chosen phones."""
        chosen = (phone_service(self._hass, d) for d in self._entry.options.get(CONF_PHONES, []))
        return [service for service in chosen if service is not None]

    @property
    def tracked_phone(self) -> str | None:
        """The notify service of the phone whose position Tempo reads (its tracker's device)."""
        tracker = self._entry.options.get(
            CONF_TRACKER_ENTITY_ID, self._entry.data.get(CONF_TRACKER_ENTITY_ID)
        )
        entity = None if tracker is None else er.async_get(self._hass).async_get(tracker)
        return None if entity is None else phone_service(self._hass, entity.device_id)

    async def async_start(self) -> None:
        """Load the live notifications to end, listen to coordinator updates, process."""
        self._live = await self._store.async_load() or {}
        self._unsubs.append(self._coordinator.async_add_listener(self._async_process))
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
        self._buttons = {key: kept for key, kept in self._buttons.items() if key in unread}
        self._notified_proposals = {
            key: sent for key, sent in self._notified_proposals.items() if key in pending
        }
        for notification in data.notifications:
            self._surface_notification(notification)
        self._end_started_trips()
        self._request_location(data)
        for proposal in data.proposals:
            if proposal.get("status", "pending") == "pending":
                self._notify_proposal(proposal)
        if (data.summary or {}).get("inbox"):
            self._hass.bus.async_fire(INBOX_EVENT)

    def _surface_notification(self, notification: dict[str, Any]) -> None:
        if (
            notification.get("acknowledged")
            or notification.get("id") is None
            or notification.get("lia")  # Lia's to hand to the user
        ):
            return
        notification_id = str(notification["id"])
        title = str(notification.get("title") or "Tempo")
        message = str(notification.get("message") or "")
        tag = f"tempo_{notification['tag']}"
        data: dict[str, Any] = {
            "tag": phone_tag(tag),
            "group": GROUP,
            "push": {"interruption-level": interruption_level(notification)},
        }
        due = notification.get("due_at")
        if notification.get("kind") == "departure_end":  # on board the last ride: ended
            persistent_notification.async_dismiss(self._hass, tag)
            self._surfaced.setdefault(notification_id, set())
            title, message, due, data = "", "clear_notification", None, {"tag": data["tag"]}
        elif str(notification["tag"]).startswith(TRIP_PREFIX) and due:
            data |= {"live_update": True, "notification_icon": "mdi:bus-clock"}
        else:
            due = None
        if notification_id not in self._surfaced:
            persistent_notification.async_create(
                self._hass, message, title=title, notification_id=tag
            )
            self._surfaced[notification_id] = set()
        if tag not in self._in_flight:
            self._in_flight.add(tag)
            self._hass.async_create_task(
                self._async_deliver(
                    notification_id, title, message, tag, data, due, notification.get("question")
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
        question: dict[str, Any] | None = None,
    ) -> None:
        try:
            phones, sent = self.phones, self._surfaced.setdefault(notification_id, set())
            if not sent.issuperset(phones):
                if question and notification_id not in self._buttons:
                    self._buttons[notification_id] = await self._async_lia_buttons(question, title)
                if actions := self._buttons.get(notification_id):
                    data = data | {"actions": actions}
                await self._async_call_notify(phones, title, message, data, sent)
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

    async def _async_lia_buttons(
        self, question: dict[str, Any], title: str
    ) -> list[dict[str, Any]]:
        """The buttons of a trip's notification that asks a question (issue #6): its choices,
        each answering in the question's Lia thread (``lia.buttons``). None without Lia: the
        notification still tells the trip."""
        if not self._hass.services.has_service(LIA_DOMAIN, "buttons"):
            LOGGER.warning("Tempo question sent without buttons: Lia's integration not loaded")
            return []
        request = {
            "thread": question["thread"],
            "actions": [{"title": choice} for choice in question["choices"]],
            "message": question["text"],
            "subject": GROUP,
            "title": title,
        }
        try:
            response = await self._hass.services.async_call(
                LIA_DOMAIN, "buttons", request, blocking=True, return_response=True
            )
        except Exception as err:  # whatever Lia's failure, the trip's notification still goes
            LOGGER.warning("Tempo question sent without buttons (%s)", type(err).__name__)
            return []
        actions = (response or {}).get("actions")
        return [a for a in actions if isinstance(a, dict)] if isinstance(actions, list) else []

    @callback
    def _request_location(self, data: TempoData) -> None:
        """During a trip, from ``LOCATION_REQUEST_BEFORE`` its departure, ask the tracked phone
        for its position every ``LOCATION_REQUEST_INTERVAL`` (the iPhone sends it rarely by
        itself): the departure check sees a missed ride, or the user on board (user's request
        of 10/12). On board, no more requests: the positions the phone sends itself still update
        the ride (user's request of 11/12). The departure is the earlier of the advice and the
        planned one, and the requests go on while the trip is checked, past its departure: a
        bus really missed is said (issue #4, user's decision of 22/12)."""
        service, now = self.tracked_phone, dt_util.utcnow()
        check = (data.summary or {}).get("departure_check")
        planned = [parse_dt(check.get(key)) for key in ("leave_at", "departure")] if check else []
        departure = min((t for t in planned if t), default=None) or departure_time(data)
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
            await self._async_call_notify([service], "", "request_location_update", {})
        except HomeAssistantError as err:
            LOGGER.warning("Tempo location request failed (%s)", type(err).__name__)

    @callback
    def _end_started_trips(self) -> None:
        """End the live notification of a trip once its commitment has started."""
        if not (phones := self.phones):
            return
        now = dt_util.utcnow()
        for tag, start in list(self._live.items()):
            if datetime.fromisoformat(start) <= now and tag not in self._in_flight:
                self._in_flight.add(tag)
                self._hass.async_create_task(self._async_end(phones, tag), eager_start=True)

    async def _async_end(self, phones: list[str], tag: str) -> None:
        try:
            await self._async_call_notify(phones, "", "clear_notification", {"tag": tag})
            self._live.pop(tag, None)
            await self._store.async_save(self._live)
        except HomeAssistantError as err:
            LOGGER.warning("Tempo live notification end will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    def _notify_proposal(self, proposal: dict[str, Any]) -> None:
        """A request prepared with Claude, pushed once: it is confirmed with Claude (user's
        decision of 08/12). Lia's requests are confirmed in her conversation, and a source's
        proposal goes to Lia's inbox (#36)."""
        phones = self.phones
        if not phones or proposal.get("id") is None or proposal.get("requested_by") != "claude":
            return
        proposal_id = str(proposal["id"])
        tag = f"tempo_proposal_{proposal_id}"
        if self._notified_proposals.get(proposal_id, set()).issuperset(phones) or (
            tag in self._in_flight
        ):
            return
        title = f"Tempo : {proposal.get('title') or 'modification à approuver'}"
        self._in_flight.add(tag)
        data = {"tag": tag, "group": GROUP, "push": {"interruption-level": PASSIVE}}
        self._hass.async_create_task(
            self._async_deliver_proposal(phones, proposal_id, title, CLAUDE_HINT, data),
            eager_start=True,
        )

    async def _async_deliver_proposal(
        self, phones: list[str], proposal_id: str, title: str, hint: str, data: dict[str, Any]
    ) -> None:
        tag = data["tag"]
        try:
            sent = self._notified_proposals.setdefault(proposal_id, set())
            await self._async_call_notify(phones, title, hint, data, sent)
        except HomeAssistantError as err:
            LOGGER.warning("Tempo proposal delivery will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    async def _async_call_notify(
        self,
        phones: list[str],
        title: str,
        message: str,
        data: dict[str, Any],
        sent: set[str] | None = None,
    ) -> None:
        """Deliver to each phone not in ``sent``, in the app's format, and add it there. Every
        phone is tried; a failure is raised after, so that only the phones left get it again
        (a technical message, without ``sent``, goes again to all: it alerts nobody)."""
        sent = set() if sent is None else sent
        payload = {"title": title, "message": message, "data": data}
        failure: HomeAssistantError | None = None
        for service in phones:
            if service in sent:
                continue
            try:
                await self._hass.services.async_call("notify", service, payload, blocking=True)
            except HomeAssistantError as err:
                failure = err
            else:
                sent.add(service)
        if failure is not None:
            raise failure
