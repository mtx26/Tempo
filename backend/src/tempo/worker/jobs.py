"""Background jobs. Each job is a plain function over a session factory so it can
be tested against a real PostgreSQL without the scheduling loop.

- ``ics_sync``: download the university feed (the URL saved from Home Assistant before 0.24,
  ``PUT /v1/ics``, until a calendar of courses replaces it; it often embeds a personal token:
  never logged), parse window + margin, reconcile and tell the user (``sync_feed``).
  Protected commitments are never moved here: the re-plan turns conflicts into proposals.
- ``travel_profiles``: complete the day profiles of the timetable MOTIS serves (last job of a
  round, ``planning.profiles``).
- ``replan``: run the planning pipeline when requested, nightly, or when the plan is stale.
  MOTIS unavailable: the published plan stays, the outage is notified and the re-plan tried
  again after ``REPLAN_RETRY_AFTER``.
- ``departure_check``: following the next outbound trip, in ``worker.trip_tracking``.
A failing job records its error in ``job_run`` in a separate transaction (security review item:
a failed sync must leave a trace even though its own transaction was rolled back).
"""

import ipaddress
import logging
import socket
import traceback
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx2
from psycopg.errors import ForeignKeyViolation
from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import (
    CALENDAR_FUTURE,
    CONVERSATION_DRAFT_KIND,
    CONVERSATION_RETENTION,
    ICS_MARGIN,
    ICS_PAST,
    ICS_URL_SETTING,
    IDEMPOTENCY_RETENTION,
    LATE_REMINDER,
    MAX_ICS_BYTES,
    NIGHTLY_REPLAN,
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
    read_until,
    replan,
)
from tempo.sync.ics import IcsParseError, parse_ics
from tempo.sync.ics_repository import sync_feed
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
        if due is not None and not due():
            return False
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


# --- iCal ---


def is_public_host(host: str) -> bool:
    """Every address the host resolves to is public (no redirect into the internal network)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    addresses = {info[4][0] for info in infos}
    return bool(addresses) and all(ipaddress.ip_address(a).is_global for a in addresses)


def fetch_ics(
    client: httpx2.Client,
    url: str,
    *,
    allow_http: bool = False,
    host_check: Callable[[str], bool] = is_public_host,
) -> bytes:
    """Download the feed. Redirects are followed manually: each hop must stay https and point to
    a public host. Errors never include the URL (it often embeds a personal token)."""
    for _ in range(client.max_redirects + 1):
        parts = urlsplit(url)
        if parts.scheme != "https" and not (allow_http and parts.scheme == "http"):
            raise JobError("iCal URL must use https")
        if not parts.hostname or not host_check(parts.hostname):
            raise JobError("iCal host is not a public address")
        try:
            with client.stream("GET", url, follow_redirects=False) as response:
                if response.has_redirect_location:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise JobError(f"iCal download failed: HTTP {response.status_code}")
                chunks: list[bytes] = []
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_ICS_BYTES:
                        raise JobError("iCal feed larger than 10 MB: refused")
                    chunks.append(chunk)
                return b"".join(chunks)
        except JobError:
            raise
        except Exception as exc:  # any client error: report its type only, never the URL
            raise JobError(f"iCal download failed: {type(exc).__name__}") from None
    raise JobError("iCal download failed: too many redirects")


def ics_sync(
    sessions: Sessions,
    data: bytes,
    now: datetime,
    tz: ZoneInfo,
    *,
    source_name: str = "université",
    url: str | None = None,
) -> dict[str, int]:
    """Import the iCal feed ``data`` (downloaded from ``url``, when given: dropped if that URL is
    no longer the saved one, as when a calendar of courses of Home Assistant has replaced it
    meanwhile, issue #25)."""
    window = (now - ICS_PAST, now + CALENDAR_FUTURE)
    try:
        imported = parse_ics(data, window[0], window[1] + ICS_MARGIN, default_tz=tz)
    except IcsParseError as exc:
        raise JobError(str(exc)) from None
    with sessions() as session:
        lock_replan(session)
        if url is not None and get_setting(session, ICS_URL_SETTING) != url:
            return {}
        until = read_until(session, now, tz)
        label = "Horaire universitaire"
        run = sync_feed(session, source_name, label, imported, window, now=now, tz=tz, until=until)
        session.commit()
        return {
            "added": run.added,
            "removed": run.removed,
            "changed": run.changed,
            "restored": run.restored,
        }


def replan_due(session: Session, now: datetime, tz: ZoneInfo) -> str | None:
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
    nightly = datetime.combine(now.astimezone(tz).date(), NIGHTLY_REPLAN, tzinfo=tz)
    if last < nightly <= now:
        return "nightly"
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
        reason = replan_due(session, now, tz)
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
    session: Session, row: ReminderRow, now: datetime, tz: ZoneInfo
) -> list[datetime]:
    """Due instants of ``row`` in ``(now - REMINDER_GRACE, now]`` (several for a recurrence)."""
    if row.target_type == "time":
        if row.remind_at is None:
            return []
        if row.rrule is None:
            return [row.remind_at] if row.remind_at <= now else []
        return recurrence_starts(
            row.rrule, row.remind_at, tz, now - REMINDER_GRACE, now + timedelta(microseconds=1)
        )
    start = _reminder_target_start(session, row)
    if start is None:
        return []
    due = start - timedelta(minutes=row.offset_minutes)
    if now >= start + REMINDER_GRACE:
        row.status = "done"  # the target is long past: nothing left to remind
    return [due] if due <= now < start + timedelta(minutes=1) else []


def _reminder_target_start(session: Session, row: ReminderRow) -> datetime | None:
    """Current start of the target activity (a class too); cancels the reminder when its
    target is gone."""
    act = session.get(ActivityRow, uuid.UUID(row.target_id))
    if act is None or act.status in ("cancelled", "done", "missed"):
        row.status = "cancelled"
        return None
    return act.start_at


def reminders_job(sessions: Sessions, now: datetime, tz: ZoneInfo) -> int:
    """Fire due reminders as notifications. Identity = reminder + due instant, so a restart
    never duplicates one and a moved target gets a fresh reminder at its new time."""
    fired = 0
    with sessions() as session:
        for row in session.scalars(select(ReminderRow).where(ReminderRow.status == "active")):
            try:
                due_times = _reminder_due(session, row, now, tz)
            except DomainError as exc:
                logger.warning("could not expand reminder %s: %s", row.id, exc)
                continue
            for due in due_times:
                if now - due > REMINDER_GRACE:
                    continue
                late = now - due > LATE_REMINDER
                notify(
                    session,
                    "reminder",
                    "Rappel" + (" (en retard)" if late else ""),
                    row.message,
                    f"user_reminder:{row.id}:{due.astimezone(UTC).isoformat()}",
                )
                fired += 1
            one_shot = row.target_type == "time" and row.rrule is None
            if one_shot and row.remind_at is not None and row.remind_at <= now:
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
