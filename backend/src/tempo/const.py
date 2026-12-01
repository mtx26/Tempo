"""Application constants and configurable defaults, in one place (ARCHITECTURE.md §8).

Bottom of the layer stack: no ``tempo`` import, so every package may depend on it.

Rules:
- A value the user can change in the conversation is a SETTING (``app_setting``); its default
  lives in ``SETTING_DEFAULTS`` and is read through ``db.store.get_setting``. The database value
  always wins.
- Dynamic values (sunrise and sunset, journey durations, positions) are never constants.
- Technical details strictly local to one implementation (parsing limits of a file format,
  API paths, regular expressions, prompts) stay in their module.
"""

from datetime import time, timedelta
from pathlib import Path

# --- configurable defaults (settings) ---------------------------------------------------------

BUFFER_MINUTES = 10
"""Arrive this long before a commitment (setting ``buffer_minutes``); exams included."""
TOLERANCE_PER_MINUTE = 6
"""Cost of each tolerance minute used (late arrival or early departure at a class), in minutes
of travel and waiting: 10 tolerance minutes are used only to save more than an hour."""
MAX_JOURNEY_MINUTES = 180
"""Longest acceptable door-to-door journey (setting ``max_journey_minutes``)."""
ACTIVITY_HOURS = (time(6, 0), time(22, 0))
"""Preferred hours of flexible activities (soft; setting ``activity_hours``)."""

SETTING_DEFAULTS: dict[str, object] = {
    "horizon_days": 14,  # rolling detailed planning horizon (1-42)
    "buffer_minutes": BUFFER_MINUTES,
    # Regular classes only, never an exam: the most the user accepts to arrive late / leave
    # early; a soft allowance, see ``TOLERANCE_PER_MINUTE``.
    "class_tolerance_minutes": 10,
    "reminder_minutes": [60, 15],  # departure reminders before the advised leave time
    "max_journey_minutes": MAX_JOURNEY_MINUTES,
    "transport_preferences": {},
    "activity_hours": {
        "start": ACTIVITY_HOURS[0].isoformat("minutes"),
        "end": ACTIVITY_HOURS[1].isoformat("minutes"),
    },
}

# Setting keys (stored in ``app_setting``).
ALTERNATION_SETTING = "residence_alternation"
SWITCHES_SETTING = "residence_switches"
"""Change times stated by the user for given dates (``{"YYYY-MM-DD": "HH:MM"}``)."""
TEMPORARY_SETTING = "temporary_preferences"
"""Preferences that hold for a period then expire: ``[{start, end, key, value}]``."""
LLM_MODEL_SETTING = "llm_model"

# --- study and tasks ----------------------------------------------------------------------------

SESSION_MINUTES = 90
"""Preferred study / task session (shorter allowed when necessary)."""
MIN_SESSION_MINUTES = 30
GRID_MINUTES = 15
"""Planning grid."""
BREAK_MINUTES = 15
"""Preferred break between two study sessions (consecutive sessions stay allowed)."""
SAME_SUBJECT_GAP_MINUTES = 60
"""Same subject again within this gap (or right after its class) is avoided: alternation."""
MAX_SERIES_OCCURRENCES = 400
"""Bound of one recurrence expansion: a daily rule may still list several times a day."""
EXAM_WORDS = frozenset(
    {"examen", "examens", "exam", "exams", "partiel", "partiels", "interrogation", "interro"}
)
"""Words of an iCal title that make it an examination (no attendance tolerance)."""
EXAM_DOUBT_WORDS = frozenset(
    {
        "test",
        "tests",
        "evaluation",
        "evaluations",
        "controle",
        "epreuve",
        "epreuves",
        "qcm",
        "oral",
        "orals",
        "defense",
        "quiz",
        "certificatif",
    }
)
"""Words that may mean an examination: the user is asked; meanwhile the full margin is kept."""
EXAM_SETTING = "exam_answers"
"""The user's answers per iCal series (UID): examination or not."""
POSTPONE_STEPS_DAYS = (2, 7, 14, 28)
"""Postponements simulated by ``propose_alternatives`` (smallest that resolves)."""
MAX_ALTERNATIVE_TASKS = 3

# --- planner (CP-SAT) ---------------------------------------------------------------------------

SOLVER_SECONDS = 10.0
"""Time limit of one solve (a correction re-solve gets half)."""
MAX_CORRECTIONS = 2
"""Re-placements with the real travel of the final plan (bounded)."""
MAX_BLOCKS_PER_TASK_DAY = 6
"""Model size bound only (not a preference): candidate sessions per task and day."""

# Objective weights. Leaving work unplanned dominates every preference an item can accumulate
# (tests/test_scheduler.py), so a preference never makes something unplanned.
UNPLANNED_PER_MINUTE = 5_000
"""x priority (1-3): work with a deadline and every flexible activity, whatever its category."""
NO_DEADLINE_PER_MINUTE = UNPLANNED_PER_MINUTE // 4
"""x priority: a task without deadline only uses the remaining availability. A quarter of the
deadline weight: even at priority 3 (3/4 < 1) it never displaces work due at priority 1."""
OUTSIDE_HOURS_COST = 40_000
DARK_COST = 30_000
"""Outdoor training before sunrise or after sunset: strongly avoided, never forbidden."""
BETWEEN_CLASSES_COST = 10_000
"""Training between two classes of the same day."""
CLASS_DAY_COST = 8_000
TIME_OF_DAY_COST = 1_000
"""Trainings, per period away from the preferred time of day (morning by default; afternoon or
evening when asked): morning preferred, the afternoon costs one period and the evening two."""
TIMES_OF_DAY = ("morning", "afternoon", "evening")
"""Periods by the middle of the session: before 12:00, before 18:00, from 18:00."""
COACH_DAY_COST = 500
"""Per day away from the coach's suggested day."""
PREFERRED_START_COST = 15_000
"""Away from a time the user (or coach) gave for THIS activity: above the general day / time
preferences (at most 11 000 together), below the dark (an explicit time is kept unless dark)."""
PREFERRED_START_PER_MINUTE = 10
STABILITY_COST = 4_000
"""Moving an item of the published plan costs this / (days ahead + 1) (tomorrow 2 000, in a
week ~500), plus a shift cost reaching the same amount after 4 hours."""
DISTRIBUTION_PER_MINUTE = 5
"""Study minutes of a task above its regular daily share until the deadline."""
SAME_SUBJECT_COST = 400
MISSING_BREAK_COST = 150
SHORT_BLOCK_COST = 100
OVERSHOOT_PER_MINUTE = 2

# --- transport -----------------------------------------------------------------------------------

MAX_TRAVEL = timedelta(hours=6)
"""Search span of one journey request; bound of a return without known next commitment."""
MOTIS_DIRECT_SECONDS = 1800  # Only override the native direct default for a tighter budget.
JOURNEY_ALTERNATIVES = 3
"""Alternatives shown with the best journey: conversation default and planned trips."""
SEARCH_SPAN = timedelta(hours=2)
"""Default window around a single journey bound."""
TRAVEL_REFRESH_NEAR = timedelta(seconds=60)
TRAVEL_REFRESH_FAR = timedelta(minutes=5)
TRAVEL_REFRESH_HORIZON = timedelta(hours=6)
"""Planned MOTIS itineraries are refreshed every minute within ``DEPARTURE_LOOKAHEAD``, then
every five minutes up to this far ahead."""
MAX_FEED_AGE = timedelta(minutes=10)
"""Age limit for service alerts and generic validator calls."""
TRIP_UPDATE_MAX_AGE = timedelta(seconds=90)
"""GTFS Realtime best practices, for feeds published every 30 seconds."""
MAX_CLOCK_SKEW = timedelta(minutes=2)
"""A feed or prediction timestamp this far in the future is clock drift, not an error."""

# --- presence and notification thresholds (ARCHITECTURE.md §10) --------------------------------

MAX_POSITION_AGE = timedelta(minutes=10)
MAX_POSITION_ACCURACY_M = 200.0
"""A phone position is trusted only when this fresh and this precise."""
LOCATION_NOW_TOLERANCE = timedelta(minutes=15)
"""An instant this close to now is answered with the real phone position."""
ARRIVED_RADIUS_M = 150.0
"""A trusted position this close to the destination: already there, no trip needed."""
ACCESS_SNAP_RADIUS_M = 300.0
"""A position this close to a place uses the place's transport access point."""
DEPARTURE_LOOKAHEAD = timedelta(hours=2)
"""The next departure is checked live, and the phone position used, this long before it."""
LEAVE_NOW_WINDOW = timedelta(minutes=5)
"""A departure advised this close to now is announced as « partez maintenant »."""
REPORTED_DELAY = timedelta(minutes=2)
"""A real-time delay of a transit leg is reported from this much."""
PREFERRED_TRANSPORT_TIME_TOLERANCE_MINUTES = 15
"""A preferred boarding time matches departures this close."""
NEAR_TERM_CHANGE = timedelta(days=7)
"""An iCal change of a class starting within this is notified."""
REMINDER_GRACE = timedelta(hours=6)
"""A reminder missed during an outage still fires after a restart, up to this late."""
LATE_REMINDER = timedelta(minutes=5)
"""A reminder fired more than this after its due time is marked « en retard »."""

# --- synchronisation ----------------------------------------------------------------------------

CALENDAR_FUTURE = timedelta(days=60)
"""How far ahead the calendar is known: iCal reconciled, recurrences materialised, trainings
imported by e-mail and the calendar feed exported. Also the longest dated period stated in the
conversation (all-day event, planned location, temporary access) and the
longest event duration."""
ICS_PAST = timedelta(days=1)
ICS_MARGIN = timedelta(days=7)
"""Parsed beyond the reconciled window so events moving out of it are seen as changed."""
MAX_ICS_BYTES = 10 * 1024 * 1024
ICS_SUSPECT_MIN_REMOVALS = 3
ICS_SUSPECT_REMOVAL_RATIO = 0.5
MAIL_LOOKBACK = timedelta(days=14)

# --- worker and retention -----------------------------------------------------------------------

TICK_SECONDS = 30
"""Pace of the worker rounds; also the most one round spends completing travel profiles."""
ICS_INTERVAL_MINUTES = 30
"""Pace of the iCal and e-mail synchronisation (``TEMPO_ICS_INTERVAL_MINUTES``)."""
DEPARTURE_INTERVAL_MINUTES = 2
"""Pace of the worker's departure check (``TEMPO_DEPARTURE_INTERVAL_MINUTES``)."""
NIGHTLY_REPLAN = time(3, 0)
STALE_PLAN_AFTER = timedelta(hours=6)
REPLAN_RETRY_AFTER = timedelta(minutes=15)
"""Minimum delay between automatic attempts; also the refresh pace while journeys are not
confirmed by MOTIS (outage) and the wait after a failed round of travel profiles."""
WORKER_HEARTBEAT_MAX_AGE = timedelta(minutes=5)
# Retention purges technical data only: activities are history and are never purged
# (ARCHITECTURE.md §5).
RETENTION_HOUR = 4
NOTIFICATION_RETENTION = timedelta(days=90)
PROPOSAL_RETENTION = timedelta(days=180)
VERSION_RETENTION = timedelta(days=30)
CONVERSATION_RETENTION = timedelta(days=7)
IDEMPOTENCY_RETENTION = timedelta(days=2)
PLAN_PROPOSAL_VALIDITY = timedelta(minutes=15)
CONVERSATION_DRAFT_VALIDITY = timedelta(hours=24)
CONVERSATION_DRAFT_KIND = "conversation_draft"

# --- assistant and API --------------------------------------------------------------------------

HISTORY_TURNS = 12
HISTORY_WINDOW = timedelta(hours=24)
"""Recent messages within one user's Assist conversation."""
CONVERSATION_BUDGET_SECONDS = 60.0
"""No new model call after this; Home Assistant waits longer (one re-plan + the answer)."""
MIN_CALL_SECONDS = 5.0
MAX_TOOL_RESULT_CHARS = 30_000
MAX_NOTES_CHARS = 10_000
"""Notes of an activity or a task (a column without length): longer is refused in the
conversation and cut in imported content. Other texts are bounded by their column."""
AUTH_MAX_FAILURES = 10
AUTH_FAILURE_WINDOW = timedelta(minutes=1)
AUTH_LOCKOUT = timedelta(minutes=5)
CALENDAR_PAST = timedelta(days=14)
MAX_SCHEDULE_SPAN = timedelta(days=62)
"""How far ahead the change moments of the residence alternation are read from the classes."""
DOCKER_SECRETS_DIR = Path("/run/secrets")

BUFFER = timedelta(minutes=BUFFER_MINUTES)
MAX_JOURNEY = timedelta(minutes=MAX_JOURNEY_MINUTES)
