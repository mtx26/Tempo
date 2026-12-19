"""Constants for the Tempo integration."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Final

DOMAIN: Final = "tempo"
LOGGER = logging.getLogger(__package__)

CONF_TRACKER_ENTITY_ID: Final = "tracker_entity_id"
CONF_NOTIFY_SERVICE: Final = "notify_service"
NOTIFY_DOMAINS: Final = ("notify.", "script.")
"""A notify service, or a script that delivers the home's notifications (``notify_bridge``)."""
CONF_CALENDAR_BASE_URL: Final = "calendar_base_url"
CONF_PROPOSAL_PAGE: Final = "proposal_page"
"""Home Assistant page a tap on a change-to-confirm notification opens (``/lovelace/lia``: the
dashboard of Lia's card, with the conversation); empty: the app opens as before."""
CONF_LLM_MODEL: Final = "llm_model"
"""Not stored in the entry: the backend holds the choice (GET/PUT /v1/llm)."""
CONF_ICS_URL: Final = "ics_url"
"""Kept by the backend (PUT /v1/ics), shown in the options (GET /v1/ics), never stored in the
entry nor logged."""

LIA_REPLY_EVENT: Final = "lia_reply"
"""Fired by Lia's integration (the home's generic assistant, repository maison) after each reply,
with ``servers`` (the MCP servers of the turn) and ``reply``."""
LIA_SERVER_NAME: Final = "tempo"
"""Tempo's name among Lia's servers (``LIA_SERVERS`` of the stack)."""

DEFAULT_SCAN_INTERVAL: Final = 60
MIN_SCAN_INTERVAL: Final = 30
DEFAULT_TIMEOUT_SECONDS: Final = 15
LLM_PROBE_SECONDS: Final = 40
"""The backend tests the chosen model with one short request before saving it."""
CONVERSATION_TIMEOUT_SECONDS: Final = 150
"""The backend assistant stops starting model calls after 60 s; one re-plan and the
final answer still fit: the user hears the real outcome, never a client timeout."""

WORK_KINDS: Final = ("study", "task")
"""Activities whose remaining work the to-do list shows (study and tasks)."""

# Coordinator schedule window around "now".
SCHEDULE_PAST: Final = timedelta(days=1)
SCHEDULE_FUTURE: Final = timedelta(days=14)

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
    "none",
]
PLAN_STATUSES: Final = [
    "complete",
    "partial",
    "no_solution",
    "invalid",
    "none",
]

PREVIEW_URL: Final = "/tempo_static/tempo-plan-preview.js"
"""Tempo's planning preview, the element Lia's card draws for the block ``tempo-plan-preview``."""
