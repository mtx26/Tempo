"""an access duration has no upper bound

Decision 11 (bounds of what the user states without a technical reason are removed), confirmed
at the review of step G of the U refactoring (04/12): the duration to reach an access point
(``place.access_minutes``, ``temporary_access.access_minutes``) stays positive, without the
former 240 min.

Upgrade: the two check constraints become ``access_minutes > 0``; no row changes.

Downgrade: the former constraints come back; a duration above 240 min (stated after 0032)
becomes 240 min, the former maximum.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-04 20:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | Sequence[str] | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FORMER = {  # the former constraints, word for word (0007, 0013)
    "place": "access_minutes IS NULL OR access_minutes BETWEEN 1 AND 240",
    "temporary_access": "access_minutes BETWEEN 1 AND 240",
}


def upgrade() -> None:
    for table in FORMER:
        op.drop_constraint(op.f(f"ck_{table}_access_minutes_range"), table, type_="check")
        op.create_check_constraint(
            op.f(f"ck_{table}_access_minutes_positive"), table, "access_minutes > 0"
        )


def downgrade() -> None:
    for table, former in FORMER.items():
        op.drop_constraint(op.f(f"ck_{table}_access_minutes_positive"), table, type_="check")
        clamp = f"UPDATE {table} SET access_minutes = 240 WHERE access_minutes > 240"  # noqa: S608 - constant
        op.execute(clamp)
        op.create_check_constraint(op.f(f"ck_{table}_access_minutes_range"), table, former)
