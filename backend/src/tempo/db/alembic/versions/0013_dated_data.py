"""dated data in typed tables

Planned locations, temporary access points, class attendance and the re-plan request leave
``app_setting`` for their own tables; the refusal of the day is no longer stored (the planner
reads it from the refused move proposals).

Upgrade:
- entries whose place or class no longer exists are dropped (the readers already ignored them);
- a request written before revisions existed gets one, already attempted when the last attempt
  came after it (the former rule);
- an entry outside the constraints of the new tables (period not positive, access duration out
  of 1..240, access point equal to its place, attendance both absent and timed) makes the
  migration fail, on purpose: the operations always refused such values, so one found here is
  a corruption to look at, not something to drop silently.

The downgrade writes the settings back as the application wrote them: instants in
``TEMPO_TIMEZONE``, except an attendance bound left to its class (taken from the class as the
database returns it) and the re-plan times (UTC); the refusals of the latest refusal day, each
dated in its proposal's ``timezone`` like the former ``decline_today``.

Self-contained on purpose: Alembic loads every revision at each command, so none imports the
application.

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-30 06:00:00

"""

import json
import os
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ZONE = "Europe/Brussels"
"""Default of ``TEMPO_TIMEZONE`` and zone of the former refusal of the day, at this revision."""
SETTINGS = (
    "stays",
    "access_overrides",
    "class_attendance",
    "declined_today",
    "replan_requested",
    "last_replan_attempt",
)

STAYS = """
INSERT INTO planned_location (id, place_id, start_at, end_at)
SELECT gen_random_uuid(), s->>'place_id', (s->>'start')::timestamptz, (s->>'end')::timestamptz
FROM app_setting, jsonb_array_elements(app_setting.value->'value') AS s
WHERE app_setting.key = 'stays' AND jsonb_typeof(app_setting.value->'value') = 'array'
  AND EXISTS (SELECT 1 FROM place WHERE place.id = s->>'place_id')
"""
ACCESS = """
INSERT INTO temporary_access (id, place_id, access_place_id, access_minutes, start_at, end_at)
SELECT gen_random_uuid(), a->>'place_id', a->>'access_place_id', (a->>'access_minutes')::int,
       (a->>'start')::timestamptz, (a->>'end')::timestamptz
FROM app_setting, jsonb_array_elements(app_setting.value->'value') AS a
WHERE app_setting.key = 'access_overrides' AND jsonb_typeof(app_setting.value->'value') = 'array'
  AND EXISTS (SELECT 1 FROM place WHERE place.id = a->>'place_id')
  AND EXISTS (SELECT 1 FROM place WHERE place.id = a->>'access_place_id')
"""
ATTENDANCE = """
INSERT INTO class_attendance (event_id, absent, arrive_at, leave_at)
SELECT fixed_event.id, COALESCE((e.value->>'absent')::boolean, false),
       (e.value->>'arrive_at')::timestamptz, (e.value->>'leave_at')::timestamptz
FROM app_setting, jsonb_each(app_setting.value->'value') AS e
JOIN fixed_event ON 'event:' || fixed_event.id::text = e.key
WHERE app_setting.key = 'class_attendance' AND jsonb_typeof(app_setting.value->'value') = 'object'
"""


def _instant(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _replan_state() -> None:
    """The waiting request keeps its revision; a request written before revisions existed
    gets one, already attempted when the last attempt came after it (the former rule)."""
    bind = op.get_bind()
    stored: dict[str, dict[str, Any]] = {
        key: value
        for key, value in bind.execute(
            sa.text(
                "SELECT key, value FROM app_setting "
                "WHERE key IN ('replan_requested', 'last_replan_attempt')"
            )
        )
    }
    request = stored.get("replan_requested", {})
    attempt = stored.get("last_replan_attempt", {})
    requested_at, attempt_at = _instant(request.get("value")), _instant(attempt.get("value"))
    if requested_at is None and attempt_at is None:
        return
    attempted = uuid.UUID(attempt["revision"]) if attempt.get("revision") else None
    revision = None
    if requested_at is not None and request.get("revision"):
        revision = uuid.UUID(request["revision"])
    elif requested_at is not None:  # written before revisions existed
        revision = uuid.uuid4()
        if attempt_at is not None and requested_at <= attempt_at:
            attempted = revision
    bind.execute(
        sa.text(
            "INSERT INTO replan_state (singleton, revision, requested_at, attempt_at, "
            "attempt_revision) VALUES (true, :revision, :requested_at, :attempt_at, :attempted)"
        ),
        {
            "revision": revision,
            "requested_at": requested_at,
            "attempt_at": attempt_at,
            "attempted": attempted,
        },
    )


def upgrade() -> None:
    timestamp = sa.DateTime(timezone=True)
    op.create_table(
        "planned_location",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=False),
        sa.Column("start_at", timestamp, nullable=False),
        sa.Column("end_at", timestamp, nullable=False),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_planned_location_positive_duration")),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_planned_location_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_planned_location")),
    )
    op.create_table(
        "temporary_access",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("place_id", sa.String(length=50), nullable=False),
        sa.Column("access_place_id", sa.String(length=50), nullable=False),
        sa.Column("access_minutes", sa.Integer(), nullable=False),
        sa.Column("start_at", timestamp, nullable=False),
        sa.Column("end_at", timestamp, nullable=False),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_temporary_access_positive_duration")),
        sa.CheckConstraint(
            "access_minutes BETWEEN 1 AND 240",
            name=op.f("ck_temporary_access_access_minutes_range"),
        ),
        sa.CheckConstraint(
            "access_place_id <> place_id", name=op.f("ck_temporary_access_access_other")
        ),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["place.id"],
            name=op.f("fk_temporary_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["access_place_id"],
            ["place.id"],
            name=op.f("fk_temporary_access_access_place_id_place"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_temporary_access")),
    )
    op.create_table(
        "class_attendance",
        sa.Column("event_id", sa.Uuid(), nullable=False),
        sa.Column("absent", sa.Boolean(), nullable=False),
        sa.Column("arrive_at", timestamp, nullable=True),
        sa.Column("leave_at", timestamp, nullable=True),
        sa.CheckConstraint(
            "absent = (arrive_at IS NULL AND leave_at IS NULL)",
            name=op.f("ck_class_attendance_shape"),
        ),
        sa.ForeignKeyConstraint(
            ["event_id"],
            ["fixed_event.id"],
            name=op.f("fk_class_attendance_event_id_fixed_event"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("event_id", name=op.f("pk_class_attendance")),
    )
    op.create_table(
        "replan_state",
        sa.Column("singleton", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("revision", sa.Uuid(), nullable=True),
        sa.Column("requested_at", timestamp, nullable=True),
        sa.Column("attempt_at", timestamp, nullable=True),
        sa.Column("attempt_revision", sa.Uuid(), nullable=True),
        sa.CheckConstraint("singleton", name=op.f("ck_replan_state_one_row")),
        sa.CheckConstraint(
            "(revision IS NULL) = (requested_at IS NULL)",
            name=op.f("ck_replan_state_request_complete"),
        ),
        sa.PrimaryKeyConstraint("singleton", name=op.f("pk_replan_state")),
    )
    op.execute(STAYS)
    op.execute(ACCESS)
    op.execute(ATTENDANCE)
    _replan_state()
    op.get_bind().execute(
        sa.text("DELETE FROM app_setting WHERE key = ANY(:keys)"), {"keys": list(SETTINGS)}
    )


def _ref(kind: str, details: dict[str, Any]) -> str:
    return details["ref"] if kind == "move_activity" else f"task:{details['task_id']}"


def _settings(bind: sa.Connection, tz: ZoneInfo) -> dict[str, Any]:
    """The JSON settings of revision 0012, rebuilt from the typed rows."""

    def local(value: datetime) -> str:
        return value.astimezone(tz).isoformat()

    found: dict[str, Any] = {}
    stays = bind.execute(
        sa.text("SELECT place_id, start_at, end_at FROM planned_location ORDER BY start_at")
    ).all()
    if stays:
        found["stays"] = {
            "value": [{"place_id": p, "start": local(s), "end": local(e)} for p, s, e in stays]
        }
    accesses = bind.execute(
        sa.text(
            "SELECT place_id, access_place_id, access_minutes, start_at, end_at "
            "FROM temporary_access ORDER BY start_at, place_id"
        )
    ).all()
    if accesses:
        found["access_overrides"] = {
            "value": [
                {
                    "place_id": place,
                    "access_place_id": point,
                    "access_minutes": minutes,
                    "start": local(start),
                    "end": local(end),
                }
                for place, point, minutes, start, end in accesses
            ]
        }
    attendance: dict[str, Any] = {}
    for event, absent, arrive, leave, start, end in bind.execute(
        sa.text(
            "SELECT a.event_id, a.absent, a.arrive_at, a.leave_at, f.start_at, f.end_at "
            "FROM class_attendance a JOIN fixed_event f ON f.id = a.event_id"
        )
    ):
        bounds = (("arrive_at", arrive, start), ("leave_at", leave, end))
        attendance[f"event:{event}"] = (
            {"absent": True}
            if absent
            else {  # a bound left to its class was written as the database returns the class
                key: own.isoformat() if value == own else local(value)
                for key, value, own in bounds
                if value is not None
            }
        )
    if attendance:
        found["class_attendance"] = {"value": attendance}
    refused = [
        (_ref(kind, details), decided.astimezone(ZoneInfo(details.get("timezone", ZONE))).date())
        for kind, details, decided in bind.execute(
            sa.text(
                "SELECT kind, details, decided_at FROM proposal WHERE status = 'rejected' "
                "AND kind IN ('move_activity', 'move_block') AND decided_at IS NOT NULL "
                "ORDER BY decided_at"
            )
        )
    ]
    if refused:  # the former setting held the refusals dated like the latest one
        last = refused[-1][1]
        found["declined_today"] = {
            "value": {ref: day.isoformat() for ref, day in refused if day == last}
        }
    state = bind.execute(
        sa.text("SELECT revision, requested_at, attempt_at, attempt_revision FROM replan_state")
    ).first()
    if state is not None and state.revision is not None:
        found["replan_requested"] = {
            "value": state.requested_at.astimezone(UTC).isoformat(),
            "revision": state.revision.hex,
        }
    if state is not None and state.attempt_at is not None:
        found["last_replan_attempt"] = {
            "value": state.attempt_at.astimezone(UTC).isoformat(),
            "revision": None if state.attempt_revision is None else state.attempt_revision.hex,
        }
    return found


def downgrade() -> None:
    bind = op.get_bind()
    tz = ZoneInfo(os.environ.get("TEMPO_TIMEZONE", ZONE))
    for key, value in _settings(bind, tz).items():
        bind.execute(
            sa.text("INSERT INTO app_setting (key, value) VALUES (:key, CAST(:value AS jsonb))"),
            {"key": key, "value": json.dumps(value)},
        )
    op.drop_table("replan_state")
    op.drop_table("class_attendance")
    op.drop_table("temporary_access")
    op.drop_table("planned_location")
