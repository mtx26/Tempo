"""owner, thread and expiry of a conversational request in proposal columns

The owner (``user_id``), the thread (``conversation_id``) and the expiry (``expires_at``) of a
conversational request (``conversation_draft``, ``plan_changes``) leave ``proposal.details``
for typed columns; the content stays in ``details``.

Upgrade: each key found in ``details`` fills its column and leaves ``details``. A request
written before threads existed has no thread (NULL); a proposal of the planner or the coach has
none of the three (NULL: no owner, no expiry).

The downgrade puts each non-NULL column back into ``details`` as the application wrote it (the
expiry in UTC, ISO 8601), then drops the columns. Self-contained on purpose: Alembic loads
every revision at each command, so none imports the application.

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-30 21:00:00

"""

import json
from collections.abc import Sequence
from datetime import UTC

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEYS = ("user_id", "conversation_id", "expires_at")


def upgrade() -> None:
    op.add_column("proposal", sa.Column("user_id", sa.String(length=100), nullable=True))
    op.add_column("proposal", sa.Column("conversation_id", sa.String(length=100), nullable=True))
    op.add_column("proposal", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.execute(
        "UPDATE proposal SET user_id = details->>'user_id', "
        "conversation_id = details->>'conversation_id', "
        "expires_at = CAST(details->>'expires_at' AS timestamptz), "
        "details = details - 'user_id' - 'conversation_id' - 'expires_at' "
        "WHERE details ?| array['user_id', 'conversation_id', 'expires_at']"
    )


def downgrade() -> None:
    bind = op.get_bind()
    for row in bind.execute(
        sa.text(
            "SELECT id, details, user_id, conversation_id, expires_at FROM proposal "
            "WHERE user_id IS NOT NULL OR conversation_id IS NOT NULL OR expires_at IS NOT NULL"
        )
    ).all():
        details = dict(row.details)
        for key in KEYS:
            value = getattr(row, key)
            if value is not None:
                details[key] = value.astimezone(UTC).isoformat() if key == "expires_at" else value
        bind.execute(
            sa.text("UPDATE proposal SET details = CAST(:details AS jsonb) WHERE id = :id"),
            {"id": row.id, "details": json.dumps(details)},
        )
    for key in reversed(KEYS):
        op.drop_column("proposal", key)
