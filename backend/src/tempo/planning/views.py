"""Read models for Home Assistant: the merged calendar and the sensor summary."""

import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tempo.const import TO_CONFIRM_PAST, TRIP_UPDATE_MAX_AGE, WORK_CATEGORIES
from tempo.db.models import (
    SHOWN,
    ActivityRow,
    ClassAttendanceRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    WorkLogRow,
)
from tempo.db.store import (
    active_version,
    classes,
    get_setting,
    pending_proposals,
    place_directory,
)
from tempo.timeutil import utc


def describe_changes(
    session: Session, diff: dict[str, Any], tz: ZoneInfo
) -> tuple[list[str], list[str]]:
    """A re-plan in words: its concrete changes (old and new times of an activity whose one
    session moved, counts otherwise, zero counts left out), and only the problems it adds,
    never those the plan already had."""
    moved = diff.get("moved_sessions", [])
    named = (
        {m["id"] for m in moved}
        | set(diff.get("added_sessions", []))
        | set(diff.get("removed_sessions", []))
        | set(diff.get("new_unplaced_activities", []))
        | set(diff.get("new_unplanned", {}))
        | set(diff.get("new_deadline_misses", []))
    )
    titles = {
        str(row.id): row.title
        for row in session.scalars(
            select(ActivityRow).where(ActivityRow.id.in_([uuid.UUID(i) for i in named]))
        )
    }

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
        counted: dict[str, int] = {}
        for activity in diff.get(key, []):
            counted[activity] = counted.get(activity, 0) + 1
        changes += [f"« {titles.get(a, a)} » : {n} séance(s) {label}" for a, n in counted.items()]
    if resized := diff.get("resized_sessions"):
        changes.append(f"{len(resized)} durée(s) de séance modifiée(s)")
    if diff.get("journeys_changed"):
        changes.append("trajets recalculés")
    problems = [
        f"« {titles.get(a, a)} » : {minutes} min non planifiées"
        for a, minutes in diff.get("new_unplanned", {}).items()
    ]
    problems += [
        f"échéance de « {titles.get(a, a)} » non tenue" for a in diff.get("new_deadline_misses", [])
    ]
    problems += [
        f"« {titles.get(a, a)} » sans créneau possible"
        for a in diff.get("new_unplaced_activities", [])
    ]
    return changes, problems + list(diff.get("new_conflicts", []))


def last_planned_place(items: list[dict[str, Any]], at: datetime) -> str | None:
    """Most recent place reached by ``at``: a completed plan leg, or a class or activity attended
    in person (never remote, all day, absent or missed). Observed forecasts are display only."""
    candidates: list[tuple[datetime, str]] = []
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
        elif item.get("place_id") and not (item.get("remote") or item.get("all_day")):
            candidates.append((utc(end), item["place_id"]))
    if not candidates:
        return None
    return max(candidates)[1]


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
    """Every planned item overlapping ``[start, end)``, sorted by start: the classes, the fixed
    activities and the sessions of the plan (their state: planned, done, partly done or
    missed; a cancelled one is not shown), and the journeys."""
    items: list[dict[str, Any]] = []
    directory = place_directory(session)
    for event, stated in classes(session, start, end):
        place = directory.resolve(event.location)
        items.append(
            {
                "type": "class",
                "id": f"event:{event.id}",
                "title": event.summary,
                "start": event.start_at.isoformat(),
                "end": event.end_at.isoformat(),
                "location": event.location,
                "place_id": None if place is None else place.id,
                "fixed": True,
                **({} if stated is None else {"attendance": attendance_out(stated, tz)}),
            }
        )
    places = {p.id: p.name for p in session.scalars(select(PlaceRow))}

    def item(act: ActivityRow, begins: datetime, ends: datetime, row: PlanItemRow | None) -> None:
        if utc(ends) <= utc(start) or utc(begins) >= utc(end):
            return
        split = act.split and row is not None
        items.append(
            {
                "type": act.kind,
                "id": f"block:{row.id}" if split and row is not None else f"activity:{act.id}",
                "activity_id": str(act.id),
                "block_id": None if row is None else str(row.id),
                "title": f"Étude : {act.title}" if act.kind == "study" else act.title,
                "notes": act.notes,
                "start": begins.isoformat(),
                "end": ends.isoformat(),
                "location": places.get(act.place_id or ""),
                "place_id": act.place_id,
                "locked": row is not None and row.locked,
                "state": act.status if row is None else row.state,
                "fixed": act.scheduling == "fixed" or (row is not None and row.locked),
                "all_day": act.all_day,
                "busy": act.busy,
                "remote": act.remote,
                "late_allowed": act.late_allowed,
                "series_id": None if act.series_id is None else str(act.series_id),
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
                "title": f"Trajet {trip['origin_name']} → {trip['destination_name']}",
                "start": trip["start"],
                "end": trip["end"],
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
                "event_title": trip.get("event_title"),
                "event_start": trip.get("event_start"),
                "fixed": False,
            }
        )
    items.sort(key=lambda i: utc(datetime.fromisoformat(i["start"])))
    return items


def no_journey(item: dict[str, Any], reasons: dict[str, str]) -> str | None:
    """Why a class or activity has no journey: its own data, else the planner's decision
    (``reasons``: the published plan's ``no_journey``)."""
    if (item.get("attendance") or {}).get("absent"):
        return "absence déclarée"
    if item.get("remote"):
        return "à distance : pas de trajet"
    if item.get("all_day"):
        return "journée entière : pas de trajet"
    if item["type"] != "class" and not item.get("place_id"):
        return "sans lieu : pas de trajet"
    return reasons.get(item["id"])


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
            >= utc(now) - timedelta(minutes=5)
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
        if i["type"] == "study"
    )
    open_work = session.execute(
        select(
            ActivityRow.duration_minutes,
            select(func.coalesce(func.sum(WorkLogRow.minutes), 0))
            .where(WorkLogRow.activity_id == ActivityRow.id)
            .scalar_subquery(),
        ).where(
            ActivityRow.kind.in_(WORK_CATEGORIES),
            ActivityRow.status == "active",
            ActivityRow.duration_minutes.is_not(None),
        )
    ).all()
    remaining = sum(max(0, (duration or 0) - int(done)) for duration, done in open_work)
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
        "remaining_study_minutes": remaining,
        "today_study_minutes": int(today_study),
        "pending_proposals": pending or 0,
        "unread_notifications": unread or 0,
        "to_confirm": to_confirm,
    }
