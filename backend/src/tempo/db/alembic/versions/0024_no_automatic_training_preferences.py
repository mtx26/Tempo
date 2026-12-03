"""no automatic training preferences

The days without classes, the time between two classes and the time of day are no longer
preferences of the planner; the dark stays avoided for outdoor trainings, without a setting
(ARCHITECTURE.md §8).

Upgrade: the setting ``training_preferences`` is deleted, and so are the temporary preferences
that held only training preferences (each temporary preference holds one key); the temporary
transport preferences and activity hours are kept as they are.

Downgrade: nothing comes back (the values are dropped, as asked); the former code reads the
missing setting with its defaults.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-03 23:30:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0024"
down_revision: str | Sequence[str] | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM app_setting WHERE key = 'training_preferences'")
    op.execute(
        "UPDATE app_setting SET value = jsonb_set(value, '{value}', COALESCE(("
        "SELECT jsonb_agg(item ORDER BY n) "
        "FROM jsonb_array_elements(value->'value') WITH ORDINALITY AS e(item, n) "
        "WHERE item->>'key' IS DISTINCT FROM 'training_preferences'), '[]'::jsonb)) "
        "WHERE key = 'temporary_preferences' AND jsonb_typeof(value->'value') = 'array'"
    )


def downgrade() -> None:
    pass
