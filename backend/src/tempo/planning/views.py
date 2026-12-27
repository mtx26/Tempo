"""Read models for Home Assistant: the merged calendar and the sensor summary."""

import re
import uuid
from collections import Counter
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tempo.const import (
    CLASS_CHANGES_PAST,
    LEAVE_NOW_WINDOW,
    TO_CONFIRM_PAST,
    TRIP_UPDATE_MAX_AGE,
    WORK_CATEGORIES,
)
from tempo.db.models import (
    ICAL,
    SHOWN,
    ActivityRow,
    AuditEntry,
    ClassAttendanceRow,
    NotificationRow,
    PlanItemRow,
    ProposalRow,
    occurrence_ref,
)
from tempo.db.store import (
    active_version,
    base_locations,
    base_place,
    get_setting,
    job_statuses,
    pending_proposals,
    place_directory,
)
from tempo.domain.ops import logged, remaining
from tempo.planning.engine import evening
from tempo.timeutil import local_midnight, utc
from tempo.transport.places import Place


def describe_changes(
    session: Session, diff: dict[str, Any], tz: ZoneInfo
) -> tuple[list[str], list[str]]:
    """A re-plan in words: its concrete changes (old and new times of an activity whose one
    session moved, counts otherwise, zero counts left out), and only the problems it adds or that
    the request leaves on what it changes (``service.publish``), never the others the plan
    already had."""
    moved = diff.get("moved_sessions", [])
    named = (
        {m["id"] for m in moved}
        | set(diff.get("added_sessions", []))
        | set(diff.get("removed_sessions", []))
        | set(diff.get("new_unplaced_activities", []))
        | set(diff.get("new_unplanned", {}))
        | set(diff.get("new_deadline_misses", []))
    )
    rows = {
        str(row.id): row
        for row in session.scalars(
            select(ActivityRow).where(ActivityRow.id.in_([uuid.UUID(i) for i in named]))
        )
    }
    titles = {activity: row.title for activity, row in rows.items()}

    def when(value: str) -> str:
        return f"{datetime.fromisoformat(value).astimezone(tz):%d/%m à %H:%M}"

    by_activity: dict[str, list[dict[str, str]]] = {}
    for m in moved:
        by_activity.setdefault(m["id"], []).append(m)
    changes = [
        f"« {titles.get(a, a)} » déplacée du {when(ms[0]['from'])} au {when(ms[0]['to'])}"
        if len(ms) == 1
        else f"« {titles.get(a, a)} » : {len(ms)} séances déplacées"
        for a, ms in by_activity.items()
    ]
    for key, label in (("added_sessions", "ajoutée(s)"), ("removed_sessions", "retirée(s)")):
        # By title: the periods of a recurring goal are told in one line (#67).
        counted = Counter(titles.get(a, a) for a in diff.get(key, []))
        changes += [f"« {title} » : {n} séance(s) {label}" for title, n in counted.items()]
    if resized := diff.get("resized_sessions"):
        changes.append(f"{len(resized)} durée(s) de séance modifiée(s)")
    if diff.get("journeys_changed"):
        changes.append("trajets recalculés")
    unplanned = diff.get("new_unplanned", {})
    problems = [
        f"« {titles.get(a, a)} » : {minutes} min non planifiées" for a, minutes in unplanned.items()
    ]
    problems += [
        f"échéance de « {titles.get(a, a)} » non tenue" for a in diff.get("new_deadline_misses", [])
    ]
    problems += [
        f"« {titles.get(a, a)} » sans créneau possible"
        # Work has its minutes above.
        + (f" ({rows[a].duration_minutes} min)" if a in rows and a not in unplanned else "")
        for a in diff.get("new_unplaced_activities", [])
    ]
    # Without the identifier of the condition a journey is excluded by: the assistant reads it
    # in ``explain_plan``, the user reads its name.
    issues = [re.sub(r" \([0-9a-f-]{36}\)", "", text) for text in diff.get("new_issues", [])]
    return changes, problems + issues + list(diff.get("new_conflicts", []))


def span_words(begin: datetime, end: datetime, tz: ZoneInfo) -> str:
    """A time span in the user's words: « le 08/12 de 19:00 à 02:00 le 09/12 » (its last day
    only when it is another one)."""
    begin, end = begin.astimezone(tz), end.astimezone(tz)
    words = f"le {begin:%d/%m} de {begin:%H:%M} à {end:%H:%M}"
    return words if end.date() == begin.date() else f"{words} le {end:%d/%m}"


def deadline_words(end: datetime, tz: ZoneInfo) -> str:
    """A deadline in the user's words, the day they gave (its end is the next midnight):
    « le 11/12 », or « le 11/12 à 13:59 » when it has its own time."""
    before = end.astimezone(tz) - timedelta(minutes=1)
    hour = "" if (before.hour, before.minute) == (23, 59) else f" à {before:%H:%M}"
    return f"le {before:%d/%m}{hour}"


def travel_out(act: ActivityRow) -> dict[str, Any]:
    """The journeys of an activity as shown, when they are not the default ones (there and
    back): ``travel_to`` or ``travel_back`` false, ``depart_from`` (a place id)."""
    shown: dict[str, Any] = {}
    if not act.travel_to:
        shown["travel_to"] = False
    if not act.travel_back:
        shown["travel_back"] = False
    if act.depart_place_id is not None:
        shown["depart_from"] = act.depart_place_id
    return shown


def last_planned_place(items: list[dict[str, Any]], at: datetime) -> str | None:
    """Most recent place reached by ``at``: a completed plan leg, or a class or activity attended
    in person (never all day, absent or missed; after one the user goes back from by their own
    means, or one over a day before ``at``, their base: None, the evening return of
    ``engine.home_tonight``). Observed forecasts are display only."""
    candidates: list[tuple[datetime, str | None]] = []
    for item in items:
        end = datetime.fromisoformat(item["end"])
        if (
            utc(end) > utc(at)
            or (item.get("attendance") or {}).get("absent")
            or item.get("state") == "missed"
        ):
            continue
        if item["type"] == "travel":
            if item["status"] == "routed":
                candidates.append((utc(end), item["destination"]))
        elif item.get("place_id") and not item.get("all_day"):
            back = item.get("travel_back", True) and evening(end, at.tzinfo or UTC) >= at.date()
            candidates.append((utc(end), item["place_id"] if back else None))
    if not candidates:
        return None
    return max(candidates, key=lambda c: (c[0], c[1] or ""))[1]


def attendance_out(stated: ClassAttendanceRow, tz: ZoneInfo) -> dict[str, Any]:
    """The attendance stated for a class: absent, or its arrival and departure in local
    time (as answered by ``set_class_attendance`` and shown by ``get_schedule``)."""
    if stated.absent:
        return {"absent": True}
    bounds = (("arrive_at", stated.arrive_at), ("leave_at", stated.leave_at))
    return {key: value.astimezone(tz).isoformat() for key, value in bounds if value is not None}


def schedule_items(
    session: Session,
    start: datetime,
    end: datetime,
    *,
    tz: ZoneInfo,
    as_of: datetime | None = None,
) -> list[dict[str, Any]]:
    """Every planned item overlapping ``[start, end)``, sorted by start: the fixed activities
    (classes included, ``class``), the sessions of the plan (their state: planned, done,
    partly done or missed; a cancelled one is not shown), and the journeys."""
    items: list[dict[str, Any]] = []
    directory = place_directory(session)

    def local(at: datetime) -> str:
        """Read from the database or just placed, the same instant is written alike: a preview
        compares and sorts them."""
        return at.astimezone(tz).isoformat()

    def item(act: ActivityRow, begins: datetime, ends: datetime, row: PlanItemRow | None) -> None:
        if utc(ends) <= utc(start) or utc(begins) >= utc(end):
            return
        where = directory.get(act.place_id)
        stated = act.attendance
        items.append(
            {
                "type": act.kind,
                "id": f"activity:{act.id}" if row is None else f"block:{row.id}",
                "source": act.source,
                "activity_id": str(act.id),
                "block_id": None if row is None else str(row.id),
                "title": f"Étude : {act.title}" if act.kind == "study" else act.title,
                "notes": act.notes,
                "start": local(begins),
                "end": local(ends),
                "location": None if where is None else where.name,
                "place_id": None if where is None else where.id,
                "state": act.status if row is None else row.state,
                "fixed": act.scheduling == "fixed",
                "all_day": act.all_day,
                "busy": act.blocks_time(),
                **travel_out(act),
                "late_allowed": act.late_allowed,
                "series_id": None if act.series_id is None else str(act.series_id),
                **({} if act.part_of is None else {"part_of": str(act.part_of)}),
                **({} if stated is None else {"attendance": attendance_out(stated, tz)}),
            }
        )

    # Fixed activities lie inside their window: filter on it in SQL; the sessions on theirs.
    for act in session.scalars(
        select(ActivityRow).where(
            ActivityRow.scheduling == "fixed",
            ActivityRow.status.in_(("active", "done", "partial")),
            ActivityRow.latest_end_at > start,
            ActivityRow.earliest_start_at < end,
        )
    ):
        assert act.latest_end_at is not None  # noqa: S101 - a fixed activity has its end
        item(act, act.earliest_start_at, act.latest_end_at, None)
    sessions = session.execute(
        select(PlanItemRow, ActivityRow)
        .join(ActivityRow, PlanItemRow.activity_id == ActivityRow.id)
        .where(
            PlanItemRow.kind == "session",
            PlanItemRow.state.in_(SHOWN),
            PlanItemRow.end_at > start,
            PlanItemRow.start_at < end,
            ActivityRow.status != "cancelled",
        )
        .order_by(PlanItemRow.start_at, PlanItemRow.id)
    )
    for row, act in sessions:
        item(act, row.start_at, row.end_at, row)
    version = active_version(session)
    planned_at = None if version is None else version.summary.get("planned_at")
    for row in session.scalars(
        select(PlanItemRow)
        .where(
            PlanItemRow.kind == "travel",
            PlanItemRow.end_at > PlanItemRow.start_at,
            PlanItemRow.end_at > start,
            PlanItemRow.start_at < end,
        )
        .order_by(PlanItemRow.start_at, PlanItemRow.end_at, PlanItemRow.id)
    ):
        trip = row.trip
        # Passenger information refreshed by the worker overrides the planned snapshot.
        observed = trip.get("observed") or {}
        current = {**trip, **observed}
        information = observed.get("checked_at") or planned_at
        age = (
            None
            if information is None
            else utc(as_of or datetime.now(UTC)) - utc(datetime.fromisoformat(information))
        )
        expired = age is None or not timedelta(0) <= age <= TRIP_UPDATE_MAX_AGE
        legs = current.get("legs", [])
        realtime_snapshot = any(leg.get("realtime_reported", leg.get("realtime")) for leg in legs)
        stale_snapshot = expired and realtime_snapshot
        if realtime_snapshot:
            legs = [
                {
                    **leg,
                    "realtime": False,
                    "realtime_at_planning": True,
                    "prediction_freshness": "stale" if stale_snapshot else "unverified",
                    **(
                        {"departure_time_status": "stale", "arrival_time_status": "stale"}
                        if stale_snapshot
                        else {}
                    ),
                }
                if leg.get("realtime_reported", leg.get("realtime"))
                else leg
                for leg in legs
            ]
        items.append(
            {
                "type": "travel",
                "id": f"travel:{row.id}",
                "activity_ref": served(row.anchor),
                "title": f"Trajet {trip['origin_name']} → {trip['destination_name']}",
                "start": local(datetime.fromisoformat(trip["start"])),
                "end": local(datetime.fromisoformat(trip["end"])),
                "status": trip["status"],
                "departure": current.get("departure"),
                "arrival": current.get("arrival"),
                "legs": legs,
                "information_at": information,
                "refresh_status": trip.get("refresh_status"),
                "stale_snapshot": stale_snapshot,
                "connections": current.get("connections", []),
                "arrival_margin_seconds": current.get("arrival_margin_seconds"),
                "warnings": current.get("warnings", []),
                "alternatives": trip.get("alternatives", []),
                "origin": trip["origin"],
                "destination": trip["destination"],
                "destination_name": trip["destination_name"],
                "event_title": trip.get("event_title"),
                "event_start": trip.get("event_start"),
                "fixed": False,
            }
        )
    items.sort(key=lambda i: utc(datetime.fromisoformat(i["start"])))
    return items


SERVED = ("to:", "back:", "home:")
"""Anchors of a journey that serves an activity (``PlanItemRow.anchor``)."""


def served(anchor: str | None) -> str | None:
    """The item (``activity:<id>`` or ``block:<id>``, its ``id`` in the schedule) a journey
    serves: going there, or back from it; None for the evening return, a stay or a switch."""
    for prefix in SERVED:
        if anchor and anchor.startswith(prefix):
            ref = anchor.removeprefix(prefix)
            return ref if ref.startswith(("activity:", "block:")) else None
    return None


def no_journey(item: dict[str, Any], reasons: dict[str, str]) -> str | None:
    """Why a class, an activity or a session has no journey: its own data, else the planner's
    decision (``reasons``: the published plan's ``no_journey``, by item; the planned session of
    an activity of one block kept as it is, by its activity)."""
    if (item.get("attendance") or {}).get("absent"):
        return "absence déclarée"
    if item.get("all_day"):
        return "journée entière : pas de trajet"
    if not item.get("place_id"):  # a class whose location no alias translates: asked
        return "sans lieu : pas de trajet"
    if item.get("travel_to") is False:
        return "aller par ses propres moyens : pas de trajet"
    kept = f"activity:{item.get('activity_id')}" if item.get("state") == "planned" else None
    return reasons.get(item["id"]) or reasons.get(kept or "")


def summary(session: Session, now: datetime, tz: ZoneInfo) -> dict[str, Any]:
    today = now.astimezone(tz).date()
    day_start = datetime.combine(today, time(0), tzinfo=tz)
    upcoming = schedule_items(session, now, now + timedelta(days=7), tz=tz, as_of=now)
    next_event = next(
        (
            i
            for i in upcoming
            if i["type"] != "travel"
            and i.get("state") != "done"  # a session already done is behind the user
            and utc(datetime.fromisoformat(i["end"])) > utc(now)
        ),
        None,
    )
    next_departure = next(
        (
            i
            for i in upcoming
            if i["type"] == "travel"
            and utc(datetime.fromisoformat(i["departure"] or i["start"]))
            >= utc(now) - LEAVE_NOW_WINDOW
        ),
        None,
    )
    today_items = schedule_items(
        session, day_start, day_start + timedelta(days=1), tz=tz, as_of=now
    )
    today_study = sum(
        (datetime.fromisoformat(i["end"]) - datetime.fromisoformat(i["start"])).total_seconds()
        // 60
        for i in today_items
        if i["type"] in WORK_CATEGORIES
    )
    open_work = list(
        session.scalars(
            select(ActivityRow).where(
                ActivityRow.kind.in_(WORK_CATEGORIES),
                ActivityRow.status == "active",
                ActivityRow.part_of.is_(None),  # counted in its task
                ActivityRow.current(now),
            )
        )
    )
    done = logged(session, [a.id for a in open_work])
    left = sum(remaining(a, done) or 0 for a in open_work)
    version = active_version(session)
    plan = version.summary if version is not None else {}
    pending = session.scalar(
        select(func.count()).select_from(ProposalRow).where(pending_proposals(now))
    )
    unread = session.scalar(
        select(func.count())
        .select_from(NotificationRow)
        .where(NotificationRow.acknowledged_at.is_(None))
    )
    to_confirm = [
        {
            "id": str(a.id),
            "kind": a.kind,
            "title": a.title,
        }
        for a in session.scalars(
            select(ActivityRow)
            .where(
                ActivityRow.status == "to_confirm",
                ActivityRow.ends_after(now - TO_CONFIRM_PAST),
            )
            .order_by(ActivityRow.earliest_start_at)
        )
    ]
    failing = version is None or any(
        job["name"] == "replan" and job["status"] == "error" for job in job_statuses(session)
    )
    departures = {
        name: first_departure(session, today + timedelta(days=shift), now, tz, plan, failing)
        for name, shift in (("today", 0), ("tomorrow", 1))
    }
    if (here := residence_reached(session)) is not None:  # where the phone really is (#34)
        departures["today"]["home"] = {"id": here.id, "name": here.name}
    return {
        "now": now.isoformat(),
        "plan_status": plan.get("status", "none"),
        "planned_at": plan.get("planned_at"),
        "issues": plan.get("issues", []),
        "warnings": plan.get("warnings", []),
        "unplanned_minutes": sum(plan.get("unplanned_minutes", {}).values()),
        "questions": plan.get("questions", []),
        "missed_blocks": plan.get("missed_blocks", 0),
        "next_event": next_event,
        "next_departure": next_departure,
        "departure_check": get_setting(session, "departure_check"),
        "remaining_study_minutes": left,
        "today_study_minutes": int(today_study),
        "pending_proposals": pending or 0,
        "unread_notifications": unread or 0,
        "to_confirm": to_confirm,
        "departures": departures,
        "home": departures["today"]["home"],
        "class_changes": class_changes(session, now),
    }


STEP_KEYS = (
    *("mode", "line", "headsign", "from", "to", "start", "end"),
    *("departure_track", "arrival_track", "cancelled"),
)
"""What the first departure of a day gives of each step: lines, stops, times, platforms."""


def first_departure(
    session: Session,
    day: date,
    now: datetime,
    tz: ZoneInfo,
    plan: dict[str, Any],
    failing: bool,
) -> dict[str, Any]:
    """The first journey of ``day`` still to come (issue #22), for the tablet and Lia: the
    advised departure, its steps and freshness, and the home it leaves from. ``status``:
    ``planned`` (a routed journey), ``none`` (no journey that day, the plan computed fine) or
    ``unavailable`` (no itinerary found, or the computation failing: never read as « no
    journey »). Local days (``local_midnight``: right across a change of time)."""
    start, end = local_midnight(day, tz), local_midnight(day + timedelta(days=1), tz)
    trips = [
        item
        for item in schedule_items(session, start, end, tz=tz, as_of=now)
        if item["type"] == "travel"
        and utc(datetime.fromisoformat(item["start"])) >= utc(start)
        and utc(datetime.fromisoformat(item["end"])) > utc(now)
    ]
    directory = place_directory(session)
    trip = trips[0] if trips else None
    if trip is None:
        status = "unavailable" if failing else "none"
        home = base_place(session, day, directory)
    else:
        status = "planned" if trip["status"] == "routed" else "unavailable"
        home = directory.get(trip["origin"]) or base_place(session, day, directory)
    out: dict[str, Any] = {
        "date": day.isoformat(),
        "status": status,
        "computed_at": plan.get("planned_at"),
        "plan_failing": failing,
        "home": None if home is None else {"id": home.id, "name": home.name},
    }
    if trip is not None:
        out |= {
            "travel_id": trip["id"],
            "leave_at": trip["departure"] or trip["start"],
            "arrive_at": trip["arrival"] or trip["end"],
            "origin": trip["origin"],
            "destination": trip["destination"],
            "destination_name": trip["destination_name"],
            "event_title": trip["event_title"],
            "event_start": trip["event_start"],
            "activity_ref": trip["activity_ref"],
            "lines": [leg["line"] for leg in trip["legs"] if leg.get("line")],
            "steps": [{k: leg.get(k) for k in STEP_KEYS} for leg in trip["legs"]],
            "information_at": trip["information_at"],
            "stale": trip["stale_snapshot"],
        }
    return out


def residence_reached(session: Session) -> Place | None:
    """The residence the phone last reached (``phone_place``, followed by the worker within
    the zone's radius, issue #34), when it is one of the base locations: the home of the day
    for the tablet and Lia; None elsewhere."""
    reached = get_setting(session, "phone_place")
    if not reached:
        return None
    directory = place_directory(session)
    homes = {base.place.id for base in base_locations(session, directory)}
    return directory.get(reached["id"]) if reached["id"] in homes else None


CLASS_CHANGE_KINDS = {"changed": "changed", "removed": "disappeared", "restored": "restored"}
"""A class change as published (issue #22): ``moved`` (its times), ``changed`` (another
field: title, place, room), ``disappeared`` (gone from its calendar: to check, the source does
not say why) or ``restored``. A failing source or a suspect download never removes anything
(``sync.ics_repository``), so it never reads as a disappearance."""


def class_changes(session: Session, now: datetime) -> list[dict[str, Any]]:
    """The changes of classes still to come that the calendar synchronisation recorded over
    ``CLASS_CHANGES_PAST`` (its audit), the latest per class, newest first; each with the
    class's stable identifier (``activity:<id>``, the schedule's), its times before the change
    (None: restored, or recorded before they were kept) and its room as its calendar writes it
    (issue #38)."""
    entries = session.scalars(
        select(AuditEntry)
        .where(AuditEntry.action == "ics_sync", AuditEntry.at > now - CLASS_CHANGES_PAST)
        .order_by(AuditEntry.at.desc())
    )
    latest: dict[str, tuple[datetime, dict[str, Any]]] = {}
    for entry in entries:
        for change in entry.details.get("changes", []):
            if change["change"] not in CLASS_CHANGE_KINDS:
                continue
            ref = occurrence_ref(entry.details["source"], change["uid"], change["recurrence_id"])
            latest.setdefault(ref, (entry.at, change))
    if not latest:
        return []
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.source == ICAL,
            ActivityRow.kind == "class",  # a calendar of other commitments is not one of classes
            ActivityRow.source_ref.in_(latest),
        )
    )
    out = []
    for row in rows:
        at, change = latest[row.source_ref or ""]
        if row.latest_end_at is None or utc(row.latest_end_at) <= utc(now):
            continue  # over: nothing to tell
        kind = CLASS_CHANGE_KINDS[change["change"]]
        fields = change.get("fields") or []
        if kind == "changed" and {"start_at", "end_at"} & set(fields):
            kind = "moved"
        previous = change.get("previous") or {}
        out.append(
            {
                "id": f"activity:{row.id}",
                "change": kind,
                "title": row.title,
                "start": row.earliest_start_at.isoformat(),
                "end": row.latest_end_at.isoformat(),
                "previous_start": previous.get("start_at"),
                "previous_end": previous.get("end_at"),
                "room": row.room,
                "fields": fields,
                "at": at.isoformat(),
            }
        )
    return sorted(out, key=lambda c: c["at"], reverse=True)


PREVIEW_ITEM_KEYS = ("type", "title", "start", "end", "location", "fixed")
"""What a preview of the plan shows of each item (Lia's card, through Tempo's element): never its
row id, which a re-plan may renew (a journey whose anchor changes) for the same item."""


def changes_by_day(
    before: list[dict[str, Any]], after: list[dict[str, Any]], tz: ZoneInfo
) -> list[dict[str, Any]]:
    """The days whose items differ between two readings of the schedule (``schedule_items``),
    in order, each with its items before and after (``PREVIEW_ITEM_KEYS``)."""

    def by_day(items: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        days: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            day = datetime.fromisoformat(item["start"]).astimezone(tz).date().isoformat()
            days.setdefault(day, []).append({key: item.get(key) for key in PREVIEW_ITEM_KEYS})
        return days

    old, new = by_day(before), by_day(after)
    return [
        {"date": day, "before": old.get(day, []), "after": new.get(day, [])}
        for day in sorted(old.keys() | new.keys())
        if old.get(day, []) != new.get(day, [])
    ]
