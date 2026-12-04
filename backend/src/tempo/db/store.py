"""Shared persistence services used by every package (API, assistant, planning, sync, worker).

Small and dependency-free on purpose (database models only), so that synchronisation and
interpretation code never depends on the planning pipeline:
- settings (``app_setting``): ``get_setting`` / ``set_setting``;
- the re-plan request and attempt (``replan_state``);
- audit trail (``audit_entry``): ``audit``;
- notifications, created by ONE function, de-duplicated by key: ``notify``; the alerts
  of one trip shown one at a time (``notify_trip``, ``notification_tag``);
- proposals for protected changes, stamped with their input revision: ``propose``;
- read helpers: the active schedule version, the place directory.
"""

import hashlib
import uuid
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, case, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tempo.const import (
    ALTERNATION_SETTING,
    CONVERSATION_DRAFT_KIND,
    MAX_SCHEDULE_SPAN,
    SETTING_DEFAULTS,
    SWITCHES_SETTING,
)
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ConditionRow,
    JobRunRow,
    NotificationRow,
    PhonePositionRow,
    PlaceAliasRow,
    PlaceRow,
    PlannedLocationRow,
    ProposalRow,
    ReplanStateRow,
    ScheduleVersion,
    SettingRow,
    TemporaryAccessRow,
    column_length,
)
from tempo.domain.models import Range
from tempo.timeutil import utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import Criteria, TripCondition, TripConditions
from tempo.transport.location import Alternation, DeclaredStay, PhonePosition
from tempo.transport.places import Coordinates, Place, PlaceDirectory
from tempo.transport.routing import RoutingProvider

JOB_ERROR_KINDS = frozenset(
    {
        "JobError",
        "RoutingUnavailableError",
        "OperationalError",
        "ProgrammingError",
        "PlanningNotConfiguredError",
        "PlanRejected",
    }
)
"""Error kinds reported as such by ``job_statuses``; any other one is only ``error``."""


def job_statuses(session: Session) -> list[dict[str, Any]]:
    """Health of the background jobs: the kind of the last error, never its message."""

    def iso(value: datetime | None) -> str | None:
        return None if value is None else value.isoformat()

    statuses = []
    for job in session.scalars(select(JobRunRow).order_by(JobRunRow.name)):
        kind = None if job.last_error is None else job.last_error.partition(":")[0]
        statuses.append(
            {
                "name": job.name,
                "last_started": iso(job.last_started_at),
                "last_finished": iso(job.last_finished_at),
                "last_success": iso(job.last_success_at),
                "status": job.last_status,
                "last_error": kind if kind is None or kind in JOB_ERROR_KINDS else "error",
            }
        )
    return statuses


def get_setting(session: Session, key: str) -> Any:
    """A setting, else its documented default (``SETTING_DEFAULTS``), else None."""
    row = session.get(SettingRow, key)
    value = None if row is None else row.value.get("value")
    return SETTING_DEFAULTS.get(key) if value is None else value


def set_setting(session: Session, key: str, value: Any) -> None:
    _upsert_setting(session, key, {"value": value})


def phone_position(session: Session) -> PhonePosition | None:
    tracker = get_setting(session, "tracker_entity_id")
    row = session.get(PhonePositionRow, tracker) if tracker else None
    if row is None:
        return None
    return PhonePosition(
        Coordinates(row.latitude, row.longitude), row.accuracy_m, row.observed_at, row.entity_id
    )


def trip_conditions(session: Session, tz: ZoneInfo) -> TripConditions:
    """The conditions of the journeys (``slot.trips``), each applying when the journey leaves
    in one of its ranges (weekdays, dated period; none: always)."""

    def when(ranges: list[Range]) -> Callable[[datetime], bool]:
        def applies(instant: datetime) -> bool:
            day = instant.astimezone(tz).date()
            return not ranges or any(
                (span := r.on(day, tz)) is not None
                and utc(span.start) <= utc(instant) < utc(span.end)
                for r in ranges
            )

        return applies

    rows = session.scalars(
        select(ConditionRow)
        .where(ConditionRow.trips.is_(True))
        .order_by(ConditionRow.created_at, ConditionRow.id)
    )
    return TripConditions(
        tuple(
            TripCondition(
                str(row.id),
                row.wanted,
                row.weight,
                None if row.activity_id is None else str(row.activity_id),
                Criteria.model_validate(row.criteria),
                when([Range.model_validate(item) for item in row.ranges]),
                row.note,
            )
            for row in rows
        ),
        tz,
    )


def _upsert_setting(session: Session, key: str, payload: dict[str, Any]) -> None:
    stmt = insert(SettingRow).values(key=key, value=payload)
    session.execute(
        stmt.on_conflict_do_update(index_elements=["key"], set_={"value": stmt.excluded.value})
    )


def _upsert_replan_state(session: Session, **values: Any) -> None:
    stmt = insert(ReplanStateRow).values(**values)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["singleton"], set_={key: stmt.excluded[key] for key in values}
        )
    )


def request_replan(session: Session, now: datetime) -> None:
    """Ask for a new plan: a new revision, which replaces a request still waiting.

    Locking invariant of ``replan_state``: a transaction that writes it takes the planner lock
    (``planning.service.lock_replan``) first, as every catalogue operation and worker job that
    changes planner inputs does, or never waits for that lock afterwards (departure check). The
    worker records its attempt in a separate short transaction while its re-plan transaction
    holds the lock: a writer holding this row while waiting for the lock would deadlock with
    it."""
    _upsert_replan_state(session, revision=uuid.uuid4(), requested_at=now)


def replan_state(session: Session) -> ReplanStateRow:
    """The re-plan request and the worker's last attempt, as stored now (all empty before the
    first request or attempt)."""
    stored = session.scalars(
        select(ReplanStateRow).execution_options(populate_existing=True)
    ).first()
    return stored or ReplanStateRow()


def replan_request(session: Session) -> uuid.UUID | None:
    """Revision of the request still waiting for a published plan, else None."""
    return replan_state(session).revision


def record_replan_attempt(session: Session, now: datetime, request: uuid.UUID | None) -> None:
    _upsert_replan_state(session, attempt_at=now, attempt_revision=request)


def acknowledge_replan(session: Session, request: uuid.UUID) -> None:
    # An API transaction may be writing a newer request and waiting for the planning lock.
    # Leave its request alone, including when its uncommitted write still hides the new value.
    waiting = session.scalar(
        select(ReplanStateRow.singleton)
        .where(ReplanStateRow.revision == request)
        .with_for_update(skip_locked=True)
    )
    if waiting is not None:
        session.execute(
            update(ReplanStateRow)
            .where(ReplanStateRow.revision == request)
            .values(revision=None, requested_at=None)
        )


def audit(
    session: Session, actor: str, action: str, entity: str, entity_id: str, **details: Any
) -> None:
    session.add(
        AuditEntry(
            at=datetime.now(UTC),
            actor=actor,
            action=action,
            entity=entity,
            entity_id=entity_id,
            details=details,
        )
    )


def digest(text: str) -> str:
    """Short stable digest (de-duplication keys, proposal revisions)."""
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def notify(
    session: Session,
    kind: str,
    title: str,
    message: str,
    dedupe_key: str,
    *,
    due_at: datetime | None = None,
) -> None:
    """One notification per ``dedupe_key``: a point raised again keeps its text current without
    being delivered twice; once resolved, it opens again and is delivered anew (never
    silently dropped)."""
    stmt = insert(NotificationRow).values(
        id=uuid.uuid4(),
        kind=kind,
        title=title[: column_length(NotificationRow.title)],
        message=message,
        dedupe_key=dedupe_key[: column_length(NotificationRow.dedupe_key)],
        created_at=datetime.now(UTC),
        due_at=due_at,
    )
    reopened = NotificationRow.resolved_at.is_not(None)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["dedupe_key"],
            set_={
                "title": stmt.excluded.title,
                "message": stmt.excluded.message,
                "due_at": stmt.excluded.due_at,
                "resolved_at": None,
                "created_at": case(
                    (reopened, stmt.excluded.created_at), else_=NotificationRow.created_at
                ),
                "acknowledged_at": case((reopened, None), else_=NotificationRow.acknowledged_at),
            },
        )
    )


def notify_trip(
    session: Session, trip: str, raised: Sequence[tuple[str, str, str, str]], now: datetime
) -> None:
    """The alerts and reminders of one trip (``trip``: its identity; keys
    ``departure:<trip>:<alert>``) that a departure check raises, most urgent first, as (kind,
    title, message, alert). One is shown at a time, under the trip's tag
    (``notification_tag``): one still open keeps its text current without being delivered
    again; only the most urgent new one is delivered and it replaces the others of the trip,
    marked delivered (a reminder new with an alert never is); those the check no longer
    raises are resolved, so that raised again they are delivered anew."""
    group = f"departure:{trip}:"
    keys = [f"{group}{alert}" for *_, alert in raised]
    trip_open = select(NotificationRow).where(
        NotificationRow.dedupe_key.startswith(group, autoescape=True),
        NotificationRow.resolved_at.is_(None),
    )
    opened = set(session.scalars(trip_open.with_only_columns(NotificationRow.dedupe_key)))
    new = [key for key in keys if key not in opened]
    for (kind, title, message, _), key in zip(raised, keys, strict=True):
        notify(session, kind, title, message, key)
    if new:  # the most urgent one replaces the others
        for row in session.scalars(trip_open.where(NotificationRow.dedupe_key != new[0])):
            row.acknowledged_at = row.acknowledged_at or now  # never delivered after it
            if row.dedupe_key not in keys:
                row.resolved_at = now


def notification_tag(row: NotificationRow) -> str:
    """What a notification replaces where it is shown (Home Assistant, the phone): the alerts
    and reminders of one trip replace each other (``departure:<trip>``), any other notification
    is its own (its id)."""
    key = row.dedupe_key
    return key.rpartition(":")[0] if key.startswith("departure:") else str(row.id)


def resolve_absent(
    session: Session, kinds: tuple[str, ...], raised: set[str], now: datetime, prefix: str = ""
) -> None:
    """Points of ``kinds`` the latest computation no longer raises are resolved: those whose
    key starts with ``prefix`` when given. Otherwise, questions asked in the conversation
    (``ask:``) or by a synchronisation (``location:``, the place of a class) are resolved by the
    conversation or that synchronisation itself."""
    query = select(NotificationRow).where(
        NotificationRow.resolved_at.is_(None), NotificationRow.kind.in_(kinds)
    )
    if prefix:
        query = query.where(NotificationRow.dedupe_key.startswith(prefix, autoescape=True))
    else:
        for other in ("ask:", "location:"):
            query = query.where(~NotificationRow.dedupe_key.startswith(other))
    for row in session.scalars(query):
        if row.dedupe_key not in raised:
            row.resolved_at = now
            row.acknowledged_at = row.acknowledged_at or now


def open_questions(session: Session) -> list[NotificationRow]:
    """Unresolved planner and source questions, most urgent first."""
    return list(
        session.scalars(
            select(NotificationRow)
            .where(
                NotificationRow.kind == "question",
                NotificationRow.resolved_at.is_(None),
                ~NotificationRow.dedupe_key.startswith("ask:"),
            )
            .order_by(NotificationRow.due_at.asc().nulls_last(), NotificationRow.created_at)
        )
    )


def proposal_revision(session: Session, kind: str, details: dict[str, Any]) -> str | None:
    """Digest of the state a proposal was computed on (the plan for a conversation's preview, its
    target activity otherwise). Approval recomputes it: a different value means the inputs
    changed and the proposal is obsolete. A draft has none (it is never approved)."""
    if kind == "plan_changes":
        version = active_version(session)
        request = replan_request(session)
        return digest(f"{version.id if version else ''}|{None if request is None else request.hex}")
    if "activity_id" not in details:
        return None
    act = session.get(ActivityRow, uuid.UUID(details["activity_id"]))
    placed = None if act is None else act.start_at
    return digest(
        "-"
        if act is None
        else f"{act.status}|{act.locked}|{act.earliest_start_at}|{act.latest_end_at}|"
        f"{act.duration_minutes}|{placed if act.locked else ''}"
    )


def pending_proposals(now: datetime) -> ColumnElement[bool]:
    return and_(
        ProposalRow.status == "pending",
        ProposalRow.kind != CONVERSATION_DRAFT_KIND,
        or_(ProposalRow.expires_at.is_(None), ProposalRow.expires_at > now),
    )


def propose(
    session: Session,
    kind: str,
    title: str,
    details: dict[str, Any],
    dedupe_key: str,
    *,
    user_id: str | None = None,
    conversation_id: str | None = None,
    expires_at: datetime | None = None,
) -> uuid.UUID | None:
    stmt = insert(ProposalRow).values(
        id=uuid.uuid4(),
        kind=kind,
        title=title[: column_length(ProposalRow.title)],
        details=details,
        dedupe_key=dedupe_key[: column_length(ProposalRow.dedupe_key)],
        created_at=datetime.now(UTC),
        input_revision=proposal_revision(session, kind, details),
        user_id=user_id,
        conversation_id=conversation_id,
        expires_at=expires_at,
    )
    return session.scalar(
        stmt.on_conflict_do_nothing(index_elements=["dedupe_key"]).returning(ProposalRow.id)
    )


def active_version(session: Session) -> ScheduleVersion | None:
    return session.scalars(
        select(ScheduleVersion)
        .where(ScheduleVersion.state == "active")
        .order_by(ScheduleVersion.created_at.desc())
    ).first()


def place_directory(session: Session) -> PlaceDirectory:
    places = [Place(p.id, p.name, p.coordinates) for p in session.scalars(select(PlaceRow))]
    aliases = {a.alias: a.place_id for a in session.scalars(select(PlaceAliasRow))}
    return PlaceDirectory(places, aliases)


def declared_stays(session: Session, directory: PlaceDirectory, tz: ZoneInfo) -> list[DeclaredStay]:
    """Planned locations stated in the conversation (temporary exceptions), by start, in local
    time."""
    places = {place.id: place for place in directory.places}  # a planned place is kept
    return [
        DeclaredStay(
            places[row.place_id],
            row.start_at.astimezone(tz),
            row.end_at.astimezone(tz),
            str(row.id),
        )
        for row in session.scalars(select(PlannedLocationRow).order_by(PlannedLocationRow.start_at))
    ]


def attended(
    session: Session, start: datetime, end: datetime
) -> list[tuple[ActivityRow, datetime, datetime]]:
    """The active fixed activities (classes included) overlapping ``[start, end)``, at the
    times the user attends them (``ActivityRow.attended``): a class declared absent is left
    out."""
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.status == "active",
            ActivityRow.scheduling == "fixed",
            ActivityRow.latest_end_at > start,
            ActivityRow.earliest_start_at < end,
        )
    )
    return [(row, *times) for row in rows if (times := row.attended()) is not None]


def residence_alternation(
    session: Session, directory: PlaceDirectory, tz: ZoneInfo, now: datetime | None = None
) -> Alternation | None:
    """The recurring residence schedule stated in the conversation, with the change moment of
    each change day resolved: a time the user stated for that date, the time stated for every
    change, else the end of the last attended class that day (unknown otherwise)."""
    raw = get_setting(session, ALTERNATION_SETTING)
    if not raw:
        return None
    places = [directory.get(pid) for pid in raw["residences"]]
    if any(p is None for p in places):
        return None  # a residence was deleted: no schedule rather than a wrong one
    alternation = Alternation(
        tuple(p for p in places if p is not None),
        date.fromisoformat(raw["first_day"]),
        int(raw["period_days"]),
        tz,
        None if not raw.get("switch_at") else time.fromisoformat(raw["switch_at"]),
    )
    moment = now or datetime.now(UTC)
    switches: dict[date, datetime] = {}
    if alternation.switch_at is None:  # after the last attended class of each change day
        for lesson, _, end in attended(
            session, moment - timedelta(days=alternation.period_days), moment + MAX_SCHEDULE_SPAN
        ):
            if lesson.kind != "class":
                continue
            day = end.astimezone(tz).date()
            if (day - alternation.first_day).days % alternation.period_days == 0:
                switches[day] = max(switches.get(day, end), end, key=lambda x: x.timestamp())
    for day_text, clock in (get_setting(session, SWITCHES_SETTING) or {}).items():
        day = date.fromisoformat(day_text)
        switches[day] = datetime.combine(day, time.fromisoformat(clock), tzinfo=tz)
    return replace(alternation, switches=switches)


def reference_residence(session: Session, directory: PlaceDirectory | None = None) -> Place | None:
    """The first residence of the alternation (daylight reference, geocoding focus)."""
    directory = directory or place_directory(session)
    raw = get_setting(session, ALTERNATION_SETTING) or {}
    first = (raw.get("residences") or [None])[0]
    return directory.get(first) if first else None


def temporary_accesses(session: Session) -> list[TemporaryAccessRow]:
    """Access points stated for a period (``set_temporary_access``), by start then place."""
    return list(
        session.scalars(
            select(TemporaryAccessRow).order_by(
                TemporaryAccessRow.start_at, TemporaryAccessRow.place_id
            )
        )
    )


def access_routing(
    session: Session, routing: RoutingProvider, temporary: list[Access] | None = None
) -> AccessRouting:
    """The routing provider with the user's default transport access points and journey limit.
    ``temporary`` accesses (stated for one journey only, never saved) take precedence."""
    directory = place_directory(session)
    accesses = list(temporary or [])
    places = {place.id: place for place in directory.places}  # both kept while in use
    accesses += [
        Access(
            places[item.place_id],
            places[item.access_place_id],
            timedelta(minutes=item.access_minutes),
            item.start_at,
            item.end_at,
        )
        for item in temporary_accesses(session)
    ]
    for row in session.scalars(select(PlaceRow).where(PlaceRow.access_place_id.is_not(None))):
        place, point = directory.get(row.id), directory.get(row.access_place_id)
        if place is not None and point is not None and row.access_minutes:
            accesses.append(Access(place, point, timedelta(minutes=row.access_minutes)))
    limit = timedelta(minutes=int(get_setting(session, "max_journey_minutes")))
    return AccessRouting(routing, accesses, max_journey=limit)
