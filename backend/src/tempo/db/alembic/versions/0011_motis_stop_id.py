"""Keep the native ID of an explicitly selected transit stop."""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("place", sa.Column("motis_stop_id", sa.String(300)))


def downgrade() -> None:
    op.drop_column("place", "motis_stop_id")
