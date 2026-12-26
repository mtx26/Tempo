"""Constants for the Tempo integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "tempo"
LOGGER = logging.getLogger(__package__)

CONF_TRACKER_ENTITY_ID: Final = "tracker_entity_id"
CONF_PHONES: Final = "phones"
"""Phones of the Home Assistant app (devices) that receive Tempo's notifications (#46)."""
CONF_CALENDAR_BASE_URL: Final = "calendar_base_url"
CONF_COURSE_CALENDARS: Final = "course_calendars"
"""Calendars whose events Tempo reads as classes (issue #25, pushed by ``calendars.py``)."""
CONF_BUSY_CALENDARS: Final = "busy_calendars"
"""Calendars whose events Tempo reads as fixed commitments that take time (``calendars.py``)."""
CONF_ZONES: Final = "zones"
"""Zones of Home Assistant that are Tempo's known places (issue #34, ``zones.py``)."""

LIA_REPLY_EVENT: Final = "lia_reply"
"""Fired by Lia's integration (the home's generic assistant, repository mtx26/Lia) after each reply,
with ``servers`` (the MCP servers of the turn) and ``reply``."""
LIA_SERVER_NAME: Final = "tempo"
"""Tempo's name among Lia's servers (``LIA_SERVERS`` of the stack)."""
LIA_DOMAIN: Final = "lia"
"""Lia's integration: its action ``lia.buttons`` gives the buttons of a trip's notification
that answer a question in Lia's thread (issue #6)."""

DEFAULT_SCAN_INTERVAL: Final = 60
MIN_SCAN_INTERVAL: Final = 30
DEFAULT_TIMEOUT_SECONDS: Final = 15
CHANGE_TIMEOUT_SECONDS: Final = 120
"""A change waits for the re-plan under way: given up sooner, it would still be applied."""

WORK_KINDS: Final = ("study", "task")
"""Activities whose remaining work the to-do list shows (study and tasks)."""

# Coordinator schedule window around "now".
SCHEDULE_PAST: Final = timedelta(days=1)
SCHEDULE_FUTURE: Final = timedelta(days=14)

# Window of the calendars pushed to Tempo around "now" (``calendars.py``).
READ_PAST: Final = timedelta(days=1)
READ_FUTURE: Final = timedelta(days=67)
READ_EVERY: Final = timedelta(minutes=5)
"""The calendars are read at most this often: a calendar of another integration (CalDAV)
queries its server at each read; Home Assistant rereads the remote calendars as often."""

# Position push throttling.
LOCATION_MIN_INTERVAL: Final = timedelta(seconds=60)
LOCATION_MIN_DISTANCE_M: Final = 100.0
LOCATION_REQUEST_INTERVAL: Final = timedelta(minutes=2)
"""During a trip, the phone is asked for its position this often (``request_location_update``:
the iPhone sends it rarely by itself), the departure check's own pace."""
LOCATION_REQUEST_BEFORE: Final = timedelta(minutes=30)
"""... from this long before the departure (user's request of 10/12)."""

DEPARTURE_STATUSES: Final = [
    "on_time",
    "leave_now",
    "leave_earlier",
    "at_risk",
    "late",
    "impossible",
    "unknown_position",
    "unknown_routing",
    "on_board",
    "already_there",
    "none",
]
PLAN_STATUSES: Final = [
    "complete",
    "partial",
    "no_solution",
    "invalid",
    "none",
]

PAGE_PATH: Final = "tempo"
PAGE_ELEMENT: Final = "tempo-page"
PAGE_URL: Final = "/tempo_static/tempo-page.js"
"""Tempo's page in the sidebar (``page.py``)."""
PREVIEW_URL: Final = "/tempo_static/tempo-plan-preview.js"
"""Tempo's planning preview, the element Lia's card draws for the block ``tempo-plan-preview``."""
