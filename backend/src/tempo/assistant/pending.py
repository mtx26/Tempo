"""Conversational requests: clarification of a scoped, uncommitted proposal, and the user's
decision on a waiting request (ARCHITECTURE.md §4, §9).

The model estimates from the user's words whether they agree (``decide_proposal``, a control
tool of the conversation, outside the operation catalogue); only a request that was waiting
before the user's message can be decided, never one prepared during the turn."""

import uuid
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import Field, ValidationError
from sqlalchemy import select

from tempo.assistant.catalog import (
    CATALOG,
    OpContext,
    OpError,
    PreviewChange,
    Strict,
    kept_activities,
    replay_plan_changes,
    resolve_references,
    validation_detail,
)
from tempo.const import (
    CONVERSATION_DRAFT_KIND,
    CONVERSATION_DRAFT_VALIDITY,
    MAX_PLAN_CHANGES,
)
from tempo.db.models import ProposalRow
from tempo.db.store import propose
from tempo.domain.ops import DomainError
from tempo.planning.proposals import decide
from tempo.planning.service import lock_replan

ClarificationStatus = Literal["clarification", "missing_information"]
Decided = Literal["completed", "rejected", "obsolete", "interrupted"]
"""Outcome of the user's decision, as the conversation reports it."""


class PreparedChanges(Strict):
    changes: list[PreviewChange] = Field(default_factory=list, max_length=MAX_PLAN_CHANGES)
    keep_activities: list[str] = Field(default_factory=list, max_length=20)


class ClarifyIn(PreparedChanges):
    question: str = Field(min_length=1, max_length=500)
    reason: ClarificationStatus = "clarification"


class ChangeEdit(Strict):
    step: int = Field(ge=1, description="One-based position of an existing prepared step.")
    arguments: dict[str, Any] = Field(default_factory=dict, description="Only fields to replace.")
    remove: bool = False


class ResumeIn(PreparedChanges):
    draft_id: uuid.UUID = Field(description="Exact id of the draft or pending preview to revise.")
    edits: list[ChangeEdit] = Field(default_factory=list, max_length=MAX_PLAN_CHANGES)
    release_activities: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Previously kept activity ids the user explicitly no longer needs to keep.",
    )
    question: str | None = Field(default=None, min_length=1, max_length=500)
    reason: ClarificationStatus = "clarification"


class DecideIn(Strict):
    proposal_id: uuid.UUID = Field(
        description="Exact id of one request listed as waiting for the user's decision."
    )
    approve: bool = Field(description="True: the user agrees; False: the user refuses.")
    week_start: date | None = Field(
        default=None,
        description="Coach plan whose week the document left unclear: a day of that week as "
        "the user gives it (its Monday is used)",
    )


CONTROL_TOOLS: dict[str, tuple[type[Strict], str]] = {
    "decide_proposal": (
        DecideIn,
        "Record the user's own decision on ONE request listed as waiting for a decision, only "
        "when the user's LAST message clearly agrees or refuses it. Never on your own initiative, "
        "never on a request prepared in this turn; if the message is ambiguous or several "
        "requests may be meant, ask which one instead. A draft can only be refused. Applied "
        "at once: call it before preparing other changes; a new request in the same message "
        "is then handled as usual.",
    ),
    "clarify_request": (
        ClarifyIn,
        "Pause a new request for a clarification or because a required fact is missing. "
        "Include all known constraints and any complete operations not already called this turn. "
        "No changes will be applied.",
    ),
    "resume_request": (
        ResumeIn,
        "Continue one pending draft or revise a pending preview from this thread. Supply only "
        "additional "
        "operations, explicit edits to existing steps, and additional activities to keep. "
        "Set question only if another answer is needed. Otherwise request a single preview.",
    ),
}


def active_requests(ctx: OpContext) -> list[ProposalRow]:
    if ctx.user_id is None:
        return []
    return list(
        ctx.session.scalars(
            select(ProposalRow)
            .where(
                ProposalRow.kind.in_((CONVERSATION_DRAFT_KIND, "plan_changes")),
                ProposalRow.status == "pending",
                ProposalRow.expires_at > ctx.now,
                ProposalRow.user_id == ctx.user_id,
                ProposalRow.conversation_id == ctx.conversation_id,
            )
            .order_by(ProposalRow.created_at.desc())
        )
    )


def request_changes(row: ProposalRow) -> list[dict[str, Any]]:
    key = "changes" if row.kind == CONVERSATION_DRAFT_KIND else "plan_changes"
    changes: list[dict[str, Any]] = row.details[key]
    return changes


def draft_inputs(
    ctx: OpContext,
    body: PreparedChanges,
    candidates: list[PreviewChange],
    draft: ProposalRow | None,
) -> PreparedChanges:
    previous = (
        PreparedChanges()
        if draft is None
        else PreparedChanges.model_validate(
            {
                "changes": request_changes(draft),
                "keep_activities": draft.details["keep_activities"],
            }
        )
    )
    edits: dict[int, ChangeEdit] = {}
    released: set[str] = set()
    if isinstance(body, ResumeIn):
        for change_edit in body.edits:
            if change_edit.step > len(previous.changes) or change_edit.step in edits:
                raise OpError(f"étape de brouillon introuvable ou répétée : {change_edit.step}")
            edits[change_edit.step] = change_edit
        released.update(body.release_activities)
        if released.difference(previous.keep_activities):
            raise OpError("activité à retirer des contraintes introuvable")
    changes = candidates.copy()
    for index, change in enumerate(previous.changes, start=1):
        edit = edits.get(index)
        if edit is None:
            changes.append(change)
        elif not edit.remove:
            changes.append(
                change.model_copy(
                    update={
                        "arguments": {**change.arguments, **edit.arguments},
                    }
                )
            )
    for extra in body.changes:
        if not any(
            change.name == extra.name
            and change.arguments == extra.arguments
            and (extra.ref is None or extra.ref == change.ref)
            for change in changes
        ):
            changes.append(extra)
    refs: dict[str, Any] = {}
    for change in changes:
        # Check the catalogue schema now. Dependent values get their final validation at replay.
        arguments = resolve_references(change.arguments, refs)
        CATALOG[change.name].model.model_validate(arguments)
        if change.ref is not None:
            if change.ref in refs:
                raise OpError(f"référence d'opération répétée : {change.ref}")
            if change.name == "upsert_place":
                refs[change.ref] = {"place_id": arguments["place_id"]}
            else:
                refs[change.ref] = {
                    entity: {"id": str(uuid.UUID(int=0))}
                    for entity in ("activity", "task", "reminder", "first")
                }
    retained = [activity for activity in previous.keep_activities if activity not in released]
    ids = list(dict.fromkeys([*retained, *body.keep_activities]))
    kept = kept_activities(ctx, ids)
    if draft is not None and kept[: len(retained)] != [
        activity for activity in draft.details["kept_activities"] if activity["id"] not in released
    ]:
        raise OpError("une activité à conserver a changé depuis la clarification")
    return PreparedChanges(changes=changes, keep_activities=ids)


def save_draft(
    ctx: OpContext,
    draft: ProposalRow | None,
    body: PreparedChanges,
    question: str,
    message: str,
    reason: str,
) -> uuid.UUID:
    if ctx.user_id is None:
        raise OpError("un brouillon nécessite un utilisateur et un fil de conversation")
    details = {
        "changes": [
            change.model_dump(mode="json", exclude_defaults=True) for change in body.changes
        ],
        "keep_activities": body.keep_activities,
        "kept_activities": kept_activities(ctx, body.keep_activities),
        "question": question,
        "reason": reason,
        "messages": [*(draft.details["messages"] if draft is not None else []), message],
    }
    expires_at = ctx.now + CONVERSATION_DRAFT_VALIDITY
    if draft is not None:  # a draft of this owner and thread (active_requests)
        draft.details = details
        draft.expires_at = expires_at
        return draft.id
    draft_id = propose(
        ctx.session,
        CONVERSATION_DRAFT_KIND,
        "Demande en attente de précision",
        details,
        f"{CONVERSATION_DRAFT_KIND}:{uuid.uuid4()}",
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        expires_at=expires_at,
    )
    if draft_id is None:
        raise OpError("le brouillon n'a pas pu être enregistré")
    return draft_id


def waiting_proposals(ctx: OpContext) -> list[ProposalRow]:
    """Proposals of the planner and the sources (no owner) waiting for the user's decision,
    oldest first; with the requests of the thread (``active_requests``), what the user may
    decide."""
    return list(
        ctx.session.scalars(
            select(ProposalRow)
            .where(ProposalRow.status == "pending", ProposalRow.user_id.is_(None))
            .order_by(ProposalRow.created_at)
        )
    )


def decide_request(ctx: OpContext, row: ProposalRow, body: DecideIn) -> tuple[Decided, str]:
    """Apply the user's decision with ``proposals.decide`` under the planner lock (§9): owner,
    thread, expiry and revision checked again, a compound change replayed, everything or
    nothing. Returns the outcome (``completed``, ``rejected``, ``obsolete`` or
    ``interrupted``) and its fact, in Tempo's words."""
    lock_replan(ctx.session)
    try:
        with ctx.session.begin_nested():
            if body.week_start is not None:
                if row.kind != "coach_plan":
                    raise OpError("week_start ne concerne qu'un plan d'entraînement en attente")
                monday = body.week_start - timedelta(days=body.week_start.weekday())
                row.details = {**row.details, "week_start": monday.isoformat()}
            state = decide(
                ctx.session,
                row.id,
                body.approve,
                actor=ctx.actor,
                now=ctx.now,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                apply_plan_changes=(
                    (lambda details: replay_plan_changes(ctx, details))
                    if row.kind == "plan_changes"
                    else None
                ),
            )["status"]
    except (OpError, ValidationError) as exc:
        return "interrupted", f"Impossible : {validation_detail(exc)}. Aucune modification."
    except DomainError as exc:
        return "interrupted", f"Impossible : {exc}. Aucune modification."
    preview = row.kind == "plan_changes"
    if state == "obsolete":
        again = " Demandez un nouvel aperçu." if preview else ""
        return "obsolete", f"Cette demande n'est plus valable ; aucune modification.{again}"
    if state == "rejected" and row.kind == CONVERSATION_DRAFT_KIND:
        return "rejected", "Demande abandonnée."
    subject = "les changements de l'aperçu" if preview else f"« {row.title.rstrip(' .?!')} »"
    if state == "approved":
        return "completed", f"Confirmé : {subject}."
    return "rejected", f"Refusé : {subject}."
