"""Calendars of the Tempo plan (issues #28 and #38): « Trajets » (one event per journey),
« Entraînements » (the trainings) and « Planning » (what else Tempo creates: study, tasks,
races, fixed activities). Each item is in one calendar; an imported class (its provenance) is
in none."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import TempoError
from .const import DOMAIN, LOGGER
from .coordinator import TempoConfigEntry, TempoCoordinator
from .entity import TempoEntity, parse_dt

PARALLEL_UPDATES = 0

# By translation key (the name of the phone feed too; the tablet knows the calendars by it):
# the suffix of the entity's unique ID.
CALENDARS = {
    "planning": "calendar",
    "trajets": "travel_calendar",
    "entrainements": "training_calendar",
}

# The first line of a description, « Type : <label> », is read by the tablet (infrastructure#59:
# « Type : Tâche » hides the sessions of tasks, already in its list): keep the labels stable.
TYPE_LABELS = {
    "class": "Cours",
    "study": "Étude",
    "task": "Tâche",
    "training": "Entraînement",
    "race": "Course",
    "travel": "Trajet",
}

STATE_LABELS = {
    "missed": "manqué",
    "done": "fait",
    "partial": "fait en partie",
    "to_confirm": "à confirmer",
}
PLANNED_STATES = frozenset({"active", "planned"})
"""The state of an item as planned: no state line."""


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TempoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Tempo calendars."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(TempoCalendarEntity(coordinator, name) for name in CALENDARS)


def calendar_of(item: dict[str, Any]) -> str | None:
    """The one calendar of an item (``CALENDARS``); None for an imported event."""
    if item.get("source") == "ical":
        return None
    kind = str(item.get("type"))
    return {"travel": "trajets", "training": "entrainements"}.get(kind, "planning")


def describe_item(item: dict[str, Any]) -> str:
    """Build the calendar description of a schedule item. As in the iCal feed, a journey's is
    the backend's (``travel_details``) and a training's is its instructions alone (the tablet
    shows them as they are)."""
    kind = str(item.get("type", ""))
    if kind == "travel":
        return str(item.get("travel_details") or "")
    if kind == "training":
        return str(item.get("notes") or "")
    lines = [f"Type : {TYPE_LABELS.get(kind, kind)}"]
    lines.append("Horaire fixe" if item.get("fixed") else "Déplaçable par Tempo")
    state = str(item.get("state") or "")
    if state and state not in PLANNED_STATES:
        lines.append(f"État : {STATE_LABELS.get(state, state)}")
    if item.get("location"):
        lines.append(f"Lieu : {item['location']}")
    if item.get("block_id"):
        lines.append(f"Bloc : {item['block_id']}")
    if item.get("notes"):
        lines.append(f"Notes : {item['notes']}")
    return "\n".join(lines)


def item_to_event(item: dict[str, Any]) -> CalendarEvent | None:
    """Map a backend schedule item to a calendar event (None if malformed)."""
    start = parse_dt(item.get("start"))
    end = parse_dt(item.get("end"))
    if start is None or end is None or end <= start:
        LOGGER.debug("Skipping malformed schedule item %s", item.get("id"))
        return None
    return CalendarEvent(
        start=start,
        end=end,
        summary=str(item.get("title") or TYPE_LABELS.get(str(item.get("type")), "Tempo")),
        description=describe_item(item),
        location=item.get("location") or None,
        uid=str(item["id"]) if item.get("id") is not None else None,
    )


class TempoCalendarEntity(TempoEntity, CalendarEntity):
    """One of ``CALENDARS``: the items of the plan that belong to it."""

    def __init__(self, coordinator: TempoCoordinator, name: str) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, CALENDARS[name])
        self._attr_translation_key = name

    def _shows(self, item: dict[str, Any]) -> bool:
        return calendar_of(item) == self._attr_translation_key

    @property
    def event(self) -> CalendarEvent | None:
        """Return the current event or, if none, the next upcoming one."""
        now = dt_util.utcnow()
        best: CalendarEvent | None = None
        for item in self.coordinator.data.schedule:
            event = item_to_event(item) if self._shows(item) else None
            if event is None or event.end_datetime_local <= now:
                continue
            if best is None or event.start_datetime_local < best.start_datetime_local:
                best = event
        return best

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return events in the requested range, fetched from the backend."""
        try:
            items = await self.coordinator.client.schedule(start_date, end_date)
        except TempoError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="schedule_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        shown = (item_to_event(item) for item in items if self._shows(item))
        events = [event for event in shown if event is not None]
        return [e for e in events if e.end_datetime_local > start_date and e.start < end_date]
