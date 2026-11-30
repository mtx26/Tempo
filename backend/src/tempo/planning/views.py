"""Read models for Home Assistant: the merged calendar and the sensor summary."""

import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.orm import Session

from tempo.const import TRIP_UPDATE_MAX_AGE
from tempo.db.models import (
    ActivityRow,
    ClassAttendanceRow,
    NotificationRow,
    PlaceRow,
    ProposalRow,
    StudyBlockRow,
    StudyTaskRow,
)
from tempo.db.store import (
    active_version,
    classes,
    get_setting,
    pending_proposals,
    place_directory,
)
from tempo.domain.ops import remaining_minutes
from tempo.timeutil import utc


def task_label(key: str, names: dict[str, str]) -> str:
    """The task of a study demand key; a recurring goal's later period (``<task>@<start>``)
    with its start."""
    task, _, start = key.partition("@")
    name = names.get(task, task)
    return f"{name} (dès le {date.fromisoformat(start):%d/%m})" if start else name


def describe_changes(
    session: Session, diff: dict[str, Any], tz: ZoneInfo
) -> tuple[list[str], list[str]]:
    """A re-plan in words: its concrete changes (old and new times, zero counts left out),
    and only the problems it adds, never those the plan already had."""
    moved = diff.get("moved_activities", [])
    named = {m["id"] for m in moved} | set(diff.get("new_unplaced_activities", []))
    late = {
        key.partition("@")[0]
        for key in (*diff.get("new_unplanned", {}), *diff.get("new_deadline_misses", []))
    }
    titles = {
        str(row.id): row.title
        for row in session.scalars(
            select(ActivityRow).where(ActivityRow.id.in_([uuid.UUID(i) for i in named]))
        )
    }
    tasks = {
        str(row.id): row.subject
        for row in session.scalars(
            select(StudyTaskRow).where(StudyTaskRow.id.in_([uuid.UUID(i) for i in late]))
        )
    }

    def when(value: str) -> str:
        return f"{datetime.fromisoformat(value).astimezone(tz):%d/%m à %H:%M}"

    changes = [
        f"« {titles.get(m['id'], m['id'])} » déplacée du {when(m['from'])} au {when(m['to'])}"
        for m in moved
    ]
    counts = (
        (diff.get("added_blocks", 0), "séance(s) d'étude ajoutée(s)"),
        (diff.get("removed_blocks", 0), "séance(s) d'étude retirée(s)"),
        (diff.get("moved_blocks", 0), "séance(s) d'étude déplacée(s)"),
        (len(diff.get("resized_activities", [])), "durée(s) d'activité modifiée(s)"),
    )
    changes += [f"{count} {label}" for count, label in counts if count]
    if diff.get("journeys_changed"):
        changes.append("trajets recalculés")
    problems = [
        f"« {task_label(task, tasks)} » : {minutes} min non planifiées"
        for task, minutes in diff.get("new_unplanned", {}).items()
    ]
    problems += [
        f"échéance de « {task_label(task, tasks)} » non tenue"
        for task in diff.get("new_deadline_misses", [])
    ]
    problems += [
        f"« {titles.get(ref, ref)} » sans créneau possible"
        for ref in diff.get("new_unplaced_activities", [])
    ]
    return changes, problems + list(diff.get("new_conflicts", []))


def last_planned_place(items: list[dict[str, Any]], at: datetime) -> str | None:
    """Most recent place reached by ``at``: a completed plan leg, or a class or activity attended
    in person (never remote, all day or absent). Observed forecasts are display only."""
    candidates: list[tuple[datetime, str]] = []
    for item in items:
        end = datetime.fromisoformat(item["end"])
        if utc(end) > utc(at) or (item.get("attendance") or {}).get("absent"):
            continue
        if item["type"] == "travel":
            if item["status"] in ("routed", "stale"):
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
    done: bool = False,
) -> list[dict[str, Any]]:
    """Every planned item overlapping ``[start, end)``, sorted by start. ``done`` adds the
    activities reported done, even partly: places reached, absent from the plan."""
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
    subjects = {t.id: t.subject for t in session.scalars(select(StudyTaskRow))}
    version = active_version(session)
    block_filter: ColumnElement[bool] = StudyBlockRow.locked.is_(True)
    if version is not None:
        block_filter = or_(block_filter, StudyBlockRow.schedule_version_id == version.id)
    for block in session.scalars(
        select(StudyBlockRow).where(
            block_filter,
            StudyBlockRow.state.in_(("planned", "missed", "partial")),
            StudyBlockRow.end_at > start,
            StudyBlockRow.start_at < end,
        )
    ):
        items.append(
            {
                "type": "study",
                "id": f"block:{block.id}",
                "block_id": str(block.id),
                "task_id": str(block.task_id),
                "title": f"Étude : {subjects.get(block.task_id, '?')}",
                "start": block.start_at.isoformat(),
                "end": block.end_at.isoformat(),
                "locked": block.locked,
                "state": block.state,
                "fixed": False,
            }
        )
    places = {p.id: p.name for p in session.scalars(select(PlaceRow))}
    waiting = {
        p.details.get("ref")
        for p in session.scalars(
            select(ProposalRow).where(
                ProposalRow.status == "pending",
                ProposalRow.kind.in_(("move_activity", "move_block")),
            )
        )
    }
    # Fixed and flexible activities both lie inside their window: filter on it in SQL.
    for act in session.scalars(
        select(ActivityRow).where(
            ActivityRow.status.in_(("active", "done", "partial") if done else ("active",)),
            ActivityRow.latest_end_at > start,
            ActivityRow.earliest_start_at < end,
        )
    ):
        begins = act.start_at
        if begins is None or act.duration_minutes is None:
            continue
        ends = begins + timedelta(minutes=act.duration_minutes)
        if utc(ends) <= utc(start) or utc(begins) >= utc(end):
            continue
        items.append(
            {
                "type": act.kind,
                "id": f"activity:{act.id}",
                "activity_id": str(act.id),
                "title": act.title,
                "notes": act.notes,
                "start": begins.isoformat(),
                "end": ends.isoformat(),
                "location": places.get(act.place_id or ""),
                "place_id": act.place_id,
                "locked": act.locked,
                "fixed": act.scheduling == "fixed" or act.locked,
                "all_day": act.all_day,
                "busy": act.busy,
                "remote": act.remote,
                "series_id": None if act.series_id is None else str(act.series_id),
                "task_id": None if act.task_id is None else str(act.task_id),
                "pending_move": f"activity:{act.id}" in waiting,
            }
        )
    if version is not None:
        for index, trip in enumerate(version.summary.get("travel", [])):
            t_start, t_end = (
                datetime.fromisoformat(trip["start"]),
                datetime.fromisoformat(trip["end"]),
            )
            if t_end <= t_start or utc(t_end) <= utc(start) or utc(t_start) >= utc(end):
                continue
            # Passenger information refreshed by the worker overrides the planned snapshot.
            observed = trip.get("observed") or {}
            current = {**trip, **observed}
            information = observed.get("checked_at") or version.summary.get("planned_at")
            age = (
                None
                if information is None
                else utc(as_of or datetime.now(UTC)) - utc(datetime.fromisoformat(information))
            )
            expired = age is None or not timedelta(0) <= age <= TRIP_UPDATE_MAX_AGE
            legs = current.get("legs", [])
            realtime_snapshot = any(
                leg.get("realtime_reported", leg.get("realtime")) for leg in legs
            )
            stale_snapshot = (expired and realtime_snapshot) or trip["status"] == "stale"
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
                    "id": f"travel:{version.id}:{index}",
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
            if i["type"] != "travel" and utc(datetime.fromisoformat(i["end"])) > utc(now)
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
    remaining = sum(
        remaining_minutes(t) or 0
        for t in session.scalars(select(StudyTaskRow).where(StudyTaskRow.archived.is_(False)))
    )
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
            "preferred_day": None if a.preferred_day is None else a.preferred_day.isoformat(),
        }
        for a in session.scalars(
            select(ActivityRow)
            .where(ActivityRow.status == "to_confirm")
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
        "pending_approval": plan.get("pending_approval", []),
        "unconfirmed_journeys": plan.get("unconfirmed_journeys", 0),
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
