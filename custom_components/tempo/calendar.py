"""Calendars of the Tempo plan (issue #28): « Planning » (what Tempo creates: study, tasks,
trainings, races, fixed activities; never an imported class, filtered by its provenance) and
« Trajets » (one event per journey). No event is in both."""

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
    async_add_entities([TempoCalendarEntity(coordinator), TempoTravelCalendarEntity(coordinator)])


def planned(item: dict[str, Any]) -> bool:
    """In « Planning »: created by Tempo, journeys apart (an imported class: source ical)."""
    return item.get("type") != "travel" and item.get("source") != "ical"


def journey(item: dict[str, Any]) -> bool:
    return item.get("type") == "travel"


def describe_item(item: dict[str, Any]) -> str:
    """Build the calendar description of a schedule item; a journey's is the backend's
    (``travel_details``), the same as in the iCal feed."""
    kind = str(item.get("type", ""))
    if kind == "travel":
        return str(item.get("travel_details") or "")
    lines = [f"Type : {TYPE_LABELS.get(kind, kind)}"]
    lines.append("Horaire fixe" if item.get("fixed") else "Déplaçable par Tempo")
    if item.get("locked"):
        lines.append("Verrouillé")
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
    """« Planning Tempo »: the plan, journeys and imported classes apart (``calendar.tempo``)."""

    _attr_translation_key = "planning"
    _key = "calendar"
    _shows = staticmethod(planned)

    def __init__(self, coordinator: TempoCoordinator) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, self._key)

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


class TempoTravelCalendarEntity(TempoCalendarEntity):
    """« Trajets Tempo »: one event per journey, from its departure to its arrival."""

    _attr_translation_key = "trajets"
    _key = "travel_calendar"
    _shows = staticmethod(journey)
