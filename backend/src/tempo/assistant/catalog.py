"""Catalogue of business operations: the ONLY mutation surface of Tempo.

The same typed operations are exposed to the conversational assistant (LLM tool use) and to
authenticated API clients (``GET /v1/operations``, ``POST /v1/operations/{name}``). Each has a
Pydantic input schema (validated before running), a typed JSON result, an explicit
``mutates`` flag and, declared with it, its label and confirmation rule. A ``user_only``
operation (the decision on a proposal) is neither a model tool nor reachable through
``/v1/operations``: only the user's explicit words in conversation run it. Business rules
live in the handlers / ``tempo.domain.ops``; an operation never bypasses them, and nothing
here gives access to SQL, the shell, Docker or secrets.

Times: an input datetime without offset is local time in the configured timezone
(Europe/Brussels). Results always carry ISO 8601 with offset.
"""

import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal, get_args
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import ColumnElement, String, cast, delete, inspect, or_, select
from sqlalchemy.orm import Session

from tempo.const import (
    ALTERNATION_SETTING,
    CONVERSATION_DRAFT_KIND,
    EXAM_SETTING,
    JOURNEY_ALTERNATIVES,
    LOCATION_NOW_TOLERANCE,
    MAX_ALTERNATIVE_TASKS,
    MAX_PLAN_CHANGES,
    MAX_SCHEDULE_SPAN,
    PLAN_PROPOSAL_VALIDITY,
    POSTPONE_STEPS_DAYS,
    SEARCH_SPAN,
    SWITCHES_SETTING,
    TEMPORARY_SETTING,
)
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    AvailabilityExceptionRow,
    AvailabilityRow,
    CategoryWindowRow,
    ClassAttendanceRow,
    FixedEventRow,
    NotificationRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    PlannedLocationRow,
    ProposalRow,
    RecurrenceSeriesRow,
    ReminderRow,
    ScheduleVersion,
    StudyTaskRow,
    SyncRun,
    TemporaryAccessRow,
)
from tempo.db.store import (
    access_routing,
    active_version,
    audit,
    declared_stays,
    get_setting,
    job_statuses,
    open_questions,
    pending_proposals,
    phone_position,
    place_directory,
    proposal_revision,
    propose,
    reference_residence,
    request_replan,
    residence_alternation,
    set_setting,
    temporary_accesses,
    temporary_preferences,
    transport_preferences,
)
from tempo.domain.models import TargetKind
from tempo.domain.ops import (
    DomainError,
    cancel_series,
    close_task,
    complete_block,
    continuation_rule,
    create_series,
    edit_occurrence,
    end_series_before,
    record_work,
    remaining_minutes,
    renew_period,
    sync_task_session,
    update_series,
)
from tempo.planning.proposals import decide, proposal_out
from tempo.planning.service import PlanningNotConfiguredError, lock_replan, replan
from tempo.planning.views import (
    attendance_out,
    describe_changes,
    last_planned_place,
    no_journey,
    schedule_items,
    summary,
    task_label,
)
from tempo.scheduler.model import STUDY_PREFERENCE_KEYS, Preferences, TrainingPreferences
from tempo.timeutil import utc
from tempo.transport.access import Access, Routing
from tempo.transport.itinerary import (
    Objective,
    TransportPreference,
    TransportPreferences,
    TripQuery,
    describe_travel,
    find_trips,
    journey_payload,
)
from tempo.transport.location import (
    AmbiguousLocationError,
    PositionStatus,
    assess_position,
    last_change,
    planned_place,
)
from tempo.transport.motis import MAX_SEARCH_WINDOW
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, RoutingProvider, RoutingUnavailableError


@dataclass(slots=True)
class OpContext:
    session: Session
    now: datetime
    tz: ZoneInfo
    actor: str
    routing: RoutingProvider | None = None
    changed: list[str] = field(default_factory=list)
    user_id: str | None = None
    conversation_id: str = "default"
    """Mutating operations run in this context (for the re-plan request and the audit)."""


class OpError(Exception):
    """Safe, user-facing error of an operation (validation or business rule)."""


def _never(_: dict[str, Any]) -> bool:
    return False


def _always(_: dict[str, Any]) -> bool:
    return True


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    description: str
    model: type[BaseModel]
    handler: Callable[[OpContext, Any], dict[str, Any]]
    mutates: bool
    replan: bool = False
    """A successful run invalidates the plan: a re-plan is requested."""
    user_only: bool = False
    """Only the user's own explicit words run it (conversation): never a model tool, never
    ``/v1/operations``."""
    label: str = "modification"
    """The change in the user's words, in previews and reports (never the tool name)."""
    direct: Callable[[dict[str, Any]], bool] = _never
    """Given its arguments, a simple creation (ARCHITECTURE.md §2 « Confirmation »): applied
    directly when it is the only change of the request; otherwise previewed and applied once
    the user confirms."""


CATALOG: dict[str, Operation] = {}


def operation(
    name: str,
    description: str,
    model: type[BaseModel],
    *,
    mutates: bool,
    replan: bool = False,
    user_only: bool = False,
    label: str = "modification",
    direct: Callable[[dict[str, Any]], bool] = _never,
) -> Callable[
    [Callable[[OpContext, Any], dict[str, Any]]], Callable[[OpContext, Any], dict[str, Any]]
]:
    def register(
        handler: Callable[[OpContext, Any], dict[str, Any]],
    ) -> Callable[[OpContext, Any], dict[str, Any]]:
        CATALOG[name] = Operation(
            name, description, model, handler, mutates, replan, user_only, label, direct
        )
        return handler

    return register


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoInput(Strict):
    pass


def _local(value: datetime, tz: ZoneInfo) -> datetime:
    return value.replace(tzinfo=tz) if value.tzinfo is None else value


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _uuid(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(value.removeprefix(f"{what}:"))
    except ValueError as exc:
        raise OpError(f"identifiant {what} invalide : {value}") from exc


def _place_exists(ctx: OpContext, place_id: str | None) -> None:
    if place_id is not None and ctx.session.get(PlaceRow, place_id) is None:
        raise OpError(f"lieu inconnu : {place_id} (créez-le d'abord avec upsert_place)")


# --- reading ---


@operation(
    "get_context",
    "Current date/time and timezone, residences (equal, in rotation order), phone tracker, "
    "planning settings, planned locations. Call first when dates or places are involved.",
    NoInput,
    mutates=False,
)
def get_context(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    local = ctx.now.astimezone(ctx.tz)
    alternation = get_setting(ctx.session, ALTERNATION_SETTING)
    return {
        "residences": alternation["residences"] if alternation else [],
        "now": local.isoformat(timespec="minutes"),
        "weekday": local.strftime("%A"),
        "timezone": str(ctx.tz),
        "tracker_entity_id": get_setting(ctx.session, "tracker_entity_id"),
        "horizon_days": get_setting(ctx.session, "horizon_days"),
        "buffer_minutes": get_setting(ctx.session, "buffer_minutes"),
        "class_tolerance_minutes": get_setting(ctx.session, "class_tolerance_minutes"),
        "departure_reminder_minutes": get_setting(ctx.session, "reminder_minutes"),
        "study_preferences": get_setting(ctx.session, "study_preferences", {}) or {},
        "planned_locations": _planned_locations(ctx),
        "residence_alternation": get_setting(ctx.session, ALTERNATION_SETTING),
        "temporary_access": _access_periods(ctx),
    }


class RangeIn(Strict):
    start: datetime = Field(description="Range start (local time if no offset)")
    end: datetime = Field(description="Range end, at most 62 days after start")


def _range(ctx: OpContext, body: RangeIn) -> tuple[datetime, datetime]:
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    if end <= start or end - start > MAX_SCHEDULE_SPAN:
        raise OpError("intervalle invalide (au plus 62 jours)")
    return start, end


@operation(
    "get_schedule",
    "Published plan over a range: university classes (fixed), personal events, trainings, "
    "races, task sessions, study blocks and journeys, sorted by start. An item reached "
    "without journey says why (no_journey): explain that cause before any correction.",
    RangeIn,
    mutates=False,
)
def get_schedule(ctx: OpContext, body: RangeIn) -> dict[str, Any]:
    items = schedule_items(ctx.session, *_range(ctx, body), tz=ctx.tz, as_of=ctx.now)
    version = active_version(ctx.session)
    reasons = {} if version is None else version.summary.get("no_journey", {})
    for item in items:
        if item["type"] == "travel":
            item["travel_details"] = describe_travel(item, ctx.tz)
        elif item["type"] != "study" and (why := no_journey(item, reasons)):
            item["no_journey"] = why
    return {"items": items}


@operation(
    "get_summary",
    "Short state: next item, today's study, remaining work, pending proposals, unread "
    "notifications, plan status and next departure check.",
    NoInput,
    mutates=False,
)
def get_summary(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    return summary(ctx.session, ctx.now, ctx.tz)


class ActivitiesIn(Strict):
    start: datetime | None = None
    end: datetime | None = None
    kind: Literal["personal", "training", "race", "task"] | None = None
    text: str | None = Field(default=None, max_length=200, description="Title contains")
    include_inactive: bool = Field(
        default=False,
        description="Also cancelled, done or missed activities (to consult, restore or reuse one)",
    )


def activity_out(row: ActivityRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        "notes": row.notes,
        "scheduling": row.scheduling,
        "status": row.status,
        "locked": row.locked,
        "all_day": row.all_day,
        "busy": row.busy,
        "remote": row.remote,
        "priority": row.priority,
        "duration_minutes": row.duration_minutes,
        "window_start": _iso(row.earliest_start_at),
        "window_end": _iso(row.latest_end_at),
        "planned_start": _iso(row.start_at),
        "preferred_start": _iso(row.preferred_start_at),
        "preferred_day": None if row.preferred_day is None else row.preferred_day.isoformat(),
        "place_id": row.place_id,
        "series_id": None if row.series_id is None else str(row.series_id),
        "occurrence_key": row.occurrence_key,
        "task_id": None if row.task_id is None else str(row.task_id),
        "source": row.source,
    }


@operation(
    "list_activities",
    "Search activities (personal events, trainings, races, task sessions) by period, kind or "
    "title. Returns ids needed to modify them.",
    ActivitiesIn,
    mutates=False,
)
def list_activities(ctx: OpContext, body: ActivitiesIn) -> dict[str, Any]:
    query = select(ActivityRow).order_by(ActivityRow.earliest_start_at)
    if not body.include_inactive:
        query = query.where(ActivityRow.status.in_(("active", "to_confirm")))
    if body.kind:
        query = query.where(ActivityRow.kind == body.kind)
    if body.start:
        query = query.where(ActivityRow.latest_end_at > _local(body.start, ctx.tz))
    if body.end:
        query = query.where(ActivityRow.earliest_start_at < _local(body.end, ctx.tz))
    if body.text:
        query = query.where(ActivityRow.title.ilike(f"%{body.text}%"))
    rows = list(ctx.session.scalars(query.limit(100)))
    return {"activities": [activity_out(r) for r in rows]}


class TasksIn(Strict):
    include_archived: bool = False


def task_out(row: StudyTaskRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.subject,
        "estimated_minutes": row.effort_minutes,
        "done_minutes": row.completed_minutes,
        "remaining_minutes": remaining_minutes(row),
        "target_date": None if row.target_date is None else row.target_date.isoformat(),
        "hard_deadline": row.target_kind is TargetKind.HARD,
        "priority": row.priority,
        "splittable": row.splittable,
        "place_id": row.place_id,
        "notes": row.notes,
        "archived": row.archived,
        "per": row.period,
        "plannable": row.effort_minutes is not None,
    }


@operation(
    "list_tasks",
    "Tasks and study subjects with estimated, done and remaining minutes. A task without "
    "estimated duration is kept but not planned.",
    TasksIn,
    mutates=False,
)
def list_tasks(ctx: OpContext, body: TasksIn) -> dict[str, Any]:
    query = select(StudyTaskRow).order_by(StudyTaskRow.created_at)
    if not body.include_archived:
        query = query.where(StudyTaskRow.archived.is_(False))
    return {"tasks": [task_out(r) for r in ctx.session.scalars(query)]}


@operation(
    "list_places",
    "Known places with coordinates, aliases and transport access point.",
    NoInput,
    mutates=False,
)
def list_places(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    aliases: dict[str, list[str]] = {}
    for alias in ctx.session.scalars(select(PlaceAliasRow)):
        aliases.setdefault(alias.place_id, []).append(alias.alias)
    return {
        "places": [
            {
                "id": p.id,
                "name": p.name,
                "latitude": p.latitude,
                "longitude": p.longitude,
                "aliases": sorted(aliases.get(p.id, [])),
                "access_place_id": p.access_place_id,
                "access_minutes": p.access_minutes,
            }
            for p in ctx.session.scalars(select(PlaceRow).order_by(PlaceRow.id))
        ]
    }


@operation(
    "get_position",
    "Latest REAL phone GPS position pushed by Home Assistant (its coordinates stay in Tempo), "
    "its age and whether it is fresh and accurate enough to be a travel origin now. Never "
    "replaced by plans.",
    NoInput,
    mutates=False,
)
def get_position(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    position = phone_position(ctx.session)
    if position is None:
        return {"available": False, "reason": "aucune position reçue de Home Assistant"}
    status = assess_position(position, ctx.now)
    return {
        "available": True,
        "accuracy_m": position.accuracy_m,
        "observed_at": _iso(position.observed_at),
        "age_minutes": int((ctx.now - position.observed_at).total_seconds() // 60),
        "reliable_now": status is PositionStatus.FRESH,
        "status": status.value,
    }


class LocationIn(Strict):
    at: datetime | None = Field(default=None, description="Instant (default: now)")


@operation(
    "get_location",
    "Where the user is or will be at an instant, from facts only: real phone GPS (now), the "
    "journey or located activity planned then, a planned location, the last place reached "
    "since the latest change of base, else the active residence. ``position`` tells real "
    "(fresh phone GPS), planned (from the planning, never confirmed), residence or unknown; "
    "ambiguity or an unknown residence change time is reported, never guessed.",
    LocationIn,
    mutates=False,
)
def get_location(ctx: OpContext, body: LocationIn) -> dict[str, Any]:
    at = ctx.now if body.at is None else _local(body.at, ctx.tz)
    out: dict[str, Any] = {"at": at.isoformat()}
    if abs(at - ctx.now) <= LOCATION_NOW_TOLERANCE:
        out["gps"] = get_position(ctx, NoInput())
    if out.get("gps", {}).get("reliable_now"):
        out.update(source="gps", position="real", detail="position réelle du téléphone")
        return out
    directory = place_directory(ctx.session)
    alternation = residence_alternation(ctx.session, directory, ctx.tz, ctx.now)
    stays = declared_stays(ctx.session, directory, ctx.tz)
    since = last_change(at, stays, alternation)
    items = schedule_items(
        ctx.session, since, at + timedelta.resolution, tz=ctx.tz, as_of=ctx.now, done=True
    )
    current = [
        item
        for item in items
        if datetime.fromisoformat(item["end"]) > at
        and not (item.get("attendance") or {}).get("absent")
    ]
    trip = next((item for item in current if item["type"] == "travel"), None)
    located = next((item for item in current if item.get("place_id")), None)
    try:
        planned, ambiguous = planned_place(at, stays), False
    except AmbiguousLocationError:
        planned, ambiguous = None, True
    if trip is not None:
        out.update(
            source="travel",
            origin=trip["origin"],
            destination=trip["destination"],
            detail=trip["title"],
        )
    elif located is not None:
        out.update(source="schedule", place_id=located["place_id"], detail=located["title"])
        if place := directory.get(located["place_id"]):
            out["place_name"] = place.name
    elif ambiguous:
        out.update(source="unknown", detail="plusieurs lieux prévus se chevauchent : demandez")
    elif planned is not None:
        out.update(source="planned_location", place_id=planned.id, place_name=planned.name)
    elif (last := directory.get(last_planned_place(items, at))) is not None:
        out.update(source="previous_stop", place_id=last.id, place_name=last.name)
    elif alternation is None:
        out.update(source="unknown", detail="aucune résidence configurée : demandez")
    elif (residence := alternation.residence_at(at)) is None:
        out.update(
            source="unknown",
            detail="jour de changement de résidence sans cours ni heure donnée : demandez l'heure",
        )
    else:
        out.update(source="residence_alternation", place_id=residence.id, place_name=residence.name)
    kinds = {"residence_alternation": "residence", "unknown": "unknown"}
    out["position"] = kinds.get(out["source"], "planned")
    return out


def _minutes_text(value: int) -> str:
    return f"{value // 60:02d}:{value % 60:02d}"


@operation(
    "get_rules",
    "Availability rules (weekly study windows, else the activity hours: study_availability), "
    "category windows of flexible activities, "
    "dated exceptions (general or per category), planned locations (where the user will be), "
    "residence change times, permanent and temporary preferences, reminder settings.",
    NoInput,
    mutates=False,
)
def get_rules(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    windows = ctx.session.scalars(
        select(AvailabilityRow).order_by(AvailabilityRow.weekday, AvailabilityRow.start_minute)
    )
    exceptions = ctx.session.scalars(
        select(AvailabilityExceptionRow)
        .where(AvailabilityExceptionRow.day >= ctx.now.astimezone(ctx.tz).date())
        .order_by(AvailabilityExceptionRow.day)
    )
    weekly = [
        {
            "weekday": w.weekday,
            "start": _minutes_text(w.start_minute),
            "end": _minutes_text(w.end_minute),
        }
        for w in windows
    ]
    return {
        "weekly_windows": weekly,
        "study_availability": "weekly_windows" if weekly else "activity_hours",
        "exceptions": [
            {
                "id": str(e.id),
                "day": e.day.isoformat(),
                "start": _minutes_text(e.start_minute),
                "end": _minutes_text(e.end_minute),
                "available": e.available,
                "applies_to": e.kind or "all",
                "reason": e.reason,
            }
            for e in exceptions
        ],
        "category_windows": _category_windows(ctx.session),
        "planned_locations": _planned_locations(ctx),
        "residence_alternation": get_setting(ctx.session, ALTERNATION_SETTING),
        "residence_change_times": get_setting(ctx.session, SWITCHES_SETTING, {}) or {},
        "temporary_access": _access_periods(ctx),
        "study_preferences": {
            **asdict(Preferences()),
            **(get_setting(ctx.session, "study_preferences", {}) or {}),
        },
        "activity_hours": get_setting(ctx.session, "activity_hours"),
        "training_preferences": {
            **asdict(TrainingPreferences()),
            **(get_setting(ctx.session, "training_preferences", {}) or {}),
        },
        "temporary_preferences": temporary_preferences(ctx.session, ctx.now),
        "transport_preferences": get_setting(ctx.session, "transport_preferences"),
        "departure_reminder_minutes": get_setting(ctx.session, "reminder_minutes"),
    }


class ProposalsIn(Strict):
    status: Literal["pending", "approved", "rejected", "obsolete"] = "pending"


@operation(
    "list_proposals",
    "Changes to protected commitments awaiting the user's natural-language approval.",
    ProposalsIn,
    mutates=False,
)
def list_proposals(ctx: OpContext, body: ProposalsIn) -> dict[str, Any]:
    scope = (
        pending_proposals(ctx.now)
        if body.status == "pending"
        else ProposalRow.status == body.status
    )
    query = (
        select(ProposalRow)
        .where(scope, ProposalRow.kind != CONVERSATION_DRAFT_KIND)
        .order_by(ProposalRow.created_at)
    )
    if ctx.user_id is not None:
        query = query.where(
            (ProposalRow.kind != "plan_changes")
            | (
                (ProposalRow.user_id == ctx.user_id)
                & (
                    ProposalRow.conversation_id.is_(None)
                    | (ProposalRow.conversation_id == ctx.conversation_id)
                )
            )
        )
    proposals = []
    for row in ctx.session.scalars(query):
        item = proposal_out(row)
        if ctx.user_id is None and row.kind == "plan_changes":
            item["details"] = {}
        proposals.append(item)
    return {"proposals": proposals}


class NotificationsIn(Strict):
    unread_only: bool = True
    limit: int = Field(default=20, ge=1, le=100)


@operation(
    "list_notifications",
    "Recent notifications (alerts, conflicts, reminders).",
    NotificationsIn,
    mutates=False,
)
def list_notifications(ctx: OpContext, body: NotificationsIn) -> dict[str, Any]:
    query = select(NotificationRow).order_by(NotificationRow.created_at.desc()).limit(body.limit)
    if body.unread_only:
        query = query.where(NotificationRow.acknowledged_at.is_(None))
    return {
        "notifications": [
            {
                "id": str(n.id),
                "kind": n.kind,
                "title": n.title,
                "message": n.message,
                "created_at": _iso(n.created_at),
            }
            for n in ctx.session.scalars(query)
        ]
    }


def reminder_out(row: ReminderRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "message": row.message,
        "target_type": row.target_type,
        "target_id": row.target_id,
        "offset_minutes": row.offset_minutes,
        "at": _iso(row.remind_at),
        "rrule": row.rrule,
        "status": row.status,
    }


@operation("list_reminders", "Active user reminders.", NoInput, mutates=False)
def list_reminders(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    rows = ctx.session.scalars(
        select(ReminderRow).where(ReminderRow.status == "active").order_by(ReminderRow.created_at)
    )
    return {"reminders": [reminder_out(r) for r in rows]}


@operation(
    "explain_plan",
    "Why the plan is what it is: solver status, completeness, unplanned and late work, "
    "violated strict deadlines, conflicts, unplaced activities, travel issues, what changed in "
    "the last re-plan, and the last rejected attempt. Use it to explain, never invent.",
    NoInput,
    mutates=False,
)
def explain_plan(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    version = active_version(ctx.session)
    rejected = ctx.session.scalars(
        select(ScheduleVersion)
        .where(ScheduleVersion.state == "rejected")
        .order_by(ScheduleVersion.created_at.desc())
    ).first()
    subjects = {str(t.id): t.subject for t in ctx.session.scalars(select(StudyTaskRow))}
    titles = {str(a.id): a.title for a in ctx.session.scalars(select(ActivityRow))}

    def described(plan: dict[str, Any]) -> dict[str, Any]:
        out = dict(plan)
        out["unplanned_minutes"] = {
            task_label(k, subjects): v for k, v in plan.get("unplanned_minutes", {}).items()
        }
        out["deadline_misses"] = [task_label(k, subjects) for k in plan.get("deadline_misses", [])]
        out["hard_deadline_misses"] = [
            task_label(k, subjects) for k in plan.get("hard_deadline_misses", [])
        ]
        out["deadline_capacity"] = {
            task_label(k, subjects): v for k, v in (plan.get("deadline_capacity") or {}).items()
        }
        out["unplaced_activities"] = [titles.get(k, k) for k in plan.get("unplaced_activities", [])]
        return out

    journeys = ctx.session.scalars(
        select(PlanItemRow)
        .where(PlanItemRow.kind == "travel", PlanItemRow.state != "routed")
        .order_by(PlanItemRow.start_at)
    )
    return {
        "active_plan": None
        if version is None
        else {
            "solver_status": version.solver_status,
            **described(version.summary),
            "journeys_with_problems": [row.trip for row in journeys],
        },
        "last_rejected_attempt": None
        if rejected is None or (version is not None and rejected.created_at < version.created_at)
        else {"solver_status": rejected.solver_status, **described(rejected.summary)},
    }


@operation(
    "get_sources_status",
    "Health and freshness of automatic jobs (iCal sync, re-plan, departure checks, coach "
    "e-mails), last iCal sync result and latest errors.",
    NoInput,
    mutates=False,
)
def get_sources_status(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    sync = ctx.session.scalars(select(SyncRun).order_by(SyncRun.started_at.desc())).first()
    return {
        "jobs": job_statuses(ctx.session),
        "last_ical_sync": None
        if sync is None
        else {
            "at": _iso(sync.started_at),
            "status": sync.status,
            "added": sync.added,
            "changed": sync.changed,
            "removed": sync.removed,
        },
        "departure_check": get_setting(ctx.session, "departure_check"),
        "llm_required": False,
    }


class HistoryIn(Strict):
    limit: int = Field(default=20, ge=1, le=100)


@operation(
    "get_history", "Recent audited changes (who changed what, when).", HistoryIn, mutates=False
)
def get_history(ctx: OpContext, body: HistoryIn) -> dict[str, Any]:
    rows = ctx.session.scalars(select(AuditEntry).order_by(AuditEntry.at.desc()).limit(body.limit))
    return {
        "entries": [
            {
                "at": _iso(r.at),
                "actor": r.actor,
                "action": r.action,
                "entity": r.entity,
                "id": r.entity_id,
            }
            for r in rows
        ]
    }


# --- events ---


class EventIn(Strict):
    title: str = Field(min_length=1, max_length=300)
    kind: Literal["personal", "training", "race"] = Field(
        default="personal",
        description="training = sport session (flexible by default, prescribed content in "
        "notes, kept verbatim); race = competition (always fixed)",
    )
    scheduling: Literal["fixed", "flexible"] = Field(
        description="fixed = imposed time (appointment); flexible = Tempo chooses the time "
        "inside [window_start, window_end]"
    )
    start: datetime | None = Field(default=None, description="Fixed start (or all-day first day)")
    end: datetime | None = Field(default=None, description="Fixed end (alternative to duration)")
    duration_minutes: int | None = Field(default=None, gt=0, le=14 * 24 * 60)
    window_start: datetime | None = None
    window_end: datetime | None = None
    preferred_start: datetime | None = Field(
        default=None, description="Flexible only: preferred start inside the window (soft)"
    )
    all_day: bool = False
    all_day_last_day: date | None = Field(default=None, description="Multi-day all-day event")
    busy: bool = Field(default=True, description="All-day events: False = informative only")
    place_id: str | None = Field(
        default=None,
        description="Exact id from list_places. For a descriptive location without travel, "
        "put the supplied location in the title or notes and omit this field.",
    )
    remote: bool | None = Field(
        default=None,
        description="True: Tempo plans no journey for it (online, at home, or the user does not "
        "want one). Journeys are automatic only for classes: for an event with a place, ask the "
        "user whether Tempo should plan the round trip, then set it",
    )
    locked: bool = Field(
        default=False,
        description="Only when the user explicitly asks to lock it. Flexible: needs "
        "preferred_start (the locked time). A fixed event never moves anyway.",
    )
    priority: int = Field(
        default=2,
        ge=1,
        le=3,
        description="1 low, 2 normal, 3 high: matters only when time runs out",
    )
    indoor: bool = Field(default=False, description="Training indoors (darkness then irrelevant)")
    rest_days: int = Field(
        default=0,
        ge=0,
        le=7,
        description="Training: recovery days required after the previous training, only when "
        "stated by the coach or the user (never invented)",
    )
    notes: str = Field(default="", max_length=5000)
    rrule: str | None = Field(
        default=None,
        description="RFC 5545 RRULE for a recurring event, e.g. FREQ=WEEKLY;BYDAY=TU;COUNT=10",
    )


def _event_times(ctx: OpContext, body: EventIn) -> tuple[datetime, datetime, int]:
    if body.all_day:
        if body.start is None:
            raise OpError("un événement journée entière a besoin d'un jour (start)")
        first = _local(body.start, ctx.tz).astimezone(ctx.tz).date()
        last = body.all_day_last_day or first
        if last < first or (last - first).days > 31:
            raise OpError("dernier jour invalide")
        begin = datetime.combine(first, time(0), tzinfo=ctx.tz)
        finish = datetime.combine(last + timedelta(days=1), time(0), tzinfo=ctx.tz)
        return begin, finish, int((finish - begin).total_seconds() // 60)
    if body.scheduling == "fixed":
        if body.start is None or (body.end is None and body.duration_minutes is None):
            raise OpError("un événement fixe a besoin d'un début et d'une fin ou d'une durée")
        begin = _local(body.start, ctx.tz)
        finish = (
            _local(body.end, ctx.tz)
            if body.end is not None
            else begin + timedelta(minutes=body.duration_minutes or 0)
        )
        if finish <= begin:
            raise OpError("la fin doit être après le début")
        return begin, finish, int((finish - begin).total_seconds() // 60)
    if body.duration_minutes is None:
        raise OpError("durée inconnue : demandez-la à l'utilisateur (jamais inventée)")
    if body.window_start is None or body.window_end is None:
        raise OpError("un événement flexible a besoin d'une fenêtre (window_start, window_end)")
    begin, finish = _local(body.window_start, ctx.tz), _local(body.window_end, ctx.tz)
    if finish - begin < timedelta(minutes=body.duration_minutes):
        raise OpError("fenêtre plus courte que la durée")
    if finish - begin > timedelta(days=14):
        raise OpError("fenêtre de plus de 14 jours")
    return begin, finish, body.duration_minutes


def _simple_event(arguments: dict[str, Any]) -> bool:
    """One event is a simple creation unless locked, recurring or blocking whole days."""
    return not (
        arguments.get("locked")
        or arguments.get("rrule")
        or (arguments.get("all_day") and arguments.get("busy", True))
    )


@operation(
    "create_event",
    "Create an event: personal (fixed appointment, flexible outing where Tempo picks the time "
    "in a window, all-day busy or informative, multi-day, recurring RRULE), a training "
    "(flexible) or a race (fixed). Never invent a duration, time or place: ask when unknown.",
    EventIn,
    mutates=True,
    replan=True,
    label="ajout de l'activité",
    direct=_simple_event,
)
def create_event(ctx: OpContext, body: EventIn) -> dict[str, Any]:
    _place_exists(ctx, body.place_id)
    if body.remote is None and body.place_id and ctx.actor == "assistant":
        raise OpError(
            "trajet : demande à l'utilisateur si Tempo doit planifier l'aller et le retour pour "
            "cet événement (remote)"
        )
    remote = bool(body.remote)
    if body.kind == "race" and (body.scheduling != "fixed" or body.all_day):
        raise OpError("une compétition est toujours fixe : demandez son heure de départ")
    begin, finish, duration = _event_times(ctx, body)
    if finish <= ctx.now:
        raise OpError("l'événement est déjà passé")
    scheduling = "fixed" if body.all_day else body.scheduling
    preferred = None
    if body.preferred_start is not None:
        if scheduling != "flexible":
            raise OpError("heure préférée seulement pour un événement flexible")
        preferred = _local(body.preferred_start, ctx.tz)
        if not begin <= preferred <= finish - timedelta(minutes=duration):
            raise OpError("heure préférée hors de la fenêtre")
    if body.locked and scheduling == "flexible" and preferred is None:
        raise OpError("verrouiller une activité flexible : à quelle heure ? (preferred_start)")
    locked = body.locked and scheduling == "flexible"
    template = {
        "title": body.title,
        "kind": body.kind,
        "scheduling": scheduling,
        "duration_minutes": duration,
        "window_minutes": int((finish - begin).total_seconds() // 60),
        "place_id": body.place_id,
        "notes": body.notes,
        "all_day": body.all_day,
        "busy": body.busy,
        "remote": remote,
        "priority": body.priority,
        "indoor": body.indoor,
        "rest_days": body.rest_days,
    }
    if body.rrule:
        try:
            series = create_series(
                ctx.session,
                rule=body.rrule,
                first_start=begin,
                tz=ctx.tz,
                template=template,
                now=ctx.now,
            )
        except DomainError as exc:
            raise OpError(str(exc)) from exc
        rows = list(
            ctx.session.scalars(
                select(ActivityRow)
                .where(ActivityRow.series_id == series.id)
                .order_by(ActivityRow.earliest_start_at)
            )
        )
        return {
            "series_id": str(series.id),
            "occurrences_created": len(rows),
            "first": activity_out(rows[0]) if rows else None,
        }
    row = ActivityRow(
        kind=body.kind,
        title=body.title,
        notes=body.notes,
        scheduling=scheduling,
        duration_minutes=duration,
        earliest_start_at=begin,
        latest_end_at=finish,
        preferred_start_at=preferred,
        place_id=body.place_id,
        all_day=body.all_day,
        busy=body.busy,
        remote=remote,
        priority=body.priority,
        locked=locked,
        indoor=body.indoor,
        rest_days=body.rest_days,
        source="assistant",
    )
    ctx.session.add(row)
    if locked:
        row.place(preferred)  # locked at the asked time: placed there right away
    ctx.session.flush()
    return {"activity": activity_out(row)}


class EventUpdateIn(Strict):
    activity_id: str
    scope: Literal["occurrence", "following", "series"] = Field(
        default="occurrence", description="For recurring events: this one, this and following, all"
    )
    title: str | None = Field(default=None, max_length=300)
    start: datetime | None = Field(
        default=None,
        description="Fixed: new start. Flexible: the time the user asks for (planned there "
        "and kept as preferred time; NOT locked: set_lock only on explicit request)",
    )
    preferred_start: datetime | None = Field(
        default=None, description="Flexible: a preferred time only (soft)"
    )
    duration_minutes: int | None = Field(default=None, gt=0, le=24 * 60)
    window_start: datetime | None = None
    window_end: datetime | None = None
    scheduling: Literal["fixed", "flexible"] | None = None
    place_id: str | None = None
    remote: bool | None = None
    busy: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=3)
    indoor: bool | None = None
    rest_days: int | None = Field(default=None, ge=0, le=7)
    restore: bool = Field(
        default=False,
        description="Reactivate this cancelled activity with its content, with the other changes "
        "given here (e.g. a shorter duration, another day)",
    )

    @model_validator(mode="after")
    def _one_restored(self) -> "EventUpdateIn":
        if self.restore and self.scope != "occurrence":
            raise ValueError("restore : une activité à la fois (scope occurrence)")
        return self

    notes: str | None = Field(default=None, max_length=5000)


def _activity(ctx: OpContext, activity_id: str) -> ActivityRow:
    row = ctx.session.get(ActivityRow, _uuid(activity_id, "activity"), with_for_update=True)
    if row is None:
        raise OpError("activité introuvable")
    return row


def _apply_event_changes(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> list[str]:
    changed: list[str] = []
    if row.latest_end_at <= ctx.now and not body.restore:
        raise OpError("activité terminée : plus modifiable (déclarez-la avec report_activity)")
    if row.kind == "race" and body.scheduling == "flexible":
        raise OpError("une compétition est toujours fixe")
    if body.place_id is not None:
        _place_exists(ctx, body.place_id or None)
        row.place_id = body.place_id or None
        changed.append("place_id")
    for name in (
        "title",
        "notes",
        "remote",
        "busy",
        "priority",
        "indoor",
        "rest_days",
        "duration_minutes",
    ):
        if (value := getattr(body, name)) is not None:
            setattr(row, name, value)
            changed.append(name)
    duration = timedelta(minutes=row.duration_minutes or 0)
    if body.scheduling is not None and body.scheduling != row.scheduling:
        if body.scheduling == "fixed":
            # A fixed activity needs its imposed time: given now, or the one already planned.
            chosen = body.start or row.start_at
            if chosen is None:
                raise OpError("indiquez l'heure à laquelle l'activité devient fixe")
            begin = _local(chosen, ctx.tz)
            row.earliest_start_at, row.latest_end_at = begin, begin + duration
            row.place(None)
        elif body.window_start is None and body.window_end is None:
            raise OpError("indiquez la fenêtre dans laquelle Tempo peut la placer")
        row.scheduling = body.scheduling
        changed.append("scheduling")
    if body.start is not None and "scheduling" not in changed:
        begin = _local(body.start, ctx.tz)
        if row.scheduling == "fixed":
            row.earliest_start_at, row.latest_end_at = begin, begin + duration
        else:
            # A requested time: planned there and preferred there, never implicitly locked.
            if not (row.earliest_start_at <= begin and begin + duration <= row.latest_end_at):
                raise OpError("heure hors de la fenêtre de l'activité : élargissez la fenêtre")
            row.place(begin)
            row.preferred_start_at = begin
        changed.append("start")
    if body.preferred_start is not None:
        if row.scheduling != "flexible":
            raise OpError("heure préférée seulement pour une activité flexible")
        row.preferred_start_at = _local(body.preferred_start, ctx.tz)
        changed.append("preferred_start")
    elif "duration_minutes" in changed and row.scheduling == "fixed":
        row.latest_end_at = row.earliest_start_at + duration
    if body.window_start is not None or body.window_end is not None:
        begin = _local(body.window_start or row.earliest_start_at, ctx.tz)
        finish = _local(body.window_end or row.latest_end_at, ctx.tz)
        if finish - begin < duration:
            raise OpError("fenêtre plus courte que la durée")
        row.earliest_start_at, row.latest_end_at = begin, finish
        changed.append("window")
    if row.latest_end_at <= row.earliest_start_at:
        raise OpError("horaire incohérent")
    if row.latest_end_at <= ctx.now:
        raise OpError("horaire déjà passé : donnez un jour ou une fenêtre à venir")
    row.user_modified = True
    return changed


def _overrides(body: EventUpdateIn, tz: ZoneInfo) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for name in (
        "title",
        "duration_minutes",
        "place_id",
        "remote",
        "busy",
        "priority",
        "indoor",
        "rest_days",
        "notes",
        "scheduling",
    ):
        value = getattr(body, name)
        if value is not None:
            values[name] = value
    if body.start is not None:
        values["start"] = _local(body.start, tz).isoformat()
    return values


@operation(
    "update_event",
    "Modify or move an activity (personal event, training, task session). For a recurring "
    "event choose scope occurrence / following / series. Moving a training changes only its "
    "day/time, never its prescribed content. Races are fixed. A cancelled activity is restored "
    "(restore) rather than recreated, so its content is kept.",
    EventUpdateIn,
    mutates=True,
    replan=True,
    label="modification de l'activité",
)
def update_event(ctx: OpContext, body: EventUpdateIn) -> dict[str, Any]:
    row = _activity(ctx, body.activity_id)
    if body.restore and row.status == "cancelled":
        row.status = "active" if row.duration_minutes is not None else "to_confirm"
    elif row.status not in ("active", "to_confirm") or body.restore:
        raise OpError(
            f"activité {row.status} : non modifiable (seule une activité annulée se restaure)"
        )
    if row.series_id is None or body.scope == "occurrence":
        changed = _apply_event_changes(ctx, row, body)
        if row.series_id is not None:  # recorded as an exception (a restore lifts its cancel)
            edit_occurrence(ctx.session, row, overrides=_overrides(body, ctx.tz))
        return {"activity": activity_out(row), "changed": changed}
    try:
        return _update_series(ctx, row, body)
    except DomainError as exc:
        raise OpError(str(exc)) from exc


def _update_series(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> dict[str, Any]:
    """A change to a whole series, or to this and the following occurrences."""
    series = ctx.session.get(RecurrenceSeriesRow, row.series_id)
    if series is None:
        raise OpError("série introuvable")
    if body.scope == "series" and body.start is None:
        changes = {k: v for k, v in _overrides(body, ctx.tz).items() if k != "start"}
        updated = update_series(ctx.session, series, changes, ctx.now)
        return {"series_id": str(series.id), "occurrences_updated": updated}
    # Time change of the series, or "this and following": split the series.
    key = row.occurrence_key or ""
    template = {
        **series.template,
        **{k: v for k, v in _overrides(body, ctx.tz).items() if k != "start"},
    }
    first = _local(body.start, ctx.tz) if body.start is not None else row.earliest_start_at
    if body.scope == "series":
        key = min(
            (
                r.occurrence_key or ""
                for r in ctx.session.scalars(
                    select(ActivityRow).where(
                        ActivityRow.series_id == series.id,
                        ActivityRow.status == "active",
                        ActivityRow.earliest_start_at >= ctx.now,
                    )
                )
            ),
            default=key,
        )
    rule = continuation_rule(series, key)
    end_series_before(ctx.session, series, key, ctx.now)
    new = create_series(
        ctx.session, rule=rule, first_start=first, tz=ctx.tz, template=template, now=ctx.now
    )
    return {"previous_series_id": str(series.id), "series_id": str(new.id)}


class CancelEventIn(Strict):
    activity_id: str
    scope: Literal["occurrence", "following", "series"] = "occurrence"


@operation(
    "cancel_event",
    "Cancel an activity (kept in history), or a recurring event's occurrence / following / "
    "whole series. University classes cannot be cancelled here (iCal is the authority).",
    CancelEventIn,
    mutates=True,
    replan=True,
    label="annulation de",
)
def cancel_event(ctx: OpContext, body: CancelEventIn) -> dict[str, Any]:
    row = _activity(ctx, body.activity_id)
    if row.status not in ("active", "to_confirm"):
        raise OpError(f"activité déjà {row.status}")
    if row.series_id is None or body.scope == "occurrence":
        if row.series_id is not None:
            edit_occurrence(ctx.session, row, cancel=True)
        row.status = "cancelled"
        return {"cancelled": 1, "title": row.title}
    series = ctx.session.get(RecurrenceSeriesRow, row.series_id)
    if series is None:
        raise OpError("série introuvable")
    if body.scope == "series":
        return {"cancelled": cancel_series(ctx.session, series, ctx.now)}
    before = sum(
        1
        for _ in ctx.session.scalars(
            select(ActivityRow.id).where(
                ActivityRow.series_id == series.id, ActivityRow.status == "cancelled"
            )
        )
    )
    end_series_before(ctx.session, series, row.occurrence_key or "", ctx.now)
    after = sum(
        1
        for _ in ctx.session.scalars(
            select(ActivityRow.id).where(
                ActivityRow.series_id == series.id, ActivityRow.status == "cancelled"
            )
        )
    )
    return {"cancelled": after - before}


class LockIn(Strict):
    target_id: str = Field(
        description="activity id or study block id (block:<id> or activity:<id>)"
    )
    locked: bool


@operation(
    "set_lock",
    "Lock (protect from automatic moves) or unlock a flexible activity or a study block. "
    "Only on the user's explicit request: changing a time never locks.",
    LockIn,
    mutates=True,
    replan=True,
    label="verrouillage de",
)
def set_lock(ctx: OpContext, body: LockIn) -> dict[str, Any]:
    target = body.target_id
    block = None if target.startswith("activity:") else _study_session(ctx, target)
    if target.startswith("block:") or block is not None:
        if block is None:
            raise OpError("séance introuvable")
        if block.state != "planned" or block.end_at <= ctx.now:
            raise OpError(f"séance {block.state} ou passée : rien à verrouiller")
        block.locked = body.locked  # protected in place; unlocked, the next plan may move it
        return {"block_id": str(block.id), "locked": body.locked}
    row = _activity(ctx, target)
    if row.scheduling == "fixed":
        raise OpError("activité fixe : elle ne bouge jamais, rien à verrouiller")
    if body.locked and row.start_at is None:
        raise OpError("activité pas encore placée : rien à verrouiller")
    row.locked = body.locked
    row.user_modified = True
    return {"activity": activity_out(row)}


def _study_session(ctx: OpContext, target: str) -> PlanItemRow | None:
    """The study session ``block:<id>`` (or its bare id), locked for the update."""
    row = ctx.session.get(PlanItemRow, _uuid(target, "block"), with_for_update=True)
    return row if row is not None and row.kind == "study" else None


class ReportIn(Strict):
    activity_id: str
    outcome: Literal["done", "partial", "missed"]
    actual_minutes: int | None = Field(default=None, ge=1, le=24 * 60)


@operation(
    "report_activity",
    "Record that an activity (training, event, task session) was done, partly done or missed. "
    "Never assumed from the clock: only what the user says.",
    ReportIn,
    mutates=True,
    replan=True,
    label="compte rendu de",
    direct=_always,
)
def report_activity(ctx: OpContext, body: ReportIn) -> dict[str, Any]:
    row = _activity(ctx, body.activity_id)
    if row.status not in ("active", "to_confirm"):
        raise OpError(f"activité déjà {row.status} : pour corriger du travail, utilisez log_work")
    if row.start_at is None or row.start_at > ctx.now:
        raise OpError("activité pas encore commencée : rien à déclarer")
    if row.task_id is not None and body.outcome == "partial" and body.actual_minutes is None:
        raise OpError("travail partiel : combien de minutes ? (jamais deviné)")
    row.status = body.outcome
    if row.task_id is not None and body.outcome != "missed":
        task = ctx.session.get(StudyTaskRow, row.task_id)
        minutes = body.actual_minutes or row.duration_minutes
        if task is not None and minutes:
            record_work(
                ctx.session, task, minutes, now=ctx.now, tz=ctx.tz, key=f"activity:{row.id}"
            )
    return {"activity": activity_out(row)}


class ConfirmIn(Strict):
    activity_id: str
    duration_minutes: int = Field(gt=0, le=24 * 60)
    start: datetime | None = Field(default=None, description="Race start (required for a race)")


@operation(
    "confirm_activity",
    "Give the duration (and race start) a coach plan did not state.",
    ConfirmIn,
    mutates=True,
    replan=True,
    label="confirmation de",
)
def confirm_activity(ctx: OpContext, body: ConfirmIn) -> dict[str, Any]:
    row = ctx.session.get(ActivityRow, _uuid(body.activity_id, "activity"), with_for_update=True)
    if row is None:
        raise OpError("activité introuvable")
    if row.status != "to_confirm":
        raise OpError(f"activité déjà {row.status}")
    duration = timedelta(minutes=body.duration_minutes)
    if row.kind == "race":
        if body.start is None:
            raise OpError("une course a besoin de son heure de départ")
        start = _local(body.start, ctx.tz)
        if not row.earliest_start_at <= start < row.latest_end_at:
            raise OpError("le départ doit être le jour de la course")
        row.earliest_start_at, row.latest_end_at = start, start + duration
    elif row.latest_end_at - row.earliest_start_at < duration:
        raise OpError("plus long que sa fenêtre")
    row.duration_minutes = body.duration_minutes
    row.status = "active"
    row.user_modified = True
    return {"activity": activity_out(row)}


# --- tasks ---


class TaskIn(Strict):
    title: str = Field(
        default="Étude",
        min_length=1,
        max_length=200,
        description="Study subject or task title (omitted: study without subject)",
    )
    kind: Literal["study", "personal"] = "study"
    estimated_minutes: int | None = Field(
        default=None, gt=0, le=100_000, description="Unknown: omit"
    )
    target_date: date | None = None
    hard_deadline: bool = Field(default=False, description="True only if explicitly strict")
    priority: int = Field(
        default=2,
        ge=1,
        le=3,
        description="1 low, 2 normal, 3 high: matters only when time runs out",
    )
    splittable: bool = Field(
        description="Can the work be done in several sessions? Decide from the task's nature "
        "and the user's words (a study volume: yes; one appointment-like errand: no), never "
        "from its place; ask the user when unclear"
    )
    place_id: str | None = None
    notes: str = Field(default="", max_length=5000)
    per: Literal["day", "week", "month"] | None = Field(
        default=None,
        description="Recurring goal: estimated_minutes per day, week or month, renewed every "
        "period and spread over it (e.g. 8 h per week); no target_date",
    )


@operation(
    "create_task",
    "Create a task, a study volume (e.g. 15 h of physics before Friday) or a recurring goal "
    "(per, e.g. 8 h per week). Deadlines are soft "
    "unless the user explicitly says strict; no work is planned after either without the "
    "user's approval. Without an estimated duration the task is kept but not planned. A "
    "non-splittable task is one session; a splittable task with a place gets several "
    "sessions, each with its journeys.",
    TaskIn,
    mutates=True,
    replan=True,
    label="ajout de la tâche",
    direct=_always,
)
def create_task(ctx: OpContext, body: TaskIn) -> dict[str, Any]:
    _place_exists(ctx, body.place_id)
    if body.target_date is not None and body.target_date < ctx.now.astimezone(ctx.tz).date():
        raise OpError("échéance déjà passée")
    if body.per is not None and body.target_date is not None:
        raise OpError("un objectif récurrent vise la fin de chaque période : pas d'échéance")
    row = StudyTaskRow(
        subject=body.title,
        kind=body.kind,
        effort_minutes=body.estimated_minutes,
        target_date=body.target_date,
        target_kind=TargetKind.HARD if body.hard_deadline else TargetKind.SOFT,
        priority=body.priority,
        splittable=body.splittable,
        place_id=body.place_id,
        notes=body.notes,
        period=body.per,
    )
    ctx.session.add(row)
    ctx.session.flush()
    renew_period(ctx.session, row, ctx.now, ctx.tz)
    sync_task_session(ctx.session, row, ctx.now, ctx.tz)
    return {"task": task_out(row)}


class TaskUpdateIn(Strict):
    task_id: str
    title: str | None = Field(default=None, max_length=200)
    estimated_minutes: int | None = Field(default=None, gt=0, le=100_000)
    target_date: date | None = None
    clear_target_date: bool = False
    hard_deadline: bool | None = None
    priority: int | None = Field(default=None, ge=1, le=3)
    splittable: bool | None = None
    place_id: str | None = None
    notes: str | None = Field(default=None, max_length=5000)
    completed: bool | None = Field(
        default=None,
        description="True = the user says the task is fully done (or abandoned): every "
        "remaining session is removed, locked ones included; history is kept",
    )


def _task(ctx: OpContext, task_id: str) -> StudyTaskRow:
    row = ctx.session.get(StudyTaskRow, _uuid(task_id, "task"), with_for_update=True)
    if row is None:
        raise OpError("tâche introuvable")
    return row


@operation(
    "update_task",
    "Change a task: estimate, target date (soft/strict), priority, splitting, place, notes, or "
    "declare it completed. Use log_work for progress.",
    TaskUpdateIn,
    mutates=True,
    replan=True,
    label="modification de la tâche",
)
def update_task(ctx: OpContext, body: TaskUpdateIn) -> dict[str, Any]:
    row = _task(ctx, body.task_id)
    if body.title is not None:
        row.subject = body.title
    if body.estimated_minutes is not None:
        row.effort_minutes = body.estimated_minutes
    if body.clear_target_date:
        row.target_date = None
    elif body.target_date is not None:
        row.target_date = body.target_date
    if body.hard_deadline is not None:
        row.target_kind = TargetKind.HARD if body.hard_deadline else TargetKind.SOFT
    for name in ("priority", "splittable", "notes"):
        value = getattr(body, name)
        if value is not None:
            setattr(row, name, value)
    if body.place_id is not None:
        _place_exists(ctx, body.place_id or None)
        row.place_id = body.place_id or None
    if body.completed:
        cancelled = close_task(ctx.session, row, ctx.now, ctx.tz)
        return {"task": task_out(row), "cancelled_sessions": cancelled}
    if body.completed is False:
        row.archived = False
    sync_task_session(ctx.session, row, ctx.now, ctx.tz)
    return {"task": task_out(row)}


class WorkIn(Strict):
    task_id: str | None = None
    block_id: str | None = Field(default=None, description="Study block done (all or part)")
    minutes: int | None = Field(
        default=None, ge=-100_000, le=24 * 60, description="Negative = correction"
    )
    note: str = Field(default="", max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=150)


@operation(
    "log_work",
    "Record work actually done: a study block (fully, or minutes of it) or minutes on a task. "
    "A negative value corrects an earlier report. Remaining work is recomputed from the log.",
    WorkIn,
    mutates=True,
    replan=True,
    label="travail enregistré sur",
    direct=_always,
)
def log_work(ctx: OpContext, body: WorkIn) -> dict[str, Any]:
    try:
        if body.block_id is not None:
            block = _study_session(ctx, body.block_id)
            if block is None:
                raise OpError("séance introuvable")
            if block.state in ("done", "partial"):
                raise OpError(f"séance déjà déclarée ({block.state})")
            worked = complete_block(ctx.session, block, ctx.now, ctx.tz, body.minutes)
            task = ctx.session.get(StudyTaskRow, block.task_id)
            return {"logged_minutes": worked, "task": None if task is None else task_out(task)}
        if body.task_id is None or not body.minutes:
            raise OpError("indiquez une tâche et une durée, ou une séance")
        task = _task(ctx, body.task_id)
        key = None if body.idempotency_key is None else f"user:{body.idempotency_key}"
        inserted = record_work(
            ctx.session, task, body.minutes, now=ctx.now, tz=ctx.tz, key=key, note=body.note
        )
    except DomainError as exc:
        raise OpError(str(exc)) from exc
    return {
        "logged_minutes": body.minutes if inserted else 0,
        "duplicate": not inserted,
        "task": task_out(task),
    }


# --- places, rules, location ---


class PlaceIn(Strict):
    place_id: str = Field(pattern=r"^[a-z0-9_]{1,50}$")
    name: str | None = Field(
        default=None, min_length=1, max_length=200, description="Required for a new place"
    )
    latitude: float | None = Field(
        default=None, ge=-90, le=90, description="Required for a new place; omitted = unchanged"
    )
    longitude: float | None = Field(
        default=None, ge=-180, le=180, description="Required for a new place; omitted = unchanged"
    )
    motis_stop_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description="Copy only the MOTIS stop ID from the geocoder result confirmed by the user",
    )
    aliases: list[str] | None = Field(
        default=None,
        max_length=50,
        description="Full alias list (list_places gives the current ones); omitted = keep "
        "them. A location listing several rooms resolves when each room is an alias: give each "
        "room separately",
    )
    access_place_id: str | None = Field(
        default=None,
        description="Known place where public transport is reached from here (e.g. a bus stop "
        "the user is driven to); '' removes it. Needs access_minutes. Omitted = unchanged",
    )
    access_minutes: int | None = Field(
        default=None,
        ge=1,
        le=240,
        description="Duration to reach the access place, as stated by the user (never guessed)",
    )

    @model_validator(mode="after")
    def _access_point(self) -> "PlaceIn":
        if self.access_place_id == self.place_id:
            raise ValueError("le point d'accès doit être un autre lieu")
        if self.access_place_id == "" and self.access_minutes is not None:
            raise ValueError("durée d'accès donnée sans point d'accès")
        if self.access_place_id and self.access_minutes is None:
            raise ValueError(
                "durée d'accès inconnue : demandez combien de minutes il faut pour rejoindre "
                "le point d'accès (jamais devinée)"
            )
        return self


@operation(
    "upsert_place",
    "Create or update a known place with coordinates the user gave or confirmed from "
    "find_address (never guessed) and aliases (e.g. iCal location texts). To name an existing "
    "place differently, add an alias: a second place at the same spot is refused.",
    PlaceIn,
    mutates=True,
    replan=True,
    label="enregistrement du lieu",
)
def upsert_place(ctx: OpContext, body: PlaceIn) -> dict[str, Any]:
    row = ctx.session.get(PlaceRow, body.place_id)
    if row is None:
        if body.name is None or body.latitude is None or body.longitude is None:
            raise OpError("nouveau lieu : nom et coordonnées nécessaires")
        _not_a_duplicate(ctx, body.latitude, body.longitude, body.motis_stop_id)
        row = PlaceRow(id=body.place_id)
    latitude = row.latitude if body.latitude is None else body.latitude
    longitude = row.longitude if body.longitude is None else body.longitude
    if "motis_stop_id" in body.model_fields_set:
        row.motis_stop_id = body.motis_stop_id
    elif (row.latitude, row.longitude) != (latitude, longitude):
        row.motis_stop_id = None
    row.name = body.name or row.name
    row.latitude, row.longitude = latitude, longitude
    if body.access_place_id is not None:  # "" removes it (then without minutes)
        if body.access_place_id and ctx.session.get(PlaceRow, body.access_place_id) is None:
            raise OpError(
                f"point d'accès inconnu : {body.access_place_id} (créez-le d'abord avec "
                "upsert_place, avec des coordonnées données par l'utilisateur)"
            )
        row.access_place_id = body.access_place_id or None
        row.access_minutes = body.access_minutes
    elif body.access_minutes is not None:
        if row.access_place_id is None:
            raise OpError("durée d'accès donnée sans point d'accès")
        row.access_minutes = body.access_minutes
    ctx.session.add(row)
    ctx.session.flush()
    if body.aliases is not None:
        _replace_aliases(ctx, body.place_id, body.aliases)
    return {"place_id": body.place_id}


def _replace_aliases(ctx: OpContext, place_id: str, aliases: list[str]) -> None:
    ctx.session.execute(delete(PlaceAliasRow).where(PlaceAliasRow.place_id == place_id))
    for alias in {" ".join(a.split()).casefold() for a in aliases if a.strip()}:
        existing = ctx.session.get(PlaceAliasRow, alias)
        if existing is not None and existing.place_id != place_id:
            raise OpError(f"alias « {alias} » déjà utilisé par {existing.place_id}")
        ctx.session.add(PlaceAliasRow(alias=alias, place_id=place_id))


def _not_a_duplicate(
    ctx: OpContext, latitude: float, longitude: float, stop_id: str | None
) -> None:
    """A new place must not be a known one under another identifier: the same coordinates or
    the same MOTIS stop. Nearness is no identity (an access stop by the residence is its own
    place) and two places may share a name. The existing place gets an alias instead."""
    spot = (round(latitude, 6), round(longitude, 6))
    same = [
        p
        for p in ctx.session.scalars(select(PlaceRow))
        if (round(p.latitude, 6), round(p.longitude, 6)) == spot
        or (stop_id is not None and p.motis_stop_id == stop_id)
    ]
    if same:
        raise OpError(
            f"lieu déjà connu : {same[0].id} ({same[0].name}) ; ajoutez plutôt un alias à ce lieu"
        )


class AddressIn(Strict):
    text: str = Field(
        min_length=3, max_length=200, description="Address or place exactly as the user said it"
    )
    near_place_id: str | None = Field(
        default=None, description="Known place to favour nearby matches (default: home)"
    )


@operation(
    "find_address",
    "Find a named place, explicit latitude/longitude pair, address or stop using saved places "
    "and the local MOTIS geocoder. Read the matches back and call upsert_place only "
    "with the one the user confirms; no match: ask for a more precise address (street, number, "
    "town). Never guess coordinates.",
    AddressIn,
    mutates=False,
)
def find_address(ctx: OpContext, body: AddressIn) -> dict[str, Any]:
    directory = place_directory(ctx.session)
    if places := directory.matches(body.text):
        return {
            "status": "ok",
            "ambiguous": len(places) > 1,
            "matches": [
                {
                    "place_id": p.id,
                    "label": p.name,
                    "kind": "SAVED_PLACE",
                    "latitude": p.coordinates.lat,
                    "longitude": p.coordinates.lon,
                }
                for p in places
            ],
        }
    pair = re.fullmatch(r"\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*", body.text)
    if pair is not None:
        try:
            coords = Coordinates(float(pair[1]), float(pair[2]))
        except ValueError as exc:
            raise OpError("coordonnées hors limites") from exc
        return {
            "status": "ok",
            "ambiguous": False,
            "matches": [
                {
                    "label": body.text,
                    "kind": "COORDINATES",
                    "latitude": coords.lat,
                    "longitude": coords.lon,
                }
            ],
        }
    near = directory.get(body.near_place_id) if body.near_place_id else None
    if body.near_place_id is not None and near is None:
        raise OpError("lieu de référence inconnu")
    geocode = getattr(ctx.routing, "geocode", None)
    if geocode is None:
        return {"status": "unavailable", "detail": "recherche d'adresse indisponible"}
    near = near or reference_residence(ctx.session, directory)
    try:
        matches = geocode(body.text, near=None if near is None else near.coordinates)
    except RoutingUnavailableError as exc:
        return {"status": "unavailable", "detail": f"recherche d'adresse indisponible : {exc}"}
    if not matches:
        return {
            "status": "not_found",
            "detail": "aucune correspondance : demandez une adresse plus précise",
        }
    return {
        "status": "ok",
        "ambiguous": len(matches) > 1,
        "matches": [
            {
                "label": m.label,
                "kind": m.kind,
                **({"motis_stop_id": stop_id} if (stop_id := m.coordinates.stop_id) else {}),
                "latitude": m.coordinates.lat,
                "longitude": m.coordinates.lon,
            }
            for m in matches
        ],
    }


class PlaceIdIn(Strict):
    place_id: str


@operation(
    "delete_place",
    "Delete a known place (and its aliases). Refused while something still uses it: the "
    "answer lists what to change first; nothing is removed silently.",
    PlaceIdIn,
    mutates=True,
    replan=True,
    label="suppression du lieu",
)
def delete_place(ctx: OpContext, body: PlaceIdIn) -> dict[str, Any]:
    row = ctx.session.get(PlaceRow, body.place_id)
    if row is None:
        raise OpError("lieu introuvable")
    uses = place_uses(ctx.session, body.place_id, ctx.now, ctx.tz)
    if uses:
        raise OpError("lieu encore utilisé (" + " ; ".join(uses) + ") : modifiez-les d'abord")
    # What remains is past dated data, never a use: it goes with its place.
    ctx.session.execute(delete(PlannedLocationRow).where(PlannedLocationRow.place_id == row.id))
    ctx.session.execute(delete(TemporaryAccessRow).where(_access_of(row.id)))
    ctx.session.delete(row)
    return {"deleted": body.place_id}


def _access_of(place_id: str) -> ColumnElement[bool]:
    """Temporary access points leaving from or reached at ``place_id``."""
    return or_(
        TemporaryAccessRow.place_id == place_id, TemporaryAccessRow.access_place_id == place_id
    )


def place_uses(session: Session, place_id: str, now: datetime, tz: ZoneInfo) -> list[str]:
    """What still refers to a place (deleting it would silently change or drop these)."""
    uses: list[str] = []
    if place_id in (get_setting(session, ALTERNATION_SETTING) or {}).get("residences", []):
        uses.append("résidence de l'alternance")
    uses += [
        f"point d'accès de {row.name}"
        for row in session.scalars(select(PlaceRow).where(PlaceRow.access_place_id == place_id))
    ]
    titles = list(
        session.scalars(
            select(ActivityRow.title).where(
                ActivityRow.place_id == place_id,
                ActivityRow.status.in_(("active", "to_confirm")),
                ActivityRow.latest_end_at > now,
            )
        )
    )
    if titles:
        uses.append("activités : " + ", ".join(titles[:5]))
    tasks = list(
        session.scalars(
            select(StudyTaskRow.subject).where(
                StudyTaskRow.place_id == place_id, StudyTaskRow.archived.is_(False)
            )
        )
    )
    if tasks:
        uses.append("tâches : " + ", ".join(tasks[:5]))
    planned = select(PlannedLocationRow.id).where(
        PlannedLocationRow.place_id == place_id, PlannedLocationRow.end_at > now
    )
    if session.scalar(planned.limit(1)) is not None:
        uses.append("lieux prévus")
    access = select(TemporaryAccessRow.id).where(
        _access_of(place_id), TemporaryAccessRow.end_at > now
    )
    if session.scalar(access.limit(1)) is not None:
        uses.append("accès temporaires")
    return uses


class ActivityHoursIn(Strict):
    start: str = Field(pattern=r"^\d{2}:\d{2}$")
    end: str = Field(pattern=r"^\d{2}:\d{2}$")


class TrainingPreferencesIn(Strict):
    free_days: bool | None = Field(default=None, description="Prefer days without classes")
    time_of_day: Literal["morning", "afternoon", "evening", "none"] | None = Field(
        default=None,
        description="Preferred time of day for trainings (default morning, then afternoon, "
        "evening last); evening = prefer evenings; none = no preference",
    )
    daylight: bool | None = Field(default=None, description="Avoid the dark outdoors (soft)")
    rest_days: int | None = Field(
        default=None,
        ge=0,
        le=7,
        description="Recovery days between two trainings, only when the user or coach states it",
    )


class SettingsChangeIn(Strict):
    tracker_entity_id: str | None = Field(
        default=None, pattern=r"^device_tracker\.[a-z0-9_]{1,200}$"
    )
    horizon_days: int | None = Field(default=None, ge=1, le=42)
    max_journey_minutes: int | None = Field(
        default=None,
        ge=30,
        le=600,
        description="Longest acceptable door-to-door journey; longer itineraries are rejected "
        "as unrealistic (default 180)",
    )
    buffer_minutes: int | None = Field(default=None, ge=0, le=120)
    class_tolerance_minutes: int | None = Field(
        default=None,
        ge=0,
        le=30,
        description="Classes only: the user accepts arriving this many minutes after the start "
        "and leaving this many minutes before the end (default 10)",
    )
    departure_reminder_minutes: list[Annotated[int, Field(ge=0, le=240)]] | None = Field(
        default=None, max_length=5, description="Minutes before the advised leave time"
    )
    study_preferences: dict[str, int] | None = Field(
        default=None,
        description="preferred_block_minutes (90), min_block_minutes (30), max_block_minutes "
        "(90), break_minutes (15), min_gap_same_subject_minutes (60, subject alternation); "
        "all soft except the min/max block length",
    )
    activity_hours: ActivityHoursIn | None = Field(
        default=None,
        description="Preferred hours of flexible activities (soft; default 06:00-22:00)",
    )
    training_preferences: TrainingPreferencesIn | None = Field(
        default=None,
        description="Soft preferences of training sessions only; omitted keys are unchanged",
    )
    transport_preferences: dict[str, TransportPreference | None] | None = Field(
        default=None,
        description="Named transport preferences: add or replace by name; null removes a name",
    )
    period_start: datetime | None = Field(
        default=None,
        description="With period_end: training, transport and activity hours "
        "hold ONLY for this period, then expire (the permanent ones are unchanged). Omit both "
        "for a permanent change; ask when the intended duration is unclear",
    )
    period_end: datetime | None = None


TEMPORARY_KEYS = ("training_preferences", "activity_hours", "transport_preferences")


@operation(
    "update_settings",
    "Preferences, permanent or for a period (period_start/period_end: training, transport "
    "preferences and activity hours): phone tracker, planning horizon, safety margin before "
    "appointments, tolerance to arrive late / leave early at classes, departure reminders "
    "(minutes before leaving, several allowed), study "
    "preferences (90-minute blocks...), preferred hours of flexible activities, "
    "training preferences (days without classes, time of day, avoid the dark), "
    "transport preferences by name (line, mode, stop, boarding time, transfers).",
    SettingsChangeIn,
    mutates=True,
    replan=True,
    label="modification des réglages",
)
def update_settings(ctx: OpContext, body: SettingsChangeIn) -> dict[str, Any]:
    values = body.model_dump(exclude_none=True)
    period = values.pop("period_start", None), values.pop("period_end", None)
    if body.transport_preferences is not None:
        values["transport_preferences"] = {
            name: None if value is None else value.model_dump(mode="json", exclude_none=True)
            for name, value in body.transport_preferences.items()
        }
    if (period[0] is None) != (period[1] is None):
        raise OpError("période : donnez le début et la fin, ou aucun des deux (permanent)")
    if "departure_reminder_minutes" in values:
        values["reminder_minutes"] = values.pop("departure_reminder_minutes")
    if "activity_hours" in values:
        hours = values["activity_hours"]
        try:
            opens, closes = time.fromisoformat(hours["start"]), time.fromisoformat(hours["end"])
        except ValueError as exc:
            raise OpError(f"heures d'activité invalides : {exc}") from exc
        if closes <= opens:
            raise OpError("heures d'activité : la fin doit suivre le début")
    if period[0] is not None and period[1] is not None:
        start, end = _local(period[0], ctx.tz), _local(period[1], ctx.tz)
        if end <= start or end <= ctx.now or end - start > timedelta(days=90):
            raise OpError("période invalide (future, au plus 90 jours)")
        if not values or set(values) - set(TEMPORARY_KEYS):
            raise OpError("préférences temporaires autorisées : " + ", ".join(TEMPORARY_KEYS))
        items = temporary_preferences(ctx.session, ctx.now)
        for key, value in values.items():
            items.append(
                {"key": key, "value": value, "start": start.isoformat(), "end": end.isoformat()}
            )
        set_setting(ctx.session, TEMPORARY_SETTING, items)
        return {"temporary": sorted(values), "start": start.isoformat(), "end": end.isoformat()}
    if "training_preferences" in values:
        current = get_setting(ctx.session, "training_preferences", {}) or {}
        values["training_preferences"] = {**current, **values["training_preferences"]}
    if "study_preferences" in values:
        current = get_setting(ctx.session, "study_preferences", {}) or {}
        merged = {**current, **values["study_preferences"]}
        unknown = set(merged) - STUDY_PREFERENCE_KEYS
        if unknown:
            raise OpError(f"préférences d'étude inconnues : {', '.join(sorted(unknown))}")
        try:
            Preferences(**merged)
        except (TypeError, ValueError) as exc:
            raise OpError(f"préférences d'étude invalides : {exc}") from exc
        values["study_preferences"] = merged
    if "transport_preferences" in values:
        merged_transport = {
            **get_setting(ctx.session, "transport_preferences"),
            **values["transport_preferences"],
        }
        values["transport_preferences"] = {
            name: value for name, value in merged_transport.items() if value is not None
        }
    for key, value in values.items():
        set_setting(ctx.session, key, value)
    return {"updated": sorted(values)}


class WindowIn(Strict):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    start: str = Field(pattern=r"^\d{2}:\d{2}$")
    end: str = Field(pattern=r"^(\d{2}:\d{2}|24:00)$")


class WeeklyIn(Strict):
    windows: list[WindowIn] = Field(max_length=200)


@operation(
    "set_weekly_availability",
    "Replace the permanent weekly study availability (times only: the user studies wherever "
    "they are). Optional: without windows, study fits in the activity hours around the "
    "commitments. Read get_rules first and resend the full list.",
    WeeklyIn,
    mutates=True,
    replan=True,
    label="remplacement des disponibilités hebdomadaires",
)
def set_weekly_availability(ctx: OpContext, body: WeeklyIn) -> dict[str, Any]:
    rows = []
    for window in body.windows:
        start, end = _minute(window.start), _minute(window.end)
        if end <= start:
            raise OpError("fin avant début")
        rows.append(AvailabilityRow(weekday=window.weekday, start_minute=start, end_minute=end))
    ctx.session.execute(delete(AvailabilityRow))
    ctx.session.add_all(rows)
    return {"windows": len(rows)}


class CategoryWindowIn(Strict):
    weekday: int = Field(ge=0, le=6, description="0 = Monday")
    start: str = Field(pattern=r"^\d{2}:\d{2}$")
    end: str = Field(pattern=r"^(\d{2}:\d{2}|24:00)$")


class CategoryWindowsIn(Strict):
    kind: Literal["training", "personal", "task"] = Field(
        description="Category of flexible activities (task = located task session)"
    )
    windows: list[CategoryWindowIn] = Field(
        max_length=100, description="Full list; empty = remove the restriction"
    )


def _category_windows(session: Session) -> dict[str, list[dict[str, Any]]]:
    rows = session.scalars(
        select(CategoryWindowRow).order_by(
            CategoryWindowRow.kind, CategoryWindowRow.weekday, CategoryWindowRow.start_minute
        )
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        out.setdefault(row.kind, []).append(
            {
                "weekday": row.weekday,
                "start": _minutes_text(row.start_minute),
                "end": _minutes_text(row.end_minute),
            }
        )
    return out


@operation(
    "set_category_windows",
    "Replace the weekly windows in which flexible activities of one category may be placed "
    "(e.g. trainings only 07:00-09:00 on weekdays). Hard rule: a session that does not fit "
    "stays unplaced and is reported. Empty list = no restriction. Read get_rules first.",
    CategoryWindowsIn,
    mutates=True,
    replan=True,
    label="remplacement des créneaux de la catégorie",
)
def set_category_windows(ctx: OpContext, body: CategoryWindowsIn) -> dict[str, Any]:
    rows = []
    for window in body.windows:
        start, end = _minute(window.start), _minute(window.end)
        if end <= start:
            raise OpError("fin avant début")
        rows.append(
            CategoryWindowRow(
                kind=body.kind, weekday=window.weekday, start_minute=start, end_minute=end
            )
        )
    for old in ctx.session.scalars(
        select(CategoryWindowRow).where(CategoryWindowRow.kind == body.kind)
    ):
        ctx.session.delete(old)
    ctx.session.flush()
    ctx.session.add_all(rows)
    return {"kind": body.kind, "windows": len(rows)}


def _minute(text: str) -> int:
    hours, minutes = text.split(":")
    value = int(hours) * 60 + int(minutes)
    if not 0 <= value <= 1440:
        raise OpError(f"heure invalide : {text}")
    return value


class ExceptionIn(Strict):
    day: date
    last_day: date | None = Field(
        default=None, description="Same hours every day from day to last_day (at most 31 days)"
    )
    start: str = Field(default="00:00", pattern=r"^\d{2}:\d{2}$")
    end: str = Field(default="24:00", pattern=r"^(\d{2}:\d{2}|24:00)$")
    available: bool = Field(description="True = extra free time; False = unavailable")
    applies_to: Literal["all", "study", "training", "personal", "task"] = Field(
        default="all",
        description="all = general unavailability (every flexible activity); otherwise only "
        "that category",
    )
    reason: str = Field(default="", max_length=300)


@operation(
    "add_availability_exception",
    "Dated exception, for every flexible activity or one category: unavailable time, or "
    "extra time (study, or a category that has windows). One day or a range of days. Does not "
    "override fixed commitments.",
    ExceptionIn,
    mutates=True,
    replan=True,
    label="ajout d'une exception de disponibilité",
)
def add_availability_exception(ctx: OpContext, body: ExceptionIn) -> dict[str, Any]:
    start, end = _minute(body.start), _minute(body.end)
    if end <= start:
        raise OpError("fin avant début")
    last = body.last_day or body.day
    if last < body.day or (last - body.day).days > 31:
        raise OpError("plage de jours invalide (au plus 31 jours)")
    rows = [
        AvailabilityExceptionRow(
            day=body.day + timedelta(days=offset),
            start_minute=start,
            end_minute=end,
            available=body.available,
            kind=None if body.applies_to == "all" else body.applies_to,
            reason=body.reason,
        )
        for offset in range((last - body.day).days + 1)
    ]
    ctx.session.add_all(rows)
    ctx.session.flush()
    return {"exception_ids": [str(r.id) for r in rows]}


class IdIn(Strict):
    id: str


@operation(
    "delete_availability_exception",
    "Remove a dated availability exception.",
    IdIn,
    mutates=True,
    replan=True,
    label="retrait d'une exception de disponibilité",
)
def delete_availability_exception(ctx: OpContext, body: IdIn) -> dict[str, Any]:
    row = ctx.session.get(AvailabilityExceptionRow, _uuid(body.id, "exception"))
    if row is None:
        raise OpError("exception introuvable")
    ctx.session.delete(row)
    return {"deleted": body.id}


class ClassAttendanceIn(Strict):
    event_id: str = Field(description="event:<id> of the class occurrence (get_schedule)")
    attendance: Literal["full", "partial", "absent"]
    arrive_at: datetime | None = Field(
        default=None, description="partial: when the user arrives (local time; omit = start)"
    )
    leave_at: datetime | None = Field(
        default=None, description="partial: when the user leaves (local time; omit = end)"
    )


@operation(
    "set_class_attendance",
    "One university class occurrence: 'absent' (the user does not go: no journey, time "
    "free), 'partial' (arrives later and/or leaves earlier at the stated times, e.g. to catch "
    "a train) or 'full' (back to normal). The class itself is never changed.",
    ClassAttendanceIn,
    mutates=True,
    replan=True,
    label="présence au cours",
)
def set_class_attendance(ctx: OpContext, body: ClassAttendanceIn) -> dict[str, Any]:
    event = ctx.session.get(FixedEventRow, _uuid(body.event_id, "event"))
    if event is None or event.deleted_at is not None:
        raise OpError("cours introuvable")
    row: ClassAttendanceRow | None = None
    if body.attendance == "absent":
        row = ClassAttendanceRow(event_id=event.id, absent=True)
    elif body.attendance == "partial":
        if body.arrive_at is None and body.leave_at is None:
            raise OpError("présence partielle : donne arrive_at ou leave_at")
        arrive = event.start_at if body.arrive_at is None else _local(body.arrive_at, ctx.tz)
        leave = event.end_at if body.leave_at is None else _local(body.leave_at, ctx.tz)
        if not event.start_at <= arrive < leave <= event.end_at:
            raise OpError(
                "présence partielle : les heures doivent être dans le cours, arrivée avant départ"
            )
        row = ClassAttendanceRow(event_id=event.id, absent=False, arrive_at=arrive, leave_at=leave)
    over = select(FixedEventRow.id).where(FixedEventRow.end_at <= ctx.now)
    ctx.session.execute(  # this class's previous statement, and those of classes already over
        delete(ClassAttendanceRow).where(
            or_(ClassAttendanceRow.event_id == event.id, ClassAttendanceRow.event_id.in_(over))
        )
    )
    if row is not None:
        ctx.session.add(row)
    return {
        "class": event.summary,
        "start": event.start_at.isoformat(),
        "attendance": "full" if row is None else attendance_out(row, ctx.tz),
    }


class LocationIntentIn(Strict):
    place_id: str
    start: datetime
    end: datetime


@operation(
    "set_planned_location",
    "Where the user WILL be (base for the days covered, e.g. 'tomorrow I sleep at dad's'). "
    "Temporary exception to the residence alternation: it never shifts the recurrence. Used "
    "to infer future travel origins; never changes the real GPS position.",
    LocationIntentIn,
    mutates=True,
    replan=True,
    label="lieu prévu",
)
def set_planned_location(ctx: OpContext, body: LocationIntentIn) -> dict[str, Any]:
    _place_exists(ctx, body.place_id)
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    if end <= start or end - start > timedelta(days=60):
        raise OpError("période invalide (au plus 60 jours)")
    _cut_period(ctx, PlannedLocationRow, start, end)
    ctx.session.add(PlannedLocationRow(place_id=body.place_id, start_at=start, end_at=end))
    return {"planned_locations": _planned_locations(ctx)}


def _cut_period[Row: (PlannedLocationRow, TemporaryAccessRow)](
    ctx: OpContext,
    model: type[Row],
    start: datetime,
    end: datetime,
    *where: ColumnElement[bool],
) -> None:
    """Dated temporary instructions (``where``) with ``[start, end)`` cut out: the parts of an
    overlapping one outside that period are kept (past ones are dropped). Shared by planned
    locations and temporary access points."""
    ctx.session.execute(delete(model).where(*where, model.end_at <= ctx.now))
    overlapping = select(model).where(*where, model.start_at < end, model.end_at > start)
    for row in ctx.session.scalars(overlapping):
        before, after = utc(row.start_at) < utc(start), utc(end) < utc(row.end_at)
        if before and after:  # the part after the period becomes a row of its own
            kept = {c.key: getattr(row, c.key) for c in inspect(model).column_attrs}
            ctx.session.add(model(**{**kept, "id": uuid.uuid4(), "start_at": end}))
        if before:
            row.end_at = start
        elif after:
            row.start_at = end
        else:
            ctx.session.delete(row)


def _planned_locations(ctx: OpContext) -> list[dict[str, Any]]:
    """Planned locations as stated: place, local start and end, by start."""
    return [
        {
            "place_id": row.place_id,
            "start": row.start_at.astimezone(ctx.tz).isoformat(),
            "end": row.end_at.astimezone(ctx.tz).isoformat(),
        }
        for row in ctx.session.scalars(
            select(PlannedLocationRow).order_by(PlannedLocationRow.start_at)
        )
    ]


class ClearLocationIn(Strict):
    start: datetime
    end: datetime


@operation(
    "clear_planned_location",
    "Remove planned locations within a period (parts outside it are kept).",
    ClearLocationIn,
    mutates=True,
    replan=True,
    label="retrait du lieu prévu",
)
def clear_planned_location(ctx: OpContext, body: ClearLocationIn) -> dict[str, Any]:
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    _cut_period(ctx, PlannedLocationRow, start, end)
    return {"planned_locations": _planned_locations(ctx)}


class TemporaryAccessIn(Strict):
    place_id: str = Field(description="Place left from / reached (e.g. a residence)")
    access_place_id: str = Field(description="Known place where transport is reached instead")
    access_minutes: int = Field(ge=1, le=240, description="As stated by the user, never guessed")
    start: datetime
    end: datetime


def _access_periods(ctx: OpContext) -> list[dict[str, Any]]:
    """Temporary access points as stated, local start and end, by start then place."""
    return [
        {
            "place_id": a.place_id,
            "access_place_id": a.access_place_id,
            "access_minutes": a.access_minutes,
            "start": a.start_at.astimezone(ctx.tz).isoformat(),
            "end": a.end_at.astimezone(ctx.tz).isoformat(),
        }
        for a in temporary_accesses(ctx.session)
    ]


@operation(
    "set_temporary_access",
    "Temporary transport access point of a place for a period (e.g. 'this week I am dropped "
    "at the station, 15 minutes'): planned and immediate journeys of that period use it; the "
    "place's permanent default access point is unchanged. For one search only, use "
    "search_journey's access fields instead.",
    TemporaryAccessIn,
    mutates=True,
    replan=True,
    label="accès temporaire",
)
def set_temporary_access(ctx: OpContext, body: TemporaryAccessIn) -> dict[str, Any]:
    _place_exists(ctx, body.place_id)
    _place_exists(ctx, body.access_place_id)
    if body.place_id == body.access_place_id:
        raise OpError("le point d'accès doit être un autre lieu")
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    if end <= start or end - start > timedelta(days=60):
        raise OpError("période invalide (au plus 60 jours)")
    _cut_period(ctx, TemporaryAccessRow, start, end, TemporaryAccessRow.place_id == body.place_id)
    ctx.session.add(
        TemporaryAccessRow(
            place_id=body.place_id,
            access_place_id=body.access_place_id,
            access_minutes=body.access_minutes,
            start_at=start,
            end_at=end,
        )
    )
    return {"temporary_access": _access_periods(ctx)}


class ClearTemporaryAccessIn(Strict):
    place_id: str
    start: datetime
    end: datetime


@operation(
    "clear_temporary_access",
    "Remove a place's temporary access points within a period (back to its default).",
    ClearTemporaryAccessIn,
    mutates=True,
    replan=True,
    label="retrait de l'accès temporaire",
)
def clear_temporary_access(ctx: OpContext, body: ClearTemporaryAccessIn) -> dict[str, Any]:
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    _cut_period(ctx, TemporaryAccessRow, start, end, TemporaryAccessRow.place_id == body.place_id)
    return {"temporary_access": _access_periods(ctx)}


class ResidenceAlternationIn(Strict):
    residences: list[str] = Field(
        min_length=1,
        max_length=4,
        description="Place ids in rotation order; the first one is the residence in force from "
        "the stated change on",
    )
    from_date: date = Field(
        description="Local date of ONE change the user stated (e.g. 'this Friday evening I go "
        "to dad's' -> that Friday, residences=[dad, mum])"
    )
    switch_at: str | None = Field(
        default=None,
        pattern=r"^\d{2}:\d{2}$",
        description="Omit (default): the change happens after the last class of the change day; "
        "a change day without classes is asked. Only an explicit time the user gives for EVERY "
        "change",
    )
    period_days: int = Field(default=7, ge=1, le=28, description="7 = one week each")


def _alternation_out(ctx: OpContext, periods: int) -> dict[str, Any]:
    directory = place_directory(ctx.session)
    alternation = residence_alternation(ctx.session, directory, ctx.tz, ctx.now)
    if alternation is None:
        return {"residence_alternation": None}
    stays = declared_stays(ctx.session, directory, ctx.tz)
    today = ctx.now.astimezone(ctx.tz).date()
    first = (today - alternation.first_day).days // alternation.period_days
    upcoming = []
    for index in range(first, first + periods):
        place = alternation.residences[index % len(alternation.residences)]
        start, end = alternation.switch_moment(index), alternation.switch_moment(index + 1)
        low = start or datetime.combine(alternation.change_day(index), time(0), tzinfo=ctx.tz)
        high = end or datetime.combine(
            alternation.change_day(index + 1) + timedelta(days=1), time(0), tzinfo=ctx.tz
        )
        exceptions = [
            {"place_id": x.place.id, "start": x.start.isoformat(), "end": x.end.isoformat()}
            for x in stays
            if x.start < high and low < x.end
        ]
        upcoming.append(
            {
                "start": None if start is None else max(start, ctx.now).isoformat(),
                "start_day": alternation.change_day(index).isoformat(),
                "end": None if end is None else end.isoformat(),
                "end_day": alternation.change_day(index + 1).isoformat(),
                "place_id": place.id,
                "place_name": place.name,
                "exceptions": exceptions,
            }
        )
        # start/end None: change time unknown (no class that day): to ask the user.
    return {
        "residence_alternation": get_setting(ctx.session, ALTERNATION_SETTING),
        "periods": upcoming,
    }


@operation(
    "set_residence_alternation",
    "Recurring residence schedule from ONE dated statement: residences rotate every period_days "
    "(e.g. weekly on Friday: the user leaves from the current residence, attends university "
    "and goes to the next one after the last class). Replaces the current schedule (permanent "
    "change). One-off changes are planned locations (set_planned_location) and never shift "
    "this recurrence.",
    ResidenceAlternationIn,
    mutates=True,
    replan=True,
    label="alternance de résidence",
)
def set_residence_alternation(ctx: OpContext, body: ResidenceAlternationIn) -> dict[str, Any]:
    if len(set(body.residences)) != len(body.residences):
        raise OpError("une résidence est citée deux fois")
    for place_id in body.residences:
        _place_exists(ctx, place_id)
    if body.switch_at is not None:
        try:
            time.fromisoformat(body.switch_at)
        except ValueError as exc:
            raise OpError(f"heure de changement invalide : {body.switch_at}") from exc
    set_setting(
        ctx.session,
        ALTERNATION_SETTING,
        {
            "residences": body.residences,
            "first_day": body.from_date.isoformat(),
            "switch_at": body.switch_at,
            "period_days": body.period_days,
        },
    )
    return _alternation_out(ctx, 4)


class ResidenceSwitchIn(Strict):
    day: date = Field(description="A change day (get_residence_schedule)")
    at: str | None = Field(
        default=None,
        pattern=r"^\d{2}:\d{2}$",
        description="Local time of the change that day; omit to remove a stated time",
    )


@operation(
    "set_residence_switch",
    "Time of the residence change on ONE change day, as the user states it (typically a "
    "change day without classes, which Tempo asks about).",
    ResidenceSwitchIn,
    mutates=True,
    replan=True,
    label="heure de changement de résidence",
)
def set_residence_switch(ctx: OpContext, body: ResidenceSwitchIn) -> dict[str, Any]:
    alternation = residence_alternation(ctx.session, place_directory(ctx.session), ctx.tz, ctx.now)
    if alternation is None:
        raise OpError("aucune alternance de résidences : rien à régler")
    if (body.day - alternation.first_day).days % alternation.period_days:
        raise OpError("ce jour n'est pas un jour de changement de résidence")
    switches = dict(get_setting(ctx.session, SWITCHES_SETTING, {}) or {})
    if body.at is None:
        switches.pop(body.day.isoformat(), None)
    else:
        try:
            time.fromisoformat(body.at)
        except ValueError as exc:
            raise OpError(f"heure invalide : {body.at}") from exc
        switches[body.day.isoformat()] = body.at
    today = ctx.now.astimezone(ctx.tz).date()
    switches = {d: t for d, t in switches.items() if date.fromisoformat(d) >= today}
    set_setting(ctx.session, SWITCHES_SETTING, switches)
    return {"residence_change_times": switches}


@operation(
    "clear_residence_alternation",
    "Remove the recurring residence schedule (planned locations are kept).",
    NoInput,
    mutates=True,
    replan=True,
    label="retrait de l'alternance de résidence",
)
def clear_residence_alternation(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    set_setting(ctx.session, ALTERNATION_SETTING, None)
    return {"residence_alternation": None}


class ResidenceScheduleIn(Strict):
    periods: int = Field(default=4, ge=1, le=12)


@operation(
    "get_residence_schedule",
    "The residence alternation and its next periods (residence, start, end), with the planned "
    "locations (temporary exceptions) overlapping each period.",
    ResidenceScheduleIn,
    mutates=False,
)
def get_residence_schedule(ctx: OpContext, body: ResidenceScheduleIn) -> dict[str, Any]:
    return _alternation_out(ctx, body.periods)


# --- reminders, proposals, notifications ---


class ReminderIn(Strict):
    message: str = Field(min_length=1, max_length=300)
    at: datetime | None = Field(default=None, description="Absolute time")
    target_id: str | None = Field(default=None, description="activity:<id> or event:<id> (class)")
    offset_minutes: int = Field(
        default=0, ge=0, le=7 * 24 * 60, description="Before the target start"
    )
    rrule: str | None = Field(default=None, description="Recurring absolute reminder (RRULE)")


@operation(
    "create_reminder",
    "Reminder at a time (optionally recurring) or N minutes before an activity / class; "
    "relative reminders follow the target when it moves. Departure reminders are settings.",
    ReminderIn,
    mutates=True,
    label="ajout du rappel",
    direct=_always,
)
def create_reminder(ctx: OpContext, body: ReminderIn) -> dict[str, Any]:
    from tempo.domain.ops import validate_rrule

    if (body.at is None) == (body.target_id is None):
        raise OpError("indiquez soit une heure, soit une activité cible")
    row = ReminderRow(message=body.message, offset_minutes=body.offset_minutes)
    if body.at is not None:
        row.target_type, row.remind_at = "time", _local(body.at, ctx.tz)
        if body.rrule:
            try:
                row.rrule = validate_rrule(body.rrule)
            except DomainError as exc:
                raise OpError(str(exc)) from exc
        elif row.remind_at <= ctx.now:
            raise OpError("heure déjà passée")
    else:
        assert body.target_id is not None  # noqa: S101 - checked above
        kind, _, raw = body.target_id.partition(":")
        if kind == "event":
            if ctx.session.get(FixedEventRow, _uuid(raw, "event")) is None:
                raise OpError("cours introuvable")
        elif kind == "activity":
            _activity(ctx, raw)
        else:
            raise OpError("cible : activity:<id> ou event:<id>")
        row.target_type, row.target_id = kind, raw
    ctx.session.add(row)
    ctx.session.flush()
    return {"reminder": reminder_out(row)}


@operation(
    "cancel_reminder", "Cancel a reminder.", IdIn, mutates=True, label="annulation du rappel"
)
def cancel_reminder(ctx: OpContext, body: IdIn) -> dict[str, Any]:
    row = ctx.session.get(ReminderRow, _uuid(body.id, "reminder"))
    if row is None:
        raise OpError("rappel introuvable")
    row.status = "cancelled"
    return {"reminder": reminder_out(row)}


class DecideIn(Strict):
    proposal_id: str
    approve: bool
    week_start: date | None = Field(
        default=None,
        description="Coach plan whose week the document left unclear: a day of that week as "
        "the user gives it (its Monday is used)",
    )


@operation(
    "decide_proposal",
    "Apply the user's explicit natural-language decision on ONE identified proposal. Never "
    "decide without an explicit answer. A proposal whose inputs changed becomes obsolete.",
    DecideIn,
    mutates=True,
    user_only=True,
    label="décision sur la proposition",
)
def decide_proposal(ctx: OpContext, body: DecideIn) -> dict[str, Any]:
    code = body.proposal_id
    if re.fullmatch(r"[0-9a-f]{8}", code):
        matches = list(
            ctx.session.scalars(
                select(ProposalRow.id).where(cast(ProposalRow.id, String).startswith(code)).limit(2)
            )
        )
        if len(matches) != 1:
            raise OpError("code de proposition introuvable ou ambigu")
        code = str(matches[0])
    if body.week_start is not None:
        pending = ctx.session.get(ProposalRow, _uuid(code, "proposal"))
        if pending is None or pending.kind != "coach_plan":
            raise OpError("week_start ne concerne qu'un plan d'entraînement en attente")
        monday = body.week_start - timedelta(days=body.week_start.weekday())
        pending.details = {**pending.details, "week_start": monday.isoformat()}
    applied: list[str] = []

    def apply(details: dict[str, Any]) -> None:
        batch = PreviewIn.model_validate(
            {
                "changes": details["plan_changes"],
                "keep_activities": details.get("keep_activities", []),
            }
        )
        if "kept_activities" in details and details["kept_activities"] != kept_activities(
            ctx, batch.keep_activities
        ):
            raise OpError("une activité à conserver a changé depuis l'aperçu")
        _run_plan_changes(ctx, batch, simulate=False)
        applied.extend(change.name for change in batch.changes)

    return {
        "proposal": decide(
            ctx.session,
            _uuid(code, "proposal"),
            body.approve,
            actor=ctx.actor,
            now=ctx.now,
            user_id=ctx.user_id,
            conversation_id=ctx.conversation_id,
            apply_plan_changes=apply if ctx.user_id is not None else None,
        ),
        "applied_operations": applied,
    }


class ExamIn(Strict):
    event_id: str = Field(description="event:<id> of one occurrence (get_schedule)")
    exam: bool = Field(description="As stated by the user: an examination or a regular class")


@operation(
    "set_exam",
    "Whether a university event (and every occurrence of its iCal series) is an examination "
    "(full arrival margin, no tolerance) or a regular class, as the user says.",
    ExamIn,
    mutates=True,
    replan=True,
    label="statut d'examen",
)
def set_exam(ctx: OpContext, body: ExamIn) -> dict[str, Any]:
    event = ctx.session.get(FixedEventRow, _uuid(body.event_id, "event"))
    if event is None:
        raise OpError("événement universitaire introuvable")
    answers = dict(get_setting(ctx.session, EXAM_SETTING, {}) or {})
    answers[event.uid] = body.exam
    set_setting(ctx.session, EXAM_SETTING, answers)
    return {"title": event.summary, "exam": body.exam}


def pending_question(session: Session) -> dict[str, Any] | None:
    """The most urgent unresolved question, with how many others wait (one at a time)."""
    rows = open_questions(session)
    if not rows:
        return None
    first = rows[0]
    return {
        "id": str(first.id),
        "question": first.message,
        "needed_by": _iso(first.due_at),
        "others": len(rows) - 1,
    }


@operation(
    "acknowledge_notification",
    "Mark a notification as read.",
    IdIn,
    mutates=True,
    label="notification lue",
    direct=_always,
)
def acknowledge_notification(ctx: OpContext, body: IdIn) -> dict[str, Any]:
    row = ctx.session.get(NotificationRow, _uuid(body.id, "notification"))
    if row is None:
        raise OpError("notification introuvable")
    row.acknowledged_at = row.acknowledged_at or ctx.now
    return {"acknowledged": body.id}


# --- planning and transport ---


class PlanIn(Strict):
    mode: Literal["local", "global"] = Field(
        default="local",
        description="global ONLY when the user explicitly asks to reorganise everything",
    )
    allow_today: bool = Field(
        default=False,
        description="True ONLY when the user explicitly asks to rearrange today: today's "
        "existing items may then move without a proposal (otherwise moves of today's items "
        "are proposed for approval)",
    )
    dry_run: bool = Field(
        default=False, description="Simulate: compute and report, publish nothing"
    )


@operation(
    "plan_now",
    "Re-plan now and return the REAL outcome: status, completeness, unplanned minutes, "
    "conflicts and what moved. Local mode keeps the existing plan as much as possible. "
    "dry_run simulates an alternative without publishing it.",
    PlanIn,
    mutates=True,
)
def plan_now(ctx: OpContext, body: PlanIn) -> dict[str, Any]:
    if ctx.routing is None:
        if body.dry_run:
            raise OpError("simulation impossible : routage indisponible dans l'API")
        request_replan(ctx.session, ctx.now)
        return {
            "status": "requested",
            "detail": "routage indisponible dans l'API : le worker replanifie sous une minute",
        }
    savepoint = ctx.session.begin_nested()
    try:
        version = replan(
            ctx.session,
            ctx.routing,
            ctx.now,
            ctx.tz,
            reason="assistant",
            mode=body.mode,
            allow_today=body.allow_today,
        )
        plan = dict(version.summary)
        result = {
            "published": version.state == "active" and not body.dry_run,
            "state": version.state,
            "solver_status": version.solver_status,
            "status": plan.get("status"),
            "diff": plan.get("diff"),
            "unplanned_minutes": plan.get("unplanned_minutes"),
            "deadline_misses": plan.get("deadline_misses"),
            "deadline_capacity": plan.get("deadline_capacity"),
            "study_effort": plan.get("study_effort"),
            "hard_deadline_misses": plan.get("hard_deadline_misses"),
            "unplaced_activities": plan.get("unplaced_activities"),
            "pending_approval": plan.get("pending_approval"),
            "questions": plan.get("questions"),
            "unconfirmed_journeys": plan.get("unconfirmed_journeys"),
            "issues": plan.get("issues"),
            "violations": plan.get("violations"),
            "conflicts": plan.get("conflicts"),
        }
        result["changes"], result["new_problems"] = describe_changes(
            ctx.session, plan.get("diff") or {}, ctx.tz
        )
    except PlanningNotConfiguredError as exc:
        savepoint.rollback()
        raise OpError(f"planification impossible : {exc}") from exc
    except RoutingUnavailableError as exc:
        savepoint.rollback()
        raise OpError(
            f"routage indisponible : {exc} (ce n'est pas une preuve d'impossibilité)"
        ) from exc
    if body.dry_run:
        savepoint.rollback()
    else:
        savepoint.commit()
    explain = explain_plan(ctx, NoInput())["active_plan"] if not body.dry_run else None
    if explain is not None:
        result["explanation"] = {
            k: explain.get(k) for k in ("unplanned_minutes", "unplaced_activities")
        }
    return result


class PreviewChange(Strict):
    # Audit additions to this allowlist: only transactional SQL and read-only routing.
    name: Literal[
        "create_event",
        "update_event",
        "cancel_event",
        "set_lock",
        "report_activity",
        "confirm_activity",
        "create_task",
        "update_task",
        "log_work",
        "upsert_place",
        "delete_place",
        "update_settings",
        "set_class_attendance",
        "set_weekly_availability",
        "set_category_windows",
        "add_availability_exception",
        "delete_availability_exception",
        "set_planned_location",
        "clear_planned_location",
        "set_temporary_access",
        "clear_temporary_access",
        "set_residence_alternation",
        "set_residence_switch",
        "clear_residence_alternation",
        "create_reminder",
        "cancel_reminder",
        "set_exam",
        "acknowledge_notification",
        "plan_now",
    ]
    arguments: dict[str, Any] = Field(
        description="Exact catalogue arguments. Use string identifiers from lookup tools. "
        'Inside this batch only, use {"$ref": "step.result_key"} for a named earlier result.'
    )
    ref: str | None = Field(
        default=None,
        pattern=r"^[a-zA-Z][a-zA-Z0-9_-]{0,39}$",
        description='Name this result for later steps, e.g. {"$ref": "work.activity.id"}.',
    )


class PreviewIn(Strict):
    changes: list[PreviewChange] = Field(min_length=1, max_length=MAX_PLAN_CHANGES)
    keep_activities: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Activity ids that must keep their time, duration and place.",
    )


PREVIEWABLE_OPERATIONS = frozenset(get_args(PreviewChange.model_fields["name"].annotation))


@operation(
    "preview_plan_changes",
    "Simulate a compound planning change before applying it. Use the exact arguments of "
    "each operation. Returns the plan comparison and pending approvals, with no changes applied.",
    PreviewIn,
    mutates=False,
)
def preview_plan_changes(ctx: OpContext, body: PreviewIn) -> dict[str, Any]:
    lock_replan(ctx.session)
    savepoint = ctx.session.begin_nested()
    try:
        return _run_plan_changes(replace(ctx, changed=[]), body, simulate=True)
    finally:
        savepoint.rollback()


def _run_plan_changes(ctx: OpContext, body: PreviewIn, *, simulate: bool) -> dict[str, Any]:
    execution = replace(ctx, changed=[])
    kept = kept_activities(ctx, body.keep_activities)
    references: dict[str, Any] = {}
    applied: set[tuple[str, str]] = set()
    results = []
    # The enclosing preview savepoint also rolls back the recalculation. Seeing its writes
    # here lets the same check detect a move during both preview and confirmation.
    options = PlanIn()
    for index, change in enumerate(body.changes, start=1):
        if change.name == "plan_now":
            if index != len(body.changes):
                raise OpError("le recalcul doit être la dernière étape")
            options = PlanIn.model_validate(change.arguments)
            if options.dry_run:
                raise OpError(
                    "un recalcul simulé ne peut pas faire partie des changements à appliquer"
                )
            break
        arguments = resolve_references(change.arguments, references)
        model = CATALOG[change.name].model.model_validate(arguments)
        identity = (change.name, model.model_dump_json())
        if identity in applied:
            raise OpError(f"opération répétée à l'étape {index}")
        applied.add(identity)
        outcome = run_operation(execution, change.name, arguments)
        if not outcome["ok"]:
            raise OpError(f"lot interrompu à l'étape {index} : {outcome['error']}")
        if change.ref is not None:
            if change.ref in references:
                raise OpError(f"référence d'opération répétée : {change.ref}")
            references[change.ref] = outcome["result"]
        results.append({"name": change.name, "preview_result": outcome["result"]})
    result = plan_now(execution, options)
    if not simulate and result.get("state") != "active":
        raise OpError("le recalcul n'a pas abouti, le lot est annulé")
    if kept != kept_activities(ctx, body.keep_activities):
        raise OpError("le lot déplacerait ou modifierait une activité à conserver")
    if simulate:
        result["published"] = False
    if not simulate:
        ctx.changed.extend(execution.changed)
    return {**result, "simulated_operations": results, "kept_activities": kept}


def resolve_references(value: Any, references: dict[str, Any]) -> Any:
    """Use values returned by an earlier operation in this same execution."""
    if isinstance(value, dict):
        if "$ref" in value:
            if value.keys() - {"$ref", "prefix"} or not isinstance(value["$ref"], str):
                raise OpError("référence d'opération invalide")
            result: Any = references
            for key in value["$ref"].split("."):
                if not isinstance(result, dict) or key not in result:
                    raise OpError(f"référence à un résultat indisponible : {value['$ref']}")
                result = result[key]
            prefix = value.get("prefix", "")
            if not isinstance(prefix, str) or not isinstance(result, str):
                raise OpError("la référence d'opération doit désigner un identifiant")
            return prefix + result
        resolved = {}
        for key, item in value.items():
            # Some model responses represent a named place result with a boolean marker.
            if (
                key == "place_id"
                and isinstance(item, dict)
                and item.keys() == {"is_ref", "ref"}
                and item["is_ref"] is True
                and isinstance(item["ref"], str)
                and "." not in item["ref"]
            ):
                item = {"$ref": f"{item['ref']}.place_id"}
            resolved[key] = resolve_references(item, references)
        return resolved
    if isinstance(value, list):
        return [resolve_references(item, references) for item in value]
    return value


def kept_activities(ctx: OpContext, ids: list[str]) -> list[dict[str, Any]]:
    kept = []
    for activity_id in ids:
        row = _activity(ctx, activity_id)
        if row.status != "active" or row.start_at is None:
            raise OpError(f"activité à conserver indisponible : « {row.title} »")
        activity = activity_out(row)
        kept.append(
            {
                key: activity[key]
                for key in ("id", "title", "planned_start", "duration_minutes", "place_id")
            }
        )
    return kept


def stage_plan_changes(
    ctx: OpContext, body: PreviewIn, preview: dict[str, Any], draft: ProposalRow | None = None
) -> uuid.UUID:
    if preview.get("state") != "active":
        raise OpError("le calcul n'a pas produit de planning valide à confirmer")
    details = {
        "plan_changes": body.model_dump(mode="json", exclude_defaults=True)["changes"],
        "keep_activities": body.keep_activities,
        "kept_activities": preview["kept_activities"],
        "diff": preview.get("diff"),
    }
    title = "Changements de planning à confirmer"
    expires_at = ctx.now + PLAN_PROPOSAL_VALIDITY
    if draft is not None:  # a request of this owner and thread (active_requests)
        draft.kind = "plan_changes"
        draft.title = title
        draft.details = details
        draft.input_revision = proposal_revision(ctx.session, details)
        draft.expires_at = expires_at
        return draft.id
    proposal_id = propose(
        ctx.session,
        "plan_changes",
        title,
        details,
        f"plan_changes:{uuid.uuid4()}",
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        expires_at=expires_at,
    )
    if proposal_id is None:
        raise OpError("la proposition n'a pas pu être enregistrée")
    return proposal_id


def _simulate(ctx: OpContext, change: Callable[[StudyTaskRow], None], task_id: str) -> Any:
    """Apply ``change`` to the task, re-plan, and roll everything back (nothing published)."""
    assert ctx.routing is not None  # noqa: S101 - checked by the caller
    lock_replan(ctx.session)
    savepoint = ctx.session.begin_nested()
    try:
        row = ctx.session.get(StudyTaskRow, uuid.UUID(task_id))
        assert row is not None  # noqa: S101 - listed from the active plan
        change(row)
        ctx.session.flush()
        version = replan(ctx.session, ctx.routing, ctx.now, ctx.tz, reason="simulation")
        plan = dict(version.summary)
    finally:
        savepoint.rollback()
    unplanned = int(plan.get("unplanned_minutes", {}).get(task_id, 0))
    return {
        "valid": version.state == "active",
        "unplanned_minutes": unplanned,
        "deadline_miss": task_id in plan.get("deadline_misses", []),
        "resolves": version.state == "active"
        and unplanned == 0
        and task_id not in plan.get("deadline_misses", []),
    }


@operation(
    "propose_alternatives",
    "When the active plan is partial (work that does not fit before its deadline), SIMULATE "
    "deterministic alternatives per affected task: postpone the deadline (smallest tried "
    "postponement that resolves) or reduce the volume to what fits. Nothing is published or "
    "changed; apply one only after the user agrees (a strict deadline is never relaxed "
    "without it).",
    NoInput,
    mutates=False,
)
def propose_alternatives(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    version = active_version(ctx.session)
    if version is None:
        return {"status": "no_plan", "detail": "aucun planning publié : lancez plan_now"}
    plan = dict(version.summary)
    unplanned: dict[str, int] = plan.get("unplanned_minutes", {}) or {}
    misses: list[str] = plan.get("deadline_misses", []) or []
    affected = [t for t in dict.fromkeys([*misses, *unplanned]) if misses.count(t) or unplanned[t]]
    if not affected:
        return {"status": "nothing_to_resolve", "detail": "tout le travail est planifié"}
    if ctx.routing is None:
        return {"status": "unavailable", "detail": "routage indisponible : simulation impossible"}
    tasks: list[dict[str, Any]] = []
    for task_id in affected[:MAX_ALTERNATIVE_TASKS]:
        row = ctx.session.get(StudyTaskRow, uuid.UUID(task_id))
        if row is None:
            continue
        alternatives: list[dict[str, Any]] = []
        missing = int(unplanned.get(task_id, 0))
        remaining = remaining_minutes(row) or 0
        try:
            if missing and remaining > missing and row.effort_minutes is not None:
                keep = row.effort_minutes - missing

                def reduce(task: StudyTaskRow, effort: int = keep) -> None:
                    task.effort_minutes = effort

                alternatives.append(
                    {
                        "kind": "reduce_volume",
                        "new_estimated_minutes": keep,
                        **_simulate(ctx, reduce, task_id),
                    }
                )
            if row.target_date is not None:
                original = row.target_date
                for days in POSTPONE_STEPS_DAYS:
                    new_date = original + timedelta(days=days)

                    def postpone(task: StudyTaskRow, when: date = new_date) -> None:
                        task.target_date = when

                    outcome = _simulate(ctx, postpone, task_id)
                    if outcome["resolves"] or days == POSTPONE_STEPS_DAYS[-1]:
                        alternatives.append(
                            {
                                "kind": "postpone_deadline",
                                "new_target_date": new_date.isoformat(),
                                **outcome,
                            }
                        )
                        break
        except RoutingUnavailableError as exc:
            return {"status": "error", "detail": f"routage indisponible : {exc}"}
        except PlanningNotConfiguredError as exc:
            raise OpError(f"planification impossible : {exc}") from exc
        tasks.append(
            {
                "task_id": task_id,
                "title": row.subject,
                "unplanned_minutes": missing,
                "strict": row.target_kind == TargetKind.HARD,
                "deadline_miss": task_id in misses,
                "alternatives": alternatives,
            }
        )
    return {
        "status": "alternatives",
        "tasks": tasks,
        "note": "simulations seulement : rien n'est appliqué sans accord explicite "
        "(update_task puis plan_now)",
    }


ENDPOINT = (
    "place:<id> (known place), activity:<id> (its place; its times give the default bounds), "
    "event:<id> (university class), gps (current phone position, immediate trips only), "
    "planned (where the user will be when leaving), or any address, place name or "
    "'lat,lon' as said (known places first, then the local geocoder; never saved)"
)


class JourneyIn(Strict):
    origin: str = Field(default="planned", min_length=3, max_length=100, description=ENDPOINT)
    destination: str = Field(min_length=3, max_length=100, description=ENDPOINT)
    depart_after: datetime | None = Field(
        default=None, description="Default: end of the origin activity, if any"
    )
    arrive_before: datetime | None = Field(
        default=None, description="Default: start of the destination activity, if any"
    )
    window_minutes: int = Field(
        default=SEARCH_SPAN // timedelta(minutes=1),
        ge=15,
        le=1440,
        description="Search window around a single bound",
    )
    max_alternatives: int = Field(default=JOURNEY_ALTERNATIVES, ge=0, le=10)
    objective: Literal["shortest", "earliest_arrival", "latest_departure"] = "shortest"
    max_transfers: int | None = Field(default=None, ge=0, le=10)
    max_walk_minutes: int | None = Field(default=None, ge=0, le=180, description="Walking total")
    max_pre_walk_minutes: int | None = Field(default=None, ge=0, le=60)
    max_post_walk_minutes: int | None = Field(default=None, ge=0, le=60)
    max_direct_walk_minutes: int | None = Field(default=None, ge=0, le=360)
    min_transfer_minutes: int | None = Field(default=None, ge=0, le=60)
    additional_transfer_minutes: int | None = Field(default=None, ge=0, le=60)
    transfer_time_factor: float | None = Field(default=None, ge=1, le=10)
    pedestrian_profile: Literal["FOOT", "WHEELCHAIR"] | None = None
    return_depart_after: datetime | None = Field(
        default=None, description="Also search the way back, leaving the destination after"
    )
    return_arrive_before: datetime | None = Field(
        default=None, description="Way back: arrive at the origin before"
    )
    access_place_id: str | None = Field(
        default=None,
        description="FOR THIS SEARCH ONLY (never saved): known place where public transport is "
        "reached instead of the default access point of access_side",
    )
    access_minutes: int | None = Field(
        default=None, ge=1, le=240, description="Duration to reach it, as stated (never guessed)"
    )
    access_side: Literal["origin", "destination"] = "origin"


def _journey_out(journey: Journey) -> dict[str, Any]:
    return {
        **journey_payload(journey, operator_key="operator", planning_snapshot=False),
        "duration_minutes": int(journey.duration.total_seconds() // 60),
        "transfers": journey.transfers,
        "realtime": False,
        "realtime_reported": journey.uses_realtime,
    }


@operation(
    "search_journey",
    "Public-transport itinerary via MOTIS between any places, activities, classes or the "
    "current position: arrive before, depart after, or both (a range; defaults from the "
    "activities' times); objective, criteria (max transfers, max walking), window, number of "
    "alternatives, and optionally the way back. "
    "Distinguishes results, no candidate, and routing outage. Never invents a journey. A "
    "search changes nothing and saves no place: adding a trip or an event to the plan is a "
    "separate change.",
    JourneyIn,
    mutates=False,
)
def search_journey(ctx: OpContext, body: JourneyIn) -> dict[str, Any]:
    if ctx.routing is None:
        return {"status": "unavailable", "detail": "aucun moteur de routage configuré"}
    # Leaving at the latest when arriving before a time: the start of the search window.
    span = timedelta(minutes=body.window_minutes)
    leaving = body.depart_after or (body.arrive_before and body.arrive_before - span)
    origin = _endpoint(ctx, body.origin, None if leaving is None else _local(leaving, ctx.tz))
    destination = _endpoint(ctx, body.destination)
    for end in (origin, destination):
        if isinstance(end, str):
            unknown = end.startswith(("gps", "planned"))
            return {"status": "origin_unknown" if unknown else "place_unknown", "detail": end}
    assert not isinstance(origin, str) and not isinstance(destination, str)  # noqa: S101
    depart_after = body.depart_after or origin.end or (ctx.now if body.origin == "gps" else None)
    arrive_before = body.arrive_before or destination.start
    if depart_after is None and arrive_before is None:
        raise OpError("indiquez au moins un départ minimal ou une arrivée maximale")
    preferences = transport_preferences(ctx.session, ctx.now, ctx.tz)
    # A planned origin is where the user is when the journey leaves: if the plan places them
    # elsewhere at the departure found, search again from there (a position that keeps
    # changing is asked, never guessed).
    for _ in range(2):
        routing = access_routing(
            ctx.session, ctx.routing, _temporary_access(ctx, body, origin, destination)
        )
        result = _search(
            routing, origin, destination, body, depart_after, arrive_before, ctx.tz, preferences
        )
        best = result.get("best")
        if body.origin != "planned" or best is None:
            break
        there = _endpoint(ctx, "planned", datetime.fromisoformat(best["departure"]))
        if isinstance(there, str) or there.coordinates == origin.coordinates:
            break
        origin = there
    else:
        return {
            "status": "origin_unknown",
            "detail": "la position prévue change pendant la fenêtre de recherche : précisez "
            "l'origine ou l'heure de départ",
        }
    result["from"], result["to"] = origin.name, destination.name
    if body.return_depart_after is not None or body.return_arrive_before is not None:
        result["return"] = _search(
            routing,
            destination,
            origin,
            body,
            body.return_depart_after,
            body.return_arrive_before,
            ctx.tz,
            preferences,
        )
    return result


def _temporary_access(
    ctx: OpContext, body: JourneyIn, origin: "_Endpoint", destination: "_Endpoint"
) -> list[Access]:
    """A one-off access point stated for this journey (the saved default stays unchanged)."""
    if body.access_place_id is None:
        if body.access_minutes is not None:
            raise OpError("durée d'accès donnée sans point d'accès")
        return []
    point = place_directory(ctx.session).get(body.access_place_id)
    if point is None:
        raise OpError(f"point d'accès inconnu : {body.access_place_id} (créez le lieu d'abord)")
    if body.access_minutes is None:
        raise OpError("durée pour rejoindre ce point d'accès inconnue : demandez-la")
    side = origin if body.access_side == "origin" else destination
    here = Place(f"journey_{body.access_side}", side.name, side.coordinates)
    return [Access(here, point, timedelta(minutes=body.access_minutes))]


@dataclass(frozen=True, slots=True)
class _Endpoint:
    name: str
    coordinates: Coordinates
    start: datetime | None = None
    end: datetime | None = None


def _endpoint(ctx: OpContext, ref: str, departure: datetime | None = None) -> "_Endpoint | str":
    """Resolve a journey endpoint, or explain (as a string) why it cannot be used.
    ``departure``: when the journey leaves (the phone position is for immediate trips only)."""
    kind, _, key = ref.partition(":")
    if kind == "planned":
        if departure is None:
            return "planned : indiquez l'heure de départ prévue"
        where = get_location(ctx, LocationIn(at=departure))
        if where["source"] == "gps":
            return _endpoint(ctx, "gps", departure)
        if where.get("place_id") is None:
            return "planned : lieu inconnu à l'heure de départ, précisez l'origine"
        return _endpoint(ctx, f"place:{where['place_id']}")
    if kind == "gps":
        if departure is not None and abs(departure - ctx.now) > LOCATION_NOW_TOLERANCE:
            return "gps : indiquez un départ immédiat"
        position = phone_position(ctx.session)
        if position is None or assess_position(position, ctx.now) is not PositionStatus.FRESH:
            return "gps: position absente, périmée ou imprécise : demandez le point de départ"
        return _Endpoint("position actuelle", position.coordinates)
    if kind == "activity":
        row = ctx.session.get(ActivityRow, _uuid(key, "activity"))
        if row is None:
            raise OpError("activité introuvable")
        place = (
            None if row.place_id is None or row.remote else ctx.session.get(PlaceRow, row.place_id)
        )
        if place is None:
            return f"« {row.title} » n'a pas de lieu : demandez où elle a lieu"
        start = row.start_at
        end = (
            None
            if start is None or row.duration_minutes is None
            else start + timedelta(minutes=row.duration_minutes)
        )
        return _Endpoint(place.name, place.coordinates, start, end)
    if kind == "event":
        event = ctx.session.get(FixedEventRow, _uuid(key, "event"))
        if event is None:
            raise OpError("cours introuvable")
        resolved = place_directory(ctx.session).resolve(event.location)
        if resolved is None:
            return f"lieu du cours « {event.summary} » inconnu : ajoutez un alias"
        return _Endpoint(resolved.name, resolved.coordinates, event.start_at, event.end_at)
    # A known place by its id, else looked up like find_address (names and aliases first).
    text = key if kind == "place" else ref
    if (place := ctx.session.get(PlaceRow, text)) is not None:
        return _Endpoint(place.name, place.coordinates)
    found = find_address(ctx, AddressIn(text=text)) if len(text) >= 3 else {}
    if found.get("status") != "ok":
        return f"« {text} » : {found.get('detail', 'lieu introuvable')}"
    best = found["matches"][0]
    if "place_id" in best:
        return _endpoint(ctx, f"place:{best['place_id']}")
    point = Coordinates(best["latitude"], best["longitude"], best.get("motis_stop_id"))
    return _Endpoint(best["label"], point)


def _search(
    routing: Routing,
    origin: _Endpoint,
    target: _Endpoint,
    body: JourneyIn,
    depart_after: datetime | None,
    arrive_before: datetime | None,
    tz: ZoneInfo,
    preferences: TransportPreferences,
) -> dict[str, Any]:
    """One direction through the itinerary service, reported for the conversation."""
    if depart_after is None and arrive_before is None:
        raise OpError("indiquez au moins un départ minimal ou une arrivée maximale")
    lower = None if depart_after is None else _local(depart_after, tz)
    upper = None if arrive_before is None else _local(arrive_before, tz)
    if lower is not None and upper is not None and upper <= lower:
        raise OpError("plage horaire vide")
    if lower is not None and upper is not None and upper - lower > MAX_SEARCH_WINDOW:
        limit = int(MAX_SEARCH_WINDOW.total_seconds() // 60)
        raise OpError(
            f"plage trop longue : le moteur d'itinéraires couvre au plus {limit // 60} h "
            f"{limit % 60} min, réduisez la plage"
        )
    options = (
        (
            "maxPreTransitTime",
            None if body.max_pre_walk_minutes is None else body.max_pre_walk_minutes * 60,
        ),
        (
            "maxPostTransitTime",
            None if body.max_post_walk_minutes is None else body.max_post_walk_minutes * 60,
        ),
        (
            "maxDirectTime",
            None if body.max_direct_walk_minutes is None else body.max_direct_walk_minutes * 60,
        ),
        ("minTransferTime", body.min_transfer_minutes),
        ("additionalTransferTime", body.additional_transfer_minutes),
        ("transferTimeFactor", body.transfer_time_factor),
        ("pedestrianProfile", body.pedestrian_profile),
    )
    query = TripQuery(
        origin.coordinates,
        target.coordinates,
        depart_after=lower,
        arrive_before=upper,
        objective=Objective(body.objective),
        max_transfers=body.max_transfers,
        span=timedelta(minutes=body.window_minutes),
        options=tuple((name, str(value)) for name, value in options if value is not None),
        preference=preferences.for_route(origin.name, target.name),
        max_walk=None
        if body.max_walk_minutes is None
        else timedelta(minutes=body.max_walk_minutes),
        alternatives=body.max_alternatives,
    )
    try:
        found = find_trips(routing, query)
    except RoutingUnavailableError as exc:
        return {"status": "error", "detail": f"routage indisponible : {exc}"}
    if found.best is None:
        constrained = query.max_transfers is not None or query.max_walk is not None or query.options
        reason = (
            "aucun trajet trouvé avec les critères demandés dans la plage"
            if constrained
            else "aucun itinéraire entre ces points dans la plage demandée"
        )
        return {"status": "no_candidate", "detail": reason}
    return {
        "status": "ok",
        "objective": body.objective,
        "best": _journey_out(found.best),
        "alternatives": [_journey_out(j) for j in found.alternatives[: body.max_alternatives]],
    }


# --- execution ---


def tool_definitions() -> list[dict[str, Any]]:
    """Tool definitions: name, description, JSON input schema (deterministic order)."""
    return [
        {
            "name": op.name,
            "description": op.description,
            "input_schema": op.model.model_json_schema(),
        }
        for op in sorted(CATALOG.values(), key=lambda o: o.name)
        if not op.user_only
    ]


AUDIT_KEYS = (
    ("activity", "id"),
    ("task", "id"),
    ("reminder", "id"),
    ("proposal", "id"),
    ("series_id", None),
    ("block_id", None),
    ("place_id", None),
    ("exception_id", None),
    ("deleted", None),
    ("acknowledged", None),
)


def _audit_target(result: dict[str, Any]) -> tuple[str, str]:
    """Which entity a mutation touched, read from its typed result (for get_history)."""
    for key, field_name in AUDIT_KEYS:
        value = result.get(key)
        if isinstance(value, dict) and field_name is not None and value.get(field_name):
            return key, str(value[field_name])
        if isinstance(value, str) and field_name is None:
            return key.removesuffix("_id"), value
    return "operation", "-"


def validation_detail(error: ValidationError | OpError) -> str:
    if isinstance(error, ValidationError):
        fields = ", ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in error.errors()[:5]
        )
        return f"arguments invalides : {fields}"
    return str(error)


def run_operation(ctx: OpContext, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Validate and run one operation inside a savepoint: a failure leaves nothing behind.

    Returns ``{"ok": True, "result": ...}`` or ``{"ok": False, "error": ...}``."""
    op = CATALOG.get(name)
    if op is None:
        return {"ok": False, "error": f"opération inconnue : {name}"}
    try:
        body = op.model.model_validate(arguments)
    except ValidationError as exc:
        return {"ok": False, "error": validation_detail(exc)}
    if op.mutates:
        lock_replan(ctx.session)
    writes = op.mutates and not (isinstance(body, PlanIn) and body.dry_run)
    try:
        with ctx.session.begin_nested():
            result = op.handler(ctx, body)
            if writes:
                entity, entity_id = _audit_target(result)
                audit(
                    ctx.session,
                    ctx.actor,
                    f"op:{name}",
                    entity,
                    entity_id,
                    fields=sorted(arguments),
                )
                if op.replan:
                    request_replan(ctx.session, ctx.now)
            ctx.session.flush()
    except (OpError, ValidationError) as exc:
        return {"ok": False, "error": validation_detail(exc)}
    except DomainError as exc:
        return {"ok": False, "error": str(exc)}
    if writes:
        ctx.changed.append(name)
    return {"ok": True, "result": result}
