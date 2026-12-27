"""Catalogue of business operations: the ONLY mutation surface of Tempo.

The same typed operations are exposed to the conversational assistant (LLM tool use) and to
authenticated API clients (``GET /v1/operations``, ``POST /v1/operations/{name}``). Each has a
Pydantic input schema (validated before running), a typed JSON result, an explicit
``mutates`` flag and, declared with it, its label. The decision on a
proposal is not an operation: Lia records the user's own answer in the conversation with
``decide_proposal`` (``tempo.application.requests``). Business rules live in the handlers /
``tempo.domain.ops``; an operation never bypasses them, and nothing here gives access to SQL,
the shell, Docker or secrets.

Times: an input datetime without offset is local time in the configured timezone
(Europe/Brussels). Results always carry ISO 8601 with offset.
"""

import itertools
import re
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import ColumnElement, delete, func, inspect, or_, select, update
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session, object_session

from tempo.const import (
    CALENDAR_FUTURE,
    CONDITION_PER_MINUTE,
    CONVERSATION_DRAFT_KIND,
    CONVERSATION_SOLVER_SECONDS,
    JOURNEY_ALTERNATIVES,
    MAX_NOTES_CHARS,
    MAX_POSITION_AGE,
    MIN_SESSION_MINUTES,
    PREFERRED_WEIGHT,
    SEARCH_SPAN,
    SESSION_MINUTES,
    SESSION_SETTING,
    SWITCHES_SETTING,
    WORK_CATEGORIES,
)
from tempo.db.models import (
    ICAL,
    ActivityRow,
    AuditEntry,
    BaseLocationRow,
    ClassAttendanceRow,
    ConditionRow,
    NotificationRow,
    PlaceAccessRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    PlannedLocationRow,
    ProposalRow,
    RecurrenceSeriesRow,
    ReminderRow,
    ScheduleVersion,
    SyncRun,
    WorkLogRow,
    column_length,
)
from tempo.db.store import (
    access_routing,
    active_version,
    audit,
    base_locations,
    base_place,
    declared_stays,
    digest,
    for_lia,
    get_setting,
    goes_to_lia,
    job_statuses,
    notification_tag,
    notify,
    pending_proposals,
    phone_position,
    place_directory,
    replan_request,
    request_replan,
    residence_alternation,
    set_base_locations,
    set_setting,
    temporary_accesses,
    trip_conditions,
)
from tempo.domain.models import Range
from tempo.domain.ops import (
    ACTIVE_STATES,
    REPORTED,
    RULES,
    SHORTEST_PERIOD,
    DomainError,
    Occurrence,
    ask_to_confirm,
    cancel_series,
    close,
    complete_block,
    create_series,
    delete_activity,
    end_parts,
    end_series_before,
    expand_series,
    given_at,
    given_time,
    logged,
    occurrences,
    open_parts,
    period_start,
    protected,
    record_work,
    remaining,
    set_conditions,
    set_minutes,
    split_series,
    starts_from,
    update_series,
    upsert_from_source,
)
from tempo.planning.history import Line, elements, lines, recording, undo, words
from tempo.planning.proposals import proposal_out
from tempo.planning.service import (
    PlanningNotConfiguredError,
    calculate,
    close_periods,
    lock_replan,
    mark_missed_blocks,
    pending_replan,
    publish,
)
from tempo.planning.views import (
    attendance_out,
    deadline_words,
    describe_changes,
    last_planned_place,
    no_journey,
    schedule_items,
    summary,
    travel_out,
)
from tempo.scheduler.model import SESSION_PREFERENCE_KEYS, Preferences
from tempo.timeutil import Interval, end_of_day, subtract, utc
from tempo.transport.access import Access, Routing
from tempo.transport.itinerary import (
    Criteria,
    Objective,
    TripConditions,
    TripQuery,
    describe_travel,
    find_trips,
    journey_payload,
)
from tempo.transport.location import (
    AmbiguousLocationError,
    BaseLocation,
    DeclaredStay,
    PositionStatus,
    assess_position,
    last_change,
    planned_place,
    rotation,
)
from tempo.transport.motis import MAX_SEARCH_WINDOW
from tempo.transport.places import Coordinates, Place, PlaceDirectory, normalise
from tempo.transport.routing import (
    Journey,
    RoutingProvider,
    RoutingRefusedError,
    RoutingUnavailableError,
)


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
    created: list[uuid.UUID] = field(default_factory=list)
    """Identifiers of the entities created through ``new_id``, in order."""
    replay: list[uuid.UUID] = field(default_factory=list)
    """Identifiers to give back first: a confirmed request recreates what its preview showed."""
    published: dict[str, Any] | None = None
    """The plan the last re-plan published in this context, as computed
    (``service.calculate``): a preview keeps it to publish it as it is once agreed
    (``publish_plan``, user's decision of 19/12, issue #2)."""
    change_id: uuid.UUID | None = None
    """The change its operations belong to, undone together (``planning.history``); None: each
    is a change of its own."""
    undone: list[uuid.UUID] = field(default_factory=list)
    """The changes its operations undid."""
    entry: AuditEntry | None = None
    """The history's entry of the last change run."""

    def new_id(self) -> uuid.UUID:
        """Identifier of an entity an operation creates (ids that later steps can name)."""
        value = self.replay.pop(0) if self.replay else uuid.uuid4()
        self.created.append(value)
        return value

    def written(self) -> set[str]:
        """The elements its change wrote, those it put back included."""
        own = [] if self.change_id is None else [self.change_id]
        return elements(self.session, own + self.undone)


class OpError(Exception):
    """Safe, user-facing error of an operation (validation or business rule)."""


@dataclass(frozen=True, slots=True)
class Operation:
    name: str
    description: str
    model: type[BaseModel]
    handler: Callable[[OpContext, Any], dict[str, Any]]
    mutates: bool
    replan: bool = False
    """A successful run invalidates the plan: a re-plan is requested."""
    label: str = "modification"
    """The change in the user's words, in previews and reports (never the tool name)."""
    tool: bool = True
    """A tool of the assistants (``tool_definitions``): otherwise only API clients run it, never
    a request (Home Assistant acknowledges what it delivers: user's decision of 19/12)."""
    undoable: bool = False
    """What it writes is recorded, to undo it (``planning.history``, issue #80)."""


CATALOG: dict[str, Operation] = {}


def operation(
    name: str,
    description: str,
    model: type[BaseModel],
    *,
    mutates: bool,
    replan: bool = False,
    label: str = "modification",
    tool: bool = True,
    undoable: bool = False,
) -> Callable[
    [Callable[[OpContext, Any], dict[str, Any]]], Callable[[OpContext, Any], dict[str, Any]]
]:
    def register(
        handler: Callable[[OpContext, Any], dict[str, Any]],
    ) -> Callable[[OpContext, Any], dict[str, Any]]:
        CATALOG[name] = Operation(
            name, description, model, handler, mutates, replan, label, tool, undoable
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


_NOUNS = {
    "activity": "activité",
    "block": "séance",
    "condition": "condition",
    "reminder": "rappel",
    "notification": "notification",
}
"""What an identifier names (``activity:<id>``...), in the words of an error the user reads."""


def parse_id(value: str, what: str) -> uuid.UUID:
    """An identifier as the tools take it: the bare UUID or prefixed by what it names
    (``activity:<id>``, as ``get_schedule`` lists it)."""
    try:
        return uuid.UUID(value.removeprefix(f"{what}:"))
    except ValueError as exc:
        raise OpError(f"{_NOUNS[what]} introuvable : {value}") from exc


def _place(ctx: OpContext, text: str) -> str:
    """The id of the place a field names (``_known_place``)."""
    return _known_place(ctx, text).id


def _known_place(ctx: OpContext, text: str) -> Place:
    """The place a field names, translated before anything is written
    (``PlaceDirectory.resolve``, as the iCal sync does: its id, name or alias, or rooms of one
    place). Unknown: the user says where it is; the address found and confirmed, the place is
    saved with this text as an alias and the change made again (the steps are in Lia's
    instructions, the error tells the user)."""
    place = place_directory(ctx.session).resolve(text)
    if place is None:
        raise OpError(
            f"lieu inconnu : « {text} ». Où est-ce ? Son adresse, une fois trouvée et confirmée, "
            f"sera enregistrée avec « {text} » comme alias, puis la demande reprendra"
        )
    return place


def _travel(ctx: OpContext, body: "EventIn | EventUpdateIn") -> dict[str, Any]:
    """The journey fields ``body`` gives, as stored: ``travel_to``, ``travel_back``, and
    ``depart_from`` (an id or a name; '' clears it) as ``depart_place_id``."""
    values = {
        name: value
        for name in ("travel_to", "travel_back")
        if (value := getattr(body, name)) is not None
    }
    if body.depart_from is not None:
        values["depart_place_id"] = _place(ctx, body.depart_from) if body.depart_from else None
    return values


# --- reading ---


@operation(
    "get_context",
    "Current date/time and timezone, residences (the places of the base locations, by start "
    "day), base locations, times stated for change days, phone tracker, planning settings, "
    "planned locations. Call first when dates or places are involved.",
    NoInput,
    mutates=False,
)
def get_context(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    local = ctx.now.astimezone(ctx.tz)
    bases = _bases_out(ctx)
    return {
        "residences": list(dict.fromkeys(base["place_id"] for base in bases)),
        "now": local.isoformat(timespec="minutes"),
        "weekday": local.strftime("%A"),
        "timezone": str(ctx.tz),
        "tracker_entity_id": get_setting(ctx.session, "tracker_entity_id"),
        "horizon_days": get_setting(ctx.session, "horizon_days"),
        "buffer_minutes": get_setting(ctx.session, "buffer_minutes"),
        "class_tolerance_minutes": get_setting(ctx.session, "class_tolerance_minutes"),
        "departure_notice_minutes": get_setting(ctx.session, "departure_notice_minutes"),
        "session_preferences": get_setting(ctx.session, SESSION_SETTING) or {},
        "planned_locations": _planned_locations(ctx),
        "base_locations": bases,
        "residence_change_times": _change_times(ctx),
        "temporary_access": _access_periods(ctx),
    }


class RangeIn(Strict):
    start: datetime = Field(description="Range start (local time if no offset)")
    end: datetime = Field(description="Range end")


def _range(ctx: OpContext, body: RangeIn) -> tuple[datetime, datetime]:
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    if end <= start:
        raise OpError("intervalle invalide")
    return start, end


PENDING = (
    "replan_pending: a change made since this plan waits for its re-plan (a service's: "
    "computed shortly; one of this turn: once the user agrees to its preview); say the plan "
    "does not count it yet."
)


def _pending(ctx: OpContext) -> dict[str, Any]:
    """What a read of the plan adds while a re-plan is asked and not yet published (#68)."""
    return {"replan_pending": True} if replan_request(ctx.session) is not None else {}


@operation(
    "get_schedule",
    "Published plan over a range: university classes (fixed), fixed activities, the sessions "
    "of every activity (study, task, training, outing; block_id: the session) and journeys, "
    "sorted by start. An item reached "
    "without journey says why (no_journey): explain that cause before any correction. " + PENDING,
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
    return {"items": items} | _pending(ctx)


@operation(
    "free_time",
    "Free time over a range: the gaps of the published plan (classes attended, fixed "
    "activities, placed sessions and journeys are busy; the night is free; an informative "
    "all-day event blocks nothing). For « combien j'ai de temps libre ». " + PENDING,
    RangeIn,
    mutates=False,
)
def free_time(ctx: OpContext, body: RangeIn) -> dict[str, Any]:
    start, end = _range(ctx, body)
    busy = []
    for item in schedule_items(ctx.session, start, end, tz=ctx.tz, as_of=ctx.now):
        stated = item.get("attendance", {})
        if stated.get("absent") or not item.get("busy", True):
            continue
        # As attended (``ActivityRow.attended``): the stated arrival and departure.
        begins = datetime.fromisoformat(stated.get("arrive_at", item["start"]))
        busy.append(Interval(begins, datetime.fromisoformat(stated.get("leave_at", item["end"]))))
    free = subtract(Interval(start, end), busy)
    return {
        "free_minutes": sum((i.end - i.start for i in free), timedelta()) // timedelta(minutes=1),
        "free": [
            {
                "start": i.start.astimezone(ctx.tz).isoformat(),
                "end": i.end.astimezone(ctx.tz).isoformat(),
            }
            for i in free
        ],
    } | _pending(ctx)


@operation(
    "get_summary",
    "Short state: next item, today's study, remaining work, pending proposals, unread "
    "notifications, plan status and next departure check.",
    NoInput,
    mutates=False,
)
def get_summary(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    # ``inbox``: questions and problems not yet handed to Lia; Home Assistant then asks her to
    # review them (event ``lia_inbox``, #36).
    return summary(ctx.session, ctx.now, ctx.tz) | {"inbox": len(for_lia(ctx.session))}


KINDS = Literal["study", "task", "personal", "training", "race"]
WORK_UNTIL = (
    "End of its window. Study and tasks: a deadline with its time, instead of deadline. Revision "
    "for an examination of the schedule ends when that examination starts (user's decision of "
    "23/12, #69): look the examination up in the schedule (get_schedule) before asking for its "
    "date, and give its start here, unless the user gives another deadline."
)


class ActivitiesIn(Strict):
    start: datetime | None = Field(
        default=None,
        description="Default: now (upcoming activities, and the open work whatever its "
        "deadline); earlier for the history",
    )
    end: datetime | None = None
    kind: KINDS | None = None
    text: str | None = Field(default=None, description="Title contains")
    source: str | None = Field(
        default=None, description="Only the elements sent by this service (e.g. coach)"
    )
    include_inactive: bool = Field(
        default=False,
        description="Also cancelled, done or missed activities (to consult, restore or reuse one)",
    )


def activity_out(row: ActivityRow, done: Mapping[uuid.UUID, int] | None = None) -> dict[str, Any]:
    """An activity as the operations return it; ``done``: the work logged (``logged``) when
    already read for several."""
    work = row.kind in WORK_CATEGORIES and row.part_of is None  # else logged on its task
    if work and done is None:
        done = logged(object_session(row), [row.id])  # type: ignore[arg-type]
    return {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        "notes": row.notes,
        "scheduling": row.scheduling,
        "status": row.status,
        "all_day": row.all_day,
        "busy": row.busy,
        **travel_out(row),
        "late_allowed": row.late_allowed,
        "duration_minutes": row.duration_minutes,
        "done_minutes": done.get(row.id, 0) if work and done is not None else None,
        "remaining_minutes": remaining(row, done) if work and done is not None else None,
        "session_minutes": None if not row.split else [row.session_min, row.session_max],
        "window_start": _iso(row.earliest_start_at),
        "window_end": _iso(row.latest_end_at),
        "planned_start": _iso(row.start_at),
        "sessions": [
            {
                "block_id": str(s.id),
                "start": _iso(s.start_at),
                "end": _iso(s.end_at),
                "state": s.state,
            }
            for s in row.shown
        ],
        "place_id": row.place_id,
        "series_id": None if row.series_id is None else str(row.series_id),
        "occurrence_key": row.occurrence_key,
        **({} if row.part_of is None else {"part_of": str(row.part_of)}),
        "source": row.source,
        "external_id": row.source_ref,
    }


@operation(
    "list_activities",
    "Search activities (study, tasks, personal events, trainings, races) by period, kind or "
    "title, with their sessions and, for study and tasks, the work done and left; "
    "unplanned_minutes: what the plan could not place; fixed_sessions: the sessions of a study or "
    "task the user set at a day and time, held_at (each with its own id, place and notes, its "
    "minutes counted in that work). Without start: the upcoming ones and all the open work. "
    "Returns ids needed to modify them.",
    ActivitiesIn,
    mutates=False,
)
def list_activities(ctx: OpContext, body: ActivitiesIn) -> dict[str, Any]:
    query = (  # the classes are in the schedule (get_schedule)
        select(ActivityRow)
        .where(ActivityRow.kind != "class", ActivityRow.part_of.is_(None))
        .order_by(ActivityRow.earliest_start_at)
    )
    parts = select(ActivityRow).where(ActivityRow.part_of.is_not(None))
    if not body.include_inactive:
        query = query.where(ActivityRow.status.in_(ACTIVE_STATES))
        parts = parts.where(ActivityRow.status.in_(ACTIVE_STATES))
    if body.kind:
        query = query.where(ActivityRow.kind == body.kind)
    if body.start is None:  # a recurring goal: its period under way
        query = query.where(
            or_(ActivityRow.ends_after(ctx.now), ActivityRow.kind.in_(WORK_CATEGORIES)),
            ActivityRow.current(ctx.now),
        )
    else:
        query = query.where(ActivityRow.ends_after(_local(body.start, ctx.tz)))
    if body.end:
        query = query.where(ActivityRow.earliest_start_at < _local(body.end, ctx.tz))
    if body.text:
        named = ActivityRow.title.ilike(f"%{body.text}%")
        query = query.where(
            or_(
                named, ActivityRow.id.in_(parts.where(named).with_only_columns(ActivityRow.part_of))
            )
        )
    if body.source is not None:
        query = query.where(ActivityRow.source == body.source)
    rows = list(ctx.session.scalars(query))
    done = logged(ctx.session, [r.id for r in rows if r.kind in WORK_CATEGORIES])
    version = active_version(ctx.session)
    plan = {} if version is None else version.summary
    left = plan.get("unplanned_minutes", {})
    unplaced = plan.get("unplaced_activities", [])

    def shown(row: ActivityRow) -> dict[str, Any]:
        out = activity_out(row, done)
        missing = left.get(out["id"]) or (row.duration_minutes if out["id"] in unplaced else None)
        return out | ({"unplanned_minutes": missing} if missing else {})

    set_at: dict[uuid.UUID | None, list[dict[str, Any]]] = {}
    for part in ctx.session.scalars(parts.where(ActivityRow.part_of.in_([r.id for r in rows]))):
        held = given_at(ctx.session, part.id, ctx.tz)
        set_at.setdefault(part.part_of, []).append(
            shown(part) | ({} if held is None else {"held_at": held.isoformat()})
        )
    return {
        "activities": [
            shown(row)
            | (
                {"fixed_sessions": sorted(own, key=lambda s: s.get("held_at") or "")}
                if (own := set_at.get(row.id))
                else {}
            )
            for row in rows
        ]
    }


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
    permanent = select(PlaceAccessRow).where(PlaceAccessRow.start_at.is_(None))
    accesses = {
        a.place_id: {"access_place_id": a.access_place_id, "access_minutes": a.access_minutes}
        for a in ctx.session.scalars(permanent)
    }
    return {
        "places": [
            {
                "id": p.id,
                "name": p.name,
                "latitude": p.latitude,
                "longitude": p.longitude,
                "zone": p.zone,
                "radius_m": p.radius_m,
                "aliases": sorted(aliases.get(p.id, [])),
                **accesses.get(p.id, {"access_place_id": None, "access_minutes": None}),
            }
            for p in ctx.session.scalars(select(PlaceRow).order_by(PlaceRow.id))
        ]
    }


def _gps(ctx: OpContext) -> dict[str, Any]:
    """The latest real phone position pushed by Home Assistant, without its coordinates: its
    age and whether it is fresh and accurate enough to be a travel origin now."""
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
    "ambiguity is reported, never guessed. Near now, "
    "``gps`` tells whether a real phone position was received, its age and whether it is "
    "reliable (its coordinates stay in Tempo).",
    LocationIn,
    mutates=False,
)
def get_location(ctx: OpContext, body: LocationIn) -> dict[str, Any]:
    at = ctx.now if body.at is None else _local(body.at, ctx.tz)
    out: dict[str, Any] = {"at": at.isoformat()}
    if abs(at - ctx.now) <= MAX_POSITION_AGE:
        out["gps"] = _gps(ctx)
    if out.get("gps", {}).get("reliable_now"):
        out.update(source="gps", position="real", detail="position réelle du téléphone")
        return out
    directory = place_directory(ctx.session)
    alternation = residence_alternation(ctx.session, directory, ctx.tz, ctx.now)
    stays = declared_stays(ctx.session, directory, ctx.tz)
    since = last_change(at, stays, alternation)
    items = schedule_items(ctx.session, since, at + timedelta.resolution, tz=ctx.tz, as_of=ctx.now)
    current = [
        item
        for item in items
        if datetime.fromisoformat(item["end"]) > at
        and not (item.get("attendance") or {}).get("absent")
        and item.get("state") != "missed"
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
    else:
        residence = alternation.residence_at(at)
        out.update(source="residence_alternation", place_id=residence.id, place_name=residence.name)
    kinds = {"residence_alternation": "residence", "unknown": "unknown"}
    out["position"] = kinds.get(out["source"], "planned")
    return out


@operation(
    "get_rules",
    "The conditions of the schedule and of the journeys (wanted or avoided, strict or with a "
    "weight, scope, ranges, criteria of a journey, source, note; the night is one), planned "
    "locations (where the user will be), base locations and the times stated for change days, "
    "temporary access points, "
    "session preferences, reminder settings.",
    NoInput,
    mutates=False,
)
def get_rules(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    return {
        "conditions": _conditions(ctx),
        "planned_locations": _planned_locations(ctx),
        "base_locations": _bases_out(ctx),
        "residence_change_times": _change_times(ctx),
        "temporary_access": _access_periods(ctx),
        "session_preferences": {
            **asdict(Preferences()),
            **(get_setting(ctx.session, SESSION_SETTING) or {}),
        },
        "departure_notice_minutes": get_setting(ctx.session, "departure_notice_minutes"),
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
        if ctx.user_id is None:  # the REST clients (Home Assistant): where it is answered
            item["conversation_id"] = row.conversation_id
            if row.kind == "plan_changes":
                item["details"] = {}
        proposals.append(item)
    return {"proposals": proposals}


class NotificationsIn(Strict):
    unread_only: bool = True
    limit: int = Field(default=20, ge=1)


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
                "due_at": _iso(n.due_at),
                "tag": notification_tag(n),
                # Sent by Lia, not by Home Assistant: it asks something of the user (#36).
                "lia": goes_to_lia(n),
                # A departure alert's status (late, leave_earlier...): how it interrupts on the
                # phone (Home Assistant's integration, #46); None for any other.
                "departure_status": (n.subject or {}).get("alert")
                if n.kind == "departure"
                else None,
                # An update of a trip's notification that is no more urgent: delivered without
                # sound (user's decision of 22/12, issue #6).
                "silent": bool((n.subject or {}).get("silent")),
                # The question a trip's notification asks, its buttons answering in Lia's
                # thread (``thread``, ``text``, ``choices``; issue #6); None for any other.
                "question": (n.subject or {}).get("question"),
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
    "Why the plan is what it is: solver status, completeness, unplanned and late work, missed "
    "deadlines with their capacity, conflicts, unplaced activities, travel issues, what changed "
    "in the last re-plan, and the last rejected attempt. Use it to explain, never invent. "
    + PENDING,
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
    titles = {str(a.id): a.title for a in ctx.session.scalars(select(ActivityRow))}

    def described(plan: dict[str, Any]) -> dict[str, Any]:
        out = dict(plan)
        out["unplanned_minutes"] = {
            titles.get(k, k): v for k, v in plan.get("unplanned_minutes", {}).items()
        }
        for name in ("deadline_misses", "behind_regular_pace"):
            out[name] = [titles.get(k, k) for k in plan.get(name, [])]
        out["deadline_capacity"] = {
            titles.get(k, k): v for k, v in (plan.get("deadline_capacity") or {}).items()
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
    } | _pending(ctx)


@operation(
    "get_sources_status",
    "Health and freshness of automatic jobs (re-plan, departure checks), result of the last "
    "read of a calendar of Home Assistant and latest errors.",
    NoInput,
    mutates=False,
)
def get_sources_status(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    sync = ctx.session.scalars(select(SyncRun).order_by(SyncRun.started_at.desc())).first()
    return {
        "jobs": job_statuses(ctx.session),
        "last_calendar_sync": None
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
    limit: int = Field(default=20, ge=1)
    before: datetime | None = Field(
        default=None, description="Only the changes made before this time (the older ones)"
    )


@operation(
    "get_history",
    "The changes made, newest first: what, by whom (made by hand: ha), when, with the id "
    "undo_change takes. undoable false: undo_first gives the change to undo before it, if any; "
    "without it, it cannot be undone.",
    HistoryIn,
    mutates=False,
)
def get_history(ctx: OpContext, body: HistoryIn) -> dict[str, Any]:
    before = None if body.before is None else _local(body.before, ctx.tz)
    found, more = lines(ctx.session, body.limit, before, preparing=ctx.change_id)
    return {"entries": [_line_out(ctx, line) for line in found], "more": more}


def _line_out(ctx: OpContext, line: Line) -> dict[str, Any]:
    last = line.entries[-1]
    out: dict[str, Any] = {
        "id": str(line.id),
        "at": _iso(last.at),
        "actor": last.actor,
        "text": " ".join(_entry_words(entry) for entry in line.entries),
        "undoable": line.undoable,
    }
    if line.undo_first is not None:
        out["undo_first"] = {
            "id": str(line.undo_first),
            "text": words(ctx.session, line.undo_first),
        }
    if last.undone_at is not None:
        out |= {"undone_at": _iso(last.undone_at), "undone_by": last.undone_by}
    return out


def _entry_words(entry: AuditEntry) -> str:
    """What an entry did; one made before its words were kept: which change it was."""
    if entry.words is not None:
        return entry.words
    if entry.action == "ics_sync":
        return f"Agenda importé : {len(entry.details['changes'])} changement(s)."
    operation = CATALOG.get(entry.action.removeprefix("op:"))  # None: one of an older version
    if entry.action == "proposal_approved":
        label = "changement d'une source accepté"
    else:
        label = "changement du planning" if operation is None else operation.label
    return f"{label[:1].upper()}{label[1:]}."


class UndoIn(Strict):
    change_id: str = Field(description="id of the change (get_history)")


@operation(
    "undo_change",
    "Undo a change of the history (get_history), made by anyone, by hand included: what it "
    "wrote is put back as it was, then the plan is computed again (a movable session may get "
    "another time). A change made since to the same element is undone first. It cannot be redone.",
    UndoIn,
    mutates=True,
    replan=True,
    label="annulation du changement",
)
def undo_change(ctx: OpContext, body: UndoIn) -> dict[str, Any]:
    change = parse_id(body.change_id, "change")
    entries = undo(ctx.session, change, actor=ctx.actor, now=ctx.now)
    ctx.undone.append(change)
    said: dict[bool, list[str]] = {True: [], False: []}
    for entry in entries:
        operation = CATALOG.get(entry.action.removeprefix("op:"))
        said[operation is None or operation.undoable].append(_entry_words(entry))
    return {"undone": " ".join(said[True]), "kept": said[False]}


# --- events ---


LATE_ALLOWED = (
    "Lateness tolerated (default: yes, except races): with a fixed time, Tempo may "
    "plan a journey arriving up to the tolerance (class_tolerance_minutes) late or leaving "
    "that early when that gives a better journey. False: always on time"
)


TRAVEL_TO = (
    "False: the user goes there by their own means (« j'y vais par mes propres moyens »): no "
    "journey there"
)
TRAVEL_BACK = (
    "False: the user goes back by their own means (« je rentre par mes propres moyens »): no "
    "journey back, they are at their base after it and the next journey leaves from there"
)
DEPART_FROM = (
    "The place (id or name, list_places) the journey there leaves from, after the previous "
    "activity, instead of where the user is (« je pars de chez X »)"
)

DAY_MINUTES = 24 * 60
"""The longest session: a session never crosses midnight (the model's days)."""


SPLITTABLE = (
    "Study or task: done in several sessions (true) or in one block (false), from the user's "
    "words, never from its place. Omitted at creation: study in sessions, a task in one "
    "block; a session length asked for splits it, a time given (start) with it makes one "
    "block of it"
)


def _not_classes(source: str) -> str:
    if source == ICAL:
        raise ValueError("ical : la source des cours, écrits par la synchronisation seulement")
    return source


Source = Annotated[
    str,
    Field(
        min_length=1,
        max_length=column_length(ActivityRow.source),
        description="API services only, never in conversation: the service that sends the "
        "element (e.g. coach); with external_id, its own element",
    ),
    AfterValidator(_not_classes),
]
ExternalId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=column_length(ActivityRow.source_ref),
        description="With source: the stable identifier of the element in that service",
    ),
]


class EventIn(Strict):
    title: str | None = Field(
        default=None,
        min_length=1,
        max_length=column_length(ActivityRow.title),
        description="Required, except for study (omitted: study without subject)",
    )
    kind: KINDS = Field(
        default="personal",
        description="study = study work (a subject); task = a task to do (work); training = "
        "sport session (flexible by default, prescribed content in notes, kept verbatim); race "
        "= competition (always fixed); personal = an appointment or an outing",
    )
    scheduling: Literal["fixed", "flexible"] | None = Field(
        default=None,
        description="fixed = imposed time (appointment); flexible = Tempo chooses the time "
        "inside [window_start, window_end]. Asked for a personal event only: a race and an all-day "
        "event are fixed; study and tasks are flexible, a training too unless said fixed",
    )
    start: datetime | None = Field(
        default=None,
        description="Fixed start (or all-day first day). Flexible, only when the user gives a "
        "time: held there by a strict condition (each occurrence, for a series)",
    )
    end: datetime | None = Field(default=None, description="Fixed end (alternative to duration)")
    duration_minutes: int | None = Field(
        default=None,
        gt=0,
        description="Study and tasks: the whole estimated work (unknown: omit, kept but not "
        "planned until given)",
    )
    window_start: datetime | None = Field(
        default=None, description="Study and tasks: not before (default: now)"
    )
    window_end: datetime | None = Field(default=None, description=WORK_UNTIL)
    deadline: date | None = Field(
        default=None,
        description="Study and tasks: last day of the work, included (no work is planned after "
        "it without the user's approval); omitted: no deadline",
    )
    splittable: bool | None = Field(default=None, description=SPLITTABLE)
    session_min_minutes: int | None = Field(
        default=None,
        ge=1,
        le=DAY_MINUTES,
        description=f"Split work: shortest session ({MIN_SESSION_MINUTES} min by default)",
    )
    session_max_minutes: int | None = Field(
        default=None,
        ge=1,
        le=DAY_MINUTES,
        description=f"Split work: longest session, also the preferred one ({SESSION_MINUTES})",
    )
    per: Literal["day", "week", "month"] | None = Field(
        default=None,
        description="Study and tasks: a recurring goal, duration_minutes per day, week or month, "
        "renewed every period and spread over it (e.g. 8 h per week); no deadline",
    )
    all_day: bool = False
    all_day_last_day: date | None = Field(default=None, description="Multi-day all-day event")
    busy: bool = Field(default=True, description="All-day events: False = informative only")
    place_id: str | None = Field(
        default=None,
        description="Where it takes place: a known place's id, name or alias (list_places); "
        "unknown, the answer says how to save it",
    )
    travel_to: bool = Field(default=True, description=TRAVEL_TO)
    travel_back: bool = Field(default=True, description=TRAVEL_BACK)
    depart_from: str | None = Field(default=None, description=DEPART_FROM)
    indoor: bool = Field(default=False, description="Training indoors (darkness then irrelevant)")
    late_allowed: bool | None = Field(default=None, description=LATE_ALLOWED)
    notes: str = Field(default="", max_length=MAX_NOTES_CHARS)
    rrule: str | None = Field(
        default=None,
        max_length=column_length(RecurrenceSeriesRow.rrule),
        description="RFC 5545 RRULE for a recurring event, e.g. FREQ=WEEKLY;BYDAY=TU;COUNT=10",
    )
    part_of: str | None = Field(
        default=None,
        description="The id of a study or task (list_activities): this is a session of it at the "
        "day and time the user gives (start, duration_minutes), its minutes counted in that "
        "work, the rest still placed by Tempo; title and place by default those of the work, notes "
        "its own",
    )
    fixed_sessions: list[str] = Field(
        default=[],
        description="Study and tasks: ids of study or tasks of one block already held at a time, "
        "grouped as the sessions of this new one: they keep their id, time, title, place and "
        "notes, and count in its duration_minutes (the whole work, theirs included)",
    )
    source: Source | None = None
    external_id: ExternalId | None = Field(
        default=None,
        description="With source: the element's identifier in that service. Sent again, it is "
        "updated in place, never duplicated; one the user edited (a time given included), or "
        "one done, partly done, missed or cancelled, is kept and a new version becomes a "
        "proposal. A flexible one without duration, or a race without start (with the window "
        "of its day: window_start, window_end), waits to be confirmed (to_confirm) and the "
        "user is told",
    )
    suggested_day: date | None = Field(
        default=None,
        description="With source: the day the service suggests (a wanted soft condition on its "
        "weekday; Tempo may move it)",
    )
    suggested_time: str | None = Field(
        default=None,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="With suggested_day: the time it suggests (HH:MM), for its duration",
    )
    after: list[str] = Field(
        default=[],
        description="With source: the external ids of its elements this one never starts before "
        "the end of (the service's order; sent before this one)",
    )


def _check_source(body: EventIn) -> None:
    """The fields of a service's element come together, on one activity without a time
    imposed on a flexible one (the service suggests it: ``suggested_time``)."""
    if (body.source is None) != (body.external_id is None):
        raise OpError("source et external_id vont ensemble")
    if body.source is None and (body.suggested_day or body.after):
        raise OpError("suggested_day, after : pour l'élément d'un service (source, external_id)")
    if body.suggested_time and body.suggested_day is None:
        raise OpError("suggested_time : avec suggested_day")
    timed = body.start is not None and body.scheduling != "fixed"
    if body.source is not None and (body.rrule or body.per or timed):
        raise OpError(
            "élément d'un service : une seule activité (ni rrule, ni per), sans heure imposée "
            "si elle est flexible (suggested_time)"
        )


def _event_times(ctx: OpContext, body: EventIn) -> tuple[datetime, datetime, int | None]:
    if body.all_day:
        if body.start is None:
            raise OpError("jour de l'événement journée entière non précisé")
        first = _local(body.start, ctx.tz).astimezone(ctx.tz).date()
        last = body.all_day_last_day or first
        if last < first:
            raise OpError("dernier jour invalide")
        begin = datetime.combine(first, time(0), tzinfo=ctx.tz)
        finish = datetime.combine(last + timedelta(days=1), time(0), tzinfo=ctx.tz)
        return begin, finish, int((finish - begin).total_seconds() // 60)
    # A service's race without its start: to be confirmed (``update_event``) in its window,
    # the day the coach's plan gives it.
    waiting = body.source is not None and body.kind == "race" and body.start is None
    if body.scheduling == "fixed" and not waiting:
        if body.start is None or (body.end is None and body.duration_minutes is None):
            raise OpError("un événement fixe a besoin d'un début et d'une fin ou d'une durée")
        begin = _local(body.start, ctx.tz)
        finish = (
            _local(body.end, ctx.tz)
            if body.end is not None
            else begin + timedelta(minutes=body.duration_minutes or 0)
        )
        return begin, finish, int((finish - begin).total_seconds() // 60)
    if body.duration_minutes is None and body.source is None:
        raise OpError("durée non précisée")
    if body.window_start is None or body.window_end is None:
        what = "une compétition sans départ" if waiting else "un événement flexible"
        raise OpError(f"fenêtre non précisée pour {what}")
    return _local(body.window_start, ctx.tz), _local(body.window_end, ctx.tz), body.duration_minutes


def _coherent(
    tz: ZoneInfo, kind: str, begin: datetime, end: datetime | None, minutes: int | None
) -> None:
    """The window of an activity, whatever writes it (creation, change, the duration it waited
    for): it ends after it begins and, for an event, holds its duration, on the local clock
    (a whole day lasts its 24 h the days the clocks change) or in real time. Work is planned
    up to its deadline: what does not fit is told by the plan."""
    if end is None:
        return
    work = kind in WORK_CATEGORIES
    if utc(end) <= utc(begin):
        raise OpError(
            "échéance avant le début du travail" if work else "la fin doit être après le début"
        )
    wall = end.astimezone(tz).replace(tzinfo=None) - begin.astimezone(tz).replace(tzinfo=None)
    if not work and max(wall, utc(end) - utc(begin)) < timedelta(minutes=minutes or 0):
        raise OpError("fenêtre plus courte que la durée")


def _settle(row: ActivityRow, *, waits: bool = False) -> None:
    """An activity that still counts is planned once it has what planning needs, and waits
    for it until then (``to_confirm``): its duration, and for a fixed one its time (``waits``:
    a race a service sent without its start, still without it). The one rule after a change
    or a reopening; restored, such a race is not known to wait any more (§12)."""
    if row.status not in ACTIVE_STATES:
        return
    row.status = "to_confirm" if row.duration_minutes is None or waits else "active"


def _bounds(
    body: "EventIn | EventUpdateIn", row: ActivityRow | None = None
) -> tuple[int | None, int | None]:
    """The session bounds of work given in ``body`` (over those of ``row``): the shortest and
    the longest session when split (by default ``MIN_SESSION_MINUTES`` and 120 min; a longest
    one asked shorter than the shortest in force lowers it too), (None, None) for one block.
    Split or not: as said (``splittable``), else split
    when a session length is asked for, else as it is (``row``), else the default of its kind
    (user's decision of 23/12: study in sessions, a task in one block; a time given holds one
    block there)."""
    asked = {body.session_min_minutes, body.session_max_minutes} != {None}
    if body.splittable is False and asked:
        raise OpError("séances demandées pour un travail d'un seul bloc")
    if body.splittable is not None or asked:
        split = body.splittable is not False
    elif row is not None:
        split = row.split
    else:
        split = isinstance(body, EventIn) and body.kind == "study" and body.start is None
    if not split:
        return None, None
    high = body.session_max_minutes or (row and row.session_max) or SESSION_MINUTES
    # Not asked for: the default, or the longest session when that one is asked shorter.
    low = body.session_min_minutes or (row and row.session_min) or MIN_SESSION_MINUTES
    if body.session_min_minutes is None:
        # The longest session asked shorter than the shortest one in force: the user's word
        # wins, both take it (never a refusal for a default the user did not choose).
        low = min(low, high)
    if low > high:
        raise OpError("séance la plus courte plus longue que la plus longue")
    return low, high


def _series(
    ctx: OpContext, rule: str, first: datetime, template: dict[str, Any], *, now: datetime
) -> tuple[RecurrenceSeriesRow, list[ActivityRow]]:
    """A new series (an RRULE, or the periods of a recurring goal) and its occurrences."""
    try:
        series = create_series(
            ctx.session,
            rule=rule,
            first_start=first,
            tz=ctx.tz,
            template=template,
            now=now,
            new_id=ctx.new_id,
        )
    except DomainError as exc:
        raise OpError(str(exc)) from exc
    rows = ctx.session.scalars(
        select(ActivityRow)
        .where(ActivityRow.series_id == series.id)
        .order_by(ActivityRow.earliest_start_at)
    )
    return series, list(rows)


def _create_work(ctx: OpContext, body: EventIn) -> dict[str, Any]:
    """Study or a task: work of ``duration_minutes`` (unknown: kept, to confirm), from now or
    ``window_start``, until the end of its deadline day (none: no deadline), in one block or
    split; ``per``: a recurring goal (a series, one occurrence per period)."""
    if body.scheduling == "fixed" or body.all_day or body.rrule:
        raise OpError(
            f"{FLEXIBLE_WORK} (pour une récurrence : un objectif par jour, semaine ou mois)"
        )
    today = ctx.now.astimezone(ctx.tz).date()
    if body.deadline is not None and body.deadline < today:
        raise OpError("échéance déjà passée")
    if body.fixed_sessions and (body.per or body.start or body.duration_minutes is None):
        raise OpError(
            "regrouper des séances : un travail et sa durée totale, sans heure ni période"
        )
    if body.per is not None and (body.deadline or body.window_end):
        raise OpError("un objectif récurrent vise la fin de chaque période : pas d'échéance")
    bounds = _bounds(body)
    values = {
        "title": body.title,
        "kind": body.kind,
        "scheduling": "flexible",
        "duration_minutes": body.duration_minutes,
        "session_min": bounds[0],
        "session_max": bounds[1],
        "place_id": body.place_id,
        "notes": body.notes,
        **_travel(ctx, body),
    }
    if body.per is not None:
        start = period_start(body.per, ctx.now, ctx.tz)
        template = {**values, "per": body.per}
        # A goal created with a time is a goal whose series is then given that time (#41): the
        # one rule of ``_update_series``, each period to come held, the one under way left free.
        held = {} if body.start is None else {"time_minutes": _goal_time(ctx, body.per, body.start)}
        _goal_held({**template, **held})
        series, rows = _series(ctx, RULES[body.per], start, template, now=start)  # this period
        if held:
            update_series(ctx.session, series, held, ctx.now)
        return {
            "series_id": str(series.id),
            "per": body.per,
            "activity": activity_out(rows[0]) if rows else None,
        }
    begin = ctx.now if body.window_start is None else _local(body.window_start, ctx.tz)
    end = (
        end_of_day(body.deadline, ctx.tz)
        if body.deadline is not None
        else None
        if body.window_end is None
        else _local(body.window_end, ctx.tz)
    )
    _coherent(ctx.tz, body.kind, begin, end, body.duration_minutes)
    row, written = _put(
        ctx,
        body,
        {
            **values,
            "earliest_start_at": begin,
            "latest_end_at": end,
            "status": "active" if body.duration_minutes is not None else "to_confirm",
        },
    )
    if body.start is not None:  # a time given (user's decisions of 21/12 and 22/12, #43)
        _at_time(ctx, row, _local(body.start, ctx.tz))
    ctx.session.flush()
    for activity_id in body.fixed_sessions:
        _group(ctx, _work(ctx, activity_id), row)
    grouped: dict[str, Any] = {}
    if body.fixed_sessions:
        grouped = {"grouped_sessions": len(body.fixed_sessions), **_over_work(ctx, row)}
    return {"activity": activity_out(row), **written, **grouped}


def _over_work(ctx: OpContext, task: ActivityRow) -> dict[str, int]:
    """The minutes its sessions set at a time take over the work left, told in the preview."""
    left = remaining(task, logged(ctx.session, [task.id]))
    over = 0 if left is None else set_minutes(ctx.session, [task.id]).get(task.id, 0) - left
    return {"minutes_over_work": over} if over > 0 else {}


def _group(ctx: OpContext, row: ActivityRow, task: ActivityRow) -> None:
    """An activity already in the plan at a time becomes a session of ``task``: what is left of
    it, at the time it is planned at (refused after the task's deadline); its work already logged
    follows."""
    given = given_at(ctx.session, row.id, ctx.tz)
    if given is None or row.split or row.status != "active" or row.series_id or row.part_of:
        raise OpError(
            f"« {row.title} » : seule une étude ou une tâche en cours, d'un seul bloc, tenue à une "
            "heure et hors série devient une séance d'un travail"
        )
    given = row.start_at or given  # its time over, the plan put it elsewhere since
    row.duration_minutes = remaining(row, logged(ctx.session, [row.id]))
    if given + timedelta(minutes=row.duration_minutes or 0) <= ctx.now:
        raise OpError(f"« {row.title} » : horaire déjà passé, donnez-lui d'abord une heure à venir")
    row.earliest_start_at = min(row.earliest_start_at, task.earliest_start_at)
    row.latest_end_at = task.latest_end_at
    row.kind, row.part_of = task.kind, task.id
    row.user_modified = True  # the user's: a service that sent it no longer changes it
    ctx.session.execute(
        update(WorkLogRow).where(WorkLogRow.activity_id == row.id).values(activity_id=task.id)
    )
    _at_time(ctx, row, given)
    ctx.session.flush()


_PART_FIELDS = frozenset(
    {
        *("part_of", "kind", "scheduling", "title", "notes", "start", "end", "duration_minutes"),
        *("place_id", "travel_to", "travel_back", "depart_from", "late_allowed"),
    }
)
OF_ITS_TASK = (
    "échéance, découpage, répétition, travail terminé : sur le travail entier, pas sur une séance"
)


def _open_task(ctx: OpContext, activity_id: str) -> ActivityRow:
    """The study or task a session set at a time is a part of, still open."""
    task = _work(ctx, activity_id)
    if task.part_of is not None:
        raise OpError("c'est déjà une séance d'un travail : ajoutez-la à ce travail")
    if task.status not in ACTIVE_STATES:
        raise OpError(f"travail {_STATUS_WORDS[task.status]} : rouvrez-le d'abord")
    return task


def _create_part(ctx: OpContext, body: EventIn) -> dict[str, Any]:
    """A session of study or of a task at the day and time the user gives (issue #90): an
    activity of one block held there (``_at_time``), whose minutes count in its task."""
    task = _open_task(ctx, body.part_of or "")
    if set(body.model_dump(exclude_defaults=True)) - _PART_FIELDS:
        raise OpError(OF_ITS_TASK)
    begin = None if body.start is None else _local(body.start, ctx.tz)
    minutes = body.duration_minutes
    if minutes is None and begin is not None and body.end is not None:
        minutes = int((_local(body.end, ctx.tz) - begin).total_seconds() // 60)
    if begin is None or minutes is None or minutes <= 0:
        raise OpError("séance d'un travail : jour, heure et durée non précisés")
    if begin + timedelta(minutes=minutes) <= ctx.now:
        raise OpError("horaire déjà passé : le travail déjà fait se déclare en minutes")
    place = task.place_id
    if body.place_id is not None:  # '' = no place
        place = _place(ctx, body.place_id) if body.place_id else None
    # At the place of its task, its journeys are those the user chose for it.
    stated = {"depart_place_id" if n == "depart_from" else n for n in body.model_fields_set}
    names = {"travel_to", "travel_back", "depart_place_id"} - stated
    if place != task.place_id:
        names = set()
    row = ActivityRow(
        id=ctx.new_id(),
        source="assistant",
        part_of=task.id,
        kind=task.kind,
        title=body.title or task.title,
        notes=body.notes,
        scheduling="flexible",
        duration_minutes=minutes,
        place_id=place,
        earliest_start_at=task.earliest_start_at,
        latest_end_at=task.latest_end_at,
        status="active",
        **(_travel(ctx, body) | {name: getattr(task, name) for name in names}),
        **({} if body.late_allowed is None else {"late_allowed": body.late_allowed}),
    )
    ctx.session.add(row)
    _at_time(ctx, row, begin)
    ctx.session.flush()
    return {"activity": activity_out(row), "part_of": task.title, **_over_work(ctx, task)}


def _mode(ctx: OpContext, body: EventIn) -> str | None:
    """Fixed or flexible, asked only when nothing says it: a race and a whole day are fixed, a
    training is flexible, study and tasks too; and what is told once over, with its time,
    took place at that time (fixed), whatever its kind."""
    if body.kind in WORK_CATEGORIES:
        return body.scheduling
    if body.start is not None and body.source is None and not body.rrule and not body.all_day:
        end = body.end or (
            body.duration_minutes and body.start + timedelta(minutes=body.duration_minutes)
        )
        if end and _local(end, ctx.tz) <= ctx.now:
            return "fixed"
    if body.scheduling is not None:
        return body.scheduling
    if body.kind == "race" or body.all_day:
        return "fixed"
    return "flexible" if body.kind == "training" else None


def _put(
    ctx: OpContext, body: EventIn, values: dict[str, Any]
) -> tuple[ActivityRow, dict[str, Any]]:
    """Write the activity ``values`` describe: a new one, or the element of a service
    (``source`` + ``external_id``) created or updated in place (``upsert_from_source``, with
    its suggested day and time and its order ``after``; one to confirm is told to the user).
    Returns it and, for a service, what happened (``outcome``: created, updated, unchanged or
    proposed)."""
    if body.source is None or body.external_id is None:
        row = ActivityRow(id=ctx.new_id(), source="assistant", **values)
        ctx.session.add(row)
        return row, {}
    earlier = {
        str(ref): id_
        for ref, id_ in ctx.session.execute(
            select(ActivityRow.source_ref, ActivityRow.id).where(
                ActivityRow.source == body.source, ActivityRow.source_ref.in_(body.after)
            )
        )
    }
    if unknown := [ref for ref in body.after if ref not in earlier]:
        raise OpError(f"after : élément inconnu de {body.source} : {', '.join(unknown)}")
    origin = digest(body.model_dump_json())
    row, outcome = upsert_from_source(
        ctx.session,
        body.source,
        body.external_id,
        values,
        origin=origin,
        who=f"« {body.source} »",
        day=body.suggested_day,
        at=None if body.suggested_time is None else time.fromisoformat(body.suggested_time),
        after=[earlier[ref] for ref in body.after],
        new_id=ctx.new_id,
    )
    if outcome in ("created", "updated") and row.status == "to_confirm":
        day = "" if body.suggested_day is None else f" ({body.suggested_day:%d/%m})"
        ask_to_confirm(ctx.session, row.id, f"{row.title}{day}", origin)
    return row, {"outcome": outcome}


@operation(
    "create_event",
    "Create an activity: study work or a task (a volume of work, e.g. 15 h of physics before "
    "Friday, in one block or split in sessions, or a recurring goal with per, e.g. 8 h per "
    "week; nothing is planned after its deadline without the user's approval; without a "
    "duration it is kept but not planned), a personal event (fixed appointment, flexible "
    "outing where Tempo picks the time in a window, all-day busy or informative, multi-day, "
    "recurring RRULE), a training (flexible) or a race (fixed). A session of a study or task at a "
    "day and time the user gives: part_of (never another task for it); minutes_over_work: the "
    "sessions set at a time exceed the work left, ask whether its total grows. Never invent a "
    "duration, time or place: ask when unknown.",
    EventIn,
    mutates=True,
    replan=True,
    label="ajout de l'activité",
    undoable=True,
)
def create_event(ctx: OpContext, body: EventIn) -> dict[str, Any]:
    if body.part_of is not None:
        return _create_part(ctx, body)
    body = body.model_copy(update={"scheduling": _mode(ctx, body)})
    _check_source(body)
    if body.place_id is not None:  # '' = no place, as for update_event
        place = _place(ctx, body.place_id) if body.place_id else None
        body = body.model_copy(update={"place_id": place})
    if body.title is None:
        if body.kind != "study":
            raise OpError("titre non précisé")
        body = body.model_copy(update={"title": "Étude"})
    if body.kind in WORK_CATEGORIES:
        return _create_work(ctx, body)
    if body.per or body.deadline or body.splittable is not None or body.fixed_sessions:
        raise OpError(
            "objectif récurrent, échéance, séances regroupées et découpage en séances : pour "
            "l'étude et les tâches seulement"
        )
    if body.scheduling is None:
        raise OpError("heure fixe ou flexible non précisée")
    travel = _travel(ctx, body)
    if body.kind == "race" and (body.scheduling != "fixed" or body.all_day):
        raise OpError("une compétition est toujours fixe : son heure de départ est nécessaire")
    begin, finish, duration = _event_times(ctx, body)
    _coherent(ctx.tz, body.kind, begin, finish, duration)
    scheduling = "fixed" if body.all_day else body.scheduling
    given = None if body.start is None or scheduling == "fixed" else _local(body.start, ctx.tz)
    # Added once over, it is what the user says happened (decision of 23/12): kept as done at
    # its time (``_mode``). Not a series, nor the plan of a service: not the user's word.
    over = finish <= ctx.now
    if over and (body.source is not None or body.rrule):
        raise OpError("l'événement est déjà passé")
    if over and scheduling != "fixed":
        asked = "" if body.start else " : heure à laquelle il a eu lieu non précisée"
        raise OpError(f"l'événement est déjà passé{asked}")
    # Not given: the default of its kind (``ActivityRow.late_allowed``).
    tolerated = {} if body.late_allowed is None else {"late_allowed": body.late_allowed}
    values = {
        "title": body.title,
        "kind": body.kind,
        "scheduling": scheduling,
        "duration_minutes": duration,
        "place_id": body.place_id,
        "notes": body.notes,
        "all_day": body.all_day,
        "busy": body.busy,
        **travel,
        "indoor": body.indoor,
        **tolerated,
    }
    if body.rrule:
        if given is not None:  # each occurrence at that time, its window widened to it
            assert duration is not None  # noqa: S101 - a flexible event has its duration
            begin, finish = min(begin, given), max(finish, given + timedelta(minutes=duration))
            values["time_minutes"] = int((given - begin).total_seconds() // 60)
        template = {**values, "window_minutes": int((finish - begin).total_seconds() // 60)}
        series, rows = _series(ctx, body.rrule, begin, template, now=ctx.now)
        return {
            "series_id": str(series.id),
            "occurrences_created": len(rows),
            "rrule": series.rrule,
            "first": activity_out(rows[0]) if rows else None,
        }
    row, written = _put(
        ctx,
        body,
        {
            **values,
            "earliest_start_at": begin,
            "latest_end_at": finish,
            # Without its duration, or a race without its start (a service's): to confirm.
            "status": "done"
            if over
            else "to_confirm"
            if duration is None or (body.kind == "race" and body.start is None)
            else "active",
        },
    )
    if given is not None:
        _at_time(ctx, row, given)
    ctx.session.flush()
    return {"activity": activity_out(row), **written}


class EventUpdateIn(Strict):
    activity_id: str
    scope: Literal["occurrence", "following", "series"] = Field(
        default="occurrence", description="For recurring events: this one, this and following, all"
    )
    title: str | None = Field(default=None, max_length=column_length(ActivityRow.title))
    start: datetime | None = Field(
        default=None,
        description="Fixed: new start. Flexible: the time the user gives, held there by a "
        "strict condition (source time) that replaces the time given before",
    )
    clear_time: bool = Field(
        default=False,
        description="Frees the time given (with scope following or series: the time of the "
        "series); a start given in the same request applies after",
    )
    duration_minutes: int | None = Field(
        default=None,
        gt=0,
        description="Study and tasks: the whole estimated work. An event: its length (given "
        "to one that waited for it, it is planned)",
    )
    window_start: datetime | None = None
    window_end: datetime | None = Field(default=None, description=WORK_UNTIL)
    deadline: date | None = Field(
        default=None, description="Study and tasks: new last day of the work (included)"
    )
    clear_deadline: bool = Field(default=False, description="Study and tasks: no deadline")
    splittable: bool | None = Field(default=None, description=SPLITTABLE)
    session_min_minutes: int | None = Field(default=None, ge=1, le=DAY_MINUTES)
    session_max_minutes: int | None = Field(default=None, ge=1, le=DAY_MINUTES)
    completed: bool | None = Field(
        default=None,
        description="Study and tasks: True = the user says the work is fully done (or "
        "abandoned): every remaining session is removed, history kept; "
        "False = reopen it",
    )
    scheduling: Literal["fixed", "flexible"] | None = None
    place_id: str | None = Field(
        default=None,
        description="A known place's id, name or alias (list_places); '' = no place any more "
        "(a training without a place takes place at the base in force; other activities "
        "without a place have no journey)",
    )
    travel_to: bool | None = Field(default=None, description=TRAVEL_TO)
    travel_back: bool | None = Field(default=None, description=TRAVEL_BACK)
    depart_from: str | None = Field(default=None, description=f"{DEPART_FROM}; '' = none")
    busy: bool | None = None
    indoor: bool | None = None
    late_allowed: bool | None = Field(default=None, description=LATE_ALLOWED)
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

    notes: str | None = Field(default=None, max_length=MAX_NOTES_CHARS)


_STATUS_WORDS = {
    "active": "active",
    "to_confirm": "à confirmer",
    "done": "terminée",
    "partial": "faite en partie",
    "missed": "manquée",
    "cancelled": "annulée",
}
"""An activity's status or a session's state in the words of an error the user reads."""

IMPORTED_CHANGES = (
    "événement d'un agenda importé (cours compris) : l'agenda fait autorité ; seuls les trajets "
    "(aller, retour, lieu de départ), et pour un cours la présence et l'examen, se modifient"
)


def _activity(ctx: OpContext, activity_id: str) -> ActivityRow:
    """An activity the user may change (never a class: iCal is its authority)."""
    row = ctx.session.get(ActivityRow, parse_id(activity_id, "activity"), with_for_update=True)
    if row is None:
        raise OpError("activité introuvable")
    if row.kind == "class":
        raise OpError(IMPORTED_CHANGES)
    return row


def _class(ctx: OpContext, activity_id: str) -> ActivityRow:
    row = ctx.session.get(ActivityRow, parse_id(activity_id, "activity"), with_for_update=True)
    if row is None or row.kind != "class":
        raise OpError("cours introuvable")
    return row


def _apply_work_changes(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> list[str]:
    """Study or a task: its estimate, deadline, splitting, window start."""
    changed: list[str] = []
    # Its deadline, over the end of its window as at its creation; removed, that end if given.
    end = body.window_end and _local(body.window_end, ctx.tz)
    if body.deadline is not None and not body.clear_deadline:
        end = end_of_day(body.deadline, ctx.tz)
    if end is not None or body.clear_deadline:
        for part in open_parts(ctx.session, row):
            _before(ctx, part, end)
        row.latest_end_at = end
        changed.append("deadline")
    if body.window_start is not None:
        row.earliest_start_at = _local(body.window_start, ctx.tz)
        changed.append("window")
    _coherent(ctx.tz, row.kind, row.earliest_start_at, row.latest_end_at, None)
    if "deadline" in changed:
        end_parts(ctx.session, row)
    if {body.splittable, body.session_min_minutes, body.session_max_minutes} != {None}:
        row.session_min, row.session_max = _bounds(body, row)
        changed.append("sessions")
    if body.start is not None:
        _at_time(ctx, row, _local(body.start, ctx.tz))
        changed.append("start")
    return changed


def _before(ctx: OpContext, part: ActivityRow, end: datetime | None) -> None:
    """A session set at a time never ends after the deadline of its task."""
    held = given_at(ctx.session, part.id, ctx.tz)
    if end and held and held + timedelta(minutes=part.duration_minutes or 0) > end:
        raise OpError(
            f"« {part.title} » est fixée le {held.astimezone(ctx.tz):%d/%m à %H:%M}, après "
            f"l'échéance ({deadline_words(end, ctx.tz)}) : déplacez-la ou retirez-la d'abord, ou "
            "reportez l'échéance"
        )


SPLIT_TIMES = (
    "activité en plusieurs séances : ajoutez-lui une séance à cette heure, ou donnez ses heures "
    "par une condition"
)
"""Split work gets no single time: a session of it does (``_create_part``), or its hours are a
condition of its own (``set_condition``)."""
FLEXIBLE_WORK = (
    "l'étude et les tâches sont flexibles : une heure donnée (start) les tient à cette heure"
)
"""Study and tasks never get a fixed time."""


def _at_time(ctx: OpContext, row: ActivityRow, begin: datetime) -> None:
    """A time given to a flexible activity of one block holds it there (``ops.given_time``: a
    strict condition, user's decisions of 21/12 and 22/12, #43) for its duration, what remains
    due for study or a task (21/12), its window widened to it when the time falls outside (the
    user's word wins); only the deadline of study or a task is never exceeded without the
    user's agreement (refused: pushed back in the same request, it applies first). Split in
    sessions, it gets no single time."""
    if row.split:
        raise OpError(SPLIT_TIMES)
    if row.kind in WORK_CATEGORIES:
        minutes = remaining(row, logged(ctx.session, [row.id]))
        if minutes is not None:
            minutes -= set_minutes(ctx.session, [row.id]).get(row.id, 0)
            if minutes <= 0:
                raise OpError("tout le travail restant a déjà ses séances à une heure donnée")
    else:
        minutes = row.duration_minutes
    if minutes is None:
        raise OpError("durée non précisée")
    end = begin + timedelta(minutes=minutes)
    if row.latest_end_at is not None and end > row.latest_end_at:
        if row.kind in WORK_CATEGORIES:
            raise OpError(
                f"heure après l'échéance ({deadline_words(row.latest_end_at, ctx.tz)}) : "
                "reportez l'échéance dans la même demande"
            )
        row.latest_end_at = end
    row.earliest_start_at = min(row.earliest_start_at, begin)
    given_time(ctx.session, row, begin, minutes, ctx.tz)


def _time_kept(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> None:
    """The time given to the activity, held again from the same time for its new length."""
    given = given_at(ctx.session, row.id, ctx.tz)
    kept = body.start is None and body.duration_minutes is not None and not row.split
    if kept and given and given >= ctx.now:
        _at_time(ctx, row, given)


def _given(ctx: OpContext, body: EventUpdateIn) -> dict[str, Any]:
    """What a change gives of the columns an occurrence and the template of its series share."""
    values = _travel(ctx, body)
    if body.place_id is not None:  # '' = no place any more
        values["place_id"] = body.place_id or None
    names = ("title", "duration_minutes", "busy", "indoor", "late_allowed", "notes")
    return values | {n: value for n in names if (value := getattr(body, n)) is not None}


def _apply_event_changes(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> list[str]:
    given = _given(ctx, body)
    for name, value in given.items():
        setattr(row, name, value)
    changed = list(given)
    row.user_modified = True
    if body.clear_time and given_at(ctx.session, row.id, ctx.tz) is not None:
        set_conditions(ctx.session, row.id, "time", True, [])
        changed.append("start")
    # A fixed one that waits for its time (a service's race) keeps the window of its day.
    waiting = row.status == "to_confirm" and row.scheduling == "fixed"
    if row.kind in WORK_CATEGORIES:
        changed += _apply_work_changes(ctx, row, body)
    else:
        changed += _apply_time_changes(ctx, row, body, waiting)
    _time_kept(ctx, row, body)
    _coherent(ctx.tz, row.kind, row.earliest_start_at, row.latest_end_at, row.duration_minutes)
    _settle(row, waits=waiting and "start" not in changed)
    return changed


def _apply_time_changes(
    ctx: OpContext, row: ActivityRow, body: EventUpdateIn, waiting: bool
) -> list[str]:
    """The time of an event: its start (fixed: moved; flexible: the time given, held there), its
    mode, its window."""
    changed: list[str] = []
    assert row.latest_end_at is not None  # noqa: S101 - an event has its window
    if row.kind == "race" and body.scheduling == "flexible":
        raise OpError("une compétition est toujours fixe")
    duration = timedelta(minutes=row.duration_minutes or 0)
    window = {body.window_start, body.window_end} != {None}
    if body.scheduling not in (None, row.scheduling):
        if body.scheduling == "fixed":
            # A fixed activity needs its imposed time: given now, or the one already planned.
            chosen = body.start or row.start_at
            if chosen is None:
                raise OpError("indiquez l'heure à laquelle l'activité devient fixe")
            begin = _local(chosen, ctx.tz)
            row.earliest_start_at, row.latest_end_at = begin, begin + _length(row)
            set_conditions(ctx.session, row.id, "time", True, [])  # no longer held
            row.place(None)
        elif not window:
            raise OpError("indiquez la fenêtre dans laquelle Tempo peut la placer")
        row.scheduling = body.scheduling
        changed.append("scheduling")
    elif body.start is not None:
        begin = _local(body.start, ctx.tz)
        if row.scheduling == "fixed":
            if waiting and not row.earliest_start_at <= begin < row.latest_end_at:
                raise OpError("le départ doit être le jour de la course")
            row.earliest_start_at, row.latest_end_at = begin, begin + _length(row)
        else:
            _at_time(ctx, row, begin)
        changed.append("start")
    elif body.duration_minutes is not None and row.scheduling == "fixed" and not waiting:
        row.latest_end_at = row.earliest_start_at + duration
    if window:
        begin = _local(body.window_start or row.earliest_start_at, ctx.tz)
        finish = _local(body.window_end or row.latest_end_at, ctx.tz)
        row.earliest_start_at, row.latest_end_at = begin, finish
        changed.append("window")
    # Its duration is judged once the time given is held again (``_apply_event_changes``).
    _coherent(ctx.tz, row.kind, row.earliest_start_at, row.latest_end_at, None)
    # Over, an event keeps its time: the rest of it is still corrected (its title, its notes).
    timed = changed or body.duration_minutes is not None or body.restore
    if timed and row.latest_end_at <= ctx.now:
        raise OpError("horaire déjà passé : donnez un jour ou une fenêtre à venir")
    return changed


def _length(row: ActivityRow) -> timedelta:
    """The length of an activity given an imposed time: it needs its duration."""
    if row.duration_minutes is None:
        raise OpError("durée non précisée")
    return timedelta(minutes=row.duration_minutes)


def _template_changes(ctx: OpContext, body: EventUpdateIn, row: ActivityRow) -> dict[str, Any]:
    """The fields of a series template the update gives (its time aside): those of an
    occurrence, the session bounds of its work and its mode."""
    values: dict[str, Any] = {}
    if {body.splittable, body.session_min_minutes, body.session_max_minutes} != {None}:
        values["session_min"], values["session_max"] = _bounds(body, row)
    values |= _given(ctx, body)
    if body.scheduling is not None:
        values["scheduling"] = body.scheduling
    return values


@operation(
    "update_event",
    "Modify or move an activity (study, task, personal event, training). For a recurring "
    "event or goal choose scope occurrence / following / series. Moving a training changes only "
    "its day/time, never its prescribed content. Races are fixed. Study and tasks: estimate "
    "(duration_minutes), deadline, splitting, or completed when the user says the work is done "
    "(log_work for progress). An activity that waits to be confirmed (to_confirm) is planned "
    "once given what it lacks: its duration, and for a race its start, on its day. A cancelled "
    "activity is restored (restore) rather than "
    "recreated, so its content is kept. A time (start) given to a flexible activity of one "
    "block (each occurrence, for a series; each period to come, at that day and time, for a "
    "recurring goal) holds it there by a strict condition (get_rules, "
    "source time), which replaces the time given before; delete_condition frees it. A class or "
    "another event of an imported calendar: only its journeys "
    "(travel_to, travel_back, depart_from), for this occurrence or its series.",
    EventUpdateIn,
    mutates=True,
    replan=True,
    label="modification de l'activité",
    undoable=True,
)
def update_event(ctx: OpContext, body: EventUpdateIn) -> dict[str, Any]:
    row = ctx.session.get(ActivityRow, parse_id(body.activity_id, "activity"), with_for_update=True)
    if row is None:
        raise OpError("activité introuvable")
    if row.source == ICAL:
        return _update_imported(ctx, row, body)
    if body.place_id:
        body = body.model_copy(update={"place_id": _place(ctx, body.place_id)})
    split = {body.splittable, body.session_min_minutes, body.session_max_minutes} != {None}
    work_only = [
        name
        for name, given in (
            ("échéance", body.deadline is not None or body.clear_deadline),
            ("découpage en séances", split),
            ("travail terminé", body.completed is not None),
        )
        if given
    ]
    if work_only and row.kind not in WORK_CATEGORIES:
        raise OpError(f"{', '.join(work_only)} : pour l'étude et les tâches seulement")
    if row.part_of is not None:
        if work_only or body.window_start or body.window_end:
            raise OpError(OF_ITS_TASK)
        if body.restore:
            row.latest_end_at = _open_task(ctx, str(row.part_of)).latest_end_at
            if body.start is None:
                _before(ctx, row, row.latest_end_at)
    if body.completed is False and row.status == "done":
        row.status = "active"  # reopened, with the other changes given (``_settle``)
    if body.restore and row.status == "cancelled":
        row.status = "active"
    elif row.status not in ACTIVE_STATES:
        raise OpError(
            f"activité {_STATUS_WORDS[row.status]} : non modifiable "
            "(seule une activité annulée se restaure)"
        )
    elif body.restore:  # not cancelled: nothing to restore, the rest of the request applies
        body = body.model_copy(update={"restore": False})
    if body.scheduling == "fixed" and row.kind in WORK_CATEGORIES:
        raise OpError(FLEXIBLE_WORK)  # whatever the scope: one activity, or its series (#41)
    if row.series_id is None or body.scope == "occurrence" or body.completed:
        # An occurrence changed alone keeps its changes (``user_modified``): never rebuilt.
        deadline = row.latest_end_at if row.kind in WORK_CATEGORIES else None
        changed = _apply_event_changes(ctx, row, body)
        if not body.completed:
            # A deadline pushed back or removed is exceeded, named in a preview (08/12).
            exceeded = {}
            if deadline and (row.latest_end_at is None or row.latest_end_at > deadline):
                exceeded = {"deadline_exceeded": deadline.isoformat()}
            over: dict[str, int] = {}
            if "duration_minutes" in changed and row.kind in WORK_CATEGORIES:
                task = row
                if row.part_of is not None:
                    task = ctx.session.get_one(ActivityRow, row.part_of)
                over = _over_work(ctx, task)
            return {
                "activity": activity_out(row),
                "changed": changed,
                "restored": body.restore,
                **exceeded,
                **over,
            }
        cancelled = close(ctx.session, row, "done")  # the changes given, then done
        return {"activity": activity_out(row), "changed": changed, "cancelled_sessions": cancelled}
    try:
        return _update_series(ctx, row, body)
    except DomainError as exc:
        raise OpError(str(exc)) from exc


def _update_imported(ctx: OpContext, lesson: ActivityRow, body: EventUpdateIn) -> dict[str, Any]:
    """An event of an imported calendar, a class included: only its journeys change, on this
    occurrence, or on the following ones or all of its series (its feed and UID); an occurrence
    the sync adds later takes those of the latest one (``sync.ics_repository``)."""
    given = set(body.model_dump(exclude_defaults=True)) - {"activity_id", "scope"}
    if lesson.status == "cancelled":
        raise OpError("événement introuvable")
    if not given or given - {"travel_to", "travel_back", "depart_from"}:
        raise OpError(IMPORTED_CHANGES)
    values = _travel(ctx, body)
    rows = [lesson]
    if body.scope != "occurrence":
        query = select(ActivityRow).where(ActivityRow.in_series(lesson.source_ref))
        if body.scope == "following":
            query = query.where(ActivityRow.earliest_start_at >= lesson.earliest_start_at)
        rows = list(ctx.session.scalars(query))
    for row in rows:
        for name, value in values.items():
            setattr(row, name, value)
    return {"activity": activity_out(lesson), "changed": list(values), "occurrences": len(rows)}


def _update_series(ctx: OpContext, row: ActivityRow, body: EventUpdateIn) -> dict[str, Any]:
    """A change to a whole series, or to this and the following occurrences, told by what
    they share (``series``, ``_shared``), the fields it changes (``changed``, ``start`` for
    the time) and its ``scope``."""
    series = ctx.session.get(RecurrenceSeriesRow, row.series_id)
    if series is None:
        raise OpError("série introuvable")
    if body.clear_deadline or {body.window_start, body.window_end, body.deadline} != {None}:
        raise OpError("fenêtre, échéance : pour une occurrence à la fois, pas pour toute une série")
    changes = _template_changes(ctx, body, row)
    told = {
        "scope": body.scope,
        "changed": [*changes, *(["start"] if body.start is not None or body.clear_time else [])],
        "per": series.template.get("per"),
    }
    if body.clear_time:
        changes["time_minutes"] = None  # the time of the series removed: free again
    per: str | None = series.template.get("per")
    goal = per is not None  # a recurring goal keeps its periods
    if per is not None and body.start is not None:
        changes["time_minutes"] = _goal_time(ctx, per, body.start)
    template = {**series.template, **changes}
    _goal_held(template)
    moved = body.start is not None and not goal
    # As for one occurrence: a length given to a flexible one not held at a time fits its window.
    free = template.get("scheduling") == "flexible" and template.get("time_minutes") is None
    window = int(template.get("window_minutes") or 0)
    if free and not goal and not moved and 0 < window < (body.duration_minutes or 0):
        raise OpError("fenêtre plus courte que la durée")
    if template.get("scheduling") == "fixed":
        changes["time_minutes"] = None  # no longer held: at its own time
    following, begun = body.scope == "following", _begun(row, ctx.now, goal=goal)
    over = row.latest_end_at is not None and row.latest_end_at <= ctx.now
    # Begun, the one chosen keeps its time and takes the rest; over, it stays as it is.
    alone = body
    if begun:
        timeless: dict[str, Any] = {"start": None, "clear_time": False, "scheduling": None}
        length = timedelta(minutes=body.duration_minutes or 0)
        if row.scheduling == "fixed" and row.earliest_start_at + length <= ctx.now:
            timeless["duration_minutes"] = None  # already longer than that
        alone = body.model_copy(update=timeless)
    kept = begun and (over or not _template_changes(ctx, alone, row))
    if series.ended_at is not None or not starts_from(series, ctx.now):
        timed = body.start is not None or body.clear_time
        if (begun and (kept or timed)) if following else (begun or row.user_modified):
            raise OpError("série sans occurrence à venir : rien à modifier")
    first = None
    if moved and body.start is not None:
        first = _local(body.start, ctx.tz)
        if following and not begun and first < ctx.now:
            raise OpError("horaire déjà passé : donnez une heure à venir")
        changes["shift_minutes"] = _series_shift(ctx, series, row, first, begun=begun)
        if template.get("scheduling") == "flexible":
            changes["time_minutes"] = 0  # a time given: each occurrence held there (#43)
    whole = series
    if following:
        series = split_series(ctx.session, series, row.occurrence_key or "", ctx.now)
    updated = update_series(ctx.session, series, changes, ctx.now)
    expand_series(ctx.session, series, ctx.now, ctx.new_id)
    # The one chosen, when not rebuilt with the others: begun, its window open or changed alone.
    own = row.user_modified
    apart = own or row.earliest_start_at < ctx.now
    if apart and not kept and (following or not (begun or own)):
        _apply_event_changes(ctx, row, alone)
        row.user_modified = own  # changed with its series
        updated += 1
    if begun and (following or moved):  # told from the first one to come
        first = ctx.session.scalar(
            select(func.min(ActivityRow.earliest_start_at)).where(
                ActivityRow.series_id == series.id,
                ActivityRow.status == "active",
                ActivityRow.user_modified.is_(False),
                ActivityRow.earliest_start_at >= ctx.now,
            )
        )
    elif following and not moved:
        first = row.earliest_start_at
    return {
        **({} if series is whole else {"previous_series_id": str(whole.id)}),
        "series_id": str(series.id),
        "occurrences_updated": updated,
        "series": _shared(series.template, first),
        **told,
    }


def _begun(row: ActivityRow, now: datetime, *, goal: bool) -> bool:
    """Whether an occurrence of a series has begun: a period of a goal or a fixed event, at its
    start; a flexible event at its planned time, its window being open before."""
    if goal or row.scheduling == "fixed":
        return row.earliest_start_at < now
    over = row.latest_end_at is not None and row.latest_end_at <= now
    return over or (row.start_at is not None and row.start_at < now)


def _series_shift(
    ctx: OpContext, series: RecurrenceSeriesRow, row: ActivityRow, start: datetime, *, begun: bool
) -> int:
    """How far a time given to a series moves it from its rule, in minutes on the local clock:
    the time is that of the occurrence chosen or, once begun, of the one of the nearest day."""
    key, local = row.occurrence_key or "", start.astimezone(ctx.tz)
    if begun:
        year = timedelta(days=366)
        near = occurrences(series, start - year, start + year)
        key = min(
            near,
            key=lambda o: (abs(o.start.date() - local.date()), o.key != key, abs(o.start - local)),
            default=Occurrence(key, start),
        ).key
    wall = local.replace(tzinfo=None) - datetime.fromisoformat(key)
    return int(wall.total_seconds() // 60)


def _goal_time(ctx: OpContext, per: str, start: datetime) -> int:
    """The time given to a whole recurring goal, in minutes after the start of its period on
    the local clock (``time_minutes``): the same day and hour in each period."""
    begin = _local(start, ctx.tz).astimezone(ctx.tz)
    wall = begin.replace(tzinfo=None) - period_start(per, begin, ctx.tz).replace(tzinfo=None)
    return int(wall.total_seconds() // 60)


GOAL_TIME = (
    "heure hors de la période de l'objectif : elle doit finir dans chaque période (pour un "
    "objectif par mois, le 28 au plus tard)"
)


def _goal_held(template: dict[str, Any]) -> None:
    """A recurring goal held at a time (``time_minutes``) follows the rule of one occurrence
    (#41, decisions of the user, 23/12): split in sessions, it gets no single time; of one
    block, its time ends within every period, each being the deadline of its occurrence
    (``SHORTEST_PERIOD``: no day a shorter month lacks). Judged on the template, so whatever
    the request changes: its time, its length or its splitting."""
    offset = template.get("time_minutes")
    if template.get("per") is None or offset is None:
        return
    if template.get("session_min") is not None:
        raise OpError(SPLIT_TIMES)
    if template.get("duration_minutes") is None:
        raise OpError("durée non précisée")
    if offset + int(template.get("duration_minutes") or 0) > SHORTEST_PERIOD[template["per"]]:
        raise OpError(GOAL_TIME)


def _shared(template: dict[str, Any], first: datetime | None = None) -> dict[str, Any]:
    """What the occurrences of a series share, in the fields of ``activity_out``: title, kind,
    duration, journeys and, from ``first`` when they move, their window."""
    duration = template.get("duration_minutes") or 0
    shared = {
        "title": template.get("title"),
        "kind": template.get("kind"),
        "scheduling": template.get("scheduling"),
        "duration_minutes": duration,
        "travel_to": template.get("travel_to", True),
        "travel_back": template.get("travel_back", True),
        "depart_from": template.get("depart_place_id"),
    }
    if first is not None:
        shared["window_start"] = first.isoformat()
        shared["window_end"] = (first + timedelta(minutes=duration)).isoformat()
    return shared


class CancelEventIn(Strict):
    activity_id: str
    scope: Literal["occurrence", "following", "series"] = "occurrence"


@operation(
    "cancel_event",
    "Cancel an activity (kept in history; study or a task abandoned: its remaining sessions "
    "go; one of its fixed_sessions, by its own id: only that session, its minutes placed again "
    "by Tempo), or a recurring event's occurrence / following / whole series. A class or another "
    "event of an imported calendar cannot be cancelled here (its calendar is the authority).",
    CancelEventIn,
    mutates=True,
    replan=True,
    label="annulation de",
    undoable=True,
)
def cancel_event(ctx: OpContext, body: CancelEventIn) -> dict[str, Any]:
    row = _activity(ctx, body.activity_id)
    if row.source == ICAL:  # its calendar would bring it back at the next read
        raise OpError(IMPORTED_CHANGES)
    if row.status not in ACTIVE_STATES:
        raise OpError(f"activité déjà {_STATUS_WORDS[row.status]}")
    if row.series_id is None or body.scope == "occurrence":
        shown = activity_out(row)  # as it was planned: which one is cancelled
        close(ctx.session, row, "cancelled")
        return {"cancelled": 1, "title": row.title, "activity": shown}
    series = ctx.session.get(RecurrenceSeriesRow, row.series_id)
    if series is None:
        raise OpError("série introuvable")
    if body.scope == "series":
        cancelled = cancel_series(ctx.session, series, ctx.now)
        return {"cancelled": cancelled, "title": row.title, "scope": "series"}
    count = select(func.count()).where(
        ActivityRow.series_id == series.id, ActivityRow.status == "cancelled"
    )
    before = ctx.session.scalar(count) or 0
    end_series_before(ctx.session, series, row.occurrence_key or "", ctx.now)
    after = ctx.session.scalar(count) or 0
    return {
        "cancelled": after - before,
        "activity": activity_out(row),
        "scope": "following",
    }


class SourceElementIn(Strict):
    source: Source
    external_id: ExternalId


@operation(
    "delete_event",
    "API services only, never in conversation: delete the element a service sent (source + "
    "external_id) with its sessions; the order of its other elements no longer refers to it. "
    "One the user edited (a time or a session given included), or one done, partly done, missed or "
    "cancelled, is kept (kept: true) and the user is told; one unknown or already deleted: "
    "nothing to do (outcome: absent).",
    SourceElementIn,
    mutates=True,
    replan=True,
    label="suppression de",
    undoable=True,
)
def delete_event(ctx: OpContext, body: SourceElementIn) -> dict[str, Any]:
    row = ctx.session.scalars(
        select(ActivityRow)
        .where(ActivityRow.source == body.source, ActivityRow.source_ref == body.external_id)
        .with_for_update()
    ).one_or_none()
    if row is None:
        return {"outcome": "absent"}
    parts = select(ActivityRow.id).where(ActivityRow.part_of == row.id).limit(1)
    if protected(row) or ctx.session.scalar(parts) is not None:  # its sessions are the user's
        notify(
            ctx.session,
            "coach_plan_conflict",
            "Élément protégé gardé",
            f"« {body.source} » a retiré « {row.title} » : gardé, car vous l'avez modifié, "
            "déclaré ou annulé.",
            f"source_removed:{row.id}",
        )
        return {"activity": activity_out(row), "kept": True}
    deleted = {"deleted": str(row.id), "title": row.title}
    delete_activity(ctx.session, row)
    return deleted


def _session_row(ctx: OpContext, target: str) -> PlanItemRow | None:
    """The session ``block:<id>`` (or its bare id), locked for the update."""
    row = ctx.session.get(PlanItemRow, parse_id(target, "block"), with_for_update=True)
    return row if row is not None and row.kind == "session" else None


class ReportIn(Strict):
    activity_id: str
    outcome: Literal["done", "partial", "missed"]
    actual_minutes: int | None = Field(default=None, ge=1)


@operation(
    "report_activity",
    "Record that an activity (training, event, the session under way or just ended of study "
    "or a task) was done, partly done or missed. Never assumed from the clock: only what the "
    "user says. A training or an event done before its planned time is reported done too (an "
    "event that was never planned: create_event at its past time, kept as done). A training "
    "or an event already reported is reported again: the last report "
    "counts. Study or a task already closed is corrected in minutes (log_work).",
    ReportIn,
    mutates=True,
    replan=True,
    label="compte rendu de",
    undoable=True,
)
def report_activity(ctx: OpContext, body: ReportIn) -> dict[str, Any]:
    row = _activity(ctx, body.activity_id)
    if row.status == "cancelled":
        raise OpError("activité déjà annulée")
    started = sorted(
        (s for s in row.sessions if s.state == "planned" and s.start_at <= ctx.now),
        key=lambda s: s.start_at,
    )
    if row.kind in WORK_CATEGORIES:
        if row.status not in ACTIVE_STATES:
            raise OpError(
                f"activité déjà {_STATUS_WORDS[row.status]} : "
                "pour corriger le travail fait, déclarez-le en minutes"
            )
        if not started:
            raise OpError(
                "séance pas encore commencée : rien à déclarer (du travail déjà fait se déclare "
                "en minutes)"
            )
        if body.outcome == "partial" and body.actual_minutes is None:
            raise OpError("travail partiel : minutes faites non précisées")
        current = started[-1]
        if body.outcome == "missed":
            current.state = "missed"
            if row.part_of is not None:  # its task places its minutes again
                close(ctx.session, row, "missed")
        else:
            try:
                complete_block(ctx.session, current, ctx.now, body.actual_minutes)
            except DomainError as exc:
                raise OpError(str(exc)) from exc
        return {"activity": activity_out(row), "outcome": body.outcome}
    reported = row.status in REPORTED  # reported again: the last report counts (22/12)
    if not reported and (row.start_at is None or row.start_at > ctx.now):
        # Done before its time is done (decision of 23/12) and the session planned for it is
        # no longer needed; not begun, nothing of it can be missed.
        if body.outcome == "missed":
            raise OpError("activité pas encore commencée : rien à déclarer")
        close(ctx.session, row, body.outcome)
    row.status = body.outcome
    for item in row.sessions:
        if item in started or item.state in REPORTED:
            item.state = body.outcome
    return {"activity": activity_out(row), "outcome": body.outcome}


# --- work ---


class WorkIn(Strict):
    activity_id: str | None = Field(default=None, description="Study or a task")
    block_id: str | None = Field(default=None, description="Session done (all or part)")
    minutes: int | None = Field(default=None, description="Negative = correction")
    note: str = Field(default="", max_length=MAX_NOTES_CHARS)
    idempotency_key: str | None = Field(
        default=None, max_length=column_length(WorkLogRow.idempotency_key) - len("user:")
    )


@operation(
    "log_work",
    "Record work actually done on study or a task: a session (fully, or minutes of it) or "
    "minutes on the activity. A negative value corrects an earlier report. The work left is "
    "recomputed from the log; reaching the estimate completes it.",
    WorkIn,
    mutates=True,
    replan=True,
    label="travail enregistré sur",
    undoable=True,
)
def log_work(ctx: OpContext, body: WorkIn) -> dict[str, Any]:
    key = None if body.idempotency_key is None else f"user:{body.idempotency_key}"
    sent = select(ActivityRow).join(WorkLogRow).where(WorkLogRow.idempotency_key == key)
    if key and (known := ctx.session.scalar(sent)) is not None:  # the same request again
        return {"logged_minutes": 0, "duplicate": True, "activity": activity_out(known)}
    try:
        if body.block_id is not None:
            block = _session_row(ctx, body.block_id)
            if block is None:
                raise OpError("séance introuvable")
            if block.state in ("done", "partial"):
                raise OpError(f"séance déjà déclarée ({_STATUS_WORDS[block.state]})")
            row = _work(ctx, str(block.activity_id))
            if body.minutes is None or not _ahead(ctx, row, body.minutes):
                worked = complete_block(ctx.session, block, ctx.now, body.minutes)
                return {"logged_minutes": worked, "activity": activity_out(row)}
        elif body.activity_id is None or not body.minutes:
            raise OpError("indiquez une activité et une durée, ou une séance")
        else:
            row = _work(ctx, body.activity_id)
        minutes = body.minutes
        part = None
        if row.part_of is not None:  # logged on its task
            part = row if _ahead(ctx, row, minutes) else None
            block = next((s for s in row.shown if s.state in ("planned", "missed")), None)
            if part is None and block is not None and minutes > 0:  # once per session
                complete_block(ctx.session, block, ctx.now, minutes, key=key, note=body.note)
                return {"logged_minutes": minutes, "activity": activity_out(row)}
            row = ctx.session.get_one(ActivityRow, row.part_of)
        inserted = record_work(ctx.session, row, minutes, now=ctx.now, key=key, note=body.note)
        if part is not None and inserted and part.status == "active":
            held = given_at(ctx.session, part.id, ctx.tz)
            part.duration_minutes = (part.duration_minutes or 0) - minutes
            if held is not None:
                _at_time(ctx, part, held)
    except DomainError as exc:
        raise OpError(str(exc)) from exc
    return {
        "logged_minutes": minutes if inserted else 0,
        "duplicate": not inserted,
        "activity": activity_out(row),
    }


def _ahead(ctx: OpContext, row: ActivityRow, minutes: int) -> bool:
    """Some of the work of a session set at a time still to come, done already: the session keeps
    its time, for what is left of it."""
    if row.part_of is None or row.status != "active":
        return False
    held = given_at(ctx.session, row.id, ctx.tz)
    return held is not None and held > ctx.now and 0 < minutes < (row.duration_minutes or 0)


def _work(ctx: OpContext, activity_id: str) -> ActivityRow:
    row = _activity(ctx, activity_id)
    if row.kind not in WORK_CATEGORIES:
        raise OpError(
            "travail en minutes : seulement pour l'étude et les tâches (une autre activité se "
            "déclare faite, faite en partie ou manquée)"
        )
    return row


# --- places, rules, location ---


class PlaceIn(Strict):
    place_id: str = Field(pattern=r"^[a-z0-9_]{1,50}$")
    name: str | None = Field(
        default=None,
        min_length=1,
        max_length=column_length(PlaceRow.name),
        description="Required for a new place",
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
        max_length=column_length(PlaceRow.motis_stop_id),
        description="Copy only the MOTIS stop ID from the geocoder result confirmed by the user",
    )
    add_aliases: list[str] = Field(
        default_factory=list,
        description="Aliases to add (e.g. iCal location texts); the others are kept. For a "
        "university room (« NiDeVinci.Vaughan »), give its building code, the part before the "
        "dot (« NiDeVinci »): the synchronisation places the classes by their building",
    )
    remove_aliases: list[str] = Field(
        default_factory=list, description="Aliases to remove (list_places gives the current ones)"
    )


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
    if row is not None and row.zone is not None:
        stated = {"name": body.name, "latitude": body.latitude, "longitude": body.longitude}
        if any(value is not None and value != getattr(row, key) for key, value in stated.items()):
            raise OpError(_in_home_assistant(row))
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
    ctx.session.add(row)
    ctx.session.flush()
    saved: dict[str, Any] = {"place_id": body.place_id, "name": row.name}
    if body.add_aliases or body.remove_aliases:
        saved["aliases"] = _change_aliases(ctx, row.id, body.add_aliases, body.remove_aliases)
    return saved


def _in_home_assistant(row: PlaceRow) -> str:
    """Why a place of a zone is not changed here (issue #34): Home Assistant owns it."""
    return (
        f"{row.name} est la zone {row.zone} de Home Assistant : son nom, sa position et son rayon "
        "se modifient dans Home Assistant (Paramètres, Zones) ; ici, seulement ses alias, son "
        "arrêt et ses accès"
    )


def _change_aliases(ctx: OpContext, place_id: str, add: list[str], remove: list[str]) -> list[str]:
    """Removes then adds the given aliases, stored like the texts they translate
    (``normalise``); the place's aliases afterwards."""
    gone = {normalise(alias) for alias in remove}
    new = {normalise(alias) for alias in add} - {""}
    owners = select(PlaceAliasRow.alias, PlaceRow.name).join(
        PlaceRow, PlaceRow.id == PlaceAliasRow.place_id
    )
    taken = dict(
        ctx.session.execute(
            owners.where(PlaceAliasRow.alias.in_(new), PlaceAliasRow.place_id != place_id)
        )
        .tuples()
        .all()
    )
    if taken:
        alias = min(taken)
        raise OpError(f"alias « {alias} » déjà utilisé par {taken[alias]}")
    mine = select(PlaceAliasRow.alias).where(PlaceAliasRow.place_id == place_id)
    current = set(ctx.session.scalars(mine))
    if dropped := (current & gone) - new:
        ctx.session.execute(
            delete(PlaceAliasRow).where(
                PlaceAliasRow.place_id == place_id, PlaceAliasRow.alias.in_(dropped)
            )
        )
    ctx.session.add_all(PlaceAliasRow(alias=a, place_id=place_id) for a in new - current)
    ctx.session.flush()
    return sorted((current - gone) | new)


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
    text: str = Field(min_length=1, description="Address or place exactly as the user said it")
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
    near = directory.resolve(body.near_place_id) if body.near_place_id else None
    if body.near_place_id is not None and near is None:
        raise OpError("lieu de référence inconnu")
    geocode = getattr(ctx.routing, "geocode", None)
    if geocode is None:
        return {"status": "unavailable", "detail": "recherche d'adresse indisponible"}
    near = near or base_place(ctx.session, ctx.now.astimezone(ctx.tz).date(), directory)
    try:
        matches = geocode(body.text, near=None if near is None else near.coordinates)
    except RoutingUnavailableError as exc:
        return {"status": "unavailable", "detail": f"recherche d'adresse indisponible : {exc}"}
    except RoutingRefusedError as exc:
        return {"status": "refused", "detail": f"recherche d'adresse refusée : {exc}"}
    if not matches:
        return {
            "status": "not_found",
            "detail": "aucune adresse correspondante",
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
    "answer lists what to change first; nothing is removed silently. In one batch, change "
    "those uses in earlier steps: the steps run in order.",
    PlaceIdIn,
    mutates=True,
    replan=True,
    label="suppression du lieu",
)
def delete_place(ctx: OpContext, body: PlaceIdIn) -> dict[str, Any]:
    row = ctx.session.get(PlaceRow, body.place_id)
    if row is None:
        raise OpError("lieu introuvable")
    if row.zone is not None:
        raise OpError(_in_home_assistant(row))
    uses = place_uses(ctx.session, body.place_id, ctx.now, ctx.tz)
    if uses:
        raise OpError("lieu encore utilisé (" + " ; ".join(uses) + ") : modifiez-les d'abord")
    # What remains (past dated data, its own access point) is never a use: it goes with it.
    ctx.session.execute(delete(PlannedLocationRow).where(PlannedLocationRow.place_id == row.id))
    ctx.session.execute(delete(PlaceAccessRow).where(_access_of(row.id)))
    ctx.session.delete(row)
    return {"deleted": body.place_id}


def _access_of(place_id: str) -> ColumnElement[bool]:
    """Access points (permanent or dated) leaving from or reached at ``place_id``."""
    return or_(PlaceAccessRow.place_id == place_id, PlaceAccessRow.access_place_id == place_id)


def place_uses(session: Session, place_id: str, now: datetime, tz: ZoneInfo) -> list[str]:
    """What still refers to a place (deleting it would silently change or drop these)."""
    uses: list[str] = []
    base = select(BaseLocationRow.id).where(BaseLocationRow.place_id == place_id).limit(1)
    if session.scalar(base) is not None:
        uses.append("résidence (lieu de base)")
    uses += [
        f"point d'accès de {name}"
        for name in session.scalars(
            select(PlaceRow.name)
            .join(PlaceAccessRow, PlaceAccessRow.place_id == PlaceRow.id)
            .where(PlaceAccessRow.access_place_id == place_id, PlaceAccessRow.start_at.is_(None))
        )
    ]
    titles = list(
        session.scalars(
            select(ActivityRow.title).where(
                or_(ActivityRow.place_id == place_id, ActivityRow.depart_place_id == place_id),
                ActivityRow.status.in_(ACTIVE_STATES),
                or_(ActivityRow.ends_after(now), ActivityRow.kind.in_(WORK_CATEGORIES)),
            )
        )
    )
    if titles:
        uses.append("activités : " + ", ".join(titles[:5]))
    # Occurrences beyond the materialised horizon come from the template.
    series = [
        str(row.template.get("title", "Événement"))
        for row in session.scalars(
            select(RecurrenceSeriesRow).where(
                RecurrenceSeriesRow.ended_at.is_(None),
                or_(
                    RecurrenceSeriesRow.template.contains({"place_id": place_id}),
                    RecurrenceSeriesRow.template.contains({"depart_place_id": place_id}),
                ),
            )
        )
        if starts_from(row, now)
    ]
    if series:
        uses.append("séries : " + ", ".join(series[:5]))
    trips = select(ConditionRow.id).where(
        or_(
            ConditionRow.criteria.contains({"from_place": place_id}),
            ConditionRow.criteria.contains({"to_place": place_id}),
        )
    )
    if session.scalar(trips.limit(1)) is not None:
        uses.append("conditions de trajet")
    planned = select(PlannedLocationRow.id).where(
        PlannedLocationRow.place_id == place_id, PlannedLocationRow.end_at > now
    )
    if session.scalar(planned.limit(1)) is not None:
        uses.append("lieux prévus")
    access = select(PlaceAccessRow.id).where(  # dated ones: a permanent one has no end
        _access_of(place_id), PlaceAccessRow.end_at > now
    )
    if session.scalar(access.limit(1)) is not None:
        uses.append("accès temporaires")
    return uses


class SettingsChangeIn(Strict):
    tracker_entity_id: str | None = Field(
        default=None, pattern=r"^device_tracker\.[a-z0-9_]{1,200}$"
    )
    # The calendar is known that far ahead (imported calendars, recurrences).
    horizon_days: int | None = Field(default=None, ge=1, le=CALENDAR_FUTURE.days)
    # Sent as ``maxTravelTime``, which MOTIS v2.11.4 passes on as is: nigiri (pinned by it)
    # never searches beyond ``kMaxTravelTime``, 5 days (``routing/limits.h``).
    max_journey_minutes: int | None = Field(
        default=None,
        ge=1,
        le=7200,
        description="Longest acceptable door-to-door journey; longer itineraries are rejected "
        "as unrealistic (default 180)",
    )
    buffer_minutes: int | None = Field(default=None, ge=0)
    class_tolerance_minutes: int | None = Field(
        default=None,
        ge=0,
        description="Commitments at a fixed time or under way whose lateness is tolerated "
        "(late_allowed: classes other than exams, appointments, sessions under way; not races "
        "by default): the user accepts arriving this many minutes after the start and leaving "
        "this many minutes before the end, used only for a better journey (default 10)",
    )
    departure_notice_minutes: int | None = Field(
        default=None,
        ge=0,
        description="Minutes before the advised leave time the trip's live notification opens "
        "(default 60)",
    )
    session_preferences: dict[str, int] | None = Field(
        default=None,
        description="Every split activity: granularity_minutes (15: the grid, 5, 10, 15 or "
        "30), break_minutes (15, after each session), min_gap_same_activity_minutes (60, between "
        "two sessions of the same activity); soft. The session lengths are per activity "
        "(create_event / update_event)",
    )


@operation(
    "update_settings",
    "Settings: phone tracker, planning horizon, safety margin before appointments, "
    "tolerance to arrive late / leave early where lateness is tolerated (late_allowed), "
    "when the trip's live notification opens (minutes before leaving), session preferences "
    "(break, gap between sessions of one activity). Hours, days and transport preferences: "
    "set_condition.",
    SettingsChangeIn,
    mutates=True,
    replan=True,
    label="modification des réglages",
)
def update_settings(ctx: OpContext, body: SettingsChangeIn) -> dict[str, Any]:
    values = body.model_dump(exclude_none=True)
    if SESSION_SETTING in values:
        current = get_setting(ctx.session, SESSION_SETTING) or {}
        merged = {**current, **values[SESSION_SETTING]}
        unknown = set(merged) - SESSION_PREFERENCE_KEYS
        if unknown:
            raise OpError(f"préférences de séance inconnues : {', '.join(sorted(unknown))}")
        try:
            Preferences(**merged)
        except (TypeError, ValueError) as exc:
            raise OpError(f"préférences de séance invalides : {exc}") from exc
        values[SESSION_SETTING] = merged
    for key, value in values.items():
        set_setting(ctx.session, key, value)
    return {"updated": sorted(values)}


class ConditionIn(Strict):
    id: str | None = Field(
        default=None, description="Replace this condition (id from get_rules); omitted: a new one"
    )
    wanted: bool = Field(
        description="True: wanted (« plutôt le matin », or « seulement le matin » when strict); "
        "False: avoided (« pas le mercredi soir », « jamais avant la fin de X » with after)"
    )
    strict: bool = Field(
        default=False,
        description="Hard rule: avoided = never placed there, wanted = only there; otherwise a "
        "preference with a weight",
    )
    weight: int | None = Field(
        default=None,
        ge=0,
        description=f"Preferences only: what a session pays when the condition is not met, plus "
        f"{CONDITION_PER_MINUTE} per minute (default {PREFERRED_WEIGHT})",
    )
    category: Literal["study", "training", "personal", "task"] | None = Field(
        default=None,
        description="Only this category of flexible activities; omitted with activity_id "
        "omitted: everything flexible",
    )
    activity_id: str | None = Field(
        default=None,
        description="Only this flexible activity; with trips, the journeys to and from this "
        "activity (fixed or flexible)",
    )
    trips: bool = Field(
        default=False,
        description="A condition of the journeys: criteria say what a journey is (wanted: "
        "« seulement / plutôt la ligne 71 ») or is not (avoided: « jamais / plutôt pas le bus "
        "12 »); every journey, or those of activity_id",
    )
    criteria: Criteria | None = Field(
        default=None,
        description="trips only, read together (line, mode, stop and boarding time on one leg)",
    )
    ranges: list[Range] = Field(
        default_factory=list,
        description="Ranges, one of them suffices (OR); several conditions all count. "
        "A condition whose ranges are all dated concerns only the sessions of those days. "
        "trips: WHEN it applies (weekdays, dated period, on the departure; none: always)",
    )
    note: str = Field(default="", max_length=MAX_NOTES_CHARS)

    @model_validator(mode="after")
    def _consistent(self) -> "ConditionIn":
        if self.category is not None and self.activity_id is not None:
            raise ValueError("une catégorie ou une activité, pas les deux")
        if self.strict and self.weight is not None:
            raise ValueError("une condition stricte n'a pas de poids")
        if self.trips != (self.criteria is not None):
            raise ValueError("criteria : pour une condition de trajet (trips), et seulement")
        if self.trips:
            if self.category is not None:
                raise ValueError("trajets : tous, ou ceux d'une activité (pas de catégorie)")
            if any(r.start or r.end or r.after for r in self.ranges):
                raise ValueError(
                    "trajets : plages de jours et de période ; les heures vont dans criteria"
                )
            return self
        if not self.ranges:
            raise ValueError("au moins une plage")
        ordering = [r.after is not None for r in self.ranges]
        if any(ordering) and not (
            all(ordering) and not self.wanted and self.strict and self.activity_id
        ):
            raise ValueError(
                "after : seulement dans une condition évitée stricte d'une activité, sans "
                "autre plage"
            )
        return self


def condition_out(row: ConditionRow) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "wanted": row.wanted,
        "strict": row.weight is None,
        "weight": row.weight,
        "category": row.category,
        "activity_id": None if row.activity_id is None else str(row.activity_id),
        "trips": row.trips,
        "criteria": row.criteria,
        "ranges": row.ranges,
        "source": row.source,
        "note": row.note,
    }


def _conditions(ctx: OpContext) -> list[dict[str, Any]]:
    """The conditions in force or to come: those of an activity still to be done, and the
    others unless all their ranges are dated and past."""
    upcoming = select(ActivityRow.id).where(
        ActivityRow.status.in_(ACTIVE_STATES), ActivityRow.ends_after(ctx.now)
    )
    rows = ctx.session.scalars(
        select(ConditionRow)
        .where(or_(ConditionRow.activity_id.is_(None), ConditionRow.activity_id.in_(upcoming)))
        .order_by(ConditionRow.created_at, ConditionRow.id)
    )
    return [
        condition_out(row)
        for row in rows
        if not row.ranges
        or not all(Range.model_validate(r).over(ctx.now, ctx.tz) for r in row.ranges)
    ]


@operation(
    "set_condition",
    "Create or replace (id) a condition of the schedule: wanted or avoided, strict or a "
    "preference with a weight, on everything flexible, one category or one activity, over "
    "ranges (weekdays, dated period, hours of each day; or after an activity: the order). "
    "Unavailable = avoided strict; extra or preferred time = wanted; the night is one. Never on "
    "fixed times or journeys. With trips, a condition of the journeys (transport "
    "preference): every journey or those of one activity, criteria (line, mode, stop, via, "
    "transfers, boarding time, leave after, arrive by, from/to place), ranges = when it "
    "applies. Read get_rules first. Give every field back (weight, note...): a replacement "
    "resets the missing ones.",
    ConditionIn,
    mutates=True,
    replan=True,
    label="condition",
    undoable=True,
)
def set_condition(ctx: OpContext, body: ConditionIn) -> dict[str, Any]:
    activity = None
    if body.activity_id is not None:
        activity = ctx.session.get(ActivityRow, parse_id(body.activity_id, "activity"))
        if activity is None:
            raise OpError("activité introuvable")
    criteria = body.criteria
    if criteria is not None:  # its places translated as every field of place
        criteria = criteria.model_copy(
            update={
                name: _place(ctx, text)
                for name in ("from_place", "to_place")
                if (text := getattr(criteria, name))
            }
        )
    for item in body.ranges:
        if item.after is not None:
            before = ctx.session.get(ActivityRow, parse_id(item.after, "activity"))
            if before is None or activity is None or before.id == activity.id:
                raise OpError(f"après : activité introuvable ({item.after})")
            item.after = str(before.id)
    row = None if body.id is None else ctx.session.get(ConditionRow, parse_id(body.id, "condition"))
    if body.id is not None and row is None:
        raise OpError("condition introuvable")
    if row is None:
        row = ConditionRow(id=ctx.new_id(), source="user")
        ctx.session.add(row)
    row.wanted = body.wanted
    row.weight = None if body.strict else PREFERRED_WEIGHT if body.weight is None else body.weight
    row.category = body.category
    row.activity_id = None if activity is None else activity.id
    row.trips = body.trips
    row.criteria = None if criteria is None else criteria.model_dump(exclude_none=True)
    row.ranges = [r.payload() for r in body.ranges]
    row.note = body.note
    ctx.session.flush()
    return {"condition": condition_out(row)}


class ConditionIdIn(Strict):
    id: str = Field(description="Condition id from get_rules")


@operation(
    "delete_condition",
    "Remove a condition of the schedule.",
    ConditionIdIn,
    mutates=True,
    replan=True,
    label="retrait de la condition",
    undoable=True,
)
def delete_condition(ctx: OpContext, body: ConditionIdIn) -> dict[str, Any]:
    row = ctx.session.get(ConditionRow, parse_id(body.id, "condition"))
    if row is None:
        raise OpError("condition introuvable")
    if row.source == "time" and row.activity_id is not None:
        # The user's time removed: an occurrence no longer follows the time of its series.
        ctx.session.get_one(ActivityRow, row.activity_id).user_modified = True
    shown = condition_out(row)  # which one: a preview names it
    ctx.session.delete(row)
    return {"deleted": str(row.id), "removed": shown}


class IdIn(Strict):
    id: str


class ClassAttendanceIn(Strict):
    activity_id: str = Field(description="activity:<id> of the class occurrence (get_schedule)")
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
    undoable=True,
)
def set_class_attendance(ctx: OpContext, body: ClassAttendanceIn) -> dict[str, Any]:
    lesson = _class(ctx, body.activity_id)
    if lesson.status == "cancelled":
        raise OpError("cours introuvable")
    start, end = lesson.earliest_start_at, lesson.latest_end_at
    assert end is not None  # noqa: S101 - a class has its end
    row: ClassAttendanceRow | None = None
    if body.attendance == "absent":
        # Its times written too: replacing a partial statement is an update of the same row.
        row = ClassAttendanceRow(absent=True, arrive_at=None, leave_at=None)
    elif body.attendance == "partial":
        if body.arrive_at is None and body.leave_at is None:
            raise OpError("présence partielle : heure d'arrivée ou de départ non précisée")
        arrive = start if body.arrive_at is None else _local(body.arrive_at, ctx.tz)
        leave = end if body.leave_at is None else _local(body.leave_at, ctx.tz)
        if not start <= arrive < leave <= end:
            raise OpError(
                "présence partielle : les heures doivent être dans le cours, arrivée avant départ"
            )
        row = ClassAttendanceRow(absent=False, arrive_at=arrive, leave_at=leave)
    over = select(ActivityRow.id).where(
        ActivityRow.kind == "class", ActivityRow.latest_end_at <= ctx.now
    )
    ctx.session.execute(  # the statements of classes already over
        delete(ClassAttendanceRow).where(ClassAttendanceRow.activity_id.in_(over))
    )
    lesson.attendance = row  # this class's previous statement replaced
    return {
        "class": lesson.title,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "attendance": "full" if row is None else attendance_out(row, ctx.tz),
    }


class LocationIntentIn(Strict):
    place_id: str
    start: datetime = Field(description="As the user states it (never a whole day by default)")
    end: datetime = Field(description="As the user states it; not stated: ask it")
    travel_to: bool = Field(
        default=True,
        description="False: the user is taken there (« on m'y conduit »): no journey there, "
        "there from the start wherever they were",
    )
    travel_back: bool = Field(
        default=True,
        description="False: the user leaves by other means (« je rentre avec ma mère »): no "
        "journey back, at their base from the end",
    )


@operation(
    "set_planned_location",
    "Where the user WILL be, from the start to the end they state (their base for that period; "
    "e.g. 'tomorrow I sleep at dad's' covers the night: without one, the user goes back to "
    "their base every evening). Temporary exception to the base locations: it never shifts "
    "the recurrence. A trip with nothing to do there ('there by bus, back by car') is a "
    "planned location (travel_back false), never an activity. Used to infer future travel "
    "origins; never changes the real GPS position.",
    LocationIntentIn,
    mutates=True,
    replan=True,
    label="lieu prévu",
    undoable=True,
)
def set_planned_location(ctx: OpContext, body: LocationIntentIn) -> dict[str, Any]:
    place = _known_place(ctx, body.place_id)
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    if end <= start:
        raise OpError("période invalide")
    _cut_period(ctx, PlannedLocationRow, start, end)
    row = PlannedLocationRow(
        place_id=place.id,
        start_at=start,
        end_at=end,
        travel_to=body.travel_to,
        travel_back=body.travel_back,
    )
    ctx.session.add(row)
    # The place, period and journeys written (the preview's words), then every planned location.
    return {
        "name": place.name,
        "start": start.isoformat(),
        "end": end.isoformat(),
        **_ways(row),
        "planned_locations": _planned_locations(ctx),
    }


def _cut_period[Row: (PlannedLocationRow, PlaceAccessRow)](
    ctx: OpContext,
    model: type[Row],
    start: datetime,
    end: datetime,
    *where: ColumnElement[bool],
) -> None:
    """Dated temporary instructions (``where``) with ``[start, end)`` cut out: the parts of an
    overlapping one outside that period are kept (past ones are dropped). Shared by planned
    locations and temporary access points (a permanent access point, without dates, is never
    selected). A planned location cut keeps the journeys the user described: the part before
    keeps its way there and has a way back, the part after has a way there and keeps its way
    back (the ends the cut makes were never described)."""
    ctx.session.execute(delete(model).where(*where, model.end_at <= ctx.now))
    overlapping = select(model).where(*where, model.start_at < end, model.end_at > start)
    for row in ctx.session.scalars(overlapping):
        row_start, row_end = row.start_at, row.end_at
        assert row_start is not None and row_end is not None  # noqa: S101 - compared above
        before, after = utc(row_start) < utc(start), utc(end) < utc(row_end)
        planned = isinstance(row, PlannedLocationRow)
        if before and after:  # the part after the period becomes a row of its own
            kept = {c.key: getattr(row, c.key) for c in inspect(model).column_attrs}
            ways = {"travel_to": True} if planned else {}
            ctx.session.add(model(**{**kept, "id": uuid.uuid4(), "start_at": end, **ways}))
        if not (before or after):
            ctx.session.delete(row)
            continue
        if before:
            row.end_at = start
        else:
            row.start_at = end
        if planned:  # the end the cut makes, never described: a way there or back
            setattr(row, "travel_back" if before else "travel_to", True)


def _ways(row: PlannedLocationRow) -> dict[str, bool]:
    """The journeys of a planned location left out (``travel_to``, ``travel_back`` false),
    shown as for an activity (``views.travel_out``): never the defaults."""
    return {key: False for key in ("travel_to", "travel_back") if not getattr(row, key)}


def _planned_locations(ctx: OpContext) -> list[dict[str, Any]]:
    """Planned locations as stated: place, local start and end, the journeys left out
    (``_ways``), by start."""
    return [
        {
            "place_id": row.place_id,
            "start": row.start_at.astimezone(ctx.tz).isoformat(),
            "end": row.end_at.astimezone(ctx.tz).isoformat(),
            **_ways(row),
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
    undoable=True,
)
def clear_planned_location(ctx: OpContext, body: ClearLocationIn) -> dict[str, Any]:
    start, end = _local(body.start, ctx.tz), _local(body.end, ctx.tz)
    _cut_period(ctx, PlannedLocationRow, start, end)
    return {"planned_locations": _planned_locations(ctx)}


class PlaceAccessIn(Strict):
    place_id: str = Field(description="Place left from / reached (e.g. a residence)")
    access_place_id: str = Field(
        description="Known place where public transport is reached from it (e.g. a bus stop "
        "or a station the user is driven to)"
    )
    access_minutes: int | None = Field(
        default=None,
        ge=1,
        description="Required: duration to reach the access place, as stated by the user "
        "(never guessed)",
    )
    start: datetime | None = Field(
        default=None, description="With end, only for that period; both omitted = permanent"
    )
    end: datetime | None = None


def _access_period(
    ctx: OpContext, start: datetime | None, end: datetime | None
) -> tuple[datetime, datetime] | None:
    """The local period of an access point, ``None`` for the permanent one (no dates)."""
    if start is None and end is None:
        return None
    if start is None or end is None:
        raise OpError("période incomplète : début et fin, ou aucun pour l'accès permanent")
    return _local(start, ctx.tz), _local(end, ctx.tz)


def _permanent_access(ctx: OpContext, place_id: str) -> PlaceAccessRow | None:
    return ctx.session.scalar(
        select(PlaceAccessRow).where(
            PlaceAccessRow.place_id == place_id, PlaceAccessRow.start_at.is_(None)
        )
    )


def _access_periods(ctx: OpContext) -> list[dict[str, Any]]:
    """Temporary access points as stated, local start and end, by start then place."""
    periods: list[dict[str, Any]] = []
    for a in temporary_accesses(ctx.session):
        assert a.start_at is not None and a.end_at is not None  # noqa: S101 - dated ones
        periods.append(
            {
                "place_id": a.place_id,
                "access_place_id": a.access_place_id,
                "access_minutes": a.access_minutes,
                "start": a.start_at.astimezone(ctx.tz).isoformat(),
                "end": a.end_at.astimezone(ctx.tz).isoformat(),
            }
        )
    return periods


def _place_access(ctx: OpContext, place_id: str) -> dict[str, Any]:
    """A place's permanent access point (as in ``list_places``) and every dated one."""
    permanent = _permanent_access(ctx, place_id)
    place = ctx.session.get(PlaceRow, place_id)
    assert place is not None  # noqa: S101 - resolved by _place
    return {
        "place_id": place_id,
        "name": place.name,
        "access_place_id": None if permanent is None else permanent.access_place_id,
        "access_minutes": None if permanent is None else permanent.access_minutes,
        "temporary_access": _access_periods(ctx),
    }


@operation(
    "set_place_access",
    "Transport access point of a place: the known place where public transport is reached "
    "from it and the duration to get there, both stated by the user. Without start and end: "
    "the permanent one (replaces it). With start and end: only for that period (e.g. 'this "
    "week I am dropped at the station, 15 minutes'); planned and immediate journeys of that "
    "period use it, the permanent one is unchanged. For one search only, use search_journey's "
    "access fields instead.",
    PlaceAccessIn,
    mutates=True,
    replan=True,
    label="point d'accès",
)
def set_place_access(ctx: OpContext, body: PlaceAccessIn) -> dict[str, Any]:
    place, point = _place(ctx, body.place_id), _place(ctx, body.access_place_id)
    if place == point:
        raise OpError("le point d'accès doit être un autre lieu")
    if body.access_minutes is None:
        raise OpError("durée pour rejoindre le point d'accès non précisée")
    period = _access_period(ctx, body.start, body.end)
    if period is None:
        access = _permanent_access(ctx, place) or PlaceAccessRow(place_id=place)
    else:
        start, end = period
        if end <= start:
            raise OpError("période invalide")
        _cut_period(ctx, PlaceAccessRow, start, end, PlaceAccessRow.place_id == place)
        access = PlaceAccessRow(place_id=place, start_at=start, end_at=end)
    access.access_place_id, access.access_minutes = point, body.access_minutes
    ctx.session.add(access)
    return _place_access(ctx, place)


class ClearPlaceAccessIn(Strict):
    place_id: str
    start: datetime | None = Field(
        default=None,
        description="With end, the dated access points within that period (parts outside it "
        "are kept); both omitted = the permanent one",
    )
    end: datetime | None = None


@operation(
    "clear_place_access",
    "Remove a place's transport access point: without start and end the permanent one, with "
    "them the dated ones within that period (the permanent one stays).",
    ClearPlaceAccessIn,
    mutates=True,
    replan=True,
    label="retrait du point d'accès",
)
def clear_place_access(ctx: OpContext, body: ClearPlaceAccessIn) -> dict[str, Any]:
    place = _place(ctx, body.place_id)
    period = _access_period(ctx, body.start, body.end)
    if period is None:
        ctx.session.execute(
            delete(PlaceAccessRow).where(
                PlaceAccessRow.place_id == place, PlaceAccessRow.start_at.is_(None)
            )
        )
    else:
        _cut_period(ctx, PlaceAccessRow, *period, PlaceAccessRow.place_id == place)
    return _place_access(ctx, place)


def _bases_out(ctx: OpContext, directory: PlaceDirectory | None = None) -> list[dict[str, Any]]:
    """The base locations as stated, by start day."""
    return [
        {
            "place_id": base.place.id,
            "start_day": base.start_day.isoformat(),
            "length_days": base.length_days,
            "every_days": base.every_days,
        }
        for base in base_locations(ctx.session, directory or place_directory(ctx.session))
    ]


def _alternation_out(ctx: OpContext, periods: int) -> dict[str, Any]:
    """The base locations, the times stated for change days and the next ``periods`` periods
    from the one in force today (one place: a single period without bounds), each with the
    planned locations overlapping it."""
    directory = place_directory(ctx.session)
    alternation = residence_alternation(ctx.session, directory, ctx.tz, ctx.now)
    out: dict[str, Any] = {
        "base_locations": _bases_out(ctx, directory),
        "residence_change_times": _change_times(ctx),
        "periods": [],
    }
    if alternation is None:
        return out
    stays = declared_stays(ctx.session, directory, ctx.tz)
    today = ctx.now.astimezone(ctx.tz).date()
    first = alternation.change_before(today)
    if first is None:
        place = alternation.residences[0]
        exceptions = [stay for stay in stays if stay.end > ctx.now]
        out["periods"] = [_period(place, None, None, None, None, exceptions)]
        return out
    days = [first]
    while len(days) <= periods:
        day = days[-1] + timedelta(days=1)
        while not alternation.is_change(day):
            day += timedelta(days=1)
        days.append(day)
    for day, following in itertools.pairwise(days):
        start, end = alternation.switch_moment(day), alternation.switch_moment(following)
        out["periods"].append(
            _period(
                alternation.place_on(day),
                max(start, ctx.now),
                day,
                end,
                following,
                [stay for stay in stays if stay.start < end and start < stay.end],
            )
        )
    return out


def _period(
    place: Place,
    start: datetime | None,
    start_day: date | None,
    end: datetime | None,
    end_day: date | None,
    exceptions: list[DeclaredStay],
) -> dict[str, Any]:
    return {
        "start": None if start is None else start.isoformat(),
        "start_day": None if start_day is None else start_day.isoformat(),
        "end": None if end is None else end.isoformat(),
        "end_day": None if end_day is None else end_day.isoformat(),
        "place_id": place.id,
        "place_name": place.name,
        "exceptions": [
            {"place_id": x.place.id, "start": x.start.isoformat(), "end": x.end.isoformat()}
            for x in exceptions
        ],
    }


def _write_bases(ctx: OpContext, bases: list[BaseLocation]) -> dict[str, Any]:
    try:
        set_base_locations(ctx.session, bases)
    except ValueError as exc:
        raise OpError(str(exc)) from exc
    return _alternation_out(ctx, 4)


class ResidenceAlternationIn(Strict):
    residences: list[str] = Field(
        min_length=1,
        description="Place ids in rotation order; the first one is the residence in force from "
        "the stated change on",
    )
    from_date: date = Field(
        description="Local date of ONE change the user stated (e.g. 'this Friday evening I go "
        "to dad's' -> that Friday, residences=[dad, mum])"
    )
    period_days: int = Field(default=7, ge=1, description="7 = one week each")


@operation(
    "set_residence_alternation",
    "Residences in equal turns from ONE dated statement: they rotate every period_days (e.g. "
    "weekly on Friday: the user leaves from the current residence, attends university and goes "
    "to the next one after the last class). Unequal rhythms: set_base_locations. Replaces the "
    "current base locations (permanent change). One-off changes are planned locations "
    "(set_planned_location) and never shift this recurrence.",
    ResidenceAlternationIn,
    mutates=True,
    replan=True,
    label="alternance de résidence",
)
def set_residence_alternation(ctx: OpContext, body: ResidenceAlternationIn) -> dict[str, Any]:
    residences = [_known_place(ctx, place) for place in body.residences]
    if len(set(residences)) != len(residences):
        raise OpError("une résidence est citée deux fois")
    return _write_bases(ctx, list(rotation(residences, body.from_date, body.period_days)))


class BaseLocationIn(Strict):
    place_id: str
    start_day: date = Field(
        description="Local date one of its periods starts (the rhythm runs before it too)"
    )
    length_days: int = Field(ge=1, description="Days at that place each time")
    every_days: int = Field(ge=1, description="Days from the start of one period to the next")


class BaseLocationsIn(Strict):
    bases: list[BaseLocationIn] = Field(min_length=1)


@operation(
    "set_base_locations",
    "Base locations (residences) with any rhythm, e.g. dad's one weekend in two: dad from "
    "Friday 2 days every 14, mum from Sunday 12 days every 14. Replaces all of them: every "
    "day must have exactly one (no gap, no overlap over a whole cycle); several rows may name "
    "one place. Equal turns: set_residence_alternation.",
    BaseLocationsIn,
    mutates=True,
    replan=True,
    label="lieux de base",
)
def set_base_locations_op(ctx: OpContext, body: BaseLocationsIn) -> dict[str, Any]:
    bases = [
        BaseLocation(_known_place(ctx, b.place_id), b.start_day, b.length_days, b.every_days)
        for b in body.bases
    ]
    return _write_bases(ctx, bases)


def _change_times(ctx: OpContext) -> dict[str, str]:
    """The times the user stated for change days (``set_residence_switch``), by day."""
    return dict(get_setting(ctx.session, SWITCHES_SETTING) or {})


class ResidenceSwitchIn(Strict):
    day: date = Field(description="A change day (get_residence_schedule)")
    at: str | None = Field(
        default=None,
        pattern=r"^\d{2}:\d{2}$",
        description="Local time of the change that day; omit to remove a stated time",
    )


@operation(
    "set_residence_switch",
    "Time of the change of base location on ONE change day, as the user states it (e.g. "
    "'Friday I change residence at 15:00'): that change only, with or without class; it comes "
    "before the end of the last class and noon. The other change days keep the rule.",
    ResidenceSwitchIn,
    mutates=True,
    replan=True,
    label="heure de changement de résidence",
)
def set_residence_switch(ctx: OpContext, body: ResidenceSwitchIn) -> dict[str, Any]:
    alternation = residence_alternation(ctx.session, place_directory(ctx.session), ctx.tz, ctx.now)
    if alternation is None:
        raise OpError("aucun lieu de base : rien à régler")
    if not alternation.is_change(body.day):
        raise OpError("ce jour n'est pas un jour de changement de résidence")
    switches = _change_times(ctx)
    if body.at is None:
        switches.pop(body.day.isoformat(), None)
    else:
        try:
            time.fromisoformat(body.at)
        except ValueError as exc:
            raise OpError(f"heure de changement invalide : {body.at}") from exc
        switches[body.day.isoformat()] = body.at
    today = ctx.now.astimezone(ctx.tz).date()
    switches = {d: t for d, t in switches.items() if date.fromisoformat(d) >= today}
    set_setting(ctx.session, SWITCHES_SETTING, switches)
    return {"residence_change_times": switches}


@operation(
    "clear_residence_alternation",
    "Remove the base locations (planned locations and the times stated for change days are kept).",
    NoInput,
    mutates=True,
    replan=True,
    label="retrait de l'alternance de résidence",
)
def clear_residence_alternation(ctx: OpContext, _: NoInput) -> dict[str, Any]:
    ctx.session.execute(delete(BaseLocationRow))
    return {"base_locations": []}


class ResidenceScheduleIn(Strict):
    periods: int = Field(default=4, ge=1)


@operation(
    "get_residence_schedule",
    "The base locations, the times stated for change days and the next periods (residence, "
    "start, end; one place: a single period without bounds), with the planned locations "
    "(temporary exceptions) overlapping each period.",
    ResidenceScheduleIn,
    mutates=False,
)
def get_residence_schedule(ctx: OpContext, body: ResidenceScheduleIn) -> dict[str, Any]:
    return _alternation_out(ctx, body.periods)


# --- reminders, proposals, notifications ---


class ReminderIn(Strict):
    message: str = Field(min_length=1, max_length=column_length(ReminderRow.message))
    at: datetime | None = Field(default=None, description="Absolute time")
    target_id: str | None = Field(default=None, description="activity:<id> (a class too)")
    offset_minutes: int = Field(default=0, ge=0, description="Before the target start")
    rrule: str | None = Field(
        default=None,
        max_length=column_length(ReminderRow.rrule),
        description="Recurring absolute reminder (RRULE)",
    )


@operation(
    "create_reminder",
    "Reminder at a time (optionally recurring) or N minutes before an activity / class; "
    "relative reminders follow the target when it moves. Departure reminders are settings.",
    ReminderIn,
    mutates=True,
    label="ajout du rappel",
    undoable=True,
)
def create_reminder(ctx: OpContext, body: ReminderIn) -> dict[str, Any]:
    from tempo.domain.ops import validate_rrule

    if (body.at is None) == (body.target_id is None):
        raise OpError("indiquez soit une heure, soit une activité cible")
    row = ReminderRow(
        id=ctx.new_id(),
        message=body.message,
        offset_minutes=body.offset_minutes,
        created_at=ctx.now,
    )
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
        target = ctx.session.get(ActivityRow, parse_id(body.target_id, "activity"))
        if target is None:
            raise OpError("activité introuvable")
        if target.status not in ACTIVE_STATES:
            raise OpError(f"« {target.title} » est close : aucun rappel ne partirait")
        if target.scheduling == "fixed" and target.earliest_start_at <= ctx.now:
            raise OpError(f"« {target.title} » a déjà commencé : aucun rappel ne partirait")
        if target.latest_end_at is not None and target.latest_end_at <= ctx.now:
            raise OpError(f"« {target.title} » est passée : aucun rappel ne partirait")
        row.target_type, row.target_id = "activity", str(target.id)
    ctx.session.add(row)
    ctx.session.flush()
    return {"reminder": reminder_out(row)}


@operation(
    "cancel_reminder",
    "Cancel a reminder.",
    IdIn,
    mutates=True,
    label="annulation du rappel",
    undoable=True,
)
def cancel_reminder(ctx: OpContext, body: IdIn) -> dict[str, Any]:
    row = ctx.session.get(ReminderRow, parse_id(body.id, "reminder"))
    if row is None:
        raise OpError("rappel introuvable")
    row.status = "cancelled"
    return {"reminder": reminder_out(row)}


class ExamIn(Strict):
    activity_id: str = Field(description="activity:<id> of one class occurrence (get_schedule)")
    exam: bool = Field(description="As stated by the user: an examination or a regular class")


@operation(
    "set_exam",
    "Whether a university event (and every occurrence of its iCal series) is an examination "
    "(full arrival margin, no tolerance) or a regular class, as the user says.",
    ExamIn,
    mutates=True,
    replan=True,
    label="statut d'examen",
    undoable=True,
)
def set_exam(ctx: OpContext, body: ExamIn) -> dict[str, Any]:
    lesson = _class(ctx, body.activity_id)
    for row in ctx.session.scalars(
        select(ActivityRow).where(ActivityRow.in_series(lesson.source_ref))
    ):
        row.late_allowed, row.user_modified = not body.exam, True
    return {"title": lesson.title, "exam": body.exam}


@operation(
    "acknowledge_notification",
    "Mark a notification as read (Home Assistant, once it delivered it).",
    IdIn,
    mutates=True,
    tool=False,
)
def acknowledge_notification(ctx: OpContext, body: IdIn) -> dict[str, Any]:
    row = ctx.session.get(NotificationRow, parse_id(body.id, "notification"))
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
    dry_run: bool = Field(
        default=False, description="Simulate: compute and report, publish nothing"
    )


@operation(
    "plan_now",
    "Re-plan now and return the REAL outcome: status, completeness, unplanned minutes, "
    "conflicts and what moved. Tempo re-plans by itself after a change, for its preview "
    "(the agreement publishes that plan): call it only when the user asks for a re-plan, a "
    "simulation or a reorganisation. Local mode keeps the existing plan as much as possible. "
    "dry_run simulates an alternative without publishing it.",
    PlanIn,
    mutates=True,
    label="recalcul du planning",
)
def plan_now(ctx: OpContext, body: PlanIn) -> dict[str, Any]:
    if ctx.routing is None:
        if body.dry_run:
            raise OpError("simulation impossible : routage indisponible dans l'API")
        request_replan(ctx.session, ctx.now, "operation")
        return {
            "status": "requested",
            "detail": "routage indisponible dans l'API : le worker replanifie sous une minute",
        }
    savepoint = ctx.session.begin_nested()
    try:
        requested = pending_replan(ctx.session)
        computed = calculate(
            ctx.session,
            ctx.routing,
            ctx.now,
            ctx.tz,
            mode=body.mode,
            solver_seconds=CONVERSATION_SOLVER_SECONDS,
        )
        version = publish(
            ctx.session,
            computed,
            ctx.now,
            ctx.tz,
            reason="assistant",
            requested=requested,
            written=ctx.written(),
        )
        result = _plan_told(ctx, version, published=not body.dry_run)
    except PlanningNotConfiguredError as exc:
        savepoint.rollback()
        raise OpError(f"planification impossible : {exc}") from exc
    except RoutingUnavailableError as exc:
        savepoint.rollback()
        raise OpError(
            f"routage indisponible ({exc}) : ancien planning gardé jusqu'au retour du calcul "
            "d'itinéraire"
        ) from exc
    if body.dry_run:
        savepoint.rollback()
    else:
        savepoint.commit()
        if version.state == "active":
            ctx.published = computed
    return result


def publish_plan(ctx: OpContext, computed: dict[str, Any]) -> dict[str, Any]:
    """A plan computed earlier (``ctx.published`` of a preview) published as it is, without any
    calculation, and told as ``plan_now`` tells its own (user's decision of 19/12, issue #2).
    Time has gone on meanwhile as for a re-plan: past sessions of work missed, periods over
    closed (``service.calculate``)."""
    requested = pending_replan(ctx.session)
    mark_missed_blocks(ctx.session, ctx.now, ctx.tz)
    close_periods(ctx.session, ctx.now)
    version = publish(
        ctx.session,
        computed,
        ctx.now,
        ctx.tz,
        reason="assistant",
        requested=requested,
        written=ctx.written(),
    )
    return _plan_told(ctx, version, published=True)


def _plan_told(ctx: OpContext, version: ScheduleVersion, *, published: bool) -> dict[str, Any]:
    """A plan as a re-plan tells it: its outcome, what it changes in words and, published, what
    stays unplanned (``explain_plan``)."""
    plan = dict(version.summary)
    result = {
        "published": version.state == "active" and published,
        "state": version.state,
        "solver_status": version.solver_status,
        "status": plan.get("status"),
        "diff": plan.get("diff"),
        "unplanned_minutes": plan.get("unplanned_minutes"),
        "deadline_misses": plan.get("deadline_misses"),
        "deadline_capacity": plan.get("deadline_capacity"),
        "effort": plan.get("effort"),
        "unplaced_activities": plan.get("unplaced_activities"),
        "questions": plan.get("questions"),
        "issues": plan.get("issues"),
        "violations": plan.get("violations"),
        "conflicts": plan.get("conflicts"),
    }
    result["changes"], result["new_problems"] = describe_changes(
        ctx.session, plan.get("diff") or {}, ctx.tz
    )
    explain = explain_plan(ctx, NoInput())["active_plan"] if published else None
    if explain is not None:
        result["explanation"] = {
            k: explain.get(k) for k in ("unplanned_minutes", "unplaced_activities")
        }
    return result


def kept_activities(ctx: OpContext, ids: list[str]) -> list[dict[str, Any]]:
    """The activities a request keeps, as they are now; a class, which never moves for a request
    (iCal is its authority), asks nothing and is left out (user's decision of 21/12), as any
    event of an imported calendar."""
    kept = []
    for activity_id in ids:
        row = ctx.session.get(ActivityRow, parse_id(activity_id, "activity"), with_for_update=True)
        if row is None:
            raise OpError("activité introuvable")
        if row.source == ICAL:
            continue
        if row.status != "active" or row.start_at is None:
            raise OpError(f"activité à conserver indisponible : « {row.title} »")
        activity = activity_out(row)
        kept.append(
            {key: activity[key] for key in ("id", "title", "duration_minutes", "place_id")}
            # In one time zone: read from the database or just placed, the same instant is
            # written alike.
            | {"planned_start": row.start_at.astimezone(ctx.tz).isoformat()}
        )
    return kept


ENDPOINT = (
    "place:<id> (known place), activity:<id> (its place, a class too; its times give the "
    "default bounds), gps (current phone position, immediate trips only), "
    "planned (where the user will be when leaving), or any address, place name or "
    "'lat,lon' as said (known places first, then the local geocoder; never saved)"
)


class JourneyIn(Strict):
    origin: str = Field(default="planned", min_length=1, description=ENDPOINT)
    destination: str = Field(min_length=1, description=ENDPOINT)
    depart_after: datetime | None = Field(
        default=None, description="Default: end of the origin activity, if any"
    )
    arrive_before: datetime | None = Field(
        default=None, description="Default: start of the destination activity, if any"
    )
    window_minutes: int = Field(
        default=SEARCH_SPAN // timedelta(minutes=1),
        ge=1,
        le=MAX_SEARCH_WINDOW // timedelta(minutes=1),
        description="Search window around a single bound",
    )
    max_alternatives: int = Field(default=JOURNEY_ALTERNATIVES, ge=0)
    objective: Literal["shortest", "earliest_arrival", "latest_departure"] = "shortest"
    max_transfers: int | None = Field(default=None, ge=0)
    max_walk_minutes: int | None = Field(default=None, ge=0, description="Walking total")
    # The walks before, after and instead of public transport within MOTIS's limits (defaults
    # of v2.11.4, kept by Tempo's configuration: street_routing_max_prepost_transit_seconds
    # 3600, street_routing_max_direct_seconds 21600), which it applies silently (std::min in
    # routing.cc): a longer walk is refused rather than shortened without a word.
    max_pre_walk_minutes: int | None = Field(default=None, ge=0, le=60)
    max_post_walk_minutes: int | None = Field(default=None, ge=0, le=60)
    max_direct_walk_minutes: int | None = Field(default=None, ge=0, le=360)
    min_transfer_minutes: int | None = Field(default=None, ge=0)
    additional_transfer_minutes: int | None = Field(default=None, ge=0)
    transfer_time_factor: float | None = Field(default=None, ge=1)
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
        default=None, ge=1, description="Duration to reach it, as stated (never guessed)"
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
    "alternatives, and optionally the way back. The trip conditions apply (every journey, and "
    "those of an activity it leaves or reaches). "
    "Distinguishes results, no candidate, and routing outage. Never invents a journey. A "
    "search changes nothing and saves no place. A journey always belongs to its activity, "
    "never an activity of its own (no « Trajet vers… » event): to plan it, create or update "
    "the activity the user goes to, whose journeys are automatic.",
    JourneyIn,
    mutates=False,
)
def search_journey(ctx: OpContext, body: JourneyIn) -> dict[str, Any]:
    if ctx.routing is None:
        return {"status": "unavailable", "detail": "aucun moteur de routage configuré"}
    # Leaving at the latest when arriving before a time: the start of the search window.
    span = timedelta(minutes=body.window_minutes)
    leaving = body.depart_after or (body.arrive_before and body.arrive_before - span)
    try:
        origin = _endpoint(ctx, body.origin, None if leaving is None else _local(leaving, ctx.tz))
        destination = _endpoint(ctx, body.destination)
    except _UnresolvedError as exc:
        status, detail = exc.args
        return {"status": status, "detail": detail}
    depart_after = body.depart_after or origin.end or (ctx.now if body.origin == "gps" else None)
    arrive_before = body.arrive_before or destination.start
    if depart_after is None and arrive_before is None:
        raise OpError("indiquez au moins un départ minimal ou une arrivée maximale")
    trips = trip_conditions(ctx.session, ctx.tz)
    # A planned origin is where the user is when the journey leaves: if the plan places them
    # elsewhere at the departure found, search again from there (a position that keeps
    # changing is asked, never guessed).
    for _ in range(2):
        routing = access_routing(
            ctx.session, ctx.routing, _temporary_access(ctx, body, origin, destination)
        )
        result = _search(
            routing, origin, destination, body, depart_after, arrive_before, ctx.tz, trips
        )
        best = result.get("best")
        if body.origin != "planned" or best is None:
            break
        try:
            there = _endpoint(ctx, "planned", datetime.fromisoformat(best["departure"]))
        except _UnresolvedError:
            break
        if there.coordinates == origin.coordinates:
            break
        origin = there
    else:
        return {
            "status": "origin_unknown",
            "detail": "la position prévue change pendant la fenêtre de recherche : précisez "
            "l'origine ou l'heure de départ",
        }
    result["from"], result["to"] = origin.name, destination.name
    if {body.return_depart_after, body.return_arrive_before} != {None}:
        result["return"] = _search(
            routing,
            destination,
            origin,
            body,
            body.return_depart_after,
            body.return_arrive_before,
            ctx.tz,
            trips,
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
    point = place_directory(ctx.session).get(_place(ctx, body.access_place_id))
    assert point is not None  # noqa: S101 - just translated
    if body.access_minutes is None:
        raise OpError("durée pour rejoindre ce point d'accès non précisée")
    side = origin if body.access_side == "origin" else destination
    here = Place(f"journey_{body.access_side}", side.name, side.coordinates)
    return [Access(here, point, timedelta(minutes=body.access_minutes), one_off=True)]


@dataclass(frozen=True, slots=True)
class _Endpoint:
    name: str
    coordinates: Coordinates
    start: datetime | None = None
    end: datetime | None = None
    place_id: str | None = None
    ref: str = ""
    """The activity it is (``activity:<id>``): its trip conditions apply."""


class _UnresolvedError(Exception):
    """A journey endpoint that cannot be used: ``args`` are the answer of the search (status,
    detail)."""


def _endpoint(ctx: OpContext, ref: str, departure: datetime | None = None) -> _Endpoint:
    """Resolve a journey endpoint, else ``_UnresolvedError`` says why it cannot be used.
    ``departure``: when the journey leaves (the phone position is for immediate trips only)."""
    kind, _, key = ref.partition(":")
    if kind == "planned":  # where the user is then: the phone position, or a known place
        if departure is None:
            raise _UnresolvedError("origin_unknown", "heure de départ non précisée")
        where = get_location(ctx, LocationIn(at=departure))
        if where["source"] == "gps":
            kind = "gps"
        elif where.get("place_id") is None:
            raise _UnresolvedError(
                "origin_unknown",
                "lieu prévu inconnu à l'heure de départ : point de départ non précisé",
            )
        else:
            kind, key = "place", where["place_id"]
    if kind == "gps":
        if departure is not None and abs(departure - ctx.now) > MAX_POSITION_AGE:
            raise _UnresolvedError(
                "origin_unknown", "la position du téléphone ne sert qu'à un départ immédiat"
            )
        position = phone_position(ctx.session)
        if position is None or assess_position(position, ctx.now) is not PositionStatus.FRESH:
            raise _UnresolvedError(
                "origin_unknown",
                "position du téléphone indisponible, trop ancienne ou imprécise : point de départ "
                "non précisé",
            )
        return _Endpoint("position actuelle", position.coordinates)
    directory = place_directory(ctx.session)
    if kind == "activity":
        row = ctx.session.get(ActivityRow, parse_id(key, "activity"))
        if row is None:
            raise OpError("activité introuvable")
        located = directory.get(row.place_id)
        if located is None:
            raise _UnresolvedError("place_unknown", f"lieu de « {row.title} » non précisé")
        start = row.start_at
        end = (
            row.latest_end_at
            if row.scheduling == "fixed"
            else None
            if start is None or row.duration_minutes is None
            else start + timedelta(minutes=row.duration_minutes)
        )
        return _Endpoint(
            located.name, located.coordinates, start, end, located.id, f"activity:{row.id}"
        )
    # A known place (``_place``: id, name, alias), else an address found like find_address: a
    # known place it matches, or a point.
    text = key if kind == "place" else ref
    if (place := directory.resolve(text)) is None:
        found = find_address(ctx, AddressIn(text=text)) if len(text) >= 3 else {}
        if found.get("status") != "ok":
            detail = found.get("detail", "lieu introuvable")
            raise _UnresolvedError("place_unknown", f"« {text} » : {detail}")
        best = found["matches"][0]
        if (place := directory.get(best.get("place_id"))) is None:
            point = Coordinates(best["latitude"], best["longitude"], best.get("motis_stop_id"))
            return _Endpoint(best["label"], point)
    return _Endpoint(place.name, place.coordinates, place_id=place.id)


def _search(
    routing: Routing,
    origin: _Endpoint,
    target: _Endpoint,
    body: JourneyIn,
    depart_after: datetime | None,
    arrive_before: datetime | None,
    tz: ZoneInfo,
    trips: TripConditions,
) -> dict[str, Any]:
    """One direction through the itinerary service, reported for the conversation (at least
    one bound: the callers check it)."""
    lower = None if depart_after is None else _local(depart_after, tz)
    upper = None if arrive_before is None else _local(arrive_before, tz)
    if lower is not None and upper is not None:
        if upper <= lower:
            raise OpError("plage horaire vide")
        if upper - lower > MAX_SEARCH_WINDOW:
            limit = int(MAX_SEARCH_WINDOW.total_seconds() // 60)
            raise OpError(
                f"plage trop longue : le moteur d'itinéraires couvre au plus {limit // 60} h "
                f"{limit % 60} min, réduisez la plage"
            )
    walks = (  # in seconds for MOTIS
        ("maxPreTransitTime", body.max_pre_walk_minutes),
        ("maxPostTransitTime", body.max_post_walk_minutes),
        ("maxDirectTime", body.max_direct_walk_minutes),
    )
    options = (
        *((name, minutes * 60) for name, minutes in walks if minutes is not None),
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
        preference=trips.scorer(origin.place_id, target.place_id, (origin.ref, target.ref)),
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
        if found.refused is not None:
            reason = f"{reason} (requête refusée : {found.refused})"
        return {"status": "no_candidate", "detail": reason}
    return {
        "status": "ok",
        "objective": body.objective,
        "best": _journey_out(found.best),
        "alternatives": [_journey_out(j) for j in found.alternatives[: body.max_alternatives]],
    }


# --- execution ---


def tool_definitions() -> list[dict[str, Any]]:
    """The assistants' tools (``Operation.tool``): name, description, JSON input schema
    (deterministic order)."""
    return [
        {
            "name": op.name,
            "description": op.description,
            "input_schema": op.model.model_json_schema(),
        }
        for op in sorted(CATALOG.values(), key=lambda o: o.name)
        if op.tool
    ]


AUDIT_KEYS = (
    ("activity", "id"),
    ("reminder", "id"),
    ("series_id", None),
    ("block_id", None),
    ("place_id", None),
    ("condition", "id"),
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


def validation_detail(error: Exception) -> str:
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
            change_id = ctx.change_id or uuid.uuid4()
            with recording(ctx.session, change_id) if op.undoable else nullcontext():
                result = op.handler(ctx, body)
            if writes:
                entity, entity_id = _audit_target(result)
                ctx.entry = audit(
                    ctx.session,
                    ctx.actor,
                    f"op:{name}",
                    entity,
                    entity_id,
                    change_id=change_id,
                    fields=sorted(arguments),
                )
                if op.replan:
                    request_replan(ctx.session, ctx.now, "operation")
            ctx.session.flush()
    except (OpError, ValidationError) as exc:
        return {"ok": False, "error": validation_detail(exc)}
    except DomainError as exc:
        return {"ok": False, "error": str(exc)}
    except (OverflowError, DataError):
        return {"ok": False, "error": "valeur hors limites"}
    if writes:
        ctx.changed.append(name)
    return {"ok": True, "result": result}
