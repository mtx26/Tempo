"""Recurring goals: the effort of a task renewed every day, week or month."""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("study_task", sa.Column("period", sa.String(5)))
    op.create_check_constraint(
        op.f("ck_study_task_period"), "study_task", "period IN ('day', 'week', 'month')"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_study_task_period"), "study_task", type_="check")
    op.drop_column("study_task", "period")
