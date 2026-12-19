"""Drop the conversation history: Lia holds the conversation (issue #32)

Tempo no longer runs a conversation loop: Lia keeps its own history and drives Tempo through
``/mcp``. The table ``conversation_turn`` and the Gemini model chosen in Home Assistant
(``app_setting`` row ``llm_model``) are dropped.

Downgrade: the table is recreated empty; the ``llm_model`` row is not restored.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-19 16:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | Sequence[str] | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("conversation_turn")
    op.execute("DELETE FROM app_setting WHERE key = 'llm_model'")


def downgrade() -> None:
    op.create_table(
        "conversation_turn",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.String(length=100), nullable=False),
        sa.Column("role", sa.String(length=10), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_conversation_turn"),
    )
    op.create_index(
        "ix_conversation_turn_conv", "conversation_turn", ["conversation_id", "created_at"]
    )
