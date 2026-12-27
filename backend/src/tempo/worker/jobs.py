"""Background jobs. Each job is a plain function over a session factory so it can
be tested against a real PostgreSQL without the scheduling loop.

- ``travel_profiles``: complete the day profiles of the timetable MOTIS serves (last job of a
  round, ``planning.profiles``).
- ``replan``: run the planning pipeline when requested, or when the plan is stale.
  MOTIS unavailable: the published plan stays, the outage is notified and the re-plan tried
  again after ``REPLAN_RETRY_AFTER``.
- ``departure_check``: following the next outbound trip, in ``worker.trip_tracking``.
A failing job records its error in ``job_run`` in a separate transaction (security review item:
a failed job must leave a trace even though its own transaction was rolled back).
"""

import logging
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from psycopg.errors import ForeignKeyViolation
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import (
    CONVERSATION_DRAFT_KIND,
    CONVERSATION_RETENTION,
    IDEMPOTENCY_RETENTION,
    LATE_REMINDER,
    NOTIFICATION_RETENTION,
    PROPOSAL_RETENTION,
    REMINDER_GRACE,
    REPLAN_RETRY_AFTER,
    RETENTION_HOUR,
    STALE_PLAN_AFTER,
    TICK_SECONDS,
    VERSION_RETENTION,
    WORK_CATEGORIES,
)
from tempo.db.models import (
    ActivityRow,
    JobRunRow,
    NotificationRow,
    PlanItemRow,
    ProposalRow,
    ReminderRow,
    ScheduleVersion,
    SettingRow,
)
from tempo.db.store import (
    access_routing,
    active_version,
    get_setting,
    notify,
    record_replan_attempt,
    replan_request,
    replan_state,
    request_replan,
    set_setting,
)
from tempo.domain.ops import DomainError, expand_all_series, recurrence_starts
from tempo.planning import profiles
from tempo.planning.service import (
    REPLAN_LOCK,
    PlanningNotConfiguredError,
    lock_replan,
    replan,
)
from tempo.transport.itinerary import (
    search,
)
from tempo.transport.motis import ServedTimetable
from tempo.transport.routing import (
    RoutingProvider,
    RoutingUnavailableError,
)

logger = logging.getLogger(__name__)

Sessions = sessionmaker[Session]


class JobError(RuntimeError):
    pass


def record_run(session: Session, name: str, started: datetime, error: str | None) -> None:
    finished = datetime.now(UTC)
    values = {
        "name": name,
        "last_started_at": started,
        "last_finished_at": finished,
        "last_status": "error" if error else "ok",
        "last_error": None if error is None else error[:2000],
    }
    if error is None:
        values["last_success_at"] = finished
    stmt = insert(JobRunRow).values(**values)
    session.execute(
        stmt.on_conflict_do_update(
            index_elements=["name"], set_={k: stmt.excluded[k] for k in values if k != "name"}
        )
    )


def run_job(
    sessions: Sessions,
    name: str,
    job: Callable[[], Any],
    *,
    due: Callable[[], bool] | None = None,
    records_success: bool = False,
) -> bool:
    started = datetime.now(UTC)
    error = None
    try:
        # A database out of reach while asking is not a failure of the job: recorded, it
        # would stay on a daily job already done until the next day (#75).
        if due is not None and not due():
            return False
    except OperationalError as exc:
        logger.warning("job %s not checked: %s", name, exc)
        return False
    try:
        result = job()
        if records_success:
            return result is not None
    except Exception as exc:
        logger.error("job %s failed: %s", name, exc)
        logger.debug("%s", traceback.format_exc())
        error = f"{type(exc).__name__}: {exc}"
    try:
        with sessions.begin() as session:
            record_run(session, name, started, error)
    except Exception:
        logger.exception("could not record run for job %s", name)
        return False
    return error is None


def replan_due(session: Session, now: datetime) -> str | None:
    """Why a re-plan is due now, or None."""
    version = active_version(session)
    planned_at = None if version is None else version.summary.get("planned_at")
    last = None if planned_at is None else datetime.fromisoformat(planned_at)
    state = replan_state(session)
    already_attempted = state.revision is None or state.revision == state.attempt_revision
    if (
        state.attempt_at is not None
        and already_attempted
        and now - state.attempt_at < REPLAN_RETRY_AFTER
    ):
        return None
    if state.revision is not None:
        return "requested"
    if last is None:
        return "first plan"
    if now - last >= STALE_PLAN_AFTER:
        return "stale"
    return None


def replan_job(
    sessions: Sessions, routing: RoutingProvider, now: datetime, tz: ZoneInfo
) -> str | None:
    with sessions.begin() as session:
        # Decide whether work is due under the same lock used by the publisher.
        # Another API or worker invocation already holding it can finish on its own.
        if not session.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": REPLAN_LOCK}):
            return None
        reason = replan_due(session, now)
        if reason is None:
            return None
        started = datetime.now(UTC)
        request = replan_request(session)
        tried = replan_state(session).attempt_at  # the previous attempt
        with sessions.begin() as attempt:
            record_replan_attempt(attempt, now, request)
        error = None
        try:
            # Nothing of a calculation that stops is kept (missed sessions included): they are
            # found again by the next one, as with ``plan_now``.
            with session.begin_nested():
                version = replan(session, routing, now, tz, reason=reason)
            if version.state != "active":
                error = f"PlanRejected: {version.solver_status}"
        except RoutingUnavailableError as exc:
            error = f"RoutingUnavailableError: {exc}"
            # A short outage (MOTIS restarting) stays silent: said only when the previous
            # attempt, at least ``REPLAN_RETRY_AFTER`` before, failed too (a new request may
            # come sooner), in plain words (user's request of 11/12).
            previous = session.get(JobRunRow, "replan")
            if (
                previous is not None
                and (previous.last_error or "").startswith("RoutingUnavailableError")
                and tried is not None
                and now - tried >= REPLAN_RETRY_AFTER
            ):
                notify(
                    session,
                    "routing_outage",
                    "Trajets indisponibles",
                    "Tempo ne peut pas calculer les trajets pour le moment. Ton planning actuel "
                    "est gardé et sera mis à jour dès que possible.",
                    f"routing_outage:{now.astimezone(tz).date().isoformat()}",
                )
        except PlanningNotConfiguredError as exc:
            error = "PlanningNotConfiguredError: missing planning inputs"
            notify(
                session,
                "setup",
                "Tempo n'est pas encore configuré",
                f"{exc}. Dites à Tempo dans la conversation où vous habitez (vos résidences "
                "et leur alternance).",
                "setup:home",
            )
        record_run(session, "replan", started, error)
        return reason


# --- travel profiles ---

PROFILES_JOB = "travel_profiles"


def travel_profiles_due(sessions: Sessions, now: datetime) -> bool:
    """After a failed round, the next one waits like an automatic re-plan (MOTIS outage)."""
    with sessions() as session:
        run = session.get(JobRunRow, PROFILES_JOB)
    return (
        run is None
        or run.last_status != "error"
        or run.last_finished_at is None
        or now - run.last_finished_at >= REPLAN_RETRY_AFTER
    )


def travel_profile_job(
    sessions: Sessions,
    routing: RoutingProvider,
    served: Callable[[], ServedTimetable],
    now: datetime,
    tz: ZoneInfo,
    *,
    budget: float = TICK_SECONDS,
) -> dict[str, int]:
    """Keep only the travel profiles of the timetable MOTIS serves, then complete them,
    nearest dates first, for at most one tick (``budget`` seconds; the other jobs and the
    heartbeat keep their pace). Each profile commits on its own and MOTIS is queried outside any
    transaction. A failed search skips its pair for this round and fails the job; a search the
    routing refused (HTTP 4xx, malformed answer) is not stored (the calculation searches that
    day directly, its cause then reported); a place deleted meanwhile drops its profile. When
    the served timetable is unknown, nothing is deleted."""
    started = monotonic()
    timetable = served()
    with sessions.begin() as session:
        access = access_routing(session, routing)
        needed = profiles.wanted(session, access, now, tz, timetable.last_day)
        removed = profiles.prune(session, timetable.version, needed)
        todo = profiles.missing(session, timetable.version, needed)
    built, first_error = 0, ""
    failed, gone = set[tuple[str, str]](), set[tuple[str, str]]()
    for item in todo:
        if monotonic() - started >= budget:
            break
        pair = (item.origin.id, item.destination.id)
        if pair in failed or pair in gone:
            continue
        try:
            answers = search(access, item.query)
        except RoutingUnavailableError as exc:
            failed.add(pair)
            first_error = first_error or f"{item.day}: {exc}"
            continue
        if any(answer.refused for answer in answers):
            # Never stored: a passing refusal (HTTP 429, 408 of a proxy...) would make the pair
            # impossible until the next timetable. The calculation searches it directly.
            continue
        try:
            with sessions.begin() as session:
                profiles.store(session, timetable.version, item, answers, now)
        except IntegrityError as exc:
            if not isinstance(exc.orig, ForeignKeyViolation):
                raise
            gone.add(pair)  # one of the places was deleted meanwhile: its profiles go with it
            continue
        built += 1
    if failed:
        raise RoutingUnavailableError(
            f"travel profiles of {len(failed)} pair(s) not searched, first on {first_error}"
        )
    return {"built": built, "missing": len(todo) - built, "removed": removed}


# --- retention ---


def _deleted(session: Session, statement: Any) -> int:
    result = session.execute(statement)
    return int(getattr(result, "rowcount", 0) or 0)


def retention_due(sessions: Sessions, now: datetime, tz: ZoneInfo, job: str = "retention") -> bool:
    """Retry after the local retention hour until this day's purge has committed."""
    local = now.astimezone(tz)
    if local.hour < RETENTION_HOUR:
        return False
    with sessions() as session:
        success = get_setting(session, f"{job}_success_at")
        return (
            success is None or datetime.fromisoformat(success).astimezone(tz).date() != local.date()
        )


def retention_job(sessions: Sessions, now: datetime) -> dict[str, int]:
    """Purge personal data that is no longer useful; activities are history and stay (§5).
    ``audit_entry`` is never purged here."""
    with sessions() as session:
        lock_replan(session)
        old_versions = select(ScheduleVersion.id).where(
            ScheduleVersion.state.in_(("superseded", "rejected")),
            ScheduleVersion.created_at < now - VERSION_RETENTION,
        )
        counts = {
            # A past session of study or a task lives as long as its plan version did (its
            # work log keeps the minutes, without the session); the others are the history of
            # their activity.
            "work_sessions": _deleted(
                session,
                delete(PlanItemRow).where(
                    PlanItemRow.kind == "session",
                    PlanItemRow.end_at < now - VERSION_RETENTION,
                    PlanItemRow.activity_id.in_(
                        select(ActivityRow.id).where(ActivityRow.kind.in_(WORK_CATEGORIES))
                    ),
                ),
            ),
            "schedule_versions": _deleted(
                session, delete(ScheduleVersion).where(ScheduleVersion.id.in_(old_versions))
            ),
            "notifications": _deleted(
                session,
                delete(NotificationRow).where(
                    NotificationRow.acknowledged_at < now - NOTIFICATION_RETENTION
                ),
            ),
            "proposals": _deleted(
                session,
                delete(ProposalRow).where(
                    (
                        (ProposalRow.status != "pending")
                        & (ProposalRow.decided_at < now - PROPOSAL_RETENTION)
                    )
                    | (
                        (ProposalRow.status == "pending")
                        & (ProposalRow.kind == "plan_changes")
                        & (ProposalRow.expires_at < now - PROPOSAL_RETENTION)
                    ),
                ),
            ),
        }
        set_setting(session, "retention_success_at", now.isoformat())
        session.commit()
        return counts


# --- user reminders, recurring events, conversation retention ---


def _reminder_due(
    session: Session, row: ReminderRow, now: datetime, tz: ZoneInfo, since: datetime
) -> list[datetime]:
    """Due instants of ``row`` until ``now``. However late, those missed (after ``since``: the
    last success of the job, the creation of the reminder) are said, nothing is dropped in
    silence (#59); not those of an activity moved into the past or begun before the reminder.
    Before a flexible activity, each session still planned. Cancels the reminder when its target
    is gone."""
    if row.target_type == "time":
        if row.remind_at is None:
            return []
        if row.rrule is None:
            return [row.remind_at] if row.remind_at <= now else []
        return recurrence_starts(
            row.rrule, row.remind_at, tz, since, now + timedelta(microseconds=1)
        )
    act = session.get(ActivityRow, uuid.UUID(row.target_id))
    if act is None or act.status in ("cancelled", "done", "missed"):
        row.status = "cancelled"
        return []
    last = act.latest_end_at
    if act.scheduling == "fixed":
        starts = [act.earliest_start_at]
    else:
        starts = [s.start_at for s in act.sessions if s.state == "planned"]
    if last is not None and now >= last + REMINDER_GRACE:
        row.status = "done"  # the target is long past: nothing left to follow
    before = timedelta(minutes=row.offset_minutes)
    return [s - before for s in starts if s - before <= now and (now < s or s - before > since)]


def reminders_job(sessions: Sessions, now: datetime, tz: ZoneInfo) -> int:
    """Fire due reminders as notifications, those missed during an outage included, said late.
    Identity = reminder + due instant, so a restart never duplicates one and a moved target gets
    a fresh reminder at its new time. Returns the number of new ones."""
    fired = 0
    with sessions() as session:
        run = session.get(JobRunRow, "reminders")
        success = None if run is None else run.last_success_at
        # The success is recorded after the round, whose instant is a little earlier.
        last = None if success is None else min(now, success) - LATE_REMINDER
        for row in session.scalars(select(ReminderRow).where(ReminderRow.status == "active")):
            prefix = f"user_reminder:{row.id}:"
            told = set(
                session.scalars(
                    select(NotificationRow.dedupe_key).where(
                        NotificationRow.dedupe_key.startswith(prefix)
                    )
                )
            )
            since = row.created_at if last is None else max(row.created_at, last)
            try:
                due_times = _reminder_due(session, row, now, tz, since)
            except DomainError as exc:
                logger.warning("could not expand reminder %s: %s", row.id, exc)
                continue
            for due in due_times:
                key = prefix + due.astimezone(UTC).isoformat()
                if key in told:
                    continue
                late = ""
                if now - due > LATE_REMINDER:
                    late = f" (en retard, prévu le {due.astimezone(tz):%d/%m à %H:%M})"
                notify(session, "reminder", "Rappel" + late, row.message, key)
                fired += 1
            if row.target_type == "time" and row.rrule is None and due_times:
                row.status = "done"
        session.commit()
    return fired


def series_job(sessions: Sessions, now: datetime) -> int:
    """Keep recurring personal events materialised on the rolling horizon."""
    with sessions() as session:
        lock_replan(session)
        created = expand_all_series(session, now)
        if created:
            request_replan(session, now, "series")
        session.commit()
        return created


def conversation_retention_job(sessions: Sessions, now: datetime) -> int:
    """Delete old expired drafts and expired idempotency records."""
    with sessions() as session:
        keys = _deleted(
            session,
            delete(SettingRow).where(
                SettingRow.key.like("idem:%"),
                SettingRow.value["value"]["at"].astext
                < (now - IDEMPOTENCY_RETENTION).astimezone(UTC).isoformat(),
            ),
        )
        drafts = _deleted(
            session,
            delete(ProposalRow).where(
                ProposalRow.kind == CONVERSATION_DRAFT_KIND,
                ProposalRow.expires_at < now - CONVERSATION_RETENTION,
            ),
        )
        set_setting(session, "conversation_retention_success_at", now.isoformat())
        session.commit()
        return keys + drafts
