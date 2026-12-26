"""Shared persistence services used by every package (API, assistant, planning, sync, worker).

Small and dependency-free on purpose (database models only), so that synchronisation and
interpretation code never depends on the planning pipeline:
- settings (``app_setting``): ``get_setting`` / ``set_setting``;
- the re-plan request and attempt (``replan_state``);
- audit trail (``audit_entry``): ``audit``;
- notifications, de-duplicated by key: ``notify``; the one notification of a trip, a new id
  for each new text (``notify_trip``, ``notification_tag``);
- proposals for protected changes, stamped with their input revision: ``propose``;
- read helpers: the active schedule version, the place directory.
"""

import hashlib
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, case, cast, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session

from tempo.const import (
    CONVERSATION_DRAFT_KIND,
    INFORMATION_KINDS,
    MAX_SCHEDULE_SPAN,
    PAGE,
    REALTIME_CAUSES,
    SETTING_DEFAULTS,
    SWITCHES_SETTING,
)
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    BaseLocationRow,
    ConditionRow,
    JobRunRow,
    NotificationRow,
    PhonePositionRow,
    PlaceAccessRow,
    PlaceAliasRow,
    PlaceRow,
    PlannedLocationRow,
    ProposalRow,
    ReplanStateRow,
    ScheduleVersion,
    SettingRow,
    column_length,
)
from tempo.domain.models import Range
from tempo.timeutil import local_midnight, utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import Criteria, TripCondition, TripConditions
from tempo.transport.location import (
    Alternation,
    BaseLocation,
    DeclaredStay,
    PhonePosition,
    tiling_problem,
)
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
    zones = None if row.in_zones is None else tuple(row.in_zones)
    return PhonePosition(
        Coordinates(row.latitude, row.longitude),
        row.accuracy_m,
        row.observed_at,
        row.entity_id,
        zones,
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


def request_replan(session: Session, now: datetime, reason: str) -> None:
    """Ask for a new plan: a new revision, which replaces a request still waiting. ``reason``
    (what asked: ``ics``, ``transport``, ``place``, ``departure``, ``series``, ``proposal``,
    ``operation``) joins those of the request it replaces: the plan that reads it audits them,
    so the re-plans can be counted by cause (issue #9).

    Locking invariant of ``replan_state``: a transaction that writes it takes the planner lock
    (``planning.service.lock_replan``) first, as every catalogue operation and worker job that
    changes planner inputs does, or never waits for that lock afterwards (departure check). The
    worker records its attempt in a separate short transaction while its re-plan transaction
    holds the lock: a writer holding this row while waiting for the lock would deadlock with
    it. The departure check may wait for this row, held by a transaction that holds the
    planner lock (``hold_replan_request``, or once it has written a request itself)."""
    table = ReplanStateRow.__table__
    stmt = insert(ReplanStateRow).values(revision=uuid.uuid4(), requested_at=now, reasons=[reason])
    added = cast([reason], JSONB)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["singleton"],
            set_={
                "revision": stmt.excluded.revision,
                "requested_at": stmt.excluded.requested_at,
                # Computed on the row itself: a request written meanwhile keeps its cause.
                "reasons": case(
                    (table.c.revision.is_(None), added),
                    (
                        func.coalesce(table.c.reasons, cast([], JSONB)).contains(added),
                        table.c.reasons,
                    ),
                    else_=func.coalesce(table.c.reasons, cast([], JSONB)).op("||")(added),
                ),
            },
        )
    )


def replan_state(session: Session) -> ReplanStateRow:
    """The re-plan request and the worker's last attempt, as stored now (all empty before the
    first request or attempt)."""
    stored = session.scalars(
        select(ReplanStateRow).execution_options(populate_existing=True)
    ).first()
    return stored or ReplanStateRow()


def hold_replan_request(session: Session) -> None:
    """Hold the re-plan request as it is now until the transaction ends, under the planner lock
    (``request_replan``): a plan computed earlier and published in this transaction (an agreed
    preview, issue #2) answers this request only; one written meanwhile (the departure check)
    waits, then stays asked."""
    session.execute(select(ReplanStateRow.singleton).with_for_update())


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
            .values(revision=None, requested_at=None, reasons=None)
        )


def audit(
    session: Session,
    actor: str,
    action: str,
    entity: str,
    entity_id: str,
    *,
    change_id: uuid.UUID | None = None,
    **details: Any,
) -> AuditEntry:
    entry = AuditEntry(
        at=datetime.now(UTC),
        actor=actor,
        action=action,
        entity=entity,
        entity_id=entity_id,
        change_id=change_id,
        details=details,
    )
    session.add(entry)
    return entry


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
    subject: dict[str, Any] | None = None,
) -> None:
    """One notification per ``dedupe_key``: a point raised again keeps its text (and what a
    question is about, ``subject``) current without being delivered twice; once resolved, it
    opens again and is delivered anew (never silently dropped)."""
    stmt = insert(NotificationRow).values(
        id=uuid.uuid4(),
        kind=kind,
        title=title[: column_length(NotificationRow.title)],
        message=message,
        dedupe_key=dedupe_key[: column_length(NotificationRow.dedupe_key)],
        created_at=datetime.now(UTC),
        due_at=due_at,
        subject=subject,
    )
    reopened = NotificationRow.resolved_at.is_not(None)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["dedupe_key"],
            set_={
                "title": stmt.excluded.title,
                "message": stmt.excluded.message,
                "due_at": stmt.excluded.due_at,
                "subject": stmt.excluded.subject,
                "resolved_at": None,
                "created_at": case(
                    (reopened, stmt.excluded.created_at), else_=NotificationRow.created_at
                ),
                "acknowledged_at": case((reopened, None), else_=NotificationRow.acknowledged_at),
            },
        )
    )


@dataclass(frozen=True, slots=True)
class TripNotice:
    """What the notification of a trip says now (``notify_trip``)."""

    kind: str
    title: str
    message: str
    alert: str
    """What it is: a departure status, ``on_board``..., read as ``departure_status``."""
    severity: int = 0
    """How pressing: 0 a time to leave (or on board), 1 leave now or just in time (or a change
    missed on board), 2 late, 3 no journey in time."""
    leave_at: datetime | None = None
    """The advised departure, when it gives one: the sooner, the more urgent."""
    question: dict[str, Any] | None = None
    """A question of Tempo it asks too, answered by its buttons in Lia's thread: ``thread``,
    ``text`` and ``choices`` (« Tu vas au cours ? », user's decision of 22/12, issue #6)."""

    def more_urgent_than(self, shown: dict[str, Any]) -> bool:
        """Worse than the notice ``shown`` (its ``subject``), asking a question it did not, or
        with a departure earlier by a minute or more (user's decision of 22/12, issue #6)."""
        before = shown.get("leave_at")
        asks = self.question is not None and shown.get("question") is None
        return (
            asks
            or self.severity > int(shown.get("severity", 0))
            or (
                self.leave_at is not None
                and before is not None
                and datetime.fromisoformat(before) - self.leave_at >= timedelta(minutes=1)
            )
        )


def notify_trip(
    session: Session, trip: str, notice: TripNotice | None, now: datetime, due_at: datetime
) -> None:
    """The one notification of a trip (``departure:<trip>:live``; ``due_at``: the start of its
    commitment), what the phone shows under the trip's tag (``notification_tag``). Each change
    of its text is delivered again, under a new id, so that the acknowledgement of a version
    already replaced never marks the new one delivered. It sounds when it opens and when it
    becomes more urgent than the text it replaces; any other change is delivered silent
    (``subject.silent``; user's decision of 22/12, issue #6). Nothing to say: closed. A
    commitment moved (another ``due_at``) starts over."""
    key = _trip_key(trip)
    # Locked: an acknowledgement of the version read, committed before this new one, would
    # otherwise be kept on it (the ORM writes only the columns it sees change).
    row = session.scalar(
        select(NotificationRow).where(NotificationRow.dedupe_key == key).with_for_update()
    )
    if notice is None:
        if row is not None and row.resolved_at is None:
            row.acknowledged_at = row.acknowledged_at or now
            row.resolved_at = now
        return
    title = notice.title[: column_length(NotificationRow.title)]
    opens = row is None or row.resolved_at is not None or row.due_at != due_at
    shown = {} if row is None or row.subject is None else row.subject
    said = (notice.kind, title, notice.message)
    if not opens and row is not None and (row.kind, row.title, row.message) == said:
        return
    # A version still waiting to be delivered keeps its sound.
    waiting_loud = row is not None and row.acknowledged_at is None and not shown.get("silent")
    loud = opens or waiting_loud or notice.more_urgent_than(shown)
    if row is None:
        row = NotificationRow(dedupe_key=key)
        session.add(row)
    row.id = uuid.uuid4()
    row.kind, row.title, row.message = said
    row.due_at, row.created_at = due_at, now
    row.acknowledged_at = row.resolved_at = None
    row.subject = {
        "alert": notice.alert,
        "severity": notice.severity,
        "leave_at": None if notice.leave_at is None else notice.leave_at.isoformat(),
        "question": notice.question,
        "silent": not loud,
    }


def close_trips(session: Session, now: datetime, followed: str | None = None) -> None:
    """Nothing more is said of the trips no longer followed (over, or gone from the plan): their
    notification and the question it asked (``subject.trip``) are closed (#59). Those of the
    trip ``followed`` are neither read nor locked: a press answers them meanwhile."""
    others = [
        NotificationRow.resolved_at.is_(None),
        or_(
            NotificationRow.dedupe_key.startswith("departure:"),
            NotificationRow.subject.has_key("trip"),
        ),
    ]
    if followed is not None:
        others += [
            NotificationRow.dedupe_key != _trip_key(followed),
            or_(
                NotificationRow.subject.is_(None),
                ~NotificationRow.subject.contains({"trip": followed}),
            ),
        ]
    session.execute(
        update(NotificationRow)
        .where(*others)
        .values(
            resolved_at=now, acknowledged_at=func.coalesce(NotificationRow.acknowledged_at, now)
        )
    )


def _trip_key(trip: str) -> str:
    return f"departure:{trip}:live"[: column_length(NotificationRow.dedupe_key)]


def answer_on_trip(
    session: Session, trip: str, text: str, now: datetime, question: dict[str, Any]
) -> bool:
    """The open notification of ``trip`` says ``text`` (the outcome of a press) in place of what
    it said, with the buttons of ``question`` left (to correct the answer, or all of them when it
    was not applied), without a sound; the next departure check, if any, takes over. False when
    that notification is closed."""
    row = session.scalar(  # locked before it is read, as in ``notify_trip``
        select(NotificationRow)
        .where(NotificationRow.dedupe_key == _trip_key(trip))
        .with_for_update()
    )
    if row is None or row.resolved_at is not None or row.due_at is None:
        return False
    shown = row.subject or {}
    severity, leave = int(shown.get("severity", 0)), shown.get("leave_at")
    leave_at = None if leave is None else datetime.fromisoformat(leave)
    alert = str(shown.get("alert"))
    notice = TripNotice(row.kind, row.title, text, alert, severity, leave_at, question)
    notify_trip(session, trip, notice, now, row.due_at)
    return True


def notification_tag(row: NotificationRow) -> str:
    """What a notification replaces where it is shown (Home Assistant, the phone): the
    versions of a trip's notification replace each other (``departure:<trip>``), and so do the
    news of one journey (``transport:<journey>``); any other notification is its own (its
    id)."""
    key = row.dedupe_key
    return key.rpartition(":")[0] if key.startswith(("departure:", "transport:")) else str(row.id)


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


_REQUESTS = ("plan_changes", CONVERSATION_DRAFT_KIND)
"""Proposals of a conversation (a preview, a draft): decided in it, never handed to Lia."""


def goes_to_lia(row: NotificationRow | ProposalRow) -> bool:
    """Whether Lia hands it to the user (``for_lia``, whatever its state)."""
    if isinstance(row, ProposalRow):
        return row.kind not in _REQUESTS
    return row.kind not in INFORMATION_KINDS


def for_lia(session: Session) -> list[NotificationRow | ProposalRow]:
    """What Lia has not been handed yet, most urgent first: the open notifications that ask
    something of the user (not ``INFORMATION_KINDS``), then the pending proposals of the
    sources (not a conversation's request). Handed over: a notification is acknowledged, a
    proposal has its ``handed_at``."""
    notes = select(NotificationRow).where(
        NotificationRow.resolved_at.is_(None),
        NotificationRow.acknowledged_at.is_(None),
        NotificationRow.kind.not_in(INFORMATION_KINDS),
    )
    proposals = select(ProposalRow).where(
        ProposalRow.status == "pending",
        ProposalRow.handed_at.is_(None),
        ProposalRow.kind.not_in(_REQUESTS),
    )
    return [
        *session.scalars(
            notes.order_by(NotificationRow.due_at.asc().nulls_last(), NotificationRow.created_at)
        ),
        *session.scalars(proposals.order_by(ProposalRow.created_at)),
    ]


def _real_time(causes: Sequence[str] | None) -> bool:
    """Causes of a re-plan that only follow real time (``REALTIME_CAUSES``)."""
    return bool(causes) and set(causes or ()) <= REALTIME_CAUSES


def real_time_plans(session: Session) -> tuple[ScheduleVersion | None, list[ScheduleVersion]]:
    """The plan published last for a change of its inputs, and those the worker published after
    it for real time only (``REALTIME_CAUSES``), newest first, each found through the one it
    replaced (``summary["previous"]``): they never make a preview obsolete (user's decision of
    19/12, issue #2)."""
    after: list[ScheduleVersion] = []
    version = active_version(session)
    while (
        version is not None
        and version.summary.get("reason") == "requested"
        and _real_time(version.summary.get("causes"))
    ):
        after.append(version)
        before = version.summary.get("previous")
        version = None if before is None else session.get(ScheduleVersion, uuid.UUID(before))
    return version, after


def real_time_since(session: Session, since: datetime, answered: str | None) -> list[str]:
    """The real-time causes a plan computed at ``since`` did not see: those of the plans the
    worker published since for real time only and of the re-plan still requested for it, but
    the request that plan answered (``answered``: its revision, None for none)."""

    def later(request: str | None) -> bool:
        return answered is None or request != answered

    _, after = real_time_plans(session)
    causes = {
        cause
        for version in after
        if datetime.fromisoformat(version.summary["planned_at"]) >= since
        and later(version.summary.get("request"))
        for cause in version.summary["causes"]
    }
    state = replan_state(session)
    if state.revision is not None and _real_time(state.reasons) and later(str(state.revision)):
        causes.update(state.reasons or ())
    return sorted(causes)


def proposal_revision(session: Session, kind: str, details: dict[str, Any]) -> str | None:
    """Digest of the state a proposal was computed on (the plan for a conversation's preview, its
    target activity otherwise). Approval recomputes it: a different value means the inputs
    changed and the proposal is obsolete. A draft has none (it is never approved). A preview's
    leaves out real time: the plans published and the re-plan requested for it alone
    (``real_time_plans``, user's decision of 19/12, issue #2)."""
    if kind == "plan_changes":
        # The change of the inputs counted last: the re-plan it asks for while it waits, then
        # the same once a plan has answered it (a service's change the preview already counts,
        # published by the worker before the agreement, changes nothing for it: #68).
        version, _ = real_time_plans(session)
        state = replan_state(session)
        if state.revision is not None and not _real_time(state.reasons):
            return digest(str(state.revision))
        # Answered by the worker only: a plan an agreement published is a change of its own.
        by_worker = version is not None and version.summary.get("reason") == "requested"
        answered = version.summary.get("request") if version is not None and by_worker else None
        return digest(str(answered or (version.id if version else "")))
    if "activity_id" not in details:
        return None
    act = session.get(ActivityRow, uuid.UUID(details["activity_id"]))
    if act is None:
        return digest("-")
    given = session.scalar(  # the time the user gives it (#43)
        select(ConditionRow.ranges).where(
            ConditionRow.activity_id == act.id, ConditionRow.source == "time"
        )
    )
    return digest(
        f"{act.status}|{act.earliest_start_at}|{act.latest_end_at}|{act.duration_minutes}|{given}"
    )


def pending_proposals(now: datetime) -> ColumnElement[bool]:
    """What waits for the user's decision; the page's preview, open on their screen, is not told
    elsewhere."""
    return and_(
        ProposalRow.user_id.is_distinct_from(PAGE),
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
    revision: str | None = None,
) -> uuid.UUID | None:
    """Record a proposal once per ``dedupe_key``, with the revision of the state it was
    computed on: ``revision`` when read earlier (a preview: when its changes began), else
    now."""
    stmt = insert(ProposalRow).values(
        id=uuid.uuid4(),
        kind=kind,
        title=title[: column_length(ProposalRow.title)],
        details=details,
        dedupe_key=dedupe_key[: column_length(ProposalRow.dedupe_key)],
        created_at=datetime.now(UTC),
        input_revision=proposal_revision(session, kind, details) if revision is None else revision,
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
    places = [
        Place(p.id, p.name, p.coordinates, p.radius_m, p.zone)
        for p in session.scalars(select(PlaceRow))
    ]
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
            row.travel_to,
            row.travel_back,
        )
        for row in session.scalars(select(PlannedLocationRow).order_by(PlannedLocationRow.start_at))
    ]


def attended(
    session: Session, start: datetime, end: datetime
) -> list[tuple[ActivityRow, datetime, datetime]]:
    """The active fixed activities (classes included) overlapping ``[start, end)``, at the
    times the user attends them (``ActivityRow.attended``): a class declared absent is left
    out, as is an informative all-day event."""
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.status == "active",
            ActivityRow.scheduling == "fixed",
            ActivityRow.latest_end_at > start,
            ActivityRow.earliest_start_at < end,
        )
    )
    return [
        (row, *times) for row in rows if row.blocks_time() and (times := row.attended()) is not None
    ]


def base_locations(session: Session, directory: PlaceDirectory) -> list[BaseLocation]:
    """The base locations (residences), by start day."""
    places = {place.id: place for place in directory.places}  # a base location is kept
    return [
        BaseLocation(places[row.place_id], row.start_day, row.length_days, row.every_days)
        for row in session.scalars(select(BaseLocationRow).order_by(BaseLocationRow.start_day))
    ]


def set_base_locations(session: Session, bases: Sequence[BaseLocation]) -> None:
    """Replace the base locations. ``ValueError`` (its reason, for the user) unless they give
    exactly one place to every day (``tiling_problem``)."""
    if (problem := tiling_problem(bases)) is not None:
        raise ValueError(problem)
    session.execute(delete(BaseLocationRow))
    session.add_all(
        BaseLocationRow(
            place_id=b.place.id,
            start_day=b.start_day,
            length_days=b.length_days,
            every_days=b.every_days,
        )
        for b in bases
    )
    session.flush()


def residence_alternation(
    session: Session, directory: PlaceDirectory, tz: ZoneInfo, now: datetime | None = None
) -> Alternation | None:
    """The base locations stated in the conversation, with the change moment of each change
    day resolved: the time the user stated for that day (``SWITCHES_SETTING``), else the end
    of the last attended class that day (noon without class: ``Alternation.switch_moment``).
    None without base location."""
    bases = base_locations(session, directory)
    if not bases:
        return None
    alternation = Alternation(tuple(bases), tz)
    moment = now or datetime.now(UTC)
    current = alternation.change_before(moment.astimezone(tz).date())
    if current is None:
        return alternation
    # From the change before the one in force on (``Alternation.change_at`` may look back).
    since = alternation.change_before(current - timedelta(days=1)) or current
    switches: dict[date, datetime] = {}  # after the last attended class of each change day
    for lesson, _, end in attended(session, local_midnight(since, tz), moment + MAX_SCHEDULE_SPAN):
        day = end.astimezone(tz).date()
        if lesson.kind == "class" and alternation.is_change(day):
            switches[day] = max(switches.get(day, end), end, key=lambda x: x.timestamp())
    for day_text, clock in (get_setting(session, SWITCHES_SETTING) or {}).items():
        day = date.fromisoformat(day_text)
        switches[day] = datetime.combine(day, time.fromisoformat(clock), tzinfo=tz)
    return replace(alternation, switches=switches)


def base_place(
    session: Session, day: date, directory: PlaceDirectory | None = None
) -> Place | None:
    """The base location of ``day`` (daylight reference, geocoding focus); None without base
    location."""
    bases = base_locations(session, directory or place_directory(session))
    return next((b.place for b in bases if b.covers(day)), None)


def temporary_accesses(session: Session) -> list[PlaceAccessRow]:
    """Access points stated for a period (``set_place_access``), by start then place."""
    return list(
        session.scalars(
            select(PlaceAccessRow)
            .where(PlaceAccessRow.start_at.is_not(None))
            .order_by(PlaceAccessRow.start_at, PlaceAccessRow.place_id)
        )
    )


def access_routing(
    session: Session, routing: RoutingProvider, temporary: list[Access] | None = None
) -> AccessRouting:
    """The routing provider with the user's transport access points (permanent and dated) and
    journey limit. ``temporary`` accesses (stated for one journey only, never saved) take
    precedence."""
    places = {place.id: place for place in place_directory(session).places}  # kept while in use
    stored = select(PlaceAccessRow).order_by(PlaceAccessRow.start_at, PlaceAccessRow.place_id)
    accesses = list(temporary or []) + [  # the dated ones by start, then the permanent ones
        Access(
            places[row.place_id],
            places[row.access_place_id],
            timedelta(minutes=row.access_minutes),
            row.start_at,
            row.end_at,
        )
        for row in session.scalars(stored)
    ]
    limit = timedelta(minutes=int(get_setting(session, "max_journey_minutes")))
    return AccessRouting(routing, accesses, max_journey=limit)
