"""Gestures of the calendar's form and of the page as changes of the backend (issue #77)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from .api import TempoApiClient

Change = dict[str, Any]


def change(name: str, arguments: dict[str, Any]) -> Change:
    """An operation of the conversation and its arguments."""
    return {"name": name, "arguments": arguments}


async def avoid_session(
    client: TempoApiClient, activity: str, start: datetime, end: datetime
) -> list[Change]:
    """« Not at that time », for a session of study or of a task: avoided there and placed
    elsewhere, its work not given up (user's decision of 26/12). Times are Home Assistant's."""
    slot = {"from": f"{start:%Y-%m-%dT%H:%M}", "to": f"{end:%Y-%m-%dT%H:%M}"}
    avoided = {"activity_id": activity, "wanted": False, "strict": True, "ranges": [slot]}
    changes = [change("set_condition", avoided)]
    # A time given would hold it on the slot now avoided; freeing it for nothing would detach an
    # occurrence from its goal.
    rules = await client.result("get_rules")
    if any(c["source"] == "time" and c["activity_id"] == activity for c in rules["conditions"]):
        changes.insert(0, change("update_event", {"activity_id": activity, "clear_time": True}))
    return changes
