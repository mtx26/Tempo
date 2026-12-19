"""Read-only to-do list showing Tempo's remaining work (study and task activities).

Passive display only: items cannot be created, edited or deleted here. Tasks are managed by
conversation with Lia, the home's assistant, or Claude ("ajoute 15 h de physique avant
vendredi", "j'ai fait 45 minutes de physique"); Tempo applies the business rules and the work
log.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.components.todo import TodoItem, TodoListEntity
from homeassistant.components.todo.const import TodoItemStatus, TodoListEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import TempoConfigEntry, TempoCoordinator
from .entity import TempoEntity

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: TempoConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Tempo remaining-work list."""
    async_add_entities([TempoTodoListEntity(entry.runtime_data.coordinator)])


def task_description(task: dict[str, Any]) -> str:
    """Describe the remaining work of a study or task activity and whether it has a deadline."""
    effort = task.get("duration_minutes")
    if effort is None:
        return "Durée inconnue : précisez-la à Tempo pour qu'elle soit planifiée"
    deadline = "avec échéance" if task.get("window_end") else "sans échéance"
    return (
        f"Reste {task.get('remaining_minutes', 0)} min sur {effort} min "
        f"({task.get('done_minutes', 0)} min faites) — {deadline}"
    )


def task_to_item(task: dict[str, Any]) -> TodoItem:
    """Map an activity of the backend (study or task) to a to-do item: its due day is the last
    day of its deadline (the end of that local day)."""
    due: date | None = None
    if isinstance(task.get("window_end"), str):
        try:
            due = (datetime.fromisoformat(task["window_end"]) - timedelta(minutes=1)).date()
        except ValueError:
            due = None
    remaining = task.get("remaining_minutes")
    done = remaining is not None and int(remaining) <= 0
    return TodoItem(
        summary=str(task.get("title") or ""),
        uid=str(task["id"]),
        status=TodoItemStatus.COMPLETED if done else TodoItemStatus.NEEDS_ACTION,
        due=due,
        description=task_description(task),
    )


class TempoTodoListEntity(TempoEntity, TodoListEntity):
    """Remaining work of Tempo (read-only)."""

    _attr_translation_key = "tasks"
    _attr_supported_features = TodoListEntityFeature(0)

    def __init__(self, coordinator: TempoCoordinator) -> None:
        """Initialize the list."""
        super().__init__(coordinator, "tasks")

    @property
    def todo_items(self) -> list[TodoItem]:
        """Return the open work (study and tasks the backend lists)."""
        return [task_to_item(task) for task in self.coordinator.data.tasks if task.get("id")]
