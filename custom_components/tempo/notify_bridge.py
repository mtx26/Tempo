"""Surface Tempo notifications, proposals and departure alerts in Home Assistant.

Notifications are informative only: they carry no action button. Approving or refusing a
proposal, or changing anything, is done by talking to the Tempo assistant.

* every new unread backend notification becomes a persistent notification, is pushed to the
  optional notify service, and is then acknowledged in the backend so it is not shown twice;
  both carry the backend's ``tag`` (``tempo_<tag>``): a notification replaces the one shown
  with the same tag (the alerts and reminders of one trip share theirs, the backend decides);
* pending proposals are pushed once to the optional notify service, with a hint to answer
  the assistant; with the option ``proposal_page``, a tap opens that page (the dashboard of
  Lia's card, where the conversation is shown) with ``conversation=`` the conversation where the
  request is answered, except for Claude's requests (decided with Claude).

Departure alerts and reminders are ordinary backend notifications (one source, deduplicated
there): the bridge never builds its own.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .api import TempoError
from .const import CONF_NOTIFY_SERVICE, CONF_PROPOSAL_PAGE, LOGGER
from .coordinator import TempoConfigEntry, TempoCoordinator

PROPOSAL_HINT = "Répondez à Tempo, par exemple « accepte la proposition » ou « refuse »."
CLAUDE_HINT = (
    "Demande préparée avec Claude : confirmez-la ou refusez-la dans votre conversation avec Claude."
)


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
        self._unsubs: list[Callable[[], None]] = []

    @property
    def notify_service(self) -> str | None:
        """Return the configured notify service (``notify.xxx``), if any."""
        value = self._entry.options.get(CONF_NOTIFY_SERVICE)
        return value if isinstance(value, str) and value.startswith("notify.") else None

    @callback
    def async_start(self) -> None:
        """Listen to coordinator updates; process current data."""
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
        self._notified_proposals.intersection_update(pending)
        for notification in data.notifications:
            self._surface_notification(notification)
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
        if notification_id not in self._surfaced:
            persistent_notification.async_create(
                self._hass, message, title=title, notification_id=tag
            )
            self._surfaced[notification_id] = False
        if tag not in self._in_flight:
            self._in_flight.add(tag)
            self._hass.async_create_task(
                self._async_deliver(notification_id, title, message, tag), eager_start=True
            )

    async def _async_deliver(
        self, notification_id: str, title: str, message: str, tag: str
    ) -> None:
        try:
            service = self.notify_service
            if service is not None and not self._surfaced.get(notification_id):
                await self._async_call_notify(service, title, message, {"tag": tag})
                self._surfaced[notification_id] = True
            await self._coordinator.client.ack_notification(notification_id)
        except (HomeAssistantError, TempoError) as err:
            LOGGER.warning("Tempo notification delivery will be retried (%s)", type(err).__name__)
        finally:
            self._in_flight.discard(tag)

    def _notify_proposal(self, proposal: dict[str, Any]) -> None:
        if (service := self.notify_service) is None or proposal.get("id") is None:
            return
        proposal_id = str(proposal["id"])
        tag = f"tempo_proposal_{proposal_id}"
        if proposal_id in self._notified_proposals or tag in self._in_flight:
            return
        title = f"Tempo : {proposal.get('title') or 'modification à approuver'}"
        # Confirmed where it was asked (user's decision of 08/12): Claude's with Claude.
        claude = proposal.get("requested_by") == "claude"
        hint = CLAUDE_HINT if claude else PROPOSAL_HINT
        # The page (Lia's card) only for what is decided there, not Claude's requests.
        page = None if claude else self._entry.options.get(CONF_PROPOSAL_PAGE)
        if page and (conversation := proposal.get("conversation_id")):
            # Opened on the conversation where the request is answered (user's choice of 08/12).
            page += ("&" if "?" in page else "?") + urlencode({"conversation": conversation})
        # clickAction: the Android app; url: the iOS app.
        data = {"tag": tag} | ({"clickAction": page, "url": page} if page else {})
        self._in_flight.add(tag)
        self._hass.async_create_task(
            self._async_deliver_proposal(service, proposal_id, title, hint, data),
            eager_start=True,
        )

    async def _async_deliver_proposal(
        self, service: str, proposal_id: str, title: str, hint: str, data: dict[str, str]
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
        self, service: str, title: str, message: str, data: dict[str, str]
    ) -> None:
        domain, _, name = service.partition(".")
        await self._hass.services.async_call(
            domain, name, {"title": title, "message": message, "data": data}, blocking=True
        )
