"""no e-mail import in Tempo: its pending proposals become obsolete, its job and state go

Demand of the user (01/12, step M2 of the U refactoring): Tempo no longer reads the coach's
e-mails; the independent service coachbox reads them and writes the sessions through the API
(source ``coach``, ``domain.ops.upsert_from_source``).

Upgrade: a plan whose week was unclear (``coach_plan``) and the content interpreted from an
e-mail (``training_import``) can no longer be applied: those still pending become obsolete,
decided at the upgrade, and the questions waiting for them (``proposal:<id>``, the week of a
plan) are resolved. The job ``training_mail`` (its row in ``job_run``, listed by
``get_sources_status``) and the messages already read (``training_mail_seen``) go. The
elements already imported keep their source (``coach_plan``, ``email``, ``email_llm``) and
their history; a change the coach made on a protected one (``coach_plan_change``) stays
pending.

Downgrade: nothing comes back. The proposals stay obsolete and their questions resolved; the
former worker reads the messages of its 14 days again, and its import writes each element in
place (same source and identifier) without proposing the same proposals again
(``proposal.dedupe_key`` is unique whatever the status).

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-04 18:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0031"
down_revision: str | Sequence[str] | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE proposal SET status = 'obsolete', decided_at = now() WHERE status = 'pending' "
        "AND kind IN ('coach_plan', 'training_import')"
    )
    op.execute(
        "UPDATE notification SET resolved_at = now() WHERE resolved_at IS NULL "
        "AND dedupe_key LIKE 'proposal:%'"
    )
    op.execute("DELETE FROM job_run WHERE name = 'training_mail'")
    op.execute("DELETE FROM app_setting WHERE key = 'training_mail_seen'")


def downgrade() -> None:
    """Nothing to give back (module docstring)."""
