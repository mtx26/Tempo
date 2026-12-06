"""the university classes are activities; a series occurrence is its own exception

One kind of data (ARCHITECTURE.md §5): every class of the iCal feeds becomes a fixed
activity of the category ``class`` (the check of ``activity.kind`` widened) and the source
``ical``; the tables ``fixed_event``, ``calendar_source`` and ``recurrence_exception`` go.

Upgrade (identifiers kept):
- a class (``fixed_event``) becomes the activity of the same id: ``class``, fixed at its
  times (its duration in whole minutes, rounded up), its summary the title (300 characters at
  most), its place the location translated by the aliases (``place_id``; NULL when none
  translates it, the text is not kept), ``source_ref`` ``<feed>|<UID>|<RECURRENCE-ID>`` (the
  column widened to 700), cancelled
  when it disappeared from its feed (``deleted_at``), created when first seen; its lateness
  tolerated (« retard toléré », the column now nullable) is the user's answer for its UID
  (setting ``exam_answers``, dropped; ``user_modified`` set), else from its title: no for an
  exam, NULL when it may be one, yes otherwise;
- the attendance stated for a class points to its activity (``class_attendance.activity_id``);
  a sync run keeps the name of its feed (``sync_run.source``);
- the references to a class (``event:<id>``) become ``activity:<id>`` in the anchors and the
  itineraries of the journeys, the calculations' summaries, the proposals (their keys, and the
  arguments ``event_id`` of ``set_exam`` and ``set_class_attendance`` renamed
  ``activity_id``) and the notification keys (those keyed by a digest of the reference too); a
  reminder before a class targets its activity (the conversation's history and the audit
  keep their text);
- an exception of a series occurrence is the occurrence's own row: cancelled, or changed alone
  (``user_modified``); an exception of an occurrence never materialised creates its row from
  the series' template and the exception's changes.

Downgrade (what the former schema holds; the rest is lost): the classes come back from the
activities of the source ``ical`` (a feed per name, new ids; status ``confirmed``, ``deleted_at``
and ``updated_at`` at the downgrade's instant; their location the name of their place, the
original text being lost), their attendance, sync runs, references and
reminders with them, the answers about exams from the classes the user answered for; an
exception for each occurrence of a series cancelled or changed alone (its changed start in
``overrides``, the other changes stay on its row).

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-05 09:00:00

"""

import hashlib
import json
import os
import re
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from math import ceil
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op
from dateutil.relativedelta import relativedelta

revision: str = "0028"
down_revision: str | Sequence[str] | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EXAM_WORDS = frozenset(
    {"examen", "examens", "exam", "exams", "partiel", "partiels", "interrogation", "interro"}
)
EXAM_DOUBT_WORDS = frozenset(
    {
        "test",
        "tests",
        "evaluation",
        "evaluations",
        "controle",
        "epreuve",
        "epreuves",
        "qcm",
        "oral",
        "orals",
        "defense",
        "quiz",
        "certificatif",
    }
)
"""The words of ``const`` at this revision."""
PERIODS = {
    "day": relativedelta(days=1),
    "week": relativedelta(weeks=1),
    "month": relativedelta(months=1),
}
TEMPLATE_FIELDS = frozenset(
    {
        "title",
        "kind",
        "scheduling",
        "duration_minutes",
        "session_min",
        "session_max",
        "window_minutes",
        "per",
        "place_id",
        "notes",
        "all_day",
        "busy",
        "remote",
        "indoor",
        "late_allowed",
    }
)
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
EXAM_STEPS = ("set_exam", "set_class_attendance")


def _tz() -> ZoneInfo:
    return ZoneInfo(os.environ.get("TEMPO_TIMEZONE", "Europe/Brussels"))


def _late_allowed(title: str) -> bool | None:
    plain = unicodedata.normalize("NFKD", title.casefold())
    words = set(
        "".join(c if c.isalnum() else " " for c in plain if not unicodedata.combining(c)).split()
    )
    if EXAM_WORDS & words:
        return False
    return None if EXAM_DOUBT_WORDS & words else True


def _normalise(text: str) -> str:
    return " ".join(text.split()).casefold()


def _resolver(conn: sa.Connection) -> Callable[[str | None], str | None]:
    """The place a location text names (``transport.places.PlaceDirectory.resolve`` at this
    revision): its id, a place's name or alias, or a list of rooms all of one place; None
    otherwise."""
    ids: set[str] = set()
    names: dict[str, set[str]] = {}
    for row in conn.execute(sa.text("SELECT id, name FROM place")):
        ids.add(row.id)
        names.setdefault(_normalise(row.name), set()).add(row.id)
    for row in conn.execute(sa.text("SELECT alias, place_id FROM place_alias")):
        names[_normalise(row.alias)] = {row.place_id}

    def resolve(text: str | None) -> str | None:
        if not text:
            return None
        if text in ids:
            return text
        found = names.get(_normalise(text))
        if found is None:
            rooms = [
                names.get(_normalise(r), set()) for r in re.split(r"[,;\n]", text) if r.strip()
            ]
            if len(rooms) < 2 or not all(len(places) == 1 for places in rooms):
                return None
            found = set().union(*rooms)
        return next(iter(found)) if len(found) == 1 else None

    return resolve


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def exception_id(series: uuid.UUID, key: str) -> uuid.UUID:
    """The id the downgrade gives the exception of an occurrence."""
    return uuid.UUID(hashlib.md5(f"{series}:{key}".encode()).hexdigest())  # noqa: S324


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


def _rewrite(conn: sa.Connection, classes: set[str], old: str, new: str) -> None:
    """Every reference ``<old>:<id>`` of a class becomes ``<new>:<id>`` (and the digests of
    the references in the notification keys); the arguments of the exam steps follow."""
    pattern = re.compile(rf"\b{old}:({UUID})")
    digests = {_digest(f"{old}:{c}"): _digest(f"{new}:{c}") for c in classes}

    def text(value: str) -> str:
        return pattern.sub(lambda m: f"{new}:{m[1]}" if m[1] in classes else m[0], value)

    def key(value: str) -> str:
        return ":".join(digests.get(part, part) for part in text(value).split(":"))

    def steps(value: Any) -> Any:
        if isinstance(value, list):
            return [steps(v) for v in value]
        if not isinstance(value, dict):
            return value
        out = {k: steps(v) for k, v in value.items()}
        arguments = out.get("arguments")
        if out.get("name") in EXAM_STEPS and isinstance(arguments, dict):
            source, target = (
                ("event_id", "activity_id") if old == "event" else ("activity_id", "event_id")
            )
            if source in arguments:
                out["arguments"] = {target if k == source else k: v for k, v in arguments.items()}
        return out

    def details(value: Any) -> Any:
        return steps(json.loads(text(json.dumps(value))))

    def change(table: str, column: str, how: Callable[[Any], Any], *, jsonb: bool = False) -> None:
        rows = conn.execute(
            sa.text(f"SELECT id, {column} AS value FROM {table} WHERE {column} IS NOT NULL")  # noqa: S608
        ).all()
        for row in rows:
            changed = how(row.value)
            if changed != row.value:
                conn.execute(
                    sa.text(
                        f"UPDATE {table} SET {column} = "  # noqa: S608
                        + ("CAST(:value AS jsonb)" if jsonb else ":value")
                        + " WHERE id = :id"
                    ),
                    {"id": row.id, "value": json.dumps(changed) if jsonb else changed},
                )

    if not classes:
        return
    change("plan_item", "anchor", text)
    change("plan_item", "journey", lambda v: json.loads(text(json.dumps(v))), jsonb=True)
    change("plan_item", "observed", lambda v: json.loads(text(json.dumps(v))), jsonb=True)
    change("schedule_version", "summary", lambda v: json.loads(text(json.dumps(v))), jsonb=True)
    change("proposal", "details", details, jsonb=True)
    change("proposal", "dedupe_key", text)
    change("notification", "dedupe_key", key)


def _occurrence(
    conn: sa.Connection, series: Any, key: str, cancelled: bool, overrides: dict[str, Any]
) -> None:
    """The row of an occurrence never materialised, from its series and its exception
    (``domain.ops._apply_template`` at this revision)."""
    template = {**series.template, **{k: v for k, v in overrides.items() if k in TEMPLATE_FIELDS}}
    duration = int(template.get("duration_minutes") or 0)
    if duration <= 0:
        return  # never materialisable: nothing to keep
    tz = ZoneInfo(series.timezone)
    start = (
        datetime.fromisoformat(overrides["start"])
        if "start" in overrides
        else datetime.fromisoformat(key).replace(tzinfo=tz)
    )
    scheduling = template.get("scheduling", "fixed")
    window = max(duration, int(template.get("window_minutes") or duration))
    end = start + timedelta(minutes=duration if scheduling == "fixed" else window)
    if template.get("per") in PERIODS:
        end = start + PERIODS[template["per"]]
    kind = template.get("kind", "personal")
    conn.execute(
        sa.text(
            "INSERT INTO activity (id, kind, title, notes, duration_minutes, session_min, "
            "session_max, earliest_start_at, latest_end_at, place_id, status, source, "
            "user_modified, scheduling, all_day, busy, remote, indoor, late_allowed, series_id, "
            "occurrence_key) VALUES (:id, :kind, :title, :notes, :duration, :low, :high, "
            ":start, :end, :place, :status, 'series', true, :scheduling, :all_day, :busy, "
            ":remote, :indoor, :late, :series, :key)"
        ),
        {
            "id": uuid.uuid4(),
            "kind": kind,
            "title": str(template.get("title", "Événement"))[:300],
            "notes": str(template.get("notes", "")),
            "duration": duration,
            "low": template.get("session_min"),
            "high": template.get("session_max"),
            "start": start,
            "end": end,
            "place": template.get("place_id"),
            "status": "cancelled" if cancelled else "active",
            "scheduling": scheduling,
            "all_day": bool(template.get("all_day", False)),
            "busy": bool(template.get("busy", True)),
            "remote": bool(template.get("remote", False)),
            "indoor": bool(template.get("indoor", False)),
            "late": bool(template.get("late_allowed", kind != "race")),
            "series": series.id,
            "key": key,
        },
    )


def upgrade() -> None:
    conn = op.get_bind()
    op.alter_column("activity", "source_ref", type_=sa.String(700), existing_type=sa.String(300))
    op.drop_constraint(op.f("ck_activity_kind"), "activity", type_="check")
    op.create_check_constraint(
        op.f("ck_activity_kind"),
        "activity",
        "kind IN ('study', 'task', 'training', 'race', 'personal', 'class')",
    )
    op.alter_column("activity", "late_allowed", nullable=True, existing_type=sa.Boolean())

    answers = _setting(conn, "exam_answers") or {}
    resolve = _resolver(conn)
    classes = conn.execute(
        sa.text(
            "SELECT e.id, e.uid, e.recurrence_id, e.start_at, e.end_at, e.summary, e.location, "
            "e.status, e.first_seen_at, e.deleted_at, s.name AS feed FROM fixed_event e "
            "JOIN calendar_source s ON s.id = e.source_id"
        )
    ).all()
    for lesson in classes:
        title = lesson.summary[:300]
        answered = lesson.uid in answers
        conn.execute(
            sa.text(
                "INSERT INTO activity (id, kind, title, duration_minutes, earliest_start_at, "
                "latest_end_at, status, source, source_ref, place_id, created_at, "
                "user_modified, scheduling, late_allowed) VALUES (:id, 'class', :title, "
                ":duration, :start, :end, :status, 'ical', :ref, :place, :created, "
                ":answered, 'fixed', :late)"
            ),
            {
                "id": lesson.id,
                "title": title,
                "duration": ceil((lesson.end_at - lesson.start_at) / timedelta(minutes=1)),
                "start": lesson.start_at,
                "end": lesson.end_at,
                "status": "cancelled"
                if lesson.deleted_at is not None or lesson.status == "cancelled"
                else "active",
                "ref": f"{lesson.feed}|{lesson.uid}|{lesson.recurrence_id or ''}",
                "place": resolve(lesson.location),
                "created": lesson.first_seen_at,
                "answered": answered,
                "late": not answers[lesson.uid] if answered else _late_allowed(title),
            },
        )
    _put(conn, "exam_answers", None)

    op.drop_constraint(
        op.f("fk_class_attendance_event_id_fixed_event"), "class_attendance", type_="foreignkey"
    )
    op.alter_column("class_attendance", "event_id", new_column_name="activity_id")
    op.create_foreign_key(
        op.f("fk_class_attendance_activity_id_activity"),
        "class_attendance",
        "activity",
        ["activity_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.add_column("sync_run", sa.Column("source", sa.String(100), nullable=True))
    op.execute(
        "UPDATE sync_run r SET source = s.name FROM calendar_source s WHERE s.id = r.source_id"
    )
    op.alter_column("sync_run", "source", nullable=False)
    op.drop_constraint(
        op.f("fk_sync_run_source_id_calendar_source"), "sync_run", type_="foreignkey"
    )
    op.drop_column("sync_run", "source_id")

    _rewrite(conn, {str(lesson.id) for lesson in classes}, "event", "activity")
    op.drop_constraint(op.f("ck_reminder_target_type"), "reminder", type_="check")
    op.execute("UPDATE reminder SET target_type = 'activity' WHERE target_type = 'event'")
    op.create_check_constraint(
        op.f("ck_reminder_target_type"), "reminder", "target_type IN ('time', 'activity')"
    )

    op.execute(
        "UPDATE activity a SET status = CASE WHEN e.cancelled THEN 'cancelled' ELSE a.status "
        "END, user_modified = a.user_modified OR NOT e.cancelled FROM recurrence_exception e "
        "WHERE a.series_id = e.series_id AND a.occurrence_key = e.occurrence_key"
    )
    lone = conn.execute(
        sa.text(
            "SELECT e.occurrence_key, e.cancelled, e.overrides, s.id, s.template, s.timezone "
            "FROM recurrence_exception e JOIN recurrence_series s ON s.id = e.series_id "
            "WHERE NOT EXISTS (SELECT 1 FROM activity a WHERE a.series_id = e.series_id "
            "AND a.occurrence_key = e.occurrence_key)"
        )
    ).all()
    for exception in lone:
        _occurrence(
            conn, exception, exception.occurrence_key, exception.cancelled, exception.overrides
        )
    op.drop_table("recurrence_exception")
    op.drop_table("fixed_event")
    op.drop_table("calendar_source")
    op.execute("DROP TYPE event_status")


def downgrade() -> None:
    conn = op.get_bind()
    now = datetime.now(UTC)
    status = sa.Enum("confirmed", "tentative", "cancelled", name="event_status")
    op.create_table(
        "calendar_source",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_calendar_source")),
        sa.UniqueConstraint("name", name=op.f("uq_calendar_source_name")),
    )
    op.create_table(
        "fixed_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("uid", sa.String(length=512), nullable=False),
        sa.Column("recurrence_id", sa.String(length=64), nullable=True),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("location", sa.Text(), nullable=True),
        sa.Column("status", status, nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_fixed_event_positive_duration")),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["calendar_source.id"],
            name=op.f("fk_fixed_event_source_id_calendar_source"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fixed_event")),
        sa.UniqueConstraint(
            "source_id",
            "uid",
            "recurrence_id",
            name="occurrence",
            postgresql_nulls_not_distinct=True,
        ),
    )
    op.create_index(
        "ix_fixed_event_active_start",
        "fixed_event",
        ["start_at"],
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_table(
        "recurrence_exception",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("series_id", sa.Uuid(), nullable=False),
        sa.Column("occurrence_key", sa.String(length=40), nullable=False),
        sa.Column("cancelled", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("overrides", sa.dialects.postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(
            ["series_id"],
            ["recurrence_series.id"],
            name=op.f("fk_recurrence_exception_series_id_recurrence_series"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_recurrence_exception")),
        sa.UniqueConstraint("series_id", "occurrence_key", name="exception_occurrence"),
    )

    classes = conn.execute(
        sa.text(
            "SELECT a.id, a.source_ref, a.earliest_start_at, a.latest_end_at, a.title, "
            "p.name AS location, a.status, a.created_at, a.user_modified, a.late_allowed "
            "FROM activity a LEFT JOIN place p ON p.id = a.place_id WHERE a.source = 'ical'"
        )
    ).all()
    keys = {}
    for lesson in classes:
        feed, rest = lesson.source_ref.split("|", 1)
        uid, recurrence_id = rest.rsplit("|", 1)
        keys[lesson.id] = (feed, uid, recurrence_id or None)
    feeds = {feed for feed, _, _ in keys.values()} | set(
        conn.scalars(sa.text("SELECT DISTINCT source FROM sync_run"))
    )
    sources = {
        feed: uuid.uuid5(uuid.NAMESPACE_URL, f"tempo:calendar_source:{feed}") for feed in feeds
    }
    for feed, source_id in sources.items():
        conn.execute(
            sa.text("INSERT INTO calendar_source (id, name) VALUES (:id, :name)"),
            {"id": source_id, "name": feed},
        )
    answers: dict[str, bool] = {}
    for lesson in classes:
        feed, uid, recurrence_id = keys[lesson.id]
        cancelled = lesson.status == "cancelled"
        conn.execute(
            sa.text(
                "INSERT INTO fixed_event (id, source_id, uid, recurrence_id, start_at, end_at, "
                "summary, location, status, first_seen_at, updated_at, deleted_at) VALUES (:id, "
                ":source, :uid, :rid, :start, :end, :summary, :location, 'confirmed', :seen, "
                ":now, :deleted)"
            ),
            {
                "id": lesson.id,
                "source": sources[feed],
                "uid": uid,
                "rid": recurrence_id,
                "start": lesson.earliest_start_at,
                "end": lesson.latest_end_at,
                "summary": lesson.title,
                "location": lesson.location,
                "seen": lesson.created_at,
                "now": now,
                "deleted": now if cancelled else None,
            },
        )
        if lesson.user_modified and lesson.late_allowed is not None:
            answers[uid] = not lesson.late_allowed
    _put(conn, "exam_answers", answers or None)

    op.drop_constraint(
        op.f("fk_class_attendance_activity_id_activity"), "class_attendance", type_="foreignkey"
    )
    op.alter_column("class_attendance", "activity_id", new_column_name="event_id")
    op.execute("DELETE FROM class_attendance WHERE event_id NOT IN (SELECT id FROM fixed_event)")
    op.create_foreign_key(
        op.f("fk_class_attendance_event_id_fixed_event"),
        "class_attendance",
        "fixed_event",
        ["event_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.add_column("sync_run", sa.Column("source_id", sa.Uuid(), nullable=True))
    op.execute(
        "UPDATE sync_run r SET source_id = s.id FROM calendar_source s WHERE s.name = r.source"
    )
    op.alter_column("sync_run", "source_id", nullable=False)
    op.create_foreign_key(
        op.f("fk_sync_run_source_id_calendar_source"),
        "sync_run",
        "calendar_source",
        ["source_id"],
        ["id"],
    )
    op.drop_column("sync_run", "source")

    ids = {str(lesson.id) for lesson in classes}
    _rewrite(conn, ids, "activity", "event")
    op.drop_constraint(op.f("ck_reminder_target_type"), "reminder", type_="check")
    op.execute(
        "UPDATE reminder SET target_type = 'event' WHERE target_type = 'activity' AND target_id "
        "IN (SELECT id::text FROM activity WHERE source = 'ical')"
    )
    op.create_check_constraint(
        op.f("ck_reminder_target_type"),
        "reminder",
        "target_type IN ('time', 'activity', 'event')",
    )

    for row in conn.execute(
        sa.text(
            "SELECT a.series_id, a.occurrence_key, a.status, a.earliest_start_at, s.timezone "
            "FROM activity a JOIN recurrence_series s ON s.id = a.series_id "
            "WHERE a.occurrence_key IS NOT NULL AND (a.user_modified OR a.status = 'cancelled')"
        )
    ).all():
        tz = ZoneInfo(row.timezone)
        start = row.earliest_start_at.astimezone(tz)
        moved = start.replace(tzinfo=None).isoformat(timespec="minutes") != row.occurrence_key
        conn.execute(
            sa.text(
                "INSERT INTO recurrence_exception (id, series_id, occurrence_key, cancelled, "
                "overrides) VALUES (:id, :series, :key, :cancelled, CAST(:overrides AS jsonb))"
            ),
            {
                "id": exception_id(row.series_id, row.occurrence_key),
                "series": row.series_id,
                "key": row.occurrence_key,
                "cancelled": row.status == "cancelled",
                "overrides": json.dumps({"start": start.isoformat()} if moved else {}),
            },
        )

    op.execute("DELETE FROM activity WHERE source = 'ical'")
    op.drop_constraint(op.f("ck_activity_kind"), "activity", type_="check")
    op.create_check_constraint(
        op.f("ck_activity_kind"),
        "activity",
        "kind IN ('study', 'task', 'training', 'race', 'personal')",
    )
    op.execute("UPDATE activity SET late_allowed = kind <> 'race' WHERE late_allowed IS NULL")
    op.alter_column("activity", "late_allowed", nullable=False, existing_type=sa.Boolean())
    op.alter_column("activity", "source_ref", type_=sa.String(300), existing_type=sa.String(700))
