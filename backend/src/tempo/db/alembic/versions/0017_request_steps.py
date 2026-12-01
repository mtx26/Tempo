"""steps of a conversational request: one key, the re-plan apart, the identifiers to replay

A conversation turn now runs its changes for real and a confirmed request replays them with the
identifiers they created (``ids``), instead of ``$ref`` references resolved at each run.

Upgrade, for each conversational request (``conversation_draft``, ``plan_changes``): the steps
of a draft move from ``changes`` to ``plan_changes`` like those of a preview; a ``plan_now`` step
leaves the steps for ``plan`` (its options without ``dry_run``, ``{}`` by default); each
step keeps its name and
arguments (not its ``ref`` name) and gets ``ids: []`` (a step without identifiers creates new
ones). A pending request whose arguments hold a reference (``$ref``, or the ``is_ref`` marker
some model answers used) can no longer be replayed: it becomes obsolete.

Downgrade: the steps go back to their key, the re-plan as a last ``plan_now`` step, without
``ids``. The former code would not replay the identifiers: pending conversational requests
become obsolete. Self-contained on purpose: Alembic loads every revision at each command, so
none imports the application.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-01 03:00:00

"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DRAFT = "conversation_draft"
SELECT = sa.text(
    "SELECT id, kind, status, details FROM proposal "
    "WHERE kind IN ('conversation_draft', 'plan_changes')"
)
UPDATE = sa.text(
    "UPDATE proposal SET details = CAST(:details AS jsonb), "
    "status = CASE WHEN :obsolete THEN 'obsolete' ELSE status END, "
    "decided_at = CASE WHEN :obsolete THEN now() ELSE decided_at END WHERE id = :id"
)


def upgrade() -> None:
    bind = op.get_bind()
    for row in bind.execute(SELECT).all():
        details = dict(row.details)
        steps = details.pop("changes" if row.kind == DRAFT else "plan_changes")
        plan: dict[str, object] = {}
        kept = []
        for step in steps:
            if step["name"] == "plan_now":  # a simulation is never part of a request
                plan = {k: v for k, v in step.get("arguments", {}).items() if k != "dry_run"}
            else:
                kept.append({"name": step["name"], "arguments": step["arguments"], "ids": []})
        text = json.dumps(steps)
        bind.execute(
            UPDATE,
            {
                "id": row.id,
                "obsolete": row.status == "pending" and ('"$ref"' in text or '"is_ref"' in text),
                "details": json.dumps({**details, "plan_changes": kept, "plan": plan}),
            },
        )


def downgrade() -> None:
    bind = op.get_bind()
    for row in bind.execute(SELECT).all():
        details = dict(row.details)
        steps = [
            {"name": step["name"], "arguments": step["arguments"]}
            for step in details.pop("plan_changes")
        ]
        if plan := details.pop("plan"):
            steps.append({"name": "plan_now", "arguments": plan})
        details["changes" if row.kind == DRAFT else "plan_changes"] = steps
        bind.execute(
            UPDATE,
            {"id": row.id, "obsolete": row.status == "pending", "details": json.dumps(details)},
        )
