"""general session rules: the preferred session length is the maximum

Upgrade: the key ``preferred_block_minutes`` leaves the ``study_preferences`` setting (the
preferred length is now ``max_block_minutes``).

Downgrade: a stored ``max_block_minutes`` comes back as ``preferred_block_minutes`` too (the
former code requires min <= preferred <= max and reads an absent key as 90, the default
maximum); a preferred length shorter than the maximum does not come back.

A conversational request still pending whose steps set ``preferred_block_minutes`` fails
cleanly when replayed ("préférences d'étude inconnues"): accepted.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-03 12:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0020"
down_revision: str | Sequence[str] | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE app_setting SET value = value #- '{value,preferred_block_minutes}' "
        "WHERE key = 'study_preferences'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE app_setting SET value = jsonb_set(value, '{value,preferred_block_minutes}', "
        "value->'value'->'max_block_minutes') "
        "WHERE key = 'study_preferences' AND value->'value' ? 'max_block_minutes'"
    )
