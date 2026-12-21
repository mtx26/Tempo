"""Tempo's schema (the 37 former migrations squashed)

The schema and the rows that migrations 0001 to 0037 produced, in one step (``0037_schema.sql``,
written by ``pg_dump``): the UMONS places and their aliases, and the night condition « Nuit »
of the default activity hours. It keeps the revision id 0037: a database already at 0037 is at
head and nothing runs; an empty one gets the same schema in one step. A database older than
0037 must first be upgraded with Tempo 0.15.0 (docs/operations.md, « Database migrations »).

Downgrade: everything is dropped (base).

Revision ID: 0037
Revises:
Create Date: 2026-12-08 15:00:00

"""

from collections.abc import Sequence
from pathlib import Path

from alembic import op

revision: str = "0037"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = Path(__file__).with_suffix(".sql")
TABLES = (
    "activity",
    "app_setting",
    "audit_entry",
    "base_location",
    "class_attendance",
    "conversation_turn",
    "job_run",
    "notification",
    "phone_position",
    "place",
    "place_access",
    "place_alias",
    "plan_item",
    "planned_location",
    "proposal",
    "recurrence_series",
    "reminder",
    "replan_state",
    "schedule_version",
    "slot",
    "sync_run",
    "travel_profile",
    "work_log",
)


def upgrade() -> None:
    # Driver SQL: no bind parameters are parsed in the dump.
    op.get_bind().exec_driver_sql(SCHEMA.read_text(encoding="utf-8"))


def downgrade() -> None:
    op.execute(f"DROP TABLE {', '.join(f'public.{t}' for t in TABLES)} CASCADE")
