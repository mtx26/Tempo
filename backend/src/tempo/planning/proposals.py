"""Decisions on proposals (ARCHITECTURE.md §9): changes to protected commitments applied only
after the user's natural-language approval, re-validated against their input revision."""

import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from tempo.const import CLAUDE, CONVERSATION_DRAFT_KIND
from tempo.db.models import ActivityRow, ProposalRow
from tempo.db.store import audit, proposal_revision, request_replan
from tempo.domain.ops import REPORTED, DomainError, set_conditions, upsert_from_source
from tempo.planning.history import recording


def proposal_out(row: ProposalRow) -> dict[str, Any]:
    """The request as read by a client: its content with its expiry (not its owner or thread);
    one of Claude's says so (``requested_by``), since it is confirmed with Claude."""
    expiry = row.expires_at
    shown = {} if expiry is None else {"expires_at": expiry.astimezone(UTC).isoformat()}
    origin = {"requested_by": CLAUDE} if row.user_id == CLAUDE else {}
    return {
        **origin,
        "id": str(row.id),
        "kind": row.kind,
        "title": row.title,
        # The plan a preview publishes once agreed is not shown: its changes are.
        "details": {key: v for key, v in row.details.items() if key != "publication"} | shown,
        "status": row.status,
        "created_at": row.created_at.isoformat(),
    }


def _apply_coach_change(session: Session, row: ProposalRow, tz: ZoneInfo) -> None:
    """Approved change of a source on a protected element: its protection lifted (no longer
    edited by the user, its time given removed, a cancelled one back), the source's version is
    written like any other (``upsert_from_source``): its columns, its suggested day and time,
    its order.
    One done, partly done or missed keeps that outcome: nothing written."""
    activity = session.get(ActivityRow, uuid.UUID(row.details["activity_id"]))
    if activity is None or activity.status in REPORTED:
        return
    version = row.details["values"]
    values: dict[str, Any] = {
        key: datetime.fromisoformat(value)
        if key in ("earliest_start_at", "latest_end_at") and value is not None
        else value
        for key, value in version.items()
        if key in ActivityRow.__table__.columns  # not its day, time and order
    }
    activity.user_modified = False
    set_conditions(session, activity.id, "time", True, [])
    activity.status = values.get("status", "active")
    day, at = version.get("preferred_day"), version.get("preferred_time")
    upsert_from_source(  # no longer protected: written, never proposed (origin, who unused)
        session,
        activity.source,
        str(activity.source_ref),
        values,
        origin=str(row.id),
        who="",
        day=None if day is None else date.fromisoformat(day),
        at=None if at is None else time.fromisoformat(at),
        after=[uuid.UUID(before) for before in version.get("after", [])],
    )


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
    out_of_date: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Approve or reject a pending proposal. Approval re-checks the input revision: changed
    inputs, or a request ``out_of_date`` by now (a preview whose plan has begun), make the
    proposal ``obsolete`` and nothing is applied (a re-plan is requested)."""
    # Locked and read again: a decision taken meanwhile by another session is seen.
    row = session.get(ProposalRow, proposal_id, with_for_update=True, populate_existing=True)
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
        decided = {"approved": "acceptée", "rejected": "refusée", "obsolete": "obsolète"}
        raise DomainError(f"proposition déjà {decided[row.status]}")
    expired = row.expires_at is not None and now >= row.expires_at
    if expired or (
        approve
        and (
            (
                row.input_revision is not None
                and proposal_revision(session, row.kind, row.details) != row.input_revision
            )
            or (out_of_date is not None and out_of_date(row.details))
        )
    ):
        row.status, row.decided_at = "obsolete", now
        if not conversational:
            request_replan(session, now, "proposal")
        audit(session, actor, "proposal_obsolete", "proposal", str(row.id), kind=row.kind)
        return proposal_out(row)
    if approve and draft:
        raise DomainError("ce brouillon attend une précision avant de pouvoir être confirmé")
    row.status, row.decided_at = ("approved" if approve else "rejected"), now
    change_id = None
    if approve:
        if compound and apply_plan_changes is not None:
            apply_plan_changes(row.details)
        else:  # a source's change on a protected element (coach_plan_change)
            change_id = uuid.uuid4()
            with recording(session, change_id):
                _apply_coach_change(session, row, tz)
            request_replan(session, now, "proposal")
    entry = audit(
        session,
        actor,
        "proposal_" + row.status,
        "proposal",
        str(row.id),
        change_id=change_id,
        kind=row.kind,
    )
    if change_id is not None:
        entry.words = f"Accepté : « {row.title.rstrip(' .?!')} »."
    return proposal_out(row)
