"""Calendars of the Tempo plan (issues #28 and #38): « Trajets » (one event per journey),
« Entraînements » (the trainings) and « Planning » (what else Tempo creates: study, tasks,
races, fixed activities). Each item is in one calendar; an imported class (its provenance) is
in none.

« Planning » and « Entraînements » are changed with Home Assistant's own form (issue #77): it is
translated into the operations of the conversation, whose rules and refusals apply."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityFeature,
    CalendarEvent,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .api import TempoApiError, TempoError, TempoTimeoutError
from .const import DOMAIN, LOGGER, WORK_KINDS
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

# What an event added in a calendar is; « Trajets », computed by Tempo, is not edited.
ADDED_KIND = {"planning": "personal", "entrainements": "training"}

STUDY_PREFIX = "Étude : "
"""What the backend puts before the subject of a study session in the schedule."""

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
    all_day = bool(item.get("all_day"))
    return CalendarEvent(
        start=dt_util.as_local(start).date() if all_day else start,
        end=dt_util.as_local(end).date() if all_day else end,
        summary=str(item.get("title") or TYPE_LABELS.get(str(item.get("type")), "Tempo")),
        description=describe_item(item),
        location=item.get("location") or None,
        # With its times: Tempo moves a session under the same identifier, and what is saved is a
        # change to the event as the form showed it.
        uid=f"{item['id']}|{item['start']}|{item['end']}" if item.get("id") is not None else None,
        # Home Assistant then asks « this one » or « and the following » (never for a goal of
        # work: its sessions are placed by Tempo).
        recurrence_id=str(item["start"])
        if item.get("series_id") and item.get("type") not in WORK_KINDS
        else None,
    )


def written_notes(item: dict[str, Any], description: str | None) -> str:
    """The notes in a description saved by the form: without the lines ``describe_item``
    wrote."""
    generated = describe_item({**item, "notes": None}).splitlines()
    written = [line for line in (description or "").splitlines() if line not in generated]
    return "\n".join(line.removeprefix("Notes : ") for line in written).strip()


def form_changes(
    item: dict[str, Any], shown: CalendarEvent, form: dict[str, Any]
) -> dict[str, Any]:
    """The arguments of ``update_event`` for what the form changes in ``item``, as it was
    ``shown``: a time Tempo changed since is not the user's."""
    changes: dict[str, Any] = {}
    prefix = STUDY_PREFIX if item.get("type") == "study" else ""
    if form["summary"] != shown.summary:
        changes["title"] = form["summary"].removeprefix(prefix)
    if (form.get("location") or "") != (shown.location or ""):
        changes["place_id"] = form.get("location") or ""
    notes = written_notes(item, form.get("description"))
    if notes != written_notes(item, shown.description):
        changes["notes"] = notes
    start, end = form["dtstart"], form["dtend"]
    if form.get("rrule"):
        raise _refused("recurrence_not_editable")
    if isinstance(start, datetime) == shown.all_day:
        raise _refused("all_day_not_editable")
    if start != shown.start:
        changes["start"] = start.isoformat()
    if (length := _length(start, end)) != _length(shown.start, shown.end):
        if item.get("type") in WORK_KINDS:
            raise _refused("work_length_not_editable")
        changes["duration_minutes"] = int(length.total_seconds() // 60)
    return changes


def _length(start: date, end: date) -> timedelta:
    """Real time between two times (a night the clocks change included), or whole days."""
    if isinstance(start, datetime) and isinstance(end, datetime):
        return dt_util.as_utc(end) - dt_util.as_utc(start)
    return end - start


def _refused(key: str, **placeholders: str) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN, translation_key=key, translation_placeholders=placeholders
    )


class TempoCalendarEntity(TempoEntity, CalendarEntity):
    """One of ``CALENDARS``: the items of the plan that belong to it."""

    def __init__(self, coordinator: TempoCoordinator, name: str) -> None:
        """Initialize the calendar."""
        super().__init__(coordinator, CALENDARS[name])
        self._attr_translation_key = name
        self._added_kind = ADDED_KIND.get(name)
        if self._added_kind is not None:
            self._attr_supported_features = (
                CalendarEntityFeature.CREATE_EVENT
                | CalendarEntityFeature.UPDATE_EVENT
                | CalendarEntityFeature.DELETE_EVENT
            )
        self._displayed: dict[str, tuple[dict[str, Any], CalendarEvent]] = {}
        """What the calendar showed, by ``uid``."""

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
        shown = [item for item in items if self._shows(item)]
        now = dt_util.utcnow()
        found = [(item, event) for item in shown if (event := item_to_event(item)) is not None]
        # What a form still open shows stays, other ranges included; what is over goes.
        self._displayed = {
            uid: (item, event)
            for uid, (item, event) in self._displayed.items()
            if event.end_datetime_local > now
        } | {event.uid: (item, event) for item, event in found if event.uid is not None}
        return [
            e
            for _, e in found
            if e.end_datetime_local > start_date and e.start_datetime_local < end_date
        ]

    async def async_create_event(self, **kwargs: Any) -> None:
        """Add an event at the time of the form."""
        start, end = kwargs["dtstart"], kwargs["dtend"]
        arguments: dict[str, Any] = {
            "title": kwargs["summary"],
            "kind": self._added_kind,
            "scheduling": "fixed",
            "start": start.isoformat(),
            "notes": kwargs.get("description") or "",
        }
        if isinstance(start, datetime):
            arguments["end"] = end.isoformat()
        else:  # the form's last day is excluded, Tempo's is included
            arguments |= {
                "all_day": True,
                "all_day_last_day": (end - timedelta(days=1)).isoformat(),
            }
        if kwargs.get("location"):
            arguments["place_id"] = kwargs["location"]
        if kwargs.get("rrule"):
            arguments["rrule"] = kwargs["rrule"]
        await self._change(("create_event", arguments))

    async def async_update_event(
        self,
        uid: str,
        event: dict[str, Any],
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        """Change what the form changes."""
        if recurrence_range:  # the operation loses occurrences of the series (issue #78)
            raise _refused("following_not_editable")
        item, shown = self._item(uid)
        changes = form_changes(item, shown, event)
        if changes:
            target = {"activity_id": item["activity_id"], "scope": "occurrence"}
            await self._change(("update_event", {**target, **changes}))

    async def async_delete_event(
        self,
        uid: str,
        recurrence_id: str | None = None,
        recurrence_range: str | None = None,
    ) -> None:
        """Cancel an event. A session of study or of a task is avoided at that time instead, and
        placed elsewhere: its work is not given up (user's decision of 26/12)."""
        item, shown = self._item(uid)
        activity = item["activity_id"]
        if item.get("type") not in WORK_KINDS:
            scope = "following" if recurrence_range else "occurrence"
            await self._change(("cancel_event", {"activity_id": activity, "scope": scope}))
            return
        start, end = shown.start_datetime_local, shown.end_datetime_local
        if start <= dt_util.utcnow():
            raise _refused("session_begun")
        slot = {
            "from": f"{start:%Y-%m-%dT%H:%M}",
            "to": f"{end:%Y-%m-%dT%H:%M}",
        }
        avoided = {"activity_id": activity, "wanted": False, "strict": True, "ranges": [slot]}
        changes = [("set_condition", avoided)]
        if await self._held(activity):  # else it would stay on the slot now avoided
            changes.insert(0, ("update_event", {"activity_id": activity, "clear_time": True}))
        await self._change(*changes)

    async def _held(self, activity: str) -> bool:
        """Whether a time given holds the activity (freeing it for nothing would detach an
        occurrence from its goal)."""
        try:
            rules = await self.coordinator.client.result("get_rules")
        except TempoError as err:
            raise _refused("change_failed", error=str(err)) from err
        return any(
            c["source"] == "time" and c["activity_id"] == activity for c in rules["conditions"]
        )

    def _item(self, uid: str) -> tuple[dict[str, Any], CalendarEvent]:
        """The item displayed as ``uid``, not closed, and its event."""
        if uid not in self._displayed:
            raise _refused("event_not_found")
        item, event = self._displayed[uid]
        state = str(item.get("state") or "")
        if state and state not in PLANNED_STATES:
            raise _refused("event_closed", state=STATE_LABELS.get(state, state))
        return item, event

    async def _change(self, *operations: tuple[str, dict[str, Any]]) -> None:
        """Run the operations, then refresh what Tempo displays."""
        try:
            for name, arguments in operations:
                await self.coordinator.client.change(name, arguments)
        except TempoApiError as err:  # the backend's reason, in plain words
            raise _refused("change_refused", error=err.detail) from err
        except TempoTimeoutError as err:
            raise _refused("change_unknown") from err
        except TempoError as err:
            raise _refused("change_failed", error=str(err)) from err
        finally:
            await self.coordinator.async_request_refresh()
