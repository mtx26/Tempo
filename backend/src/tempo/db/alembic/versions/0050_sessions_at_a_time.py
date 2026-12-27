"""A session of study or of a task set at a day and time (issue #90)

``activity.part_of``: the study or task this activity of one block is a session of; its minutes
count in that work.

Downgrade: such a session becomes a task of its own again, its minutes then counted twice.

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-27 10:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0050"
down_revision: str | Sequence[str] | None = "0049"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("activity", sa.Column("part_of", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_activity_part_of_activity"),
        "activity",
        "activity",
        ["part_of"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_activity_part_of"), "activity", ["part_of"])


def downgrade() -> None:
    op.drop_column("activity", "part_of")
