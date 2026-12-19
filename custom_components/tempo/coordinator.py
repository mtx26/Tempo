"""Data update coordinator polling the Tempo backend."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import TempoApiClient, TempoAuthError, TempoError
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOGGER,
    SCHEDULE_FUTURE,
    SCHEDULE_PAST,
)

if TYPE_CHECKING:
    from .location import TempoLocationPusher
    from .notify_bridge import TempoNotificationBridge
    from .zones import TempoZonePusher


@dataclass
class TempoData:
    """Snapshot of the backend state used by entities."""

    summary: dict[str, Any] = field(default_factory=dict)
    schedule: list[dict[str, Any]] = field(default_factory=list)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    proposals: list[dict[str, Any]] = field(default_factory=list)
    notifications: list[dict[str, Any]] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    """Operation get_context: home place, tracker, horizon, margins, planned locations."""
    places: list[dict[str, Any]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    """What is configured and failing (/v1/diagnostics ``problems``): service problems sensor."""


def changes_planning(reply: Mapping[str, Any]) -> bool:
    """A reply of Lia's turn with Tempo's server after which the displayed data is stale: a
    change or a preview."""
    return bool(reply.get("changed") or reply.get("proposal_id"))


def pending_proposals(data: TempoData | None) -> list[dict[str, Any]]:
    """Return pending proposals, oldest first (ISO timestamps sort chronologically).

    The sensor attributes use this single ordering.
    """
    if data is None:
        return []
    pending = [
        p
        for p in data.proposals
        if p.get("status", "pending") == "pending" and p.get("id") is not None
    ]
    return sorted(pending, key=lambda p: str(p.get("created_at") or ""))


@dataclass
class TempoRuntimeData:
    """Objects attached to a loaded config entry."""

    client: TempoApiClient
    coordinator: TempoCoordinator
    backend_version: str | None = None
    location: TempoLocationPusher | None = None
    zones: TempoZonePusher | None = None
    bridge: TempoNotificationBridge | None = None


type TempoConfigEntry = ConfigEntry[TempoRuntimeData]


class TempoCoordinator(DataUpdateCoordinator[TempoData]):
    """Poll summary, schedule, tasks, proposals, notifications, context, places, health."""

    config_entry: TempoConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: TempoConfigEntry, client: TempoApiClient
    ) -> None:
        """Initialize the coordinator."""
        interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.client = client

    async def _async_update_data(self) -> TempoData:
        now = dt_util.now()
        try:
            (
                (summary, schedule, tasks, proposals, notifications),
                (settings, places, diagnostics),
            ) = await asyncio.gather(
                asyncio.gather(
                    self.client.summary(),
                    self.client.schedule(now - SCHEDULE_PAST, now + SCHEDULE_FUTURE),
                    self.client.tasks(),
                    self.client.proposals(),
                    self.client.notifications(),
                ),
                asyncio.gather(
                    self.client.context(), self.client.places(), self.client.diagnostics()
                ),
            )
        except TempoAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except TempoError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        return TempoData(
            summary=summary or {},
            schedule=list(schedule or []),
            tasks=list(tasks or []),
            proposals=list(proposals or []),
            notifications=list(notifications or []),
            settings=dict(settings or {}),
            places=list(places or []),
            problems=[str(problem) for problem in (diagnostics or {}).get("problems") or []],
        )
