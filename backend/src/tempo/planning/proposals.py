"""Decisions on proposals (ARCHITECTURE.md §9): changes to protected commitments applied only
after the user's natural-language approval, re-validated against their input revision."""

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import update
from sqlalchemy.orm import Session

from tempo.ai.apply import apply_result, result_from_json
from tempo.const import CONVERSATION_DRAFT_KIND
from tempo.db.models import ActivityRow, NotificationRow, ProposalRow
from tempo.db.store import audit, notify, proposal_revision, request_replan
from tempo.domain.ops import DomainError, daylight, set_conditions, suggested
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


def _apply_training_import(session: Session, row: ProposalRow, tz: ZoneInfo) -> None:
    """Approved AI-interpreted e-mail content: insert it (still validated, idempotent)."""
    details = row.details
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


def _apply_coach_change(session: Session, row: ProposalRow, tz: ZoneInfo) -> None:
    """Approved change of a source on a protected element: take the source's version (its
    columns, its suggested day and time as the coach's conditions); the element then follows
    its source again (``user_modified`` cleared, unlocked)."""
    activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
    if activity is None or activity.status == "done":
        return
    values = row.details["values"]
    for key, value in values.items():
        if key not in ActivityRow.__table__.columns:
            continue  # its suggested day and time, or a field of an older version
        if key in ("earliest_start_at", "latest_end_at") and value is not None:
            value = datetime.fromisoformat(value)
        setattr(activity, key, value)
    day, at = values.get("preferred_day"), values.get("preferred_time")
    when = suggested(
        None if day is None else date.fromisoformat(day),
        None if at is None else time.fromisoformat(at),
        activity.duration_minutes,
    )
    set_conditions(session, activity.id, "coach", True, when)
    activity.user_modified = False
    for item in activity.sessions:
        item.locked = False
    daylight(session, activity, tz)


def _apply_coach_plan(session: Session, row: ProposalRow, tz: ZoneInfo) -> None:
    """A coach plan whose week the document left unclear, dated by the user's answer."""
    if "week_start" not in row.details:
        raise DomainError("semaine du plan inconnue : donnez un jour de cette semaine (week_start)")
    plan = WeeklyPlan(
        date.fromisoformat(row.details["week_start"]),
        [PlanSession(**item) for item in row.details["sessions"]],
    )
    today = (row.decided_at or datetime.now(UTC)).astimezone(tz).date()
    apply_weekly_plan(session, plan, tz=tz, today=today, origin=row.details["origin"])


PROPOSAL_HANDLERS: dict[str, Callable[[Session, ProposalRow, ZoneInfo], None]] = {
    "training_import": _apply_training_import,
    "coach_plan_change": _apply_coach_change,
    "coach_plan": _apply_coach_plan,
}
"""What approving a proposal does, per kind."""


def decide(
    session: Session,
    proposal_id: uuid.UUID,
    approve: bool,
    *,
    actor: str,
    now: datetime,
    tz: ZoneInfo,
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
    if approve:
        if compound and apply_plan_changes is not None:
            apply_plan_changes(row.details)
        else:
            handler = PROPOSAL_HANDLERS.get(row.kind)
            if handler is not None:
                handler(session, row, tz)
            request_replan(session, now)
    audit(session, actor, "proposal_" + row.status, "proposal", str(row.id), kind=row.kind)
    return proposal_out(row)
