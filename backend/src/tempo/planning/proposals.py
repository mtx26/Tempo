"""Decisions on proposals (ARCHITECTURE.md §9): changes to protected commitments applied only
after the user's natural-language approval, re-validated against their input revision."""

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.orm import Session

from tempo.ai.apply import apply_result, result_from_json
from tempo.const import CONVERSATION_DRAFT_KIND
from tempo.db.models import ActivityRow, NotificationRow, PlanItemRow, ProposalRow
from tempo.db.store import audit, notify, proposal_revision, request_replan
from tempo.domain.ops import DomainError
from tempo.sync.coach_import import apply_weekly_plan
from tempo.sync.coach_plan import PlanSession, WeeklyPlan


def proposal_out(row: ProposalRow) -> dict[str, Any]:
    """The request as read by a client: its content with its expiry (not its owner or thread)."""
    expiry = row.expires_at
    shown = {} if expiry is None else {"expires_at": expiry.astimezone(UTC).isoformat()}
    return {
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        "details": {**row.details, **shown},
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    }


def _apply_unlock(session: Session, row: ProposalRow) -> None:
    """The session is no longer protected: the next re-plan may move it, never delete it."""
    block = session.get(PlanItemRow, uuid.UUID(row.details["block_id"]))
    if block is not None and block.locked:
        block.locked = False


def _apply_unlock_activity(session: Session, row: ProposalRow) -> None:
    activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
    if activity is not None and activity.locked:
        activity.locked = False  # flexible again: the next re-plan moves it around the class


def _apply_training_import(session: Session, row: ProposalRow) -> None:
    """Approved AI-interpreted e-mail content: insert it (still validated, idempotent)."""
    details = row.details
    tz = ZoneInfo(details["timezone"])
    applied = apply_result(
        session,
        result_from_json(details["result"]),
        tz=tz,
        today=datetime.now(UTC).astimezone(tz).date(),  # re-validated at approval time
        source="email_llm",
        source_ref=details["source_ref"],
    )
    if applied.rejected:
        notify(
            session,
            "training_rejected",
            "Import refusé en partie",
            " ; ".join(applied.rejected),
            f"approval_rejected:{row.id}",
        )


COACH_FIELDS = frozenset(
    {
        "title",
        "notes",
        "duration_minutes",
        "earliest_start_at",
        "latest_end_at",
        "preferred_day",
        "status",
    }
)


def _apply_coach_change(session: Session, row: ProposalRow) -> None:
    """Approved coach change on a protected session: take the coach's version (validated keys
    only); the session then follows the coach again (``user_modified`` cleared)."""
    activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
    if activity is None or activity.status == "done":
        return
    for key, value in row.details["values"].items():
        if key not in COACH_FIELDS:
            continue
        if key == "preferred_day" and value is not None:
            value = date.fromisoformat(value)
        elif key in ("earliest_start_at", "latest_end_at") and value is not None:
            value = datetime.fromisoformat(value)
        setattr(activity, key, value)
    activity.user_modified = False
    activity.locked = False


def _apply_move_activity(session: Session, row: ProposalRow) -> None:
    """Approved move: the activity takes the proposed slot (not locked: C15); without an
    alternative, it leaves the day."""
    activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
    if activity is None or activity.status != "active":
        return
    to = row.details.get("to_start")
    activity.place(None if to is None else datetime.fromisoformat(to))


def _apply_move_block(session: Session, row: ProposalRow) -> None:
    """Approved move: the session left the plan when its move was proposed (a pinned session,
    ``block:<id>`` of a plain task); it comes back at the proposed slot with its identifier.
    Without an alternative it stays out, its effort planned again."""
    if row.details.get("to_start") is None:
        return
    session.add(
        PlanItemRow(
            id=uuid.UUID(row.details["ref"].removeprefix("block:")),
            kind="study",
            task_id=uuid.UUID(row.details["task_id"]),
            start_at=datetime.fromisoformat(row.details["to_start"]),
            end_at=datetime.fromisoformat(row.details["to_end"]),
            state="planned",
        )
    )


def _apply_coach_plan(session: Session, row: ProposalRow) -> None:
    """A coach plan whose week the document left unclear, dated by the user's answer."""
    if "week_start" not in row.details:
        raise DomainError("semaine du plan inconnue : donnez un jour de cette semaine (week_start)")
    tz = ZoneInfo(row.details["timezone"])
    plan = WeeklyPlan(
        date.fromisoformat(row.details["week_start"]),
        [PlanSession(**item) for item in row.details["sessions"]],
    )
    today = (row.decided_at or datetime.now(UTC)).astimezone(tz).date()
    apply_weekly_plan(session, plan, tz=tz, today=today, origin=row.details["origin"])


PROPOSAL_HANDLERS: dict[str, Callable[[Session, ProposalRow], None]] = {
    "unlock_block": _apply_unlock,
    "unlock_activity": _apply_unlock_activity,
    "training_import": _apply_training_import,
    "coach_plan_change": _apply_coach_change,
    "coach_plan": _apply_coach_plan,
    "move_activity": _apply_move_activity,
    "move_block": _apply_move_block,
}
"""What approving a proposal does, per kind."""


def decide(
    session: Session,
    proposal_id: uuid.UUID,
    approve: bool,
    *,
    actor: str,
    now: datetime,
    user_id: str | None = None,
    conversation_id: str | None = None,
    apply_plan_changes: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Approve or reject a pending proposal. Approval re-checks the input revision: changed
    inputs make the proposal ``obsolete`` and nothing is applied (a re-plan is requested)."""
    row = session.get(ProposalRow, proposal_id, with_for_update=True)
    if row is None:
        raise DomainError("proposition introuvable")
    draft = row.kind == CONVERSATION_DRAFT_KIND
    compound = row.kind == "plan_changes"
    conversational = draft or compound
    if conversational:
        if (
            user_id is None
            or user_id != row.user_id
            or (row.conversation_id is not None and row.conversation_id != conversation_id)
        ):
            raise DomainError("proposition introuvable")
        if compound and apply_plan_changes is None:
            raise DomainError("proposition introuvable")
    if row.status != "pending":
        raise DomainError(f"proposition déjà {row.status}")
    expired = row.expires_at is not None and now >= row.expires_at
    if expired or (
        approve
        and row.input_revision is not None
        and proposal_revision(session, row.kind, row.details) != row.input_revision
    ):
        row.status, row.decided_at = "obsolete", now
        if not conversational:
            request_replan(session, now)
        audit(session, actor, "proposal_obsolete", "proposal", str(row.id), kind=row.kind)
        return proposal_out(row)
    if approve and draft:
        raise DomainError("ce brouillon attend une précision avant de pouvoir être confirmé")
    row.status, row.decided_at = ("approved" if approve else "rejected"), now
    session.execute(  # the question that waited for this decision is answered
        update(NotificationRow)
        .where(
            NotificationRow.dedupe_key == f"proposal:{row.id}",
            NotificationRow.resolved_at.is_(None),
        )
        .values(resolved_at=now)
    )
    if not approve and row.kind in ("move_activity", "move_block"):
        # Declined same-day move: the planner reads this refusal and does not place the item
        # again on the user's local day (from tomorrow onward).
        if row.kind == "move_activity":
            activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
            if activity is not None:
                activity.place(None)
        request_replan(session, now)
    if approve:
        if compound and apply_plan_changes is not None:
            apply_plan_changes(row.details)
        else:
            handler = PROPOSAL_HANDLERS.get(row.kind)
            if handler is not None:
                handler(session, row)
            request_replan(session, now)
    audit(session, actor, "proposal_" + row.status, "proposal", str(row.id), kind=row.kind)
    return proposal_out(row)
