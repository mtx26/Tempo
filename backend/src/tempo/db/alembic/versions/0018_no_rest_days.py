"""recovery is an ordinary activity: ``rest_days`` removed

Upgrade: the column ``activity.rest_days`` and its check are dropped; the key ``rest_days``
leaves the ``training_preferences`` setting, the temporary training preferences, the series
templates and the occurrence overrides.

Downgrade: the column comes back at 0 with its check (the values do not come back); the JSON
keys stay absent (the former code reads them with a default).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-01 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("ck_activity_rest_days_range"), "activity", type_="check")
    op.drop_column("activity", "rest_days")
    op.execute("UPDATE recurrence_series SET template = template - 'rest_days'")
    op.execute("UPDATE recurrence_exception SET overrides = overrides - 'rest_days'")
    op.execute(
        "UPDATE app_setting SET value = value #- '{value,rest_days}' "
        "WHERE key = 'training_preferences'"
    )
    op.execute(
        "UPDATE app_setting SET value = jsonb_set(value, '{value}', COALESCE(("
        "SELECT jsonb_agg(CASE WHEN item->>'key' = 'training_preferences' "
        "THEN item #- '{value,rest_days}' ELSE item END) "
        "FROM jsonb_array_elements(value->'value') AS item), '[]'::jsonb)) "
        "WHERE key = 'temporary_preferences' AND jsonb_typeof(value->'value') = 'array'"
    )


def downgrade() -> None:
    op.add_column(
        "activity", sa.Column("rest_days", sa.Integer(), server_default="0", nullable=False)
    )
    op.create_check_constraint(
        op.f("ck_activity_rest_days_range"), "activity", "rest_days BETWEEN 0 AND 7"
    )
