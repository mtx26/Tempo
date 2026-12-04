"""the last version a source sent of each of its elements

Decision of the review of H (04/12): a change of the source, not of the user, makes a protected
element's proposal; ``activity.received`` keeps the last version its source sent
(``domain.ops.upsert_from_source``).

Upgrade: the nullable column, NULL everywhere: the version an element received before is not
known (its columns may hold the user's changes, its suggested day and order are conditions). The
first time its source sends it again, a protected element is compared with its columns as before
0030 (one proposal when they differ), then with the version kept.

Downgrade: the column goes.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-04 12:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0030"
down_revision: str | Sequence[str] | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("activity", sa.Column("received", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("activity", "received")
