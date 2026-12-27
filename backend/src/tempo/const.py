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
"""Cost of each tolerance minute (late arrival or early departure at a commitment whose
lateness is tolerated) in the choice of the published journey (``travel.class_trip``), in
minutes of travel and waiting: 10 tolerance minutes are used only to save more than an hour.
Never in the model, which always plans on time."""
MAX_JOURNEY_MINUTES = 180
"""Longest acceptable door-to-door journey (setting ``max_journey_minutes``)."""

SETTING_DEFAULTS: dict[str, object] = {
    "horizon_days": 14,  # rolling detailed planning horizon (at most CALENDAR_FUTURE)
    "buffer_minutes": BUFFER_MINUTES,
    # Commitments whose lateness is tolerated only (``activity.late_allowed``, a class known
    # not to be an exam): the most the user accepts to arrive late / leave early, for a
    # better published journey, see ``TOLERANCE_PER_MINUTE``.
    "class_tolerance_minutes": 10,
    # The trip's notification opens this long before the advised departure (user's decision
    # of 22/12, issue #6: one live notification instead of the reminders of 60 and 15 min).
    "departure_notice_minutes": 60,
    "max_journey_minutes": MAX_JOURNEY_MINUTES,
}

# Setting keys (stored in ``app_setting``).
SWITCHES_SETTING = "residence_switches"
"""Times the user stated for given change days of the base location (``{"YYYY-MM-DD":
"HH:MM"}``, ``set_residence_switch``): each is the time of that change only, with or without
class (decision of the user on issue #8, 19/12)."""
SWITCH_WITHOUT_CLASS = time(12)
"""Rule decided by the user on 19/12 (issue #8), not a setting: with no time stated for that
day, a change day of the residence without class changes at noon, asked of no one
(``transport.location.Alternation.switch_moment``); one with a class, after the last one."""
CLASS_CHANGES_PAST = timedelta(days=2)
"""How long a change of class recorded by the synchronisation is published (issue #22)."""

# --- activities and their sessions --------------------------------------------------------------

WORK_CATEGORIES = ("study", "task")
"""Categories whose work is logged (``work_log``): the rest of an activity is its duration less
its work, it stays open until done, its past sessions never reported are missed and a deadline
it misses is reported. The other categories (training, race, personal) are events: what
happened is reported once (``report_activity``)."""
SESSION_MINUTES = 120
"""Longest session of a split activity by default (study, splittable task), also the
preferred one (shorter allowed when necessary): decision of the user (07/12), 90 before
(migration 0037)."""
MIN_SESSION_MINUTES = 30
"""Shortest session of a split activity by default (user's decision of 24/12, issue #47: no
quarter of an hour squeezed between two commitments when a deadline presses; none from 19/12
to 24/12, 60 before). A rest shorter than the shortest session is not planned: the activity
keeps showing it as left."""
GRID_MINUTES = 15
"""Planning grid (default of the setting ``session_preferences.granularity_minutes``)."""
BREAK_MINUTES = 15
"""Preferred break after each session of a split activity (consecutive sessions stay
allowed)."""
SAME_ACTIVITY_GAP_MINUTES = 60
"""Two sessions of the same activity within this gap are avoided (setting key
``min_gap_same_activity_minutes``)."""
SESSION_SETTING = "session_preferences"
"""The three general values of the sessions (granularity, break, gap of the same activity)."""
EXAM_WORDS = frozenset(
    {"examen", "examens", "exam", "exams", "partiel", "partiels", "interrogation", "interro"}
)
"""Words of an iCal title that make it an examination (no lateness tolerated)."""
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
"""Words that may mean an examination: the user is asked; meanwhile no lateness tolerated."""

# --- planner (CP-SAT) ---------------------------------------------------------------------------

WORKER_SOLVER_SECONDS = 30.0
"""Time limit of a calculation by the worker (initial value, adjusted on measurement)."""
CONVERSATION_SOLVER_SECONDS = 20.0
"""Time limit of a calculation asked in the conversation (``plan_now``, simulation)."""
GOAL_SHARE = 0.8
"""What a goal of the planner takes at most of the time left while work is missing: the rest
serves the nearest deadlines. Measured on 27/12: on a busy fortnight the sessions are gathered
late (10 to 16 s), and no later goal can do it."""
GOAL_PATIENCE_SECONDS = 5.0
"""The goals after the first one (deadlines, comfort: ``solver.solve``) stop when nothing better
comes for this long: measured on 27/12, what comes later moves a few minutes, and someone
waits."""

# Objective weights. Leaving work unplanned dominates every preference an item can accumulate
# (tests/test_scheduler.py), so a preference never makes something unplanned.
UNPLANNED_PER_MINUTE = 5_000
"""Per minute of work or activity left unplanned: one weight for everything Tempo places,
whatever its category."""
PREFERRED_WEIGHT = 15_000
"""Default weight of a soft condition (``slot.weight``, modifiable per condition): a session
it concerns pays it when outside the condition (wanted) or inside it (avoided)."""
DAYLIGHT_WEIGHT = 30_000
"""Weight of the daylight of an outdoor training (sunrise to sunset, each day of its window,
``planning.service._daylight``)."""
CONDITION_PER_MINUTE = 10
"""Added to the weight of a soft condition per minute away from its nearest range (wanted, also
across days) or inside its ranges (avoided)."""
STABILITY_COST = 4_000
"""Moving an item of the published plan costs this / (days ahead + 1) (tomorrow 2 000, in a
week ~500), plus a shift cost reaching the same amount after 4 hours."""
DISTRIBUTION_PER_MINUTE = 1
"""Minutes of a split activity above its regular daily share until its deadline. Weaker than
the session length (decision of the user, 22/12, issue #47; 5 before): a session of the
preferred length is not cut into shorter ones to even the days, since two short sessions
(``SHORT_BLOCK_COST`` each) cost more than its ``SESSION_MINUTES`` above the share (a longest
session asked for of 200 minutes or more may still be)."""
SAME_ACTIVITY_COST = 400
MISSING_BREAK_COST = 150
SHORT_BLOCK_COST = 100
"""A session shorter than the longest allowed (the preferred length)."""
BRIEF_SESSION_COST = 200
"""A session shorter than half the longest allowed, on top of ``SHORT_BLOCK_COST``: avoided,
never forbidden (decision of the user, 22/12, issue #47). More than one short session, so a
short rest is shared with the session before it (2 h 10: 75 + 60, never 120 + 15); work that
is short altogether, or that only fits short gaps, is still planned."""

# --- transport -----------------------------------------------------------------------------------

MAX_TRAVEL = timedelta(hours=6)
"""Search span of one journey request; bound of a return without known next commitment."""
HOME_STAY = timedelta(minutes=90)
"""Value decided by the user on 07/12 (1 h 30, « pour limiter les trajets »), not a setting:
once a place is over (activity or planned location), the user goes back to where they must be
(planned location in force, else the base location) when they can stay there at least this
long, from their arrival to their next departure (towards the next place, by their own means,
or for a change of base), margins included; otherwise directly on (``planning.engine._back_to``,
the one decision for the chain and the model). With no place after it that evening, always
back."""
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
"""A planned trip's realtime check older than this is shown as stale (GTFS Realtime best
practices, for feeds published every 30 seconds; the worker checks every minute)."""
RT_FEED_MAX_AGE = timedelta(minutes=3)
"""The relay serves a TripUpdates copy until it is this old: one poll (a minute) plus the
portal's delay, up to 115 s for TEC (measured 16/12/2026, issue #20). Below this, a copy that
is a bit old is still truer than the static timetable MOTIS falls back to without one."""
MAX_CLOCK_SKEW = timedelta(minutes=2)
"""A feed or prediction timestamp this far in the future is clock drift, not an error."""

# --- presence and notification thresholds (ARCHITECTURE.md §10) --------------------------------

MAX_POSITION_AGE = timedelta(minutes=10)
MAX_POSITION_ACCURACY_M = 200.0
"""A phone position is trusted only when this fresh and this precise; an instant this close to
now (location, immediate departure) is answered with it."""
ARRIVED_RADIUS_M = 150.0
"""A trusted position this close to the destination: already there, no trip needed."""
ACCESS_SNAP_RADIUS_M = 300.0
"""A position this close to a place uses the place's transport access point."""
LEFT_PLACE_RADIUS_M = 2000.0
"""A trusted position this far from the place of a class of the day still to come, the phone
having been there: the user has left it (« je quitte Mons ») and is asked whether they still go
(user's request of 11/12)."""
ON_BOARD_RADIUS_M = 300.0
"""A trusted position this close to where a vehicle MOTIS has there may be at its time, twice
in two places: the user is on board (user's requests of 10/12 and 11/12)."""
VEHICLE_SLACK = timedelta(minutes=2)
"""A vehicle may run this much late or early on its timetable (MOTIS has no live data for most
buses): the bus of 11/12 was 1 min behind."""
DEPARTURE_LOOKAHEAD = timedelta(hours=2)
"""The next departure is checked live, and the phone position used, this long before it."""
LEAVE_NOW_WINDOW = timedelta(minutes=5)
"""A departure advised this close to now is announced as « partez maintenant »; one just past
by this much is still the next departure of the summary (``views.summary``)."""
REPORTED_DELAY = timedelta(minutes=2)
"""A real-time delay of a transit leg is reported from this much."""
TO_CONFIRM_PAST = timedelta(days=7)
"""Sessions still to confirm are listed (status, Lia) until this long after their window; older
ones stay in the history."""
NEAR_TERM_CHANGE = timedelta(days=7)
"""An iCal change of a class starting within this is notified."""
REMINDER_GRACE = timedelta(hours=6)
"""How long a reminder still follows its target once begun: moved later, it is said again."""
LATE_REMINDER = timedelta(minutes=5)
"""A reminder fired more than this after its due time is marked « en retard » with that time,
however late (#59)."""

# --- synchronisation ----------------------------------------------------------------------------

CALENDAR_FUTURE = timedelta(days=60)
"""How far ahead the calendar is known: calendars reconciled, recurrences materialised and the
calendar feed exported. Not a bound of what the user states."""
ICS_MARGIN = timedelta(days=7)
"""Read beyond the reconciled window so events moving out of it are seen as changed."""

# --- worker and retention -----------------------------------------------------------------------

TICK_SECONDS = 30
"""Pace of the worker rounds; also the most one round spends completing travel profiles."""
SERIES_INTERVAL_MINUTES = 30
"""Pace at which the worker materialises the occurrences of the series."""
DEPARTURE_INTERVAL_MINUTES = 2
"""Pace of the worker's departure check (``TEMPO_DEPARTURE_INTERVAL_MINUTES``)."""
STALE_PLAN_AFTER = timedelta(hours=6)
REPLAN_RETRY_AFTER = timedelta(minutes=15)
"""Minimum delay between automatic attempts (a MOTIS outage included: the published plan
stays until MOTIS answers again); also the wait after a failed round of travel profiles."""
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
REALTIME_CAUSES = frozenset({"transport", "departure"})
"""Causes of a re-plan request (``store.request_replan``) that only follow real time: a journey
compromised, a departure missed. Neither they nor the plan the worker publishes for them make a
waiting preview obsolete: the journey is not part of the agreement (user's decision of 19/12,
issue #2)."""
CONVERSATION_DRAFT_VALIDITY = timedelta(hours=24)
CONVERSATION_DRAFT_KIND = "conversation_draft"

# --- assistant and API --------------------------------------------------------------------------
API_CLIENTS = ("api", "ha")
"""Tokens that open the whole REST API: Home Assistant's, and the former shared one if still set."""
SERVICE_SOURCES = {"coachbox": "coach"}
"""A service with its own token writes and reads only the elements of its source (``source``
+ ``external_id``), by ``SOURCE_OPERATIONS`` (user's decisions of 07/12 and 21/12, #42,
ARCHITECTURE.md §2): coachbox the coach's sessions; moodlebox no longer writes (Moodle out of
Tempo, user's decision of 21/12)."""
SOURCE_OPERATIONS = ("create_event", "delete_event", "list_activities")
CLAUDE = "claude"
"""Claude's client through ``/mcp``: its actor and the owner of its requests, confirmed with
Claude (user's decisions of 08/12); a client reads it as ``requested_by``."""
PAGE = "page"
"""The owner of the previews of Home Assistant's page: never joined nor replaced by Lia's or
Claude's (issue #77)."""
LIA = "lia"
"""Lia's client through ``/mcp`` (``api/lia.py``): the conversation agent outside Tempo."""
INFORMATION_KINDS = frozenset(
    {
        "departure",
        "departure_reminder",
        "departure_end",
        "reminder",
        "ics_changed",
        "transport",
        "coach_plan_conflict",
        "routing_outage",
    }
)
"""Notifications that only inform (a departure, a reminder, a change already made, an outage):
Tempo's integration sends them to the phone. Every other one asks something of the user (a
question, a conflict, a problem of the plan) and goes to Lia first, as do the pending
proposals of the sources (``application.questions``, user's decision of 21/12, #36)."""
LIA_THREAD = "lia-tempo-"
"""Lia's thread of a question of Tempo (``lia-tempo-<id>``): where a press of its buttons is
said."""
QUESTION_CHOICES: dict[str, tuple[str, ...]] = {
    "exam": ("Examen", "Cours normal"),
    "attendance": ("J'y vais", "Je n'y vais pas"),
    "proposal": ("Accepter", "Refuser"),
}
"""The fixed answers of a question, by type (a question with its subject); any other is
answered in words (« Répondre »)."""

MAX_NOTES_CHARS = 10_000
"""Notes of an activity or a task (a column without length): longer is refused by the
catalogue, in the conversation as for a connected service (422 from ``/v1/operations``, coachbox
included). Other texts are bounded by their column."""
CALENDAR_PAST = timedelta(days=14)
MAX_SCHEDULE_SPAN = timedelta(days=62)
"""How far ahead the change moments of the base locations are read from the classes."""
DOCKER_SECRETS_DIR = Path("/run/secrets")

BUFFER = timedelta(minutes=BUFFER_MINUTES)
MAX_JOURNEY = timedelta(minutes=MAX_JOURNEY_MINUTES)
