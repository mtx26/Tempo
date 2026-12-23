"""The daylight of an outdoor training is read with the plan: its stored conditions go (#66)

Written only when the training was created or changed, they never followed a residence declared
or changed afterwards. The planner now reads the daylight at each calculation
(``planning.service._daylight``), so the stored ones would count twice: they are deleted, and
no condition has the source ``daylight`` any more.

Downgrade: the source is allowed again; a version that stores the daylight writes it at the next
change of each training.

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-23 23:30:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0047"
down_revision: str | Sequence[str] | None = "0046"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM slot WHERE source = 'daylight'")
    op.drop_constraint("source", "slot", type_="check")
    op.create_check_constraint("source", "slot", "source IN ('user', 'coach', 'time')")


def downgrade() -> None:
    op.drop_constraint("source", "slot", type_="check")
    op.create_check_constraint("source", "slot", "source IN ('user', 'coach', 'daylight', 'time')")
