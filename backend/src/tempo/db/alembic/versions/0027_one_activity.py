"""one kind of activity: ``study_task`` merged into ``activity``

Every activity is the one form the planner places (ARCHITECTURE.md §5, §8): study work and tasks
become activities of the categories ``study`` and ``task``, with their whole duration, their
splitting (``session_min``/``session_max``, or one block) and their deadline
(``latest_end_at``, NULL: none); a flexible activity may have several sessions in
``plan_item`` (kind ``session``), the lock is on the session; the work log points to the
activity.

Upgrade (identifiers kept; local wall clock, timezone ``TEMPO_TIMEZONE``, Europe/Brussels by
default):
- a task becomes the activity of the same id: ``study`` (a study task) or ``task`` (a personal
  one), its estimate its duration (none: ``to_confirm``), its target date the end of that local
  day (none: no deadline), its window from its creation; splittable: sessions of the former
  study preferences' bounds (30 to 90 min by default), else one block; archived: ``done``;
- a recurring goal becomes a series of the same id (``per``: each occurrence lasts its period),
  its current period (the one of its target date, or of today when that date is past) the
  occurrence of the same id, every other
  period with work logged or sessions an occurrence too (done, partly done or missed when
  past, by the work logged then); its work is filed by the instant it was logged (the former
  rule: a period counted the work logged in it), its sessions by their start;
- a study session becomes a session of its task (of the occurrence of its period); the
  placement of a flexible activity its session (state from the activity's status, the lock
  moved from the activity); the activity of a session of a located or non-splittable task is
  deleted, its placement becomes a session of the task (id kept, locked as it was), the
  journeys anchored to it and the reminders pointing to it are rewritten to the task (the
  n-th session by length then start: ``activity:<task>/<n>``), its conditions go with it;
- the setting ``study_preferences`` becomes ``session_preferences`` (break, grid, gap of the
  same activity, renamed ``min_gap_same_activity_minutes``); its session bounds are on the
  activities.

Downgrade (what the former schema can hold; the rest is lost):
- an activity of the category study or task gives its task back (same id; a recurring goal's
  series gives the task of its id, the occurrence of its id (a goal created later: the one
  under way) the target date and the work done;
  done or cancelled: archived), the work log points to it again;
- its sessions: of a split activity without journeys, study sessions; otherwise each session
  becomes the activity of a session of the task (the session's id, its length, its state as
  status, its lock), anchors and reminders rewritten to it (the first one for a reminder);
- a session of another activity is its placement again (one per activity, a planned one
  first; the others are lost), its lock goes back to the activity;
- the occurrences of the goals and their series, the conditions of study and tasks, the
  session bounds (unless the most common ones differ from 30/90: the former preferences) are
  lost.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-04 18:00:00

"""

import json
import os
import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op
from dateutil.relativedelta import relativedelta

revision: str = "0027"
down_revision: str | Sequence[str] | None = "0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LENGTHS = (30, 90)
"""The former default bounds of a study session."""
PERIODS = {
    "day": relativedelta(days=1),
    "week": relativedelta(weeks=1),
    "month": relativedelta(months=1),
}
RULES = {"day": "FREQ=DAILY", "week": "FREQ=WEEKLY", "month": "FREQ=MONTHLY"}
STATES = ("done", "partial", "missed", "cancelled")


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TEMPO_TIMEZONE", "Europe/Brussels"))


def _midnight(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0), tzinfo=tz)


def _period(per: str, day: date) -> date:
    """First day of the day, week (Monday) or month of ``day``."""
    if per == "week":
        return day - timedelta(days=day.weekday())
    if per == "month":
        return day.replace(day=1)
    return day


def _setting(conn: sa.Connection, key: str) -> Any:
    value = conn.scalar(sa.text("SELECT value FROM app_setting WHERE key = :key"), {"key": key})
    return None if value is None else value.get("value")


def _put(conn: sa.Connection, key: str, value: Any) -> None:
    conn.execute(sa.text("DELETE FROM app_setting WHERE key = :key"), {"key": key})
    if value is not None:
        conn.execute(
            sa.text("INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"),
            {"key": key, "value": json.dumps({"value": value})},
        )


def _insert_activity(conn: sa.Connection, **values: Any) -> None:
    row = {
        "notes": "",
        "place_id": None,
        "session_min": None,
        "session_max": None,
        "series_id": None,
        "occurrence_key": None,
        "remote": False,
        **values,
    }
    conn.execute(
        sa.text(
            "INSERT INTO activity (id, kind, title, notes, duration_minutes, session_min, "
            "session_max, earliest_start_at, latest_end_at, place_id, status, source, "
            "created_at, scheduling, remote, series_id, occurrence_key) VALUES (:id, :kind, "
            ":title, :notes, :duration_minutes, :session_min, :session_max, :earliest_start_at, "
            ":latest_end_at, :place_id, :status, :source, :created_at, 'flexible', :remote, "
            ":series_id, :occurrence_key)"
        ),
        row,
    )


def upgrade() -> None:
    conn = op.get_bind()
    tz = _tz()
    now = datetime.now(tz)
    op.add_column("activity", sa.Column("session_min", sa.Integer(), nullable=True))
    op.add_column("activity", sa.Column("session_max", sa.Integer(), nullable=True))
    op.alter_column("activity", "latest_end_at", nullable=True)
    for name in ("kind", "window"):
        op.drop_constraint(op.f(f"ck_activity_{name}"), "activity", type_="check")
    for name in ("kind", "study_task", "activity_ref", "lock_only_study", "state"):
        op.drop_constraint(op.f(f"ck_plan_item_{name}"), "plan_item", type_="check")
    op.drop_index(op.f("ix_plan_item_activity"), table_name="plan_item")
    op.add_column("work_log", sa.Column("activity_id", sa.Uuid(), nullable=True))

    preferences = _setting(conn, "study_preferences") or {}
    bounds = (
        preferences.get("min_block_minutes", LENGTHS[0]),
        preferences.get("max_block_minutes", LENGTHS[1]),
    )
    logs = conn.execute(
        sa.text("SELECT id, task_id, minutes, recorded_at FROM work_log ORDER BY id")
    ).all()
    blocks = conn.execute(
        sa.text("SELECT id, task_id, start_at FROM plan_item WHERE kind = 'study' ORDER BY id")
    ).all()
    owners: dict[uuid.UUID, dict[date, uuid.UUID]] = {}
    """A recurring goal: its occurrence by the first day of its period."""
    tasks = conn.execute(
        sa.text(
            "SELECT id, subject, effort_minutes, target_date, archived, created_at, kind, "
            "splittable, notes, place_id, period FROM study_task ORDER BY created_at, id"
        )
    ).all()
    for task in tasks:
        kind = "study" if task.kind == "study" else "task"
        low, high = bounds if task.splittable else (None, None)
        status = (
            "done" if task.archived else "to_confirm" if task.effort_minutes is None else "active"
        )
        common = {
            "kind": kind,
            "title": task.subject,
            "notes": task.notes,
            "duration_minutes": task.effort_minutes,
            "session_min": low,
            "session_max": high,
            "place_id": task.place_id,
            "created_at": task.created_at,
        }
        if task.period is None:
            end = (
                None
                if task.target_date is None
                else _midnight(task.target_date + timedelta(days=1), tz)
            )
            earliest = (
                task.created_at if end is None else min(task.created_at, end - timedelta(minutes=1))
            )
            _insert_activity(
                conn,
                id=task.id,
                earliest_start_at=earliest,
                latest_end_at=end,
                status=status,
                source="assistant",
                **common,
            )
            continue
        per = task.period
        # The period under way (a target date left behind: the worker had not renewed it yet).
        current = _period(per, max(task.target_date or now.date(), now.date()))
        conn.execute(
            sa.text(
                "INSERT INTO recurrence_series (id, rrule, dtstart, timezone, template, "
                "created_at, ended_at) VALUES (:id, :rrule, :dtstart, :tz, "
                "CAST(:template AS jsonb), :created_at, :ended_at)"
            ),
            {
                "id": task.id,
                "rrule": RULES[per],
                "dtstart": _midnight(current, tz),
                "tz": str(tz),
                "template": json.dumps(
                    {
                        "title": task.subject,
                        "kind": kind,
                        "scheduling": "flexible",
                        "duration_minutes": task.effort_minutes,
                        "session_min": low,
                        "session_max": high,
                        "per": per,
                        "place_id": task.place_id,
                        "notes": task.notes,
                        "remote": False,
                    }
                ),
                "created_at": task.created_at,
                "ended_at": now if task.archived else None,
            },
        )
        worked: Counter[date] = Counter()
        for log in logs:
            if log.task_id == task.id:
                worked[_period(per, log.recorded_at.astimezone(tz).date())] += log.minutes
        firsts = {current, *worked} | {
            _period(per, b.start_at.astimezone(tz).date()) for b in blocks if b.task_id == task.id
        }
        owners[task.id] = {}
        for first in sorted(firsts):
            start = _midnight(first, tz)
            end = start + PERIODS[per]
            if first == current:
                state = status
            elif task.archived:
                state = "done"
            elif end > now:
                state = "active"
            elif task.effort_minutes is not None and worked[first] >= task.effort_minutes:
                state = "done"
            else:
                state = "partial" if worked[first] > 0 else "missed"
            occurrence = task.id if first == current else uuid.uuid4()
            owners[task.id][first] = occurrence
            _insert_activity(
                conn,
                id=occurrence,
                earliest_start_at=start,
                latest_end_at=end,
                status=state,
                source="series",
                series_id=task.id,
                occurrence_key=start.replace(tzinfo=None).isoformat(timespec="minutes"),
                **common,
            )
    periods = {t.id: t.period for t in tasks}

    def owner(task_id: uuid.UUID, instant: datetime) -> uuid.UUID:
        per = periods[task_id]
        if per is None:
            return task_id
        return owners[task_id][_period(per, instant.astimezone(tz).date())]

    for log in logs:
        conn.execute(
            sa.text("UPDATE work_log SET activity_id = :owner WHERE id = :id"),
            {"owner": owner(log.task_id, log.recorded_at), "id": log.id},
        )
    for block in blocks:
        conn.execute(
            sa.text("UPDATE plan_item SET kind = 'session', activity_id = :owner WHERE id = :id"),
            {"owner": owner(block.task_id, block.start_at), "id": block.id},
        )
    state = (
        "CASE a.status WHEN 'done' THEN 'done' WHEN 'partial' THEN 'partial' WHEN 'missed' THEN "
        "'missed' WHEN 'cancelled' THEN 'cancelled' ELSE 'planned' END"
    )
    op.execute(
        f"UPDATE plan_item p SET kind = 'session', state = {state}, locked = a.locked "  # noqa: S608
        "FROM activity a WHERE p.kind = 'activity' AND p.activity_id = a.id "
        "AND a.task_id IS NULL"
    )
    sessions = conn.execute(
        sa.text(
            "SELECT a.id, a.task_id, a.status, a.locked, p.id AS placement, p.start_at "
            "FROM activity a JOIN plan_item p ON p.kind = 'activity' AND p.activity_id = a.id "
            "WHERE a.task_id IS NOT NULL ORDER BY a.task_id, a.duration_minutes DESC, p.start_at"
        )
    ).all()
    rank: Counter[uuid.UUID] = Counter()
    for item in sessions:
        target = owner(item.task_id, item.start_at)
        ref = f"activity:{target}" + (f"/{rank[target]}" if rank[target] else "")
        rank[target] += 1
        conn.execute(
            sa.text(
                "UPDATE plan_item SET kind = 'session', activity_id = :task, locked = :locked, "
                "state = :state WHERE id = :id"
            ),
            {
                "task": target,
                "locked": item.locked,
                "state": item.status if item.status in STATES else "planned",
                "id": item.placement,
            },
        )
        conn.execute(
            sa.text("UPDATE plan_item SET anchor = :new WHERE kind = 'travel' AND anchor = :old"),
            {"new": f"to:{ref}", "old": f"to:activity:{item.id}"},
        )
    op.execute(
        "UPDATE reminder r SET target_id = a.task_id::text FROM activity a "
        "WHERE r.target_type = 'activity' AND r.target_id = a.id::text AND a.task_id IS NOT NULL"
    )
    op.execute("DELETE FROM activity WHERE task_id IS NOT NULL")

    op.alter_column("work_log", "activity_id", nullable=False)
    op.create_foreign_key(
        op.f("fk_work_log_activity_id_activity"),
        "work_log",
        "activity",
        ["activity_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_constraint(op.f("fk_work_log_task_id_study_task"), "work_log", type_="foreignkey")
    op.drop_column("work_log", "task_id")
    op.drop_constraint(op.f("fk_activity_task_id_study_task"), "activity", type_="foreignkey")
    op.drop_column("activity", "task_id")
    op.drop_column("activity", "locked")
    op.drop_constraint(op.f("fk_plan_item_task_id_study_task"), "plan_item", type_="foreignkey")
    op.drop_column("plan_item", "task_id")
    op.drop_table("study_task")
    op.create_check_constraint(
        op.f("ck_activity_kind"),
        "activity",
        "kind IN ('study', 'task', 'training', 'race', 'personal')",
    )
    op.create_check_constraint(
        op.f("ck_activity_window"),
        "activity",
        "latest_end_at IS NULL OR latest_end_at > earliest_start_at",
    )
    op.create_check_constraint(
        op.f("ck_activity_fixed_end"),
        "activity",
        "latest_end_at IS NOT NULL OR scheduling = 'flexible'",
    )
    op.create_check_constraint(
        op.f("ck_activity_session_bounds"),
        "activity",
        "(session_min IS NULL) = (session_max IS NULL) AND "
        "(session_min IS NULL OR 0 < session_min AND session_min <= session_max)",
    )
    op.create_check_constraint(
        op.f("ck_plan_item_kind"), "plan_item", "kind IN ('session', 'travel')"
    )
    op.create_check_constraint(
        op.f("ck_plan_item_activity_ref"),
        "plan_item",
        "(kind = 'session') = (activity_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_plan_item_lock_only_session"), "plan_item", "kind = 'session' OR NOT locked"
    )
    op.create_index(op.f("ix_plan_item_activity_id"), "plan_item", ["activity_id"])
    kept = {
        "break_minutes": "break_minutes",
        "granularity_minutes": "granularity_minutes",
        "min_gap_same_subject_minutes": "min_gap_same_activity_minutes",
    }
    general = {kept[k]: v for k, v in preferences.items() if k in kept}
    _put(conn, "study_preferences", None)
    _put(conn, "session_preferences", general or None)


def downgrade() -> None:
    conn = op.get_bind()
    tz = _tz()
    now = datetime.now(tz)
    op.create_table(
        "study_task",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("effort_minutes", sa.Integer(), nullable=True),
        sa.Column("completed_minutes", sa.Integer(), server_default="0", nullable=False),
        sa.Column("target_date", sa.Date(), nullable=True),
        sa.Column("archived", sa.Boolean(), server_default="false", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("kind", sa.String(length=10), server_default="study", nullable=False),
        sa.Column("splittable", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("notes", sa.Text(), server_default="", nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=True),
        sa.Column("period", sa.String(length=5), nullable=True),
        sa.CheckConstraint("kind IN ('study', 'personal')", name=op.f("ck_study_task_kind")),
        sa.CheckConstraint(
            "completed_minutes >= 0", name=op.f("ck_study_task_non_negative_completed")
        ),
        sa.CheckConstraint("period IN ('day', 'week', 'month')", name=op.f("ck_study_task_period")),
        sa.CheckConstraint(
            "effort_minutes IS NULL OR effort_minutes > 0",
            name=op.f("ck_study_task_positive_effort"),
        ),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_study_task_place_id_place"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_study_task")),
    )
    op.add_column("activity", sa.Column("task_id", sa.Uuid(), nullable=True))
    op.add_column(
        "activity", sa.Column("locked", sa.Boolean(), server_default="false", nullable=False)
    )
    op.add_column("plan_item", sa.Column("task_id", sa.Uuid(), nullable=True))
    op.add_column("work_log", sa.Column("task_id", sa.Uuid(), nullable=True))
    for name in ("kind", "window", "fixed_end", "session_bounds"):
        op.drop_constraint(op.f(f"ck_activity_{name}"), "activity", type_="check")
    for name in ("kind", "activity_ref", "lock_only_session"):
        op.drop_constraint(op.f(f"ck_plan_item_{name}"), "plan_item", type_="check")
    op.drop_index(op.f("ix_plan_item_activity_id"), table_name="plan_item")

    goals = {
        row.id: row
        for row in conn.execute(
            sa.text(
                "SELECT id, template, created_at, ended_at FROM recurrence_series "
                "WHERE template->>'per' IS NOT NULL"
            )
        )
    }
    work = conn.execute(
        sa.text(
            "SELECT a.id, a.kind, a.title, a.notes, a.duration_minutes, a.session_min, "
            "a.session_max, "
            "a.earliest_start_at, a.latest_end_at, a.place_id, a.remote, a.status, "
            "a.created_at, a.series_id, COALESCE((SELECT SUM(w.minutes) FROM work_log w "
            "WHERE w.activity_id = a.id), 0) AS done FROM activity a "
            "WHERE a.kind IN ('study', 'task') ORDER BY a.created_at, a.id"
        )
    ).all()
    owner = {w.id: w.series_id if w.series_id in goals else w.id for w in work}
    bounds: Counter[tuple[int, int]] = Counter()
    for w in work:
        if w.series_id in goals:
            continue
        last = None if w.latest_end_at is None else w.latest_end_at - timedelta(minutes=1)
        conn.execute(
            sa.text(
                "INSERT INTO study_task (id, subject, effort_minutes, completed_minutes, "
                "target_date, archived, created_at, kind, splittable, notes, place_id) VALUES "
                "(:id, :subject, :effort, :done, :target, :archived, :created_at, :kind, "
                ":splittable, :notes, :place_id)"
            ),
            {
                "id": w.id,
                "subject": w.title,
                "effort": w.duration_minutes,
                "done": max(0, w.done),
                "target": None if last is None else last.astimezone(tz).date(),
                "archived": w.status in ("done", "cancelled"),
                "created_at": w.created_at,
                "kind": "study" if w.kind == "study" else "personal",
                "splittable": w.session_min is not None,
                "notes": w.notes,
                "place_id": w.place_id,
            },
        )
    for series_id, series in goals.items():
        template = series.template
        occurrences = [w for w in work if w.series_id == series_id]
        current = (  # the one of the goal's id, else (created later) the period under way
            next((w for w in occurrences if w.id == series_id), None)
            or next((w for w in occurrences if w.earliest_start_at <= now < w.latest_end_at), None)
            or max(occurrences, key=lambda w: w.earliest_start_at, default=None)
        )
        last = (
            None
            if current is None or current.latest_end_at is None
            else current.latest_end_at - timedelta(minutes=1)
        )
        conn.execute(
            sa.text(
                "INSERT INTO study_task (id, subject, effort_minutes, completed_minutes, "
                "target_date, archived, created_at, kind, splittable, notes, place_id, period) "
                "VALUES (:id, :subject, :effort, :done, :target, :archived, :created_at, :kind, "
                ":splittable, :notes, :place_id, :period)"
            ),
            {
                "id": series_id,
                "subject": template.get("title", ""),
                "effort": template.get("duration_minutes"),
                "done": 0 if current is None else max(0, current.done),
                "target": None if last is None else last.astimezone(tz).date(),
                "archived": series.ended_at is not None,
                "created_at": series.created_at,
                "kind": "study" if template.get("kind") == "study" else "personal",
                "splittable": template.get("session_min") is not None,
                "notes": template.get("notes", ""),
                "place_id": template.get("place_id"),
                "period": template["per"],
            },
        )
    for w in work:
        if w.session_min is not None:
            bounds[(w.session_min, w.session_max)] += 1
        conn.execute(
            sa.text("UPDATE work_log SET task_id = :task WHERE activity_id = :id"),
            {"task": owner[w.id], "id": w.id},
        )
    by_id = {w.id: w for w in work}
    sessions = conn.execute(
        sa.text(
            "SELECT p.id, p.activity_id, p.start_at, p.end_at, p.state, p.locked FROM plan_item p "
            "JOIN activity a ON a.id = p.activity_id WHERE p.kind = 'session' "
            "AND a.kind IN ('study', 'task') ORDER BY p.activity_id, "
            "p.end_at - p.start_at DESC, p.start_at"
        )
    ).all()
    rank: Counter[uuid.UUID] = Counter()
    for item in sessions:
        w = by_id[item.activity_id]
        task = owner[w.id]
        if w.session_min is not None and (w.place_id is None or w.remote):
            conn.execute(
                sa.text(
                    "UPDATE plan_item SET kind = 'study', task_id = :task, activity_id = NULL "
                    "WHERE id = :id"
                ),
                {"task": task, "id": item.id},
            )
            continue
        length = int((item.end_at - item.start_at).total_seconds() // 60)
        latest = max(w.latest_end_at or item.end_at, item.end_at)
        conn.execute(
            sa.text(
                "INSERT INTO activity (id, kind, title, notes, duration_minutes, "
                "earliest_start_at, latest_end_at, place_id, status, source, created_at, "
                "scheduling, remote, locked, task_id) VALUES (:id, 'task', :title, :notes, "
                ":duration, :earliest, :latest, :place_id, :status, 'task', :created_at, "
                "'flexible', :remote, :locked, :task)"
            ),
            {
                "id": item.id,
                "title": w.title,
                "notes": w.notes,
                "duration": length,
                "earliest": min(w.earliest_start_at, item.start_at),
                "latest": latest,
                "place_id": w.place_id,
                "status": "active" if item.state == "planned" else item.state,
                "created_at": w.created_at,
                "remote": w.remote,
                "locked": item.locked,
                "task": task,
            },
        )
        conn.execute(
            sa.text(
                "UPDATE plan_item SET kind = 'activity', activity_id = :id, state = NULL, "
                "locked = false WHERE id = :id"
            ),
            {"id": item.id},
        )
        ref = f"to:activity:{w.id}" + (f"/{rank[w.id]}" if rank[w.id] else "")
        conn.execute(
            sa.text("UPDATE plan_item SET anchor = :new WHERE kind = 'travel' AND anchor = :old"),
            {"new": f"to:activity:{item.id}", "old": ref},
        )
        if not rank[w.id]:
            conn.execute(
                sa.text(
                    "UPDATE reminder SET target_id = :new WHERE target_type = 'activity' "
                    "AND target_id = :old"
                ),
                {"new": str(item.id), "old": str(w.id)},
            )
        rank[w.id] += 1
    # The work log leaves the activities before they go (its foreign key would delete it).
    op.drop_constraint(op.f("fk_work_log_activity_id_activity"), "work_log", type_="foreignkey")
    op.drop_column("work_log", "activity_id")
    conn.execute(
        sa.text("DELETE FROM activity WHERE id = ANY(:ids)"), {"ids": [w.id for w in work]}
    )
    conn.execute(
        sa.text("DELETE FROM recurrence_series WHERE id = ANY(:ids)"), {"ids": list(goals)}
    )
    # One placement per other activity (a planned one first), its lock back on the activity.
    op.execute(
        "DELETE FROM plan_item p USING plan_item q WHERE p.kind = 'session' "
        "AND q.kind = 'session' AND p.activity_id = q.activity_id AND p.id <> q.id AND "
        "((q.state = 'planned') > (p.state = 'planned') OR ((q.state = 'planned') = "
        "(p.state = 'planned') AND (q.start_at, q.id) > (p.start_at, p.id)))"
    )
    op.execute(
        "UPDATE activity a SET locked = p.locked FROM plan_item p "
        "WHERE p.kind = 'session' AND p.activity_id = a.id"
    )
    op.execute(
        "UPDATE plan_item SET kind = 'activity', state = NULL, locked = false "
        "WHERE kind = 'session'"
    )

    op.alter_column("work_log", "task_id", nullable=False)
    op.create_foreign_key(
        op.f("fk_work_log_task_id_study_task"),
        "work_log",
        "study_task",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_activity_task_id_study_task"),
        "activity",
        "study_task",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        op.f("fk_plan_item_task_id_study_task"),
        "plan_item",
        "study_task",
        ["task_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.drop_column("activity", "session_min")
    op.drop_column("activity", "session_max")
    op.alter_column("activity", "latest_end_at", nullable=False)
    op.create_check_constraint(
        op.f("ck_activity_kind"), "activity", "kind IN ('training', 'race', 'personal', 'task')"
    )
    op.create_check_constraint(
        op.f("ck_activity_window"), "activity", "latest_end_at > earliest_start_at"
    )
    op.create_check_constraint(
        op.f("ck_plan_item_kind"), "plan_item", "kind IN ('study', 'activity', 'travel')"
    )
    op.create_check_constraint(
        op.f("ck_plan_item_study_task"), "plan_item", "(kind = 'study') = (task_id IS NOT NULL)"
    )
    op.create_check_constraint(
        op.f("ck_plan_item_activity_ref"),
        "plan_item",
        "(kind = 'activity') = (activity_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_plan_item_lock_only_study"), "plan_item", "kind = 'study' OR NOT locked"
    )
    op.create_check_constraint(
        op.f("ck_plan_item_state"), "plan_item", "(kind = 'activity') = (state IS NULL)"
    )
    op.create_index(
        op.f("ix_plan_item_activity"),
        "plan_item",
        ["activity_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'activity'"),
    )
    preferences = _setting(conn, "session_preferences") or {}
    back = {
        "min_gap_same_subject_minutes" if k == "min_gap_same_activity_minutes" else k: v
        for k, v in preferences.items()
    }
    common = bounds.most_common(1)
    if common and common[0][0] != LENGTHS:  # the former bounds of every study session
        back["min_block_minutes"], back["max_block_minutes"] = common[0][0]
    _put(conn, "session_preferences", None)
    _put(conn, "study_preferences", back or None)
