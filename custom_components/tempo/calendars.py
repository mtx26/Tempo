"""Push the calendars ticked in the options to the Tempo backend (issue #25, PUT /v1/calendars).

Tempo has no Home Assistant token: the integration reads the ticked calendar entities inside
Home Assistant and sends their events as the calendars give them, over [now - READ_PAST,
now + READ_FUTURE]; the backend decides which events count. They are read once Home Assistant
has started, then at a refresh of the coordinator at most every READ_EVERY, and sent only when
they differ from the last push or the day has changed (the window has moved). A ticked calendar
that cannot be read is sent as unavailable, never as an empty list; a calendar no longer ticked
is left out, and the backend removes its events.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components.calendar import CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .api import TempoApiError, TempoError
from .const import (
    CONF_BUSY_CALENDARS,
    CONF_COURSE_CALENDARS,
    LOGGER,
    READ_EVERY,
    READ_FUTURE,
    READ_PAST,
)
from .coordinator import TempoConfigEntry

ROLES = {CONF_COURSE_CALENDARS: "class", CONF_BUSY_CALENDARS: "busy"}
"""Option of the ticked calendars -> what Tempo reads their events as."""


def event_of(event: CalendarEvent) -> dict[str, Any]:
    """What Tempo is told of an event (never its description)."""
    return {
        "uid": event.uid,
        "recurrence_id": event.recurrence_id,
        "start": event.start.isoformat(),
        "end": event.end.isoformat(),
        "summary": event.summary,
        "location": event.location,
    }


class TempoCalendarPusher:
    """Forward the ticked calendars to PUT /v1/calendars."""

    def __init__(self, hass: HomeAssistant, entry: TempoConfigEntry) -> None:
        """Initialize the pusher with the calendars ticked in the entry's options."""
        self._hass = hass
        self._entry = entry
        self.calendars = [
            (entity_id, role)
            for option, role in ROLES.items()
            for entity_id in entry.options.get(option, [])
        ]
        self._sent: str | None = None
        self._read_at: datetime | None = None
        self._unsubs: list[Callable[[], None]] = []

    @callback
    def async_start(self) -> None:
        """Push once Home Assistant has started (calendars loaded), then at each refresh."""
        self._unsubs.append(async_at_started(self._hass, self._async_started))

    @callback
    def async_stop(self) -> None:
        """Stop listening."""
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def _async_started(self, _hass: HomeAssistant) -> None:
        coordinator = self._entry.runtime_data.coordinator
        self._unsubs.append(coordinator.async_add_listener(self._async_refreshed))
        self._async_refreshed()

    @callback
    def _async_refreshed(self) -> None:
        now = dt_util.utcnow()
        if self._read_at is not None and now - self._read_at < READ_EVERY:
            return  # a calendar of another integration may query its server at each read
        self._read_at = now
        self._entry.async_create_background_task(
            self._hass, self.async_push(), "tempo_calendars_push"
        )

    async def async_push(self) -> None:
        """Read the ticked calendars and send them if they changed since the last push."""
        now = dt_util.now()
        read_from, read_to = now - READ_PAST, now + READ_FUTURE
        calendars = [
            await self._read(entity_id, role, read_from, read_to)
            for entity_id, role in self.calendars
        ]
        # The day makes the moved window reach Tempo at least daily; without a calendar there
        # is no window to move: the empty list is sent once.
        day = now.date().isoformat() if calendars else None
        digest = hashlib.sha256(json.dumps([day, calendars]).encode()).hexdigest()
        if digest == self._sent:
            return
        try:
            await self._entry.runtime_data.client.put_calendars(read_from, read_to, calendars)
        except TempoApiError as err:  # its detail can quote an event: not logged
            LOGGER.warning("Tempo refused the calendars (HTTP %s)", err.status)
        except TempoError as err:
            LOGGER.warning("Could not push the calendars to Tempo: %s", err)
        else:
            self._sent = digest

    async def _read(
        self, entity_id: str, role: str, read_from: datetime, read_to: datetime
    ) -> dict[str, Any]:
        state = self._hass.states.get(entity_id)
        component = self._hass.data.get(DATA_COMPONENT)
        entity = component.get_entity(entity_id) if component else None
        unavailable = {
            "entity_id": entity_id,
            "name": state.name if state else entity_id,
            "role": role,
            "available": False,
            "events": [],
        }
        if state is None or state.state == STATE_UNAVAILABLE or entity is None:
            LOGGER.debug("%s is missing or unavailable: sent as unavailable", entity_id)
            return unavailable
        try:
            events = await entity.async_get_events(self._hass, read_from, read_to)
        except Exception as err:  # whatever a calendar of any integration raises
            # Its type only: the message of another integration may quote its server's URL.
            LOGGER.warning("Could not read %s: %s", entity_id, type(err).__name__)
            return unavailable
        return {**unavailable, "available": True, "events": [event_of(e) for e in events]}
