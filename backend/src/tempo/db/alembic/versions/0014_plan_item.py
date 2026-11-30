"""published plan in plan_item

Study sessions, flexible activity placements and journeys leave ``study_block``,
``activity.planned_start_at`` and ``schedule_version.summary["travel"]`` for one table,
``plan_item``, where each item keeps its identifier from one plan to the next. One step, no
double writing: a session keeps the identifier of its ``study_block`` row (``work_log``, the
idempotency keys ``block:<id>``, the notifications ``missed:<id>``, the proposals and the
calendar UID stay valid), which a versioned table cannot give it.

Upgrade:
- study sessions: the rows of the active version and the locked ones; a row of a superseded
  version that was in force when it began (no publication between its version and its start),
  or that was reported (state other than planned, or a work log); a single row per task, start
  and end (referenced by the work log first, then current, reported, locked, most recent), a
  referenced one always kept. A row of a superseded version still ``planned`` began before it
  was replaced, out of the plan the former code showed: it becomes ``missed``, without
  notification. Not carried over (copies no reader shows): later rows of superseded versions
  and their duplicates;
- placements: ``planned_start_at`` of the flexible activities with a duration; not carried
  over: a start left on a fixed activity or on one without duration (never read);
- journeys: those of the active version, with their worker observation and an anchor derived
  from what they serve (the event reached, the planned location, the residence change of the
  day, the evening return); the identifier of a journey shown by the calendars changes once.
  An anchor that cannot be derived, or that is repeated, is left empty: that journey gets a new
  identifier at the next plan. A rejected attempt keeps its journeys that are not routed
  (``journeys_with_problems``, what ``explain_plan`` read of it); the journeys of superseded
  versions are dropped, like ``summary["flexible_slots"]`` (copies; the code recomputes the
  latter when absent);
- open notifications: an issue or a load alert keyed by the digest of its text gets the key of
  its identity (kind and subject, read from the text), so that nothing is delivered again; a
  key already taken is left as it was.

The downgrade rebuilds the former supports from the rows: ``study_block`` (an unlocked row in
the version that published it last), the placements, the journeys of the active version (by
start, instants in UTC, without anchor), the journeys of a rejected attempt (those not routed)
and the former notification keys. Self-contained on
purpose: Alembic loads every revision at each command, so none imports the application.

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 12:00:00

"""

import hashlib
import json
import os
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ZONE = "Europe/Brussels"
"""Default of ``TEMPO_TIMEZONE`` at this revision (local days of the anchors)."""

ACTIVE = "SELECT id FROM schedule_version WHERE state = 'active' ORDER BY created_at DESC LIMIT 1"
STUDY = """
WITH block AS (
  SELECT b.*, v.created_at AS version_at,
         b.locked OR (b.schedule_version_id = CAST(:active AS uuid)) IS TRUE AS current,
         EXISTS (SELECT 1 FROM work_log w WHERE w.block_id = b.id) AS logged,
         v.state = 'superseded' AS superseded,
         NOT EXISTS (SELECT 1 FROM schedule_version p
                     WHERE p.state IN ('active', 'superseded')
                       AND p.created_at > v.created_at AND p.created_at <= b.start_at) AS in_force
  FROM study_block b LEFT JOIN schedule_version v ON v.id = b.schedule_version_id
),
ranked AS (
  SELECT *, row_number() OVER (
           PARTITION BY task_id, start_at, end_at
           ORDER BY logged DESC, current DESC, state <> 'planned' DESC, locked DESC,
                    version_at DESC NULLS FIRST, id
         ) AS rank
  FROM block
  WHERE current OR (superseded AND (logged OR state <> 'planned' OR in_force))
)
INSERT INTO plan_item (id, kind, task_id, start_at, end_at, state, locked, version_id)
SELECT id, 'study', task_id, start_at, end_at,
       CASE WHEN NOT current AND state = 'planned' THEN 'missed' ELSE state END,
       locked, schedule_version_id
FROM ranked WHERE logged OR rank = 1
"""
PLACEMENTS = """
INSERT INTO plan_item (id, kind, activity_id, start_at, end_at, locked, version_id)
SELECT gen_random_uuid(), 'activity', a.id, a.planned_start_at,
       a.planned_start_at + make_interval(mins => a.duration_minutes), false,
       CAST(:active AS uuid)
FROM activity a
WHERE a.planned_start_at IS NOT NULL AND a.scheduling = 'flexible'
  AND a.duration_minutes IS NOT NULL
"""
TROUBLES = """
UPDATE schedule_version SET summary = summary - 'travel' || jsonb_build_object(
  'journeys_with_problems',
  COALESCE((SELECT jsonb_agg(t.trip ORDER BY t.n)
            FROM jsonb_array_elements(summary->'travel') WITH ORDINALITY AS t(trip, n)
            WHERE t.trip->>'status' <> 'routed'), '[]'::jsonb))
WHERE state = 'rejected' AND summary ? 'travel'
"""
OBSERVATION = ("observed", "refresh_status", "refresh_attempt_at")
"""Keys the worker wrote on a journey of the summary."""
COLUMNS = ("start", "end", "origin", "destination", "status")
"""Keys of a journey of the summary that become columns."""

ISSUES = (  # (kind, pattern of the text, group of the subject)
    ("impossible_connection", re.compile(r"impossible connection (.+)$", re.S)),
    ("no_return", re.compile(r"no return journey found (.+)$", re.S)),
    (
        "travel_clash",
        re.compile(
            r"« (.+) » : (?:routage indéterminé|aucun créneau compatible trouvé après les "
            r"recherches effectuées) ; séance non placée$",
            re.S,
        ),
    ),
    ("unplaced", re.compile(r"« (.+) » : aucun créneau libre(?: à la résidence)? dans sa ", re.S)),
    ("deadline_passed", re.compile(r"task (\S+): strict deadline already passed with work left$")),
    ("origin_unknown", re.compile(r"travel origin unknown at (.+)$")),
)
"""Texts of the issues at revision 0013, and what identifies each."""
PACE = re.compile(
    r"« (.+) » : avec les échéances plus proches, -?\d+ min à faire pour -?\d+ min d'étude "
    r"disponibles d'ici le (\d{4}-\d{2}-\d{2}) : ",
    re.S,
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def _plan_item() -> None:
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "plan_item",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=10), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("activity_id", sa.Uuid(), nullable=True),
        sa.Column("anchor", sa.String(length=200), nullable=True),
        sa.Column("start_at", timestamp, nullable=False),
        sa.Column("end_at", timestamp, nullable=False),
        sa.Column("state", sa.String(length=20), nullable=True),
        sa.Column("locked", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("origin_id", sa.String(length=50), nullable=True),
        sa.Column("destination_id", sa.String(length=50), nullable=True),
        sa.Column("journey", JSONB(), nullable=True),
        sa.Column("observed", JSONB(), nullable=True),
        sa.Column("version_id", sa.Uuid(), nullable=True),
        sa.CheckConstraint(
            "kind IN ('study', 'activity', 'travel')", name=op.f("ck_plan_item_kind")
        ),
        sa.CheckConstraint(
            "(kind = 'study') = (task_id IS NOT NULL)", name=op.f("ck_plan_item_study_task")
        ),
        sa.CheckConstraint(
            "(kind = 'activity') = (activity_id IS NOT NULL)",
            name=op.f("ck_plan_item_activity_ref"),
        ),
        sa.CheckConstraint(
            "kind = 'study' OR NOT locked", name=op.f("ck_plan_item_lock_only_study")
        ),
        sa.CheckConstraint(
            "(kind = 'activity') = (state IS NULL)", name=op.f("ck_plan_item_state")
        ),
        sa.CheckConstraint(
            "kind = 'travel' OR end_at > start_at", name=op.f("ck_plan_item_positive_duration")
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["study_task.id"],
            name=op.f("fk_plan_item_task_id_study_task"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["activity_id"],
            ["activity.id"],
            name=op.f("fk_plan_item_activity_id_activity"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["schedule_version.id"],
            name=op.f("fk_plan_item_version_id_schedule_version"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_plan_item")),
    )
    op.create_index(
        "ix_plan_item_activity",
        "plan_item",
        ["activity_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'activity'"),
    )
    op.create_index(
        "ix_plan_item_anchor",
        "plan_item",
        ["anchor"],
        unique=True,
        postgresql_where=sa.text("anchor IS NOT NULL"),
    )


class _Anchors:
    """What a journey of revision 0013 serves, from its own fields and the stored data: the
    rules of the planner that published it (``to:``, ``stay-in:``, ``stay-out:``, ``switch:``,
    ``home:``)."""

    def __init__(self, bind: sa.Connection, tz: ZoneInfo) -> None:
        self.tz = tz
        self.events = bind.execute(
            sa.text(
                "SELECT f.id, f.summary, COALESCE(a.arrive_at, f.start_at) "
                "FROM fixed_event f LEFT JOIN class_attendance a ON a.event_id = f.id "
                "WHERE f.deleted_at IS NULL AND f.status <> 'cancelled'"
            )
        ).all()
        self.activities = bind.execute(
            sa.text(
                "SELECT id, title, CASE WHEN scheduling = 'fixed' THEN earliest_start_at "
                "ELSE planned_start_at END FROM activity"
            )
        ).all()
        self.stays = bind.execute(
            sa.text("SELECT id, place_id, start_at, end_at FROM planned_location")
        ).all()
        alternation = bind.execute(
            sa.text("SELECT value FROM app_setting WHERE key = 'residence_alternation'")
        ).scalar()
        self.alternation = (alternation or {}).get("value") or {}

    def _day(self, moment: datetime) -> date:
        return moment.astimezone(self.tz).date()

    def _change_day(self, day: date) -> bool:
        alternation = self.alternation
        if len(alternation.get("residences") or ()) < 2:
            return False
        first = date.fromisoformat(alternation["first_day"])
        return (day - first).days % int(alternation["period_days"]) == 0

    def __call__(self, trip: dict[str, Any]) -> str | None:
        origin, destination = trip.get("origin"), trip.get("destination")
        if not trip.get("returning"):
            if trip.get("event_start") is None:
                return None
            start = datetime.fromisoformat(trip["event_start"])
            title = trip.get("event_title")
            found = [
                f"to:event:{i}" for i, name, at in self.events if name == title and at == start
            ]
            found += [
                f"to:activity:{i}"
                for i, name, at in self.activities
                if name == title and at == start
            ]
            found += [
                f"stay-in:{i}"
                for i, place, begins, _ in self.stays
                if place == destination and begins == start
            ]
            return found[0] if len(found) == 1 else None
        if trip.get("event_end") is None:
            return None
        end = datetime.fromisoformat(trip["event_end"])
        leaving = [i for i, place, _, ends in self.stays if place == origin and ends == end]
        if leaving:  # the end of a planned location
            return f"stay-out:{leaving[0]}"
        later = sorted(
            (begins, i)
            for i, place, begins, _ in self.stays
            if place == destination and begins >= end and self._day(begins) == self._day(end)
        )
        if later:  # a planned location that begins after the last commitment of the day
            return f"stay-in:{later[0][1]}"
        if any(
            place == destination and begins <= end < ends for _, place, begins, ends in self.stays
        ):  # the evening return to the planned location of the night
            return f"home:{self._day(end).isoformat()}"
        if self._change_day(self._day(end)):  # the residence change of the day
            return f"switch:{self._day(end).isoformat()}"
        return None


def _journeys(bind: sa.Connection, tz: ZoneInfo) -> None:
    active = bind.execute(
        sa.text(
            "SELECT id, summary FROM schedule_version WHERE state = 'active' "
            "ORDER BY created_at DESC LIMIT 1"
        )
    ).first()
    if active is None:
        return
    anchor_of = _Anchors(bind, tz)
    taken: set[str] = set()
    for trip in active.summary.get("travel") or []:
        anchor = anchor_of(trip)
        if anchor in taken:
            anchor = None
        if anchor is not None:
            taken.add(anchor)
        observed = {key: trip[key] for key in OBSERVATION if trip.get(key) is not None}
        bind.execute(
            sa.text(
                "INSERT INTO plan_item (id, kind, anchor, start_at, end_at, state, locked, "
                "origin_id, destination_id, journey, observed, version_id) VALUES (:id, "
                "'travel', :anchor, :start, :end, :state, false, :origin, :destination, "
                "CAST(:journey AS jsonb), CAST(:observed AS jsonb), :version)"
            ),
            {
                "id": uuid.uuid4(),
                "anchor": anchor,
                "start": datetime.fromisoformat(trip["start"]),
                "end": datetime.fromisoformat(trip["end"]),
                "state": trip["status"],
                "origin": trip["origin"],
                "destination": trip["destination"],
                "journey": json.dumps(
                    {k: v for k, v in trip.items() if k not in COLUMNS + OBSERVATION}
                ),
                "observed": json.dumps(observed) if observed else None,
                "version": active.id,
            },
        )


def _typed_key(key: str, message: str) -> str | None:
    """The key of a point of the plan by its identity, from its key and text at revision
    0013."""
    if key.startswith("pace:"):
        found = PACE.match(message)
        return None if found is None else f"pace:{_digest(f'{found[1]}@{found[2]}')}"
    for code, pattern in ISSUES:
        if found := pattern.match(message):
            return f"issue:{code}:{_digest(found[1])}"
    return None


def _rekey(bind: sa.Connection, renamed: dict[str, str]) -> None:
    """Notifications renamed; a key already taken leaves the row as it was."""
    taken = set(bind.execute(sa.text("SELECT dedupe_key FROM notification")).scalars())
    for old, new in sorted(renamed.items()):
        if new != old and new not in taken:
            bind.execute(
                sa.text("UPDATE notification SET dedupe_key = :new WHERE dedupe_key = :old"),
                {"new": new, "old": old},
            )
            taken.discard(old)
            taken.add(new)


def upgrade() -> None:
    bind = op.get_bind()
    tz = ZoneInfo(os.environ.get("TEMPO_TIMEZONE", ZONE))
    _plan_item()
    active = bind.execute(sa.text(ACTIVE)).scalar()
    bind.execute(sa.text(STUDY), {"active": active})
    bind.execute(sa.text(PLACEMENTS), {"active": active})
    _journeys(bind, tz)
    op.execute(
        "UPDATE work_log SET block_id = NULL WHERE block_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM plan_item p WHERE p.id = work_log.block_id)"
    )
    op.drop_constraint("fk_work_log_block_id_study_block", "work_log", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_work_log_block_id_plan_item"),
        "work_log",
        "plan_item",
        ["block_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_table("study_block")
    op.drop_column("activity", "planned_start_at")
    op.execute(TROUBLES)
    op.execute(
        "UPDATE schedule_version SET summary = summary - 'travel' - 'flexible_slots' "
        "WHERE summary ? 'travel' OR summary ? 'flexible_slots'"
    )
    rows = bind.execute(
        sa.text(
            "SELECT dedupe_key, message FROM notification WHERE kind = 'plan_issue' "
            "AND resolved_at IS NULL AND (dedupe_key LIKE 'issue:%' OR dedupe_key LIKE 'pace:%')"
        )
    ).all()
    _rekey(bind, {key: new for key, message in rows if (new := _typed_key(key, message))})


def downgrade() -> None:
    bind = op.get_bind()
    op.create_table(
        "study_block",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("schedule_version_id", sa.Uuid(), nullable=True),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("locked", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("state", sa.String(length=20), server_default="planned", nullable=False),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_study_block_positive_duration")),
        sa.ForeignKeyConstraint(
            ["schedule_version_id"],
            ["schedule_version.id"],
            name=op.f("fk_study_block_schedule_version_id_schedule_version"),
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["study_task.id"],
            name=op.f("fk_study_block_task_id_study_task"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_study_block")),
    )
    op.execute(
        "INSERT INTO study_block (id, task_id, schedule_version_id, start_at, end_at, locked, "
        "state) SELECT id, task_id, CASE WHEN locked THEN NULL ELSE version_id END, start_at, "
        "end_at, locked, state FROM plan_item WHERE kind = 'study'"
    )
    op.drop_constraint("fk_work_log_block_id_plan_item", "work_log", type_="foreignkey")
    op.create_foreign_key(
        op.f("fk_work_log_block_id_study_block"),
        "work_log",
        "study_block",
        ["block_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.add_column(
        "activity", sa.Column("planned_start_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(
        "UPDATE activity SET planned_start_at = p.start_at FROM plan_item p "
        "WHERE p.kind = 'activity' AND p.activity_id = activity.id"
    )
    op.execute(
        "UPDATE schedule_version SET summary = summary - 'journeys_with_problems' || "
        "jsonb_build_object('travel', summary->'journeys_with_problems') "
        "WHERE state = 'rejected' AND summary ? 'journeys_with_problems'"
    )
    active = bind.execute(sa.text(ACTIVE)).scalar()
    if active is not None:
        trips = [
            {
                **(journey or {}),
                **(observed or {}),
                "start": start.astimezone(UTC).isoformat(),
                "end": end.astimezone(UTC).isoformat(),
                "origin": origin,
                "destination": destination,
                "status": state,
            }
            for start, end, origin, destination, state, journey, observed in bind.execute(
                sa.text(
                    "SELECT start_at, end_at, origin_id, destination_id, state, journey, "
                    "observed FROM plan_item WHERE kind = 'travel' ORDER BY start_at, end_at"
                )
            )
        ]
        bind.execute(
            sa.text(
                "UPDATE schedule_version SET summary = summary || "
                "jsonb_build_object('travel', CAST(:travel AS jsonb)) WHERE id = :id"
            ),
            {"travel": json.dumps(trips), "id": active},
        )
    rows = bind.execute(
        sa.text(
            "SELECT dedupe_key, message FROM notification WHERE kind = 'plan_issue' "
            "AND (dedupe_key LIKE 'pace:%' OR dedupe_key LIKE 'issue:%:%')"
        )
    ).all()
    _rekey(bind, {key: f"{key.split(':')[0]}:{_digest(message)}" for key, message in rows})
    op.drop_table("plan_item")
