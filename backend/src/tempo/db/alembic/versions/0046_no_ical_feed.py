"""The worker's iCal feed is gone: its job row and its URL are removed (issue #62)

The calendars of Home Assistant are the only source of classes (issue #25). The row of the job
``ics_sync`` would stay listed among the jobs for ever, and the setting ``ics_url`` would never
be read again: both are deleted. The classes the feed imported stay, as history.

Downgrade: nothing to restore (a version that still has the job writes its row again when it
runs).

Revision ID: 0046
Revises: 0045
Create Date: 2026-12-23 22:00:00

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0046"
down_revision: str | Sequence[str] | None = "0045"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("DELETE FROM job_run WHERE name = 'ics_sync'")
    op.execute("DELETE FROM app_setting WHERE key = 'ics_url'")


def downgrade() -> None:
    pass
