"""Background jobs. Each job is a plain function over a session factory so it can
be tested against a real PostgreSQL without the scheduling loop.

- ``ics_sync``: download the university feed (URL saved from Home Assistant, ``PUT /v1/ics``;
  it often embeds a personal token: never logged), parse window + margin, reconcile, notify
  near-term changes and request a re-plan when anything changed.
  Protected commitments are never moved here: the re-plan turns conflicts into proposals.
- ``travel_profiles``: complete the day profiles of the timetable MOTIS serves (last job of a
  round, ``planning.profiles``).
- ``replan``: run the planning pipeline when requested, nightly, or when the plan is stale.
  MOTIS unavailable: the published plan stays, the outage is notified and the re-plan tried
  again after ``REPLAN_RETRY_AFTER``.
- ``departure_check``: re-check the next outbound trip from the phone's CURRENT position with live
  routing and notify the user when they must leave now / earlier, are at risk or late.
A failing job records its error in ``job_run`` in a separate transaction (security review item:
a failed sync must leave a trace even though its own transaction was rolled back).
"""

import ipaddress
import logging
import socket
import traceback
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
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
    DEPARTURE_LOOKAHEAD,
    ICS_MARGIN,
    ICS_PAST,
    IDEMPOTENCY_RETENTION,
    LATE_REMINDER,
    LEFT_PLACE_RADIUS_M,
    MAX_ICS_BYTES,
    NEAR_TERM_CHANGE,
    NIGHTLY_REPLAN,
    NOTIFICATION_RETENTION,
    ON_BOARD_RADIUS_M,
    PROPOSAL_RETENTION,
    REMINDER_GRACE,
    REPLAN_RETRY_AFTER,
    RETENTION_HOUR,
    STALE_PLAN_AFTER,
    TICK_SECONDS,
    TRAVEL_REFRESH_FAR,
    TRAVEL_REFRESH_HORIZON,
    TRAVEL_REFRESH_NEAR,
    VEHICLE_SLACK,
    VERSION_RETENTION,
    WORK_CATEGORIES,
)
from tempo.db.models import (
    ActivityRow,
    JobRunRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    ReminderRow,
    ScheduleVersion,
    SettingRow,
)
from tempo.db.store import (
    access_routing,
    active_version,
    attended,
    digest,
    get_setting,
    notify,
    notify_trip,
    phone_position,
    place_directory,
    record_replan_attempt,
    replan_request,
    replan_state,
    request_replan,
    resolve_absent,
    set_setting,
    trip_conditions,
)
from tempo.domain.models import FixedEvent
from tempo.domain.ops import DomainError, expand_all_series, recurrence_starts
from tempo.planning import profiles
from tempo.planning.engine import under_way
from tempo.planning.service import (
    REPLAN_LOCK,
    PlanningNotConfiguredError,
    lock_replan,
    read_until,
    replan,
)
from tempo.sync.ics import IcsParseError, parse_ics
from tempo.sync.ics_repository import apply_ics_sync, buildings
from tempo.timeutil import utc
from tempo.transport.access import around, published_access
from tempo.transport.departure import (
    DepartureAdvice,
    DepartureStatus,
    check_departure,
    checked_position,
    planned_ride,
)
from tempo.transport.itinerary import (
    Objective,
    TripQuery,
    find_trips,
    journey_notes,
    journey_payload,
    leg_payload,
    ride_name,
    search,
)
from tempo.transport.location import (
    LocatedEvent,
    PhonePosition,
    PositionStatus,
    assess_position,
    is_at,
    place_at,
    same_place,
)
from tempo.transport.motis import ServedTimetable, Vehicle
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import (
    STREET_MODES,
    Journey,
    RoutingProvider,
    RoutingRefusedError,
    RoutingUnavailableError,
)

logger = logging.getLogger(__name__)

ALERT_STATUSES = frozenset(
    {
        DepartureStatus.LEAVE_NOW,
        DepartureStatus.LEAVE_EARLIER,
        DepartureStatus.AT_RISK,
        DepartureStatus.LATE,
        DepartureStatus.IMPOSSIBLE,
    }
)
"""The statuses the user hears about as soon as they appear. An unknown position or routing is
said by the departure reminders, which then follow the published plan (user's request of
10/12: fewer notifications)."""
REPLAN_STATUSES = frozenset(
    {
        DepartureStatus.LEAVE_EARLIER,
        DepartureStatus.AT_RISK,
        DepartureStatus.LATE,
        DepartureStatus.IMPOSSIBLE,
    }
)
"""Statuses reached only from a fresh phone position: away from the planned origin, the plan
is computed again from where the user really is."""
HELD_STATUSES = REPLAN_STATUSES - {DepartureStatus.LEAVE_EARLIER}
"""No journey from the phone keeps the margin: said only once the planned ride is missed
(``planned_ride``)."""

Sessions = sessionmaker[Session]
Vehicles = Callable[[Coordinates, datetime, float, timedelta], tuple[Vehicle, ...]]
"""The vehicles near a point at a time (``MotisClient.vehicles``)."""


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
) -> dict[str, int]:
    window = (now - ICS_PAST, now + CALENDAR_FUTURE)
    try:
        imported = parse_ics(data, window[0], window[1] + ICS_MARGIN, default_tz=tz)
    except IcsParseError as exc:
        raise JobError(str(exc)) from None
    with sessions() as session:
        lock_replan(session)
        run, changes = apply_ics_sync(session, source_name, imported, window, now=now)
        counts = {
            "added": run.added,
            "removed": run.removed,
            "changed": run.changed,
            "restored": run.restored,
        }
        changed = sum(counts.values())
        if run.status == "suspect":
            notify(
                session,
                "ics_suspect",
                "Horaire universitaire suspect",
                "Le flux iCal semble vide ou a perdu beaucoup d'événements : aucune suppression "
                "n'a été appliquée. Vérifiez le calendrier de l'université.",
                f"ics_suspect:{now.date()}",
            )
        elif changed:
            soon = [line for c in changes if (line := _ics_change(c, now, tz))]
            if soon:
                notify(
                    session,
                    "ics_changed",
                    "Horaire universitaire modifié",
                    " ; ".join(soon) + ". Le planning d'étude et les trajets sont recalculés ; "
                    "les éléments verrouillés ou commencés restent en place.",
                    f"ics_changed:{run.id}",
                )
            # Past changes count too: the day's residence change is the end of its last class.
            until = read_until(session, now, tz)
            if soon or any(_starts_before(c, until) for c in changes):
                request_replan(session, now, "ics")
        for warning in [*imported.warnings, *imported.skipped]:
            # Skipped items (all-day or invalid events) are never dropped silently.
            notify(
                session,
                "ics_warning",
                "Horaire : élément à vérifier",
                warning,
                f"icsw:{warning}",
            )
        _ask_locations(session, source_name, imported.events, now)
        session.commit()
        return counts


def _ask_locations(session: Session, feed: str, events: list[FixedEvent], now: datetime) -> None:
    """Where a location no alias translates is: asked once per text of its buildings
    (``buildings``: the first class to come named, due at its start), until an alias translates
    it and the next sync places the classes; the question goes once no class of the feed names
    it."""
    places = place_directory(session)
    unknown: dict[str, FixedEvent] = {}
    for event in sorted(events, key=lambda e: utc(e.start)):
        written = buildings(event.location)
        if written and utc(event.end) > utc(now) and places.resolve(written) is None:
            unknown.setdefault(written, event)
    asked: set[str] = set()
    for written, event in unknown.items():
        key = f"location:{feed}:{digest(written)}"
        asked.add(key)
        notify(
            session,
            "question",
            "Tempo a besoin d'une précision",
            f"Où a lieu « {event.summary} » (lieu indiqué : « {written} ») ? Donnez le lieu ou son "
            "adresse pour que je planifie le trajet.",
            key,
            due_at=event.start,
        )
    resolve_absent(session, ("question",), asked, now, f"location:{feed}:")


def _starts_before(change: dict[str, Any], until: datetime) -> bool:
    """Its old or new time starts before ``until`` (``planning.service.read_until``)."""
    return any(
        datetime.fromisoformat(v["start_at"]) < until
        for v in (change.get("before"), change.get("after"))
        if v
    )


def _ics_change(change: dict[str, Any], now: datetime, tz: ZoneInfo) -> str | None:
    """A class change of times or of place in the coming days, with its old and new values
    (None: later, or its times kept and no known place left: a place found by an alias answers
    the question of its place only). A change of place alone is told too (issue #22)."""
    before, after = change.get("before"), change.get("after")
    starts = [datetime.fromisoformat(s["start_at"]) for s in (before, after) if s]
    if not any(now <= start <= now + NEAR_TERM_CHANGE for start in starts):
        return None
    if before and after:
        times = [
            [datetime.fromisoformat(v[k]) for k in ("start_at", "end_at")] for v in (before, after)
        ]
        if times[0] == times[1]:
            was, now_at = before.get("location"), after.get("location")
            if was is None or was == now_at:
                return None
            start = datetime.fromisoformat(after["start_at"]).astimezone(tz)
            where = now_at or "lieu inconnu"
            return f"« {after['summary']} » du {start:%d/%m %H:%M} : {was} → {where}"

    def slot(value: dict[str, Any]) -> str:
        start = datetime.fromisoformat(value["start_at"]).astimezone(tz)
        end = datetime.fromisoformat(value["end_at"]).astimezone(tz)
        where = f", {value['location']}" if value.get("location") else ""
        return f"{start:%d/%m %H:%M}-{end:%H:%M}{where}"

    if before is None:
        return None if after is None else f"« {after['summary']} » ajouté : {slot(after)}"
    if after is None:
        return f"« {before['summary']} » du {slot(before)} supprimé"
    return f"« {after['summary']} » : {slot(before)} → {slot(after)}"


# --- re-planning ---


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


# --- departure check ---


def refresh_travel(sessions: Sessions, fetch: Callable[[str], Journey], now: datetime) -> int:
    """Record MOTIS's current view of the published journeys (``plan_item.observed`` only:
    their times, places and status are the plan's)."""
    with sessions() as session:
        trips = {
            (row.id, row.version_id): row.trip
            for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        }
        buffer = timedelta(minutes=int(get_setting(session, "buffer_minutes")))
        next_trip = _followed(session, now)
        followed = None if next_trip is None else next_trip.id
    # MOTIS is queried outside any transaction; a journey is updated only if not republished.
    updates = {
        key: _observe(trip, fetch, now, buffer, followed=key[0] == followed)
        for key, trip in trips.items()
        if _refresh_due(trip, now)
    }
    if not updates:
        return 0
    recorded = 0
    with sessions.begin() as session:
        lock_replan(session)
        for (identifier, version_id), (patch, messages, disrupted) in updates.items():
            row = session.get(PlanItemRow, identifier)
            if row is None or row.version_id != version_id:
                continue
            trip = row.trip
            if trip.get("refresh_attempt_at", "") >= patch["refresh_attempt_at"]:
                continue
            row.observed = {**(row.observed or {}), **patch}
            recorded += 1
            if messages:
                message = "\n".join(dict.fromkeys(messages))
                notify(
                    session,
                    "transport",
                    f"Trajet vers {trip['destination_name']}",
                    message,
                    # One per trip on the phone (``notification_tag``): a new notice replaces
                    # the previous one (user's request of 11/12).
                    f"transport:{digest(trip['itinerary_id'])}:{digest(message)}",
                )
            if disrupted and replan_request(session) is None:
                request_replan(session, now, "transport")
    return recorded


def _refresh_due(trip: dict[str, Any], now: datetime) -> bool:
    """A native itinerary not over yet, within the refresh horizon, not checked too recently
    (every minute close to the departure, then every five minutes)."""
    if not trip.get("itinerary_id"):
        return False
    start = datetime.fromisoformat(trip["start"])
    arrival = (trip.get("observed") or {}).get("arrival") or trip["end"]
    if datetime.fromisoformat(arrival) <= now or start - now > TRAVEL_REFRESH_HORIZON:
        return False
    interval = TRAVEL_REFRESH_NEAR if start - now <= DEPARTURE_LOOKAHEAD else TRAVEL_REFRESH_FAR
    checked = trip.get("refresh_attempt_at")
    return not checked or now - datetime.fromisoformat(checked) >= interval


def _observe(
    trip: dict[str, Any],
    fetch: Callable[[str], Journey],
    now: datetime,
    buffer: timedelta,
    *,
    followed: bool,
) -> tuple[dict[str, Any], list[str], bool]:
    """MOTIS's current view of a planned itinerary: the patch of the trip, the news for the
    user, and whether the trip is newly compromised (told and a re-plan requested once per
    itinerary while the journey stays published: ``observed.compromised``, the itinerary found
    compromised, ``service._write_journey``). Compromised (user's decision of 19/12, issue
    #18): a cancelled ride, and a lateness past the arrival margin or a broken change, except
    for the journey the departure check follows (``followed``, ``_followed``), whose lateness
    and missed change are the check's alone (rule of 15/12), never told twice. A ride ahead of
    the published departure never is. Only an outbound journey has an arrival margin: a way
    back is compromised by a cancellation alone, never by its lateness (user's decision of
    19/12 after the review). A broken change never shows here: ``Journey`` refuses overlapping
    legs, such an answer is a malformed one (ARCHITECTURE.md §12, the user's to decide)."""
    patch: dict[str, Any] = {"refresh_attempt_at": now.isoformat(), "refresh_status": "unavailable"}
    try:
        # MOTIS answers between transport points: the published access legs surround it again,
        # door to door as published (never the access points saved since).
        journey = around(fetch(trip["itinerary_id"]), *published_access(trip.get("legs", [])))
    except (RoutingUnavailableError, RoutingRefusedError):
        return patch, [], False
    observed = journey_payload(journey, operator_key="agency")
    outbound = not trip.get("returning")
    disrupted = any(leg.cancelled for leg in journey.legs) or (
        not followed
        and (
            (outbound and journey.arrival + buffer > datetime.fromisoformat(trip["end"]))
            or any(c["margin_seconds"] < 0 for c in observed["connections"])
        )
    )
    newly = disrupted and trip.get("compromised") != trip["itinerary_id"]
    previous = trip.get("observed") or trip
    # As for the departure alerts (0.16.6), the notices and line delays stay in the journey's
    # description, never in a notification: the user never asked for them (11/12); only a new
    # platform and a compromised journey are notified.
    messages: list[str] = []
    for before, after in zip(
        (leg for leg in previous.get("legs", []) if leg.get("trip_id")),
        (leg for leg in observed["legs"] if leg.get("trip_id")),
        strict=False,
    ):
        for field in ("departure_track", "arrival_track"):
            if after.get(field) and after[field] != before.get(field):
                messages.append(
                    f"{after.get('line') or after['mode']} : nouveau quai {after[field]}."
                )
    if newly:
        messages.append("Trajet compromis. Tempo vérifie les alternatives.")
    margin = (
        int((datetime.fromisoformat(trip["event_start"]) - journey.arrival).total_seconds())
        if outbound and trip.get("event_start")
        else None
    )
    patch.update(
        refresh_status="disrupted" if disrupted else "checked",
        observed={"checked_at": now.isoformat(), **observed, "arrival_margin_seconds": margin},
    )
    if disrupted:
        patch["compromised"] = trip["itinerary_id"]
    return patch, messages, newly


@dataclass(frozen=True, slots=True)
class _Trip:
    start: datetime
    end: datetime
    departure: datetime | None
    destination: Place
    title: str
    event_start: datetime
    """Official start of the commitment (never shifted by the class tolerance)."""
    origin: str
    """Place id the journey leaves from (``gps``: the phone position at planning time)."""
    serves: tuple[str, ...]
    """The events it leaves and reaches (a direct journey between two activities: both)."""
    legs: list[dict[str, Any]]
    """The planned journey (``journey_payload``), as MOTIS last observed it when it did."""
    refreshed: datetime | None = None
    """The departure of the journey as MOTIS last observed it (``observed``), when it did."""
    under_way: bool = False
    """The journey of a planned location the user is already on the way to
    (``engine.heading_journey``): followed on board, never a departure alert."""


def _followed(session: Session, now: datetime) -> PlanItemRow | None:
    """The journey the departure check follows: the first outbound one leaving within
    ``DEPARTURE_LOOKAHEAD`` and not over (ways back to the base, whichever it is, have no
    commitment to reach in time)."""
    rows = session.scalars(
        select(PlanItemRow)
        .where(
            PlanItemRow.kind == "travel",
            PlanItemRow.end_at > now,
            PlanItemRow.start_at <= now + DEPARTURE_LOOKAHEAD,
        )
        .order_by(PlanItemRow.start_at, PlanItemRow.end_at)
    )
    return next((row for row in rows if not row.trip.get("returning")), None)


def _next_outbound(session: Session, now: datetime) -> _Trip | None:
    row = _followed(session, now)
    if row is None:
        return None
    trip = row.trip
    departure = trip.get("departure")
    refreshed = (trip.get("observed") or {}).get("departure")
    return _Trip(
        row.start_at,
        row.end_at,
        None if departure is None else datetime.fromisoformat(departure),
        Place(
            trip["destination"],
            trip["destination_name"],
            _coordinates(session, trip["destination"]),
        ),
        trip.get("event_title") or trip["destination_name"],
        datetime.fromisoformat(trip.get("event_start") or trip["end"]),
        trip["origin"],
        tuple(trip.get("serves", ())),
        list((trip.get("observed") or trip).get("legs") or ()),
        None if refreshed is None else datetime.fromisoformat(refreshed),
        under_way=under_way(trip["origin"], row.anchor),
    )


def _coordinates(session: Session, place_id: str) -> Coordinates:
    row = session.get(PlaceRow, place_id)
    if row is None:
        raise JobError(f"place {place_id} disappeared")
    return row.coordinates


def _origin(session: Session, trip: _Trip) -> Coordinates | None:
    """Where the journey leaves from; None from the phone position (``gps``) or from a place
    deleted since the plan, then checked as from ``gps`` (review of issue #6)."""
    row = None if trip.origin == "gps" else session.get(PlaceRow, trip.origin)
    return None if row is None else row.coordinates


def _follow_phone_place(session: Session, position: PhonePosition | None, now: datetime) -> None:
    """The plan is computed again as soon as the fresh phone position reaches a known place
    away from the last one reached (decision of 09/12; the first one ever seen is only
    recorded), whatever the time of the next commitment: the planner leaves from that place,
    not before now (``PlanningInput.reached``). Places that count as one (``same_place``, such
    as the buildings of a campus) are no change."""
    if position is None or assess_position(position, now) is not PositionStatus.FRESH:
        return
    directory = place_directory(session)
    place = place_at(position, directory.places)
    last = get_setting(session, "phone_place")
    before = None if last is None else directory.get(last["id"])
    if place is None or (before is not None and same_place(place.coordinates, before.coordinates)):
        return
    set_setting(session, "phone_place", {"id": place.id, "at": now.isoformat()})
    if last is not None:  # the first place seen is no change
        request_replan(session, now, "place")


def _ask_attendance(session: Session, lesson: ActivityRow, message: str, tz: ZoneInfo) -> None:
    """Ask once whether the user goes to this class (user's request of 11/12): the question
    (``attendance``) is answered on the phone, to Lia, as if told to her (Home Assistant)."""
    title = f"{lesson.title} à {_hm(lesson.earliest_start_at, tz)}"
    notify(session, "attendance", title, message, f"attendance:{lesson.id}")


def _classes(
    session: Session, start: datetime, end: datetime
) -> list[tuple[ActivityRow, datetime, datetime]]:
    """The classes with a place the user attends over ``[start, end)``, by attended start."""
    return sorted(
        (
            item
            for item in attended(session, start, end)
            if item[0].kind == "class" and item[0].place_id
        ),
        key=lambda item: item[1],
    )


def _ask_if_leaving(
    session: Session, position: PhonePosition | None, now: datetime, tz: ZoneInfo
) -> None:
    """The phone, at the place of a class of the day still to come since today (the last
    known place it reached), is now ``LEFT_PLACE_RADIUS_M`` away from it: « tu vas encore au
    cours ? ». A class under way counts: the user leaves it before its end."""
    last = get_setting(session, "phone_place")
    if (
        last is None
        or position is None
        or assess_position(position, now) is not PositionStatus.FRESH
    ):
        return
    today = now.astimezone(tz).date()
    if datetime.fromisoformat(last["at"]).astimezone(tz).date() != today:
        return
    tomorrow = datetime.combine(today + timedelta(days=1), time(), tz)
    lesson = next((row for row, *_ in _classes(session, now, tomorrow)), None)
    place = None if lesson is None else session.get(PlaceRow, lesson.place_id)
    before = session.get(PlaceRow, last["id"])
    if (
        lesson is not None
        and place is not None
        and before is not None
        and same_place(place.coordinates, before.coordinates)
        and position.coordinates.distance_m(place.coordinates) > LEFT_PLACE_RADIUS_M
    ):
        message = f"Tu as quitté {place.name}. Tu vas encore au cours ?"
        _ask_attendance(session, lesson, message, tz)


def _ask_if_not_leaving(
    session: Session,
    trip: _Trip,
    origin: Coordinates | None,
    position: PhonePosition,
    now: datetime,
    tz: ZoneInfo,
) -> None:
    """Too late for a class and the fresh phone position still where its journey leaves from
    (``origin``, ``_origin``): « tu vas au cours ? »."""
    if (
        origin is None
        or assess_position(position, now) is not PositionStatus.FRESH
        or not is_at(position, origin)
    ):
        return
    lesson = next(
        (
            row
            for row, start, _ in _classes(
                session, trip.event_start, trip.event_start + timedelta(minutes=1)
            )
            if start == trip.event_start and row.place_id == trip.destination.id
        ),
        None,
    )
    if lesson is not None:
        _ask_attendance(session, lesson, "Tu n'es pas parti. Tu vas au cours ?", tz)


def _uses_position(check: dict[str, Any]) -> bool:
    """Whether a re-plan at the time of this departure check leaves from the phone position:
    the planner uses it from ``DEPARTURE_LOOKAHEAD`` before the commitment
    (``engine.first_origin``), later than the check of a longer journey begins."""
    return (
        bool(check)
        and datetime.fromisoformat(check["event_start"])
        - datetime.fromisoformat(check["checked_at"])
        <= DEPARTURE_LOOKAHEAD
    )


def departure_job(
    sessions: Sessions,
    routing: RoutingProvider,
    now: datetime,
    tz: ZoneInfo,
    vehicles: Vehicles | None = None,
) -> str | None:
    with sessions() as session:
        position = phone_position(session)
        _follow_phone_place(session, position, now)
        _ask_if_leaving(session, position, now, tz)
        session.commit()  # never holds ``replan_state`` during the routing below
        trip = _next_outbound(session, now)
        if trip is None:
            set_setting(session, "departure_check", None)
            session.commit()
            return None
        movable = _movable(session, trip)
        # One trip per commitment, whatever the end of its block (class tolerance, re-plans):
        # an activity the planner may move keeps its trip when it is moved (10/12).
        identity = trip.event_start.astimezone(tz).isoformat() if movable is None else movable
        if _ended(session, identity, trip.event_start):
            set_setting(session, "departure_check", None)
            session.commit()
            return DepartureStatus.ON_BOARD.value
        # On board once seen in the same vehicle in two places (user's request of 11/12):
        # never for one passing by, nor while waiting at a stop (``_inside``).
        # The first place seen with a vehicle stays with the worker: never shown (``_gps``).
        previous = get_setting(session, "departure_check") or {}
        # On board, the phone is no longer asked for its position (user's request of 11/12):
        # the ride stays followed until a fresh position updates it.
        if (
            previous.get("status") == DepartureStatus.ON_BOARD
            and previous.get("event_start") == trip.event_start.isoformat()
            and (position is None or assess_position(position, now) is not PositionStatus.FRESH)
        ):
            return DepartureStatus.ON_BOARD.value
        seen = get_setting(session, "vehicle_sighting")
        origin = _origin(session, trip)
        vehicle = _vehicle(vehicles, trip, origin, position, now, seen)
        # Taken in the vehicle: once on board in it, every position with it; before, only one
        # taken once it has left the stop the phone is at (``_inside``).
        aboard = None
        if (
            vehicle is not None
            and position is not None
            and (
                _inside(vehicle, position)
                or (
                    previous.get("status") == DepartureStatus.ON_BOARD
                    and (seen or {}).get("trip_id") == vehicle.trip_id
                )
            )
        ):
            aboard = position.coordinates
        sighting = _sighting(seen, vehicle, aboard)
        set_setting(session, "vehicle_sighting", sighting)
        planned_left = (
            vehicle is not None
            and position is not None
            and vehicle.trip_id in _rides_left(trip, utc(position.observed_at))
        )
        # Already on board, the next ride of the planned journey (left: ``_vehicle``) needs no
        # second place.
        if (
            aboard is not None
            and vehicle is not None
            and position is not None
            and sighting is not None
            and (
                aboard.distance_m(Coordinates(sighting["lat"], sighting["lon"]))
                > max(ON_BOARD_RADIUS_M, position.accuracy_m)
                or (previous.get("status") == DepartureStatus.ON_BOARD and planned_left)
            )
            and (onward := _journey_on(session, routing, trip, vehicle, tz)) is not None
        ):
            # Where the vehicle goes next, for the journey of a planned location the user is on
            # the way to (``planning.service._heading``), with the position it was found with.
            stop = vehicle.next_stop
            ride = {
                "next_stop": {"lat": stop.lat, "lon": stop.lon, "stop_id": stop.stop_id},
                "arrival": vehicle.arrival.isoformat(),
                "seen": position.observed_at.isoformat(),
            }
            set_setting(session, "vehicle_sighting", {**sighting, "ride": ride})
            _follow_ride(session, trip, vehicle, onward, identity, now, tz)
            session.commit()
            return DepartureStatus.ON_BOARD.value
        if trip.under_way:  # already left: nothing to tell before the ride is found
            set_setting(session, "departure_check", None)
            session.commit()
            return None
        # Seen once with a ride of the planned journey that has left: on board but for the
        # second place, nothing new is said meanwhile (issue #4).
        if planned_left and previous.get("event_start") == trip.event_start.isoformat():
            session.commit()
            return str(previous["status"])
        # The outbound block ends at the commitment start (the margin is inside the block).
        buffer = timedelta(minutes=int(get_setting(session, "buffer_minutes")))
        target = LocatedEvent(trip.end, trip.end + timedelta(minutes=1), trip.destination)
        door_to_door = access_routing(session, routing)
        # At the origin of the journey and no nearer its stop (when known): from the place, as
        # the plan (user's decision of 19/12, issue #6); the phone position elsewhere.
        here = (
            position
            if position is None or origin is None
            else checked_position(position, trip.legs, origin)
        )
        advice = check_departure(
            target,
            here,
            door_to_door,
            now=now,
            buffer=buffer,
            planned_departure=trip.departure,
            # The conditions the model applied to the planned journey (its planned origin, the
            # events it serves), whatever the phone position.
            preference=trip_conditions(session, tz).scorer(
                trip.origin, trip.destination.id, trip.serves
            ),
        )
        # The planned ride is missed only once it has left (issue #4): while it may still be
        # caught and gets there in time, no lateness, no question and no new plan; the user is
        # told to leave now for it. Too late itself, its lateness is said at once.
        held = (
            planned_ride(door_to_door, trip.legs, here, origin, trip.destination.coordinates)
            if advice.status in HELD_STATUSES and here is not None and origin is not None
            else None
        )
        if held is not None and held.arrival <= trip.end - buffer:
            advice = DepartureAdvice(
                DepartureStatus.LEAVE_NOW, held, warnings=journey_notes(held).all
            )
        state = _check_state(trip, now, advice)
        if (
            advice.status in REPLAN_STATUSES
            and held is None  # nothing planned again before the planned bus has left (#5)
            and position is not None
            and origin is not None
            and not is_at(position, origin)
            and _uses_position(state)
            and (
                not _uses_position(previous)
                or (previous["event_start"], previous["status"])
                != (state["event_start"], state["status"])
            )
            and replan_request(session) is None
        ):
            request_replan(session, now, "departure")
        set_setting(session, "departure_check", state)
        # Late because the planned bus itself is: no question while it is still to come
        # (user's decision of 15/12, issue #5).
        if (
            advice.status in (DepartureStatus.LATE, DepartureStatus.IMPOSSIBLE)
            and position
            and held is None
        ):
            _ask_if_not_leaving(session, trip, origin, position, now, tz)
        raised: list[tuple[str, str, str, str]] = []  # the alert first (``notify_trip``)
        unknown = advice.status in (
            DepartureStatus.UNKNOWN_POSITION,
            DepartureStatus.UNKNOWN_ROUTING,
        )
        # No live check and nothing planned in time: said, never left silent.
        alert = (
            DepartureAdvice(DepartureStatus.IMPOSSIBLE)
            if unknown and trip.departure is None
            else advice
        )
        live = (
            []
            if advice.journey is None
            else [leg_payload(leg, operator_key="agency") for leg in advice.journey.legs]
        )
        # The planner moves a flexible session the user cannot reach in time: no alert, the
        # reminder of its new time follows (user's decision of 10/12).
        if alert.status in ALERT_STATUSES and not (
            movable is not None and alert.status in REPLAN_STATUSES
        ):
            title, message = _departure_alert(alert, live, trip, tz)
            raised.append(("departure", title, message, alert.status.value))
        # Without a usable live answer, reminders still follow the PLANNED departure, or the
        # refreshed one when MOTIS has the journey leaving earlier (user's decision of 19/12,
        # issue #18).
        if unknown:
            leave = min(filter(None, (trip.departure, trip.refreshed)), default=None)
            reminder = _reminder(session, leave, trip.legs, trip, now, tz, planned=True)
        elif advice.status in REMINDER_STATUSES:
            reminder = _reminder(session, advice.leave_at, live, trip, now, tz)
        else:
            reminder = None
        if reminder:
            raised.append(reminder)
        notify_trip(session, identity, raised, now, trip.event_start)
        session.commit()
        return advice.status.value


def _vehicle(
    vehicles: Vehicles | None,
    trip: _Trip,
    origin: Coordinates | None,
    position: PhonePosition | None,
    now: datetime,
    seen: dict[str, Any] | None,
) -> Vehicle | None:
    """The vehicle MOTIS has where and when a fresh position was taken (user's request of
    11/12): within ``ON_BOARD_RADIUS_M`` (or the position's accuracy when larger) of where it
    may be then (``VEHICLE_SLACK``): the one already seen, else a ride of the planned journey
    that has left, else the only one there (several: unknown). Asked only once the phone has
    left the trip's origin when known (``_origin``; ``is_at``, as for the question and the
    re-plan: user's decision of 19/12, issue #10)."""
    if (
        vehicles is None
        or position is None
        or assess_position(position, now) is not PositionStatus.FRESH
        or (origin is not None and is_at(position, origin))
    ):
        return None
    here = position.coordinates
    radius = max(ON_BOARD_RADIUS_M, position.accuracy_m)
    try:
        observed = utc(position.observed_at)
        found = vehicles(here, observed, radius, VEHICLE_SLACK)
    except (RoutingUnavailableError, RoutingRefusedError):
        return None
    # Of the rides of one vehicle the slack gives, the one running then first (the one leaving
    # when one arrives as the other leaves).
    found = tuple(
        sorted(
            (v for v in found if here.distance_to_path_m(v.path) <= radius),
            key=lambda v: not v.departure <= observed < v.arrival,
        )
    )
    for chosen in ({(seen or {}).get("trip_id")}, _rides_left(trip, observed)):
        if taken := next((v for v in found if v.trip_id in chosen), None):
            return taken
    return found[0] if len({v.trip_id for v in found}) == 1 else None


def _rides_left(trip: _Trip, at: datetime) -> set[str]:
    """The rides of the planned journey that have left their first stop at ``at``."""
    return {
        leg["trip_id"]
        for leg in trip.legs
        if leg.get("trip_id") and utc(datetime.fromisoformat(leg["start"])) <= at
    }


def _inside(vehicle: Vehicle, position: PhonePosition) -> bool:
    """Whether a position may be one taken in the vehicle before the user is on board in it:
    once it has left the stop it runs from, and not at the stop it runs to. A position taken
    before the bus leaves the stop the phone is at never counts for « Dans le bus » (user's
    decision of 20/12, issue #10, option b), which takes two positions in the vehicle itself
    (decision of 19/12)."""
    return utc(position.observed_at) >= vehicle.departure and not is_at(position, vehicle.next_stop)


def _sighting(
    previous: dict[str, Any] | None, vehicle: Vehicle | None, here: Coordinates | None
) -> dict[str, Any] | None:
    """Where the phone was first seen in this vehicle (``vehicle_sighting``, kept by the worker
    alone); ``here`` None: the position does not count (``_inside``)."""
    if vehicle is None:
        return None
    if previous is not None and previous["trip_id"] == vehicle.trip_id:
        return previous
    if here is None:
        return None
    return {"trip_id": vehicle.trip_id, "lat": here.lat, "lon": here.lon}


def _journey_on(
    session: Session, routing: RoutingProvider, trip: _Trip, vehicle: Vehicle, tz: ZoneInfo
) -> Journey | None:
    """The journey on from the next stop of the vehicle the user is on, when it gets there (real
    time), with the trip's conditions: the planned change when it is still made, else the next
    one (user's request of 11/12). None found: unknown."""
    query = TripQuery(
        vehicle.next_stop,
        trip.destination.coordinates,
        depart_after=vehicle.arrival,
        objective=Objective.EARLIEST_ARRIVAL,
        preference=trip_conditions(session, tz).scorer(
            trip.origin, trip.destination.id, trip.serves
        ),
    )
    try:
        return find_trips(access_routing(session, routing), query).best
    except RoutingUnavailableError:
        return None


def _ended(session: Session, identity: str, due_at: datetime) -> bool:
    """Whether the user was seen on board the last ride of this trip (``_follow_ride``): its
    check is over, nothing more is said about it (the walk to the commitment included)."""
    return (
        session.scalar(
            select(NotificationRow.id).where(
                NotificationRow.dedupe_key == f"departure:{identity}:on_board",
                NotificationRow.due_at == due_at,
            )
        )
        is not None
    )


def _check_state(trip: _Trip, now: datetime, advice: DepartureAdvice) -> dict[str, Any]:
    """The state of the departure check (``departure_check``) Home Assistant shows."""
    return {
        "status": advice.status.value,
        "leave_at": None if advice.leave_at is None else advice.leave_at.isoformat(),
        "minutes_late": advice.minutes_late,
        "reason": advice.reason,
        "warnings": advice.warnings,
        "checked_at": now.isoformat(),
        "event_title": trip.title,
        "event_start": trip.event_start.isoformat(),
    }


def _follow_ride(
    session: Session,
    trip: _Trip,
    vehicle: Vehicle,
    onward: Journey,
    identity: str,
    now: datetime,
    tz: ZoneInfo,
) -> None:
    """On board: no departure check. Before a change, the notification tells the next ride
    (``_journey_on``): a planned change missed and an arrival after the start are said, and
    delivered anew. On the last ride the live notification ends (``departure_end``) and so
    does the check (``_ended``)."""
    set_setting(
        session,
        "departure_check",
        _check_state(trip, now, DepartureAdvice(DepartureStatus.ON_BOARD)),
    )
    on = f"Dans le {ride_name({'mode': vehicle.mode, 'line': vehicle.line})}"
    after = next(
        (
            leg
            for leg in onward.legs
            if leg.mode not in STREET_MODES and leg.trip_id != vehicle.trip_id
        ),
        None,
    )
    if after is None:
        raised = [("departure_end", _commitment(trip, tz), on, "on_board")]
        notify_trip(session, identity, raised, now, trip.event_start)
        return
    planned = [leg.get("trip_id") for leg in trip.legs if leg["mode"] not in STREET_MODES]
    change = (
        planned[planned.index(vehicle.trip_id) + 1 :]
        if vehicle.trip_id in planned
        else [after.trip_id]
    )
    missed = bool(change) and after.trip_id != change[0]
    late = max(0, -(-(utc(onward.arrival) - utc(trip.event_start)) // timedelta(minutes=1)))
    then = f"{ride_name(leg_payload(after, operator_key='agency'))} de {_hm(after.start, tz)}"
    message = (
        ("" if not late else f"Retard de {late} min : ")
        + f"{on} · puis {then}"
        + (" (correspondance ratée)" if missed else "")
        + (f", arrivée {_hm(onward.arrival, tz)}" if missed or late else "")
    )
    # A new notification for each next ride (and once late), delivered anew to the phone.
    alert = f"ride_{digest(vehicle.trip_id + ' ' + str(after.trip_id))}" + ("_late" if late else "")
    notify_trip(
        session,
        identity,
        [("departure", _commitment(trip, tz), message, alert)],
        now,
        trip.event_start,
    )


REMINDER_STATUSES = frozenset(
    {
        DepartureStatus.ON_TIME,
        DepartureStatus.LEAVE_NOW,
        DepartureStatus.LEAVE_EARLIER,
    }
)


def _reminder(
    session: Session,
    leave_at: datetime | None,
    legs: list[dict[str, Any]],
    trip: _Trip,
    now: datetime,
    tz: ZoneInfo,
    *,
    planned: bool = False,
) -> tuple[str, str, str, str] | None:
    """Configurable departure reminders (setting ``reminder_minutes``, default 60 and 15): the
    smallest threshold already reached, as ``notify_trip`` takes it (its alert: the
    threshold). Without a live check (unknown position or routing), the reminder gives the
    departure of the published plan, or of its refreshed journey when it leaves earlier, and
    says so."""
    if leave_at is None:
        return None
    left = (leave_at - now).total_seconds() / 60
    thresholds = sorted(get_setting(session, "reminder_minutes") or [])
    reached = [m for m in thresholds if 0 <= left <= m]
    if not reached:
        return None
    message = _trip_line(f"Pars à {_hm(leave_at, tz)}", legs, None, tz)
    if planned:
        message += " (horaire prévu, sans suivi en direct)"
    return ("departure_reminder", _commitment(trip, tz), message, str(reached[0]))


def _departure_alert(
    advice: DepartureAdvice, legs: list[dict[str, Any]], trip: _Trip, tz: ZoneInfo
) -> tuple[str, str]:
    """Title and message of a departure alert, short (user's request of 10/12): the commitment
    and its official start in the title (the same for every notification of the trip, the
    fixed header of the phone's live notification), what to do and the ride to take in the
    message. Late, the ride is the next one that gets there (``check_departure``: the earliest
    arrival), the delay counted from the official start."""
    leave = "" if advice.leave_at is None else _hm(advice.leave_at, tz)
    arrival = None if advice.journey is None else advice.journey.arrival
    match advice.status:
        case DepartureStatus.LEAVE_NOW:
            action, arrival = "Pars maintenant", None
        case DepartureStatus.LEAVE_EARLIER:
            action, arrival = f"Pars plus tôt, à {leave}", None
        case DepartureStatus.AT_RISK:
            action = f"Pars à {leave}, ce sera juste"
        case DepartureStatus.LATE if arrival is not None:
            late = -(-int((arrival - trip.event_start).total_seconds()) // 60)
            action = f"Retard de {late} min : pars à {leave}"
        case _:  # IMPOSSIBLE (LATE always has a journey here: the trip ends after now)
            return _commitment(trip, tz), "Aucun trajet trouvé à temps"
    return _commitment(trip, tz), _trip_line(action, legs, arrival, tz)


def _movable(session: Session, trip: _Trip) -> str | None:
    """The activity of the flexible session the trip reaches, if the planner may still move
    it (not locked), as the identity of its trip."""
    found = session.scalar(
        select(PlanItemRow.activity_id).where(
            PlanItemRow.kind == "session",
            PlanItemRow.start_at == trip.event_start,
            PlanItemRow.locked.is_(False),
            PlanItemRow.activity_id.is_not(None),
        )
    )
    return None if found is None else str(found)


def _commitment(trip: _Trip, tz: ZoneInfo) -> str:
    return f"{trip.title} à {_hm(trip.event_start, tz)}"


def _trip_line(
    action: str, legs: list[dict[str, Any]], arrival: datetime | None, tz: ZoneInfo
) -> str:
    """« Pars à 7h02 · Bus E110 de 7h14, arrivée 8h05 »: what to do, then the first ride of the
    journey (on foot when there is none) and its arrival when it matters."""
    parts = []
    ride = next((leg for leg in legs if leg["mode"] not in STREET_MODES), None)
    if ride is not None:
        parts.append(f"{ride_name(ride)} de {_hm(datetime.fromisoformat(ride['start']), tz)}")
    elif legs and all(leg["mode"] == "WALK" for leg in legs):
        parts.append("À pied")
    if arrival is not None:
        parts.append(f"arrivée {_hm(arrival, tz)}")
    return " · ".join([action, ", ".join(parts)]) if parts else action


def _hm(moment: datetime, tz: ZoneInfo) -> str:
    """A time as said in French: « 7h05 »."""
    local = moment.astimezone(tz)
    return f"{local.hour}h{local:%M}"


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
