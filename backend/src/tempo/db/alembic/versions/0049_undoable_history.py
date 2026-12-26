"""What each change wrote, to undo it (issue #80)

``change_row`` keeps the rows of the plan's elements before and after a change. A trigger writes
it, only while ``tempo.change`` holds the identifier of the change being recorded
(``planning.history.recording``): the worker and the synchronisations record nothing. A trigger
rather than the ORM's events, which miss SQL statements and cascades.

Changes made before this revision keep their entry, without a sentence, and cannot be undone.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-26 16:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0049"
down_revision: str | Sequence[str] | None = "0048"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "activity",
    "recurrence_series",
    "slot",
    "class_attendance",
    "planned_location",
    "reminder",
    "work_log",
    "plan_item",
)

FUNCTION = """
CREATE FUNCTION record_change() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    change text := current_setting('tempo.change', true);
BEGIN
    IF change IS NULL OR change = '' THEN
        RETURN NULL;
    END IF;
    -- What a service last sent is not a change: it may only have proposed one.
    IF TG_OP = 'UPDATE' AND to_jsonb(OLD) - 'received' = to_jsonb(NEW) - 'received' THEN
        RETURN NULL;
    END IF;
    INSERT INTO change_row (change_id, table_name, before, after) VALUES (
        change::uuid,
        TG_TABLE_NAME,
        CASE WHEN TG_OP <> 'INSERT' THEN to_jsonb(OLD) END,
        CASE WHEN TG_OP <> 'DELETE' THEN to_jsonb(NEW) END
    );
    RETURN NULL;
END
$$
"""


def upgrade() -> None:
    op.add_column("audit_entry", sa.Column("change_id", sa.Uuid(), nullable=True))
    op.add_column("audit_entry", sa.Column("words", sa.Text(), nullable=True))
    op.add_column("audit_entry", sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("audit_entry", sa.Column("undone_by", sa.String(length=50), nullable=True))
    op.create_index("ix_audit_entry_change_id", "audit_entry", ["change_id"])
    jsonb = postgresql.JSONB(astext_type=sa.Text())
    op.create_table(
        "change_row",
        sa.Column("id", sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column("change_id", sa.Uuid(), nullable=False),
        sa.Column("table_name", sa.String(length=63), nullable=False),
        sa.Column("before", jsonb, nullable=True),
        sa.Column("after", jsonb, nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_change_row"),
    )
    op.create_index("ix_change_row_change_id", "change_row", ["change_id"])
    op.execute(FUNCTION)
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER record_change AFTER INSERT OR UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION record_change()"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DROP TRIGGER record_change ON {table}")
    op.execute("DROP FUNCTION record_change()")
    op.drop_table("change_row")
    op.drop_index("ix_audit_entry_change_id", table_name="audit_entry")
    for column in ("undone_by", "undone_at", "words", "change_id"):
        op.drop_column("audit_entry", column)
