"""What asked for the waiting re-plan (issue #9)

``replan_state.reasons``: the causes of the request still waiting (``ics``, ``transport``,
``place``, ``departure``, ``series``, ``proposal``, ``operation``), copied to the audit entry of
the plan that reads it, so the re-plans can be counted by cause.

Downgrade: the column is dropped.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-16 03:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0038"
down_revision: str | Sequence[str] | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("replan_state", sa.Column("reasons", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("replan_state", "reasons")
