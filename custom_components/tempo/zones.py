"""Push the zones chosen in the options to the Tempo backend: its known places (issue #34).

A zone's name, coordinates and radius are Home Assistant's; Tempo keeps its MOTIS stop, aliases
and accesses. Every chosen zone is sent once Home Assistant has started (an empty list unlinks
them all) and again when one of them changes; a zone's state (how many people are in it) is not
a change. A chosen zone that no longer exists is left out: its place stays in Tempo, unlinked.
"""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.const import ATTR_FRIENDLY_NAME, ATTR_LATITUDE, ATTR_LONGITUDE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.start import async_at_started

from .api import TempoApiClient, TempoError
from .const import LOGGER

ATTR_RADIUS = "radius"

type Zone = dict[str, object]


def zone_of(state: State) -> Zone | None:
    """What Tempo is told of a zone; None while it has no position or radius."""
    latitude = state.attributes.get(ATTR_LATITUDE)
    longitude = state.attributes.get(ATTR_LONGITUDE)
    radius = state.attributes.get(ATTR_RADIUS)
    if not all(isinstance(v, int | float) for v in (latitude, longitude, radius)):
        return None
    if radius <= 0:  # type: ignore[operator]
        return None
    name = state.attributes.get(ATTR_FRIENDLY_NAME) or state.object_id
    return {
        "entity_id": state.entity_id,
        "name": str(name),
        "latitude": float(latitude),  # type: ignore[arg-type]
        "longitude": float(longitude),  # type: ignore[arg-type]
        "radius_m": float(radius),  # type: ignore[arg-type]
    }


class TempoZonePusher:
    """Forward the chosen zones to PUT /v1/zones."""

    def __init__(self, hass: HomeAssistant, client: TempoApiClient, zones: list[str]) -> None:
        """Initialize the pusher."""
        self._hass = hass
        self._client = client
        self.zones = zones
        self._started = False
        self._sent: list[Zone] | None = None
        self._unsubs: list[Callable[[], None]] = []

    @callback
    def async_start(self) -> None:
        """Push the chosen zones once Home Assistant has started (all zones loaded), then follow
        them."""
        self._unsubs.append(async_at_started(self._hass, self._async_started))
        if self.zones:
            self._unsubs.append(
                async_track_state_change_event(self._hass, self.zones, self._async_state_changed)
            )

    @callback
    def async_stop(self) -> None:
        """Stop listening."""
        while self._unsubs:
            self._unsubs.pop()()

    @callback
    def _async_started(self, _hass: HomeAssistant) -> None:
        self._started = True
        self._async_push_if_changed()

    @callback
    def _async_state_changed(self, event: Event[EventStateChangedData]) -> None:
        if self._started:
            self._async_push_if_changed()

    @callback
    def _async_push_if_changed(self) -> None:
        zones: list[Zone] = []
        for entity_id in self.zones:
            state = self._hass.states.get(entity_id)
            if state is None or (zone := zone_of(state)) is None:
                LOGGER.debug("%s is unknown or has no position or radius: left out", entity_id)
                continue
            zones.append(zone)
        if zones == self._sent:
            return
        self._sent = zones
        self._hass.async_create_task(
            self._async_push(zones), name="tempo_zones_push", eager_start=True
        )

    async def _async_push(self, zones: list[Zone]) -> None:
        try:
            await self._client.put_zones(zones)
        except TempoError as err:
            LOGGER.warning("Could not push the zones to Tempo: %s", err)
            self._sent = None  # the next change retries
