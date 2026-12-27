"""The requests of a conversation turn, whatever drives it (ARCHITECTURE.md §2, §4, §9).

A turn runs the changes the model asks for, for real, inside one savepoint: the model reads their
real results, and later steps use the identifiers earlier ones created. At the end of the turn,
every change is previewed with the re-plan it needs (none is applied directly: ARCHITECTURE.md
§2; none for a reminder, ``_replan``), rolled back and saved as a request (``plan_changes``)
with the identifiers its steps created and the plan computed, so that the user's own decision
replays the same changes and publishes that plan as it is, never computed again (user's
decision of 19/12, issue #2). A clarification rolls the
changes back and keeps them in a draft (``conversation_draft``) until the user answers. One
request waits in a thread: a new one joins it, after its steps, and is decided with it; a draft
keeps its question, a preview that the new one cannot join stays as it was.

The user's decision on a waiting request is recorded by the model (``decide_proposal``): only a
request that waited before the user's message can be decided, never one prepared in the turn,
and first, before the model reads anything (user's decision of 21/12, #44): a text it reads
then, an agenda title or a coach's e-mail, never decides for the user.
Nothing here depends on a model provider.

A turn runs in one process (``act``, ``finish``, ``abort`` on a ``Turn``), or call by call for a
client that keeps the turn itself (``start_turn``, ``turn_call``, ``end_turn``,
``interrupt_turn``): each call rebuilds the turn from its state (``TurnState``), runs again what
changes it, answers and undoes everything; only the call that ends the turn is kept (decision of
08/12, Lia out of Tempo)."""

import json
import logging
import uuid
from collections.abc import Collection, Iterator, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, SessionTransaction

from tempo.assistant.catalog import (
    CATALOG,
    OpContext,
    OpError,
    PlanIn,
    Strict,
    kept_activities,
    parse_id,
    plan_now,
    publish_plan,
    run_operation,
    tool_definitions,
    validation_detail,
)
from tempo.const import (
    CONVERSATION_DRAFT_KIND,
    CONVERSATION_DRAFT_VALIDITY,
    PLAN_PROPOSAL_VALIDITY,
    WORK_CATEGORIES,
)
from tempo.db.models import ActivityRow, PlaceRow, PlanItemRow, ProposalRow
from tempo.db.store import (
    audit,
    get_setting,
    hold_replan_request,
    proposal_revision,
    propose,
    real_time_since,
    replan_state,
    request_replan,
)
from tempo.domain.ops import DomainError
from tempo.planning.engine import under_way
from tempo.planning.history import recorded
from tempo.planning.proposals import decide as decide_proposal
from tempo.planning.service import lock_replan
from tempo.planning.views import changes_by_day, deadline_words, schedule_items, span_words
from tempo.timeutil import end_of_day
from tempo.transport.itinerary import Criteria, describe_travel

logger = logging.getLogger(__name__)

ClarificationStatus = Literal["clarification", "missing_information"]
Decided = Literal["completed", "rejected", "obsolete", "interrupted"]
"""Outcome of the user's decision, as the conversation reports it."""


class Change(Strict):
    name: str = Field(description="A catalogue operation that changes something.")
    arguments: dict[str, Any] = Field(
        description="Exact catalogue arguments; identifiers from lookup tools or from results "
        "of this turn."
    )


class PreparedChanges(Strict):
    changes: list[Change] = Field(default_factory=list)
    keep_activities: list[str] = Field(default_factory=list)


class ClarifyIn(PreparedChanges):
    question: str = Field(min_length=1)
    reason: ClarificationStatus = "clarification"
    preview_now: bool = Field(
        default=False,
        description="True when the changes listed are complete and do not depend on the "
        "answer: they are previewed at once and the question is asked beside the preview "
        "(another part of the request waits for it). False: everything waits for the answer.",
    )


class ChangeEdit(Strict):
    step: int = Field(ge=1, description="One-based position of an existing prepared step.")
    arguments: dict[str, Any] = Field(default_factory=dict, description="Only fields to replace.")
    remove: bool = False


class ResumeIn(PreparedChanges):
    draft_id: uuid.UUID = Field(description="Exact id of the draft or pending preview to revise.")
    edits: list[ChangeEdit] = Field(default_factory=list)
    release_activities: list[str] = Field(
        default_factory=list,
        description="Previously kept activity ids the user explicitly no longer needs to keep.",
    )
    question: str | None = Field(default=None, min_length=1)
    reason: ClarificationStatus = "clarification"


class DecideIn(Strict):
    proposal_id: uuid.UUID = Field(
        description="Exact id of one request listed as waiting for the user's decision."
    )
    approve: bool = Field(description="True: the user agrees; False: the user refuses.")


class ProposeIn(Strict):
    changes: list[Change] = Field(default_factory=list)
    plan: PlanIn | None = Field(
        default=None,
        description="A re-plan the user asks for (local, or global ONLY when the user asks to "
        "reorganise everything), previewed like the changes; dry_run is not a request.",
    )


CONTROL_TOOLS: dict[str, tuple[type[Strict], str]] = {
    "decide_proposal": (
        DecideIn,
        "Record the user's own decision on ONE request listed as waiting for a decision, only "
        "when the user's LAST message clearly agrees or refuses it. Never on your own initiative, "
        "never on a request prepared in this turn; if the message is ambiguous or several "
        "requests may be meant, ask which one instead. A draft can only be refused. Call it "
        "first, before reading or preparing anything: afterwards it is refused. Applied at "
        "once; after an agreement, a new request in the same message is then handled as "
        "usual; after a refusal, nothing else is prepared.",
    ),
    "clarify_request": (
        ClarifyIn,
        "Pause a new request for a clarification or because a required fact is missing. "
        "Include all known constraints and any complete operations not already called this turn. "
        "No changes will be applied. When only one part of the request needs the answer, set "
        "preview_now: the complete changes are previewed at once, never held by the question.",
    ),
    "resume_request": (
        ResumeIn,
        "Continue the draft or revise the preview waiting in this thread. Supply only "
        "additional "
        "operations, explicit edits to existing steps, and additional activities to keep. "
        "Set question only if another answer is needed. Otherwise request a single preview.",
    ),
}
"""Tools of the conversation outside the catalogue: the model's handle on requests."""


def model_tools() -> list[dict[str, Any]]:
    """The tools the conversation's model receives, in this order: the catalogue's
    (``tool_definitions``), then the controls of the turn."""
    return [
        *tool_definitions(),
        *(
            {"name": name, "description": text, "input_schema": model.model_json_schema()}
            for name, (model, text) in CONTROL_TOOLS.items()
        ),
    ]


@dataclass(slots=True)
class Reply:
    text: str
    operations: list[dict[str, Any]] = field(default_factory=list)
    """Operations run, in order: name, ok, error."""
    proposal_id: str | None = None
    status: Literal[
        "informative",
        "completed",
        "clarification",
        "missing_information",
        "pending_confirmation",
        "interrupted",
        "rejected",
        "obsolete",
    ] = "informative"
    draft_id: str | None = None
    display: list[dict[str, Any]] = field(default_factory=list)
    """What a client with a screen shows beside the text (Lia's card): the preview of the plan."""
    asks: bool = False
    """A preview that a change made by hand must show (``_asks``)."""
    problems: list[str] = field(default_factory=list)
    """The new problems of the plan previewed."""


class TurnInterruptedError(Exception):
    """The turn cannot go on (its reason is told, nothing it prepared is applied)."""


@dataclass(slots=True)
class Turn:
    """One message of the user being handled."""

    ctx: OpContext
    message: str
    request: ProposalRow | None
    """The request waiting in the thread before the message (draft or preview): a new request
    of the turn joins it (``_join``)."""
    decidable: dict[str, ProposalRow]
    """What the user may decide: this request and the proposals of the sources."""
    steps: list[dict[str, Any]] = field(default_factory=list)
    """Changes run in the turn, in order: name, arguments, the identifiers they created and
    their result (not stored)."""
    plan: PlanIn | None = None
    """The re-plan asked in the turn, with its most demanding options (none: only the one its
    changes need, ``_replan``)."""
    planned: dict[str, Any] | None = None
    """Result of the last re-plan of the turn with these options, while no step follows it."""
    working: SessionTransaction | None = None
    """Savepoint of the changes, opened at the first one: a decision taken before it stays."""
    start: int = 0
    """Where the changes begin in ``ctx.changed``."""
    operations: list[dict[str, Any]] = field(default_factory=list)
    decided: list[Decided] = field(default_factory=list)
    deferred: bool = False
    """A call simulated for a client that keeps the turn (``turn_call``): a re-plan to publish is
    left for the end of the turn, computed once by the call that ends it (user's decision of
    08/12: one computation); a decision publishes the plan of its preview, nothing being
    computed (#70)."""
    quiet: bool = False
    """The calls of the turn run again (``_rebuild``): not logged twice."""
    revision: str | None = None
    """The revision of the plan's inputs (``store.proposal_revision``) when the turn's changes
    begin (``_prepare``), after its decisions: that of its preview. Read once they are undone,
    it could hold a re-plan asked while the preview was computed (by the departure check, which
    waits for the row the steps hold), that the agreement would then acknowledge (#2)."""
    answer: int | None = 1
    """The model's answer the call belongs to (``lia/answer``): after the first, it may have
    read another server, so a decision is refused (``decide``), as when it is unknown (None:
    the client did not say)."""
    waiting: str | None = None
    """The re-plan request waiting then (its revision, read with ``revision``): the plan of the
    preview answers it, the agreement does not ask it again (``store.real_time_since``)."""

    def __post_init__(self) -> None:
        self.ctx.change_id = uuid.uuid4()  # what it prepares is one change, not yet made


def open_turn(ctx: OpContext, message: str) -> Turn:
    request = next(iter(active_requests(ctx)), None)
    thread = {} if request is None else {str(request.id): request}
    waiting = {str(row.id): row for row in waiting_proposals(ctx)}
    return Turn(ctx, message, request, {**thread, **waiting})


def active_requests(ctx: OpContext) -> list[ProposalRow]:
    """Drafts and previews of the user's thread not expired, newest first: the first is the
    thread's request (``open_turn``)."""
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


def waiting_proposals(ctx: OpContext) -> list[ProposalRow]:
    """Proposals of the sources (no owner) waiting for the user's decision, oldest first; with
    the request of the thread (``active_requests``), what the user may decide."""
    return list(
        ctx.session.scalars(
            select(ProposalRow)
            .where(ProposalRow.status == "pending", ProposalRow.user_id.is_(None))
            .order_by(ProposalRow.created_at)
        )
    )


def stage(
    turn: Turn, name: str, arguments: dict[str, Any], ids: Sequence[str] = ()
) -> dict[str, Any]:
    """Run an operation the model asked for and give back its outcome. A change runs for real in
    the turn's savepoint and becomes a step; a failure records nothing and the model reads the
    error. A failed change corrected later in the turn (the same operation succeeds) is not told;
    otherwise the batch is not applied. The same change twice interrupts the turn. After a
    refusal, nothing that changes or computes runs (``refused``). An operation that is not one
    of the model's tools (``Operation.tool``) is unknown to it."""
    op = CATALOG.get(name)
    if op is not None and not op.tool:
        outcome = {"ok": False, "error": f"opération inconnue : {name}"}
        turn.operations.append({"name": name, **outcome})
        if not turn.quiet:  # logged like any operation unknown to the model (``_run``)
            logger.info("assistant tool=unknown fields=[] ok=False")
        return outcome
    if op is not None and op.mutates:
        try:
            refused(turn, name)
        except OpError as exc:
            return {"ok": False, "error": str(exc)}
    if any(step["name"] == name and step["arguments"] == arguments for step in turn.steps):
        raise TurnInterruptedError("opération répétée pendant la préparation")
    outcome = _run(turn, name, arguments, list(ids))
    for earlier in turn.operations if outcome["ok"] else ():
        if earlier["name"] == name and not earlier["ok"]:
            earlier.pop("summary", None)
    turn.operations.append(_operation_fact(name, outcome, turn.ctx))
    return outcome


def refused(turn: Turn, name: str) -> None:
    """A refusal ends the turn (the user's instruction « un refus abandonne tout »): nothing
    is prepared, simulated or re-planned after it in the same message. The attempt (``name``)
    is recorded; the reply tells the user once to say the other request again (07/12)."""
    if "rejected" in turn.decided:
        error = (
            "un refus clôt la demande : rien d'autre ne se prépare, ne se simule ni ne se "
            "recalcule dans ce message"
        )
        fact = {"name": name, "ok": False, "error": error}
        if not any(operation.get("summary") == _AFTER_REFUSAL for operation in turn.operations):
            fact["summary"] = _AFTER_REFUSAL
        turn.operations.append(fact)
        raise OpError(error)


_AFTER_REFUSAL = "Rien d'autre n'est préparé après un refus : redites votre autre demande."


def _run(turn: Turn, name: str, arguments: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """One operation in the turn, given back the identifiers ``ids`` first."""
    ctx = turn.ctx
    op = CATALOG.get(name)
    if op is not None and op.mutates:
        _prepare(turn)
    ctx.replay = [uuid.UUID(value) for value in ids]
    created = len(ctx.created)
    outcome: dict[str, Any] = (
        {"ok": True, "result": dict(_DEFERRED)}
        if turn.deferred and _publishes(name, arguments)
        else run_change(ctx, name, arguments)[0]
    )
    ctx.replay = []
    if not turn.quiet:
        logger.info(
            "assistant tool=%s fields=%s ok=%s",
            name if op is not None else "unknown",
            sorted(arguments.keys() & op.model.model_fields.keys()) if op else [],
            outcome["ok"],
        )
    if not outcome["ok"] or op is None or not op.mutates:
        return outcome
    if name == "plan_now":
        options = PlanIn.model_validate(arguments)
        if options.dry_run:
            return outcome
        if turn.plan is None or options != PlanIn():  # never back to less than asked
            turn.plan = options
        turn.planned = outcome["result"] if options == turn.plan and not turn.deferred else None
        return outcome
    identifiers = [str(value) for value in ctx.created[created:]]
    turn.steps.append(
        {"name": name, "arguments": arguments, "ids": identifiers, "result": outcome["result"]}
    )
    turn.planned = None
    return outcome


def _publishes(name: str, arguments: dict[str, Any]) -> bool:
    """A re-plan to publish (``plan_now`` with valid options, not a simulation)."""
    if name != "plan_now":
        return False
    try:
        return not PlanIn.model_validate(arguments).dry_run
    except ValidationError:
        return False


_DEFERRED = {"status": "deferred", "detail": "recalcul effectué à la fin du message"}
"""What a simulated call (``Turn.deferred``) answers for a re-plan to publish: it is computed
once, at the end of the turn."""


def decide(turn: Turn, arguments: dict[str, Any]) -> dict[str, Any]:
    """``decide_proposal``: the user's decision on a request that waited before the message,
    taken first, in the model's first answer (``Turn.answer``) before any other call: what the
    model reads in the turn never decides (#44). Applied at once (a later rollback keeps it)."""
    try:
        body = DecideIn.model_validate(arguments)
        row = turn.decidable.get(str(body.proposal_id))
        if row is None:
            raise OpError("cette demande n'attend pas de décision")
        if turn.answer != 1 or any(op["name"] != "decide_proposal" for op in turn.operations):
            raise OpError(
                "une demande en attente se décide en premier, avant toute lecture ou tout "
                "changement du tour"
            )
    except (OpError, ValidationError) as exc:
        outcome: dict[str, Any] = {"ok": False, "error": validation_detail(exc)}
        told = f"Impossible : {outcome['error'].rstrip('.')}."
    else:
        status, told = decide_request(turn.ctx, row, body)
        turn.revision = None  # the changes that follow start from the decision
        if status in {"completed", "rejected"} and row.kind != CONVERSATION_DRAFT_KIND:
            turn.ctx.changed.append("decide_proposal")
        turn.decided.append(status)
        outcome = (
            {"ok": False, "error": told}
            if status == "interrupted"
            else {"ok": True, "result": told}
        )
    turn.operations.append(
        {
            "name": "decide_proposal",
            "ok": outcome["ok"],
            "error": outcome.get("error"),
            "summary": told,
        }
    )
    return outcome


def finish(turn: Turn, text: str, *, preview: bool = False) -> Reply:
    """The model's answer ends the turn. Its changes, and a re-plan with options, are previewed
    (ARCHITECTURE.md §2: none is applied directly), with the request waiting in the thread when
    there is one: after the steps of a waiting preview, which run again first; in a waiting
    draft, which keeps its question (nothing incomplete is previewed). A failed change not
    corrected in the turn stops the batch. Without them, the answer, told by its facts, keeps a
    re-plan the user asked for. An open question of the plan is never added: the model reads it
    with the message (``prompt``) and judges whether to ask it (user's decision of 19/12, #8).
    With ``preview`` (Claude's requests), a local re-plan alone is previewed as well, joining
    the request waiting in the thread."""
    ctx = turn.ctx
    failed = [
        op for op in turn.operations if not op["ok"] and op["name"] in CATALOG and "summary" in op
    ]
    if turn.steps and failed:
        return abort(turn, f"lot interrompu : {failed[0]['error']}")
    if turn.steps or turn.plan not in (None, PlanIn()) or preview:
        try:
            steps, keep, previous = _join(turn, turn.steps, [])
            if previous is None:
                return _propose(turn, [], [], None)
            if previous.kind == CONVERSATION_DRAFT_KIND:  # previewed once its question answered
                missing = previous.details["reason"] == "missing_information"
                status: ClarificationStatus = "missing_information" if missing else "clarification"
                reply = Reply("", turn.operations, status=status)
                return _suspend(turn, reply, steps, keep, previous, previous.details["question"])
            _rollback(turn)
            turn.steps.clear()
            return _rerun(turn, steps, kept_activities(ctx, keep), keep, previous, numbered=False)
        except (OpError, ValidationError) as exc:
            return abort(turn, validation_detail(exc))
    changed: list[str] = []
    if turn.working is not None:  # nothing but a re-plan the user asked for is kept
        turn.working.commit()
        changed = ctx.changed[turn.start :]
    reply = Reply(text, turn.operations)
    if facts := [operation["summary"] for operation in turn.operations if operation.get("summary")]:
        question = text if not changed and text.endswith("?") else ""
        reply.text = "\n".join(dict.fromkeys([*facts, question])).strip()
    if changed:
        reply.status = "completed"
    elif turn.decided:
        reply.status = turn.decided[-1]
    return reply


def ask(turn: Turn, arguments: dict[str, Any]) -> Reply:
    """``clarify_request``: the changes of the turn and those the model declares wait in a draft
    for the user's answer, with the request waiting in the thread (a waiting draft's question
    is asked with the new one); nothing is applied. With ``preview_now`` and no draft already
    waiting, they are previewed at once instead, the question asked beside the preview (#71).
    Invalid arguments raise, for the model to correct (``OpError``, ``ValidationError``)."""
    body = ClarifyIn.model_validate(arguments)
    steps = _declared(list(turn.steps), body.changes)
    steps, keep, previous = _join(turn, steps, _activity_ids(body.keep_activities))
    question = body.question
    if previous is not None and previous.kind == CONVERSATION_DRAFT_KIND:
        question = " ".join(dict.fromkeys([previous.details["question"], question]))
    # What is complete never waits for the question (#71). A draft already waiting keeps
    # everything: its own changes were said to depend on its answer.
    waits = previous is not None and previous.kind == CONVERSATION_DRAFT_KIND
    if body.preview_now and steps and not waits:
        _rollback(turn)
        turn.steps.clear()
        try:
            shown = _rerun(
                turn, steps, kept_activities(turn.ctx, keep), keep, previous, numbered=False
            )
        except (OpError, ValidationError) as exc:  # nothing prepared is kept: said so
            return abort(turn, validation_detail(exc))
        shown.text += f" Autre point, à préciser : {question}"
        for card in shown.display:
            card["text"] = shown.text
        return shown
    reply = Reply("", turn.operations, status=body.reason)
    try:
        return _suspend(turn, reply, steps, keep, previous, question)
    except OpError as exc:  # the draft cannot be saved (no owner): the turn stops
        return abort(turn, validation_detail(exc))


def resume(turn: Turn, arguments: dict[str, Any]) -> Reply:
    """``resume_request``: the draft or the preview waiting in the thread, with the user's
    additions and corrections. Waiting for another answer, it stays a draft; otherwise its steps
    run again in the turn (``_rerun``) and it is previewed. A request that cannot be resumed, or
    whose steps fail when they run again, raises for the model to correct (``OpError``,
    ``ValidationError``): the changes are undone and the request keeps waiting as it was."""
    ctx = turn.ctx
    body = ResumeIn.model_validate(arguments)
    previous = turn.request
    if previous is None or previous.id != body.draft_id or previous.status != "pending":
        raise OpError("demande introuvable ou expirée dans cette conversation")
    details = previous.details
    edits: dict[int, ChangeEdit] = {}
    for edit in body.edits:
        if edit.step > len(details["plan_changes"]) or edit.step in edits:
            raise OpError(f"étape de brouillon introuvable ou répétée : {edit.step}")
        edits[edit.step] = edit
    released = set(_activity_ids(body.release_activities))
    if released.difference(details["keep_activities"]):
        raise OpError("activité à retirer des contraintes introuvable")
    steps = []
    for index, step in enumerate(details["plan_changes"], start=1):
        edited = edits.get(index, ChangeEdit(step=index))
        if not edited.remove:
            values = {**step["arguments"], **edited.arguments}
            steps.append(_step(step["name"], values, step["ids"]))
    steps = _declared(steps, body.changes)
    retained = [activity for activity in details["keep_activities"] if activity not in released]
    keep = list(dict.fromkeys([*retained, *_activity_ids(body.keep_activities)]))
    kept = kept_activities(ctx, keep)
    if [activity for activity in kept if activity["id"] in retained] != [
        activity for activity in details["kept_activities"] if activity["id"] not in released
    ]:
        raise OpError("une activité à conserver a changé depuis la clarification")
    plan = _asked(details)
    if body.question is None and not steps and plan in (None, PlanIn()):
        raise OpError("aucune modification à prévisualiser")
    asked = turn.plan
    turn.plan, turn.planned = plan, None
    if body.question is not None:
        reply = Reply("", turn.operations, status=body.reason)
        return _suspend(turn, reply, steps, keep, previous, body.question)
    try:
        return _rerun(turn, steps, kept, keep, previous)
    except (OpError, ValidationError):
        turn.plan = asked
        raise


def _activity_ids(values: list[str]) -> list[str]:
    """Activities to keep or release, by their bare id: the model may name them as the plan
    lists them (``activity:<id>``, ``parse_id``)."""
    return [str(parse_id(value, "activity")) for value in values]


def _rerun(
    turn: Turn,
    steps: list[dict[str, Any]],
    kept: list[dict[str, Any]],
    keep: list[str],
    previous: ProposalRow | None,
    *,
    numbered: bool = True,
) -> Reply:
    """The steps of the request waiting in the thread (``previous``), with those that join it,
    run again in the turn with the identifiers they created, then are previewed
    (``_propose``). A step that fails raises its error (``OpError``), ``numbered`` for the model
    that edits the steps by their number (``resume``): everything is undone and the request
    keeps waiting as it was."""
    try:
        for index, step in enumerate(steps, start=1):
            outcome = _run(turn, step["name"], step["arguments"], step["ids"])
            if not outcome["ok"]:
                at = f"lot interrompu à l'étape {index} : " if numbered else ""
                raise OpError(f"{at}{outcome['error']}")
        return _propose(turn, kept, keep, previous)
    except (OpError, ValidationError):
        _rollback(turn)
        turn.steps.clear()
        turn.planned = None
        raise


def abort(turn: Turn, reason: str) -> Reply:
    """The turn stops: nothing it prepared is applied or kept (user's decision of 08/12: a
    failed batch leaves no draft waiting). A request waiting in the thread stays as it was:
    what the turn prepared is not added to it, and the reply says so (07/12)."""
    _rollback(turn)
    reply = Reply(_nothing(reason), turn.operations, status="interrupted")
    previous = turn.request
    if (
        previous is not None
        and previous.status == "pending"
        and any(operation.get("rolled_back") for operation in turn.operations)
    ):
        waiting, unchanged = (
            ("à la demande en attente", "La demande en attente reste inchangée.")
            if previous.kind == CONVERSATION_DRAFT_KIND
            else ("à l'aperçu en attente", "L'aperçu en attente reste inchangé.")
        )
        reply.text = (
            f"Votre nouvelle demande n'a pas pu être ajoutée {waiting} : "
            f"{reason.rstrip('.')}. {unchanged}"
        )
    return _close(turn, reply)


def prepare(ctx: OpContext, body: ProposeIn) -> Reply:
    """A request without a model's turn (Claude through ``/mcp``, user's decisions of 08/12):
    its changes run in a turn of their own and are previewed, never applied (``finish``); one
    that fails stops the batch and nothing waits. The preview waits in ``ctx``'s thread. Only
    changes, as in a request of Lia (``_step``), and the re-plan the user asks for (``plan``),
    previewed even alone and local (user's decision of 08/12: Claude's re-plan waits too)."""
    if body.plan is not None and body.plan.dry_run:
        raise OpError("une simulation n'est pas une demande : rien à confirmer")
    if not body.changes and body.plan is None:
        raise OpError("aucune modification ni recalcul demandé")
    for change in body.changes:
        _step(change.name, change.arguments, [])
    turn = open_turn(ctx, "")
    try:
        for change in body.changes:
            stage(turn, change.name, change.arguments)
    except TurnInterruptedError as exc:
        return abort(turn, str(exc))
    failed = [op for op in turn.operations if not op["ok"]]
    if failed:
        return abort(turn, f"lot interrompu : {failed[0]['error']}")
    turn.plan = body.plan
    return finish(turn, "", preview=True)


def confirm(ctx: OpContext, body: DecideIn) -> tuple[Decided, str]:
    """The user's decision on the request waiting in ``ctx``'s own thread (``prepare``), told
    where the request was made (user's decision of 08/12): never another owner's request."""
    row = next((r for r in active_requests(ctx) if r.id == body.proposal_id), None)
    if row is None:  # decided, another owner's, or lapsed (15 min, another call: ``api.mcp``)
        raise OpError(
            "cette demande n'attend pas ou plus de décision : prépare-la et montre-la de nouveau"
        )
    return decide_request(ctx, row, body)


def submit(ctx: OpContext, changes: list[Change]) -> tuple[Reply, uuid.UUID | None]:
    """A change made by hand in the page (issue #77): computed once, as a preview, and applied at
    once with that plan unless it must be shown (``Reply.asks``, user's decision of 26/12). It
    replaces the page's own waiting preview, never joins it. Returns with the reply the change of
    the history, once applied."""
    for waiting in active_requests(ctx):
        waiting.expires_at = ctx.now
    reply = prepare(ctx, ProposeIn(changes=changes))
    if reply.proposal_id is None:
        failed = [op["error"] for op in reply.operations if not op["ok"]]
        raise OpError(failed[0] if failed else reply.text)
    if reply.asks:
        return reply, None
    return settle(ctx, uuid.UUID(reply.proposal_id))


def settle(ctx: OpContext, proposal_id: uuid.UUID) -> tuple[Reply, uuid.UUID | None]:
    """The page's preview applied, with the change it makes in the history. One given up lapses,
    or is replaced (``submit``)."""
    status: Decided = "obsolete"  # lapsed, or the planning changed since
    said = ""
    if any(r.id == proposal_id for r in active_requests(ctx)):
        status, said = confirm(ctx, DecideIn(proposal_id=proposal_id, approve=True))
    if status == "obsolete":
        raise OpError("cet aperçu n'est plus à jour, rien n'est appliqué : refais le changement")
    if status != "completed":
        raise OpError(said)
    return Reply(said, status=status), None if ctx.entry is None else ctx.entry.change_id


def apply_together(ctx: OpContext, changes: list[Change]) -> uuid.UUID:
    """One gesture of the calendar's form, applied without a preview: one line of the history,
    whatever its operations; one that fails refuses it whole. The worker plans it."""
    ctx.change_id = uuid.uuid4()
    for change in changes:
        step = _step(change.name, change.arguments, [])
        outcome, _ = run_change(ctx, step["name"], step["arguments"])
        if not outcome["ok"]:
            raise OpError(outcome["error"])
    return ctx.change_id


def run_change(
    ctx: OpContext, name: str, arguments: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """An operation applied for good, with what it did in the words of a preview, which the
    history keeps (``AuditEntry.words``)."""
    ctx.entry = None
    outcome = run_operation(ctx, name, arguments)
    if ctx.entry is None:  # refused, a read, or a simulation
        return outcome, []
    effects = _effect(name, outcome["result"], ctx.tz, ctx.session)
    change = ctx.entry.change_id
    if CATALOG[name].undoable and change is not None and not recorded(ctx.session, change):
        ctx.entry.words = ""  # it changed nothing (an element sent again as it is): no line
    else:
        ctx.entry.words = " ".join(_ended(effect) for effect in effects)
    return outcome, effects


def _ended(sentence: str) -> str:
    return sentence if sentence.endswith(".") else f"{sentence}."


def replay(ctx: OpContext, details: dict[str, Any]) -> str:
    """Apply a confirmed request: its steps run again, in order, with the identifiers their
    preview created and, with a re-plan, at the time its plan was computed (the same
    occurrences of a series or of a goal: ``planned_at``), then the plan of its preview is
    published as it is, now (``publish_plan``, user's decision of 19/12, issue #2); the
    activities it keeps must then be as it showed them, a real-time re-plan that moved one
    meanwhile included (§2, user's decision of 21/12). Returns
    what it did in words (``_told``): its changes and the new problems of its re-plan, the
    plan's diff only for a reorganisation (the re-plan is then what was asked). Without a
    re-plan of its own (``_replan``), only its changes. A simulated call (``Turn.deferred``)
    publishes the plan as well, nothing being computed: a read of the same turn shows it (#70).

    Real time followed meanwhile (``store.real_time_since``) never made the preview obsolete:
    its journeys are not part of the agreement. Those the plan publishes are the preview's, so
    the re-plan real time asked since the preview was computed is asked again
    (``store.request_replan``), not the one its plan answered, and the worker follows it as
    usual."""
    kept = details["kept_activities"]
    execution = replace(ctx, changed=[], undone=[], change_id=uuid.uuid4())
    plan = _replan(_asked(details), details["plan_changes"])
    published = plan is not None  # else the plan stays as it is
    # Read before the steps ask for a re-plan of their own.
    followed = (
        real_time_since(ctx.session, _planned_at(details), details.get("answers"))
        if published
        else []
    )
    if plan is not None:  # a preview without its plan is out of date (``_out_of_date``)
        execution.now = _planned_at(details)
    effects = _replanned(plan)
    for index, step in enumerate(details["plan_changes"], start=1):
        execution.replay = [uuid.UUID(value) for value in step["ids"]]
        outcome, said = run_change(execution, step["name"], step["arguments"])
        if not outcome["ok"]:
            raise OpError(f"lot interrompu à l'étape {index} : {outcome['error']}")
        effects += said
    execution.replay, execution.now = [], ctx.now
    ctx.entry = execution.entry
    if not published:
        ctx.changed.extend(execution.changed)
        return _told(effects, {}, False)
    result = publish_plan(execution, details["publication"])
    if result.get("state") != "active":
        raise OpError("le recalcul n'a pas abouti, le lot est annulé")
    if kept != kept_activities(ctx, details["keep_activities"]):
        raise OpError("le lot déplacerait ou modifierait une activité à conserver")
    for cause in followed:
        request_replan(ctx.session, ctx.now, cause)
    ctx.changed.extend(execution.changed)
    if not details["plan_changes"]:  # a re-plan alone: a line of the history too
        entry = audit(ctx.session, ctx.actor, "op:plan_now", "operation", "-")
        entry.words = _ended((effects or ["Recalcul du planning"])[0])
    return _told(effects, result, plan != PlanIn())


def _planned_at(details: dict[str, Any]) -> datetime:
    """When the plan of a preview was computed."""
    return datetime.fromisoformat(details["publication"]["summary"]["planned_at"])


def _sessions_under_way(ctx: OpContext) -> list[str]:
    """The sessions under way now, none of them reported (``planned``). Read for a preview once
    the changes of its turn are rolled back: those under way when its plan was computed, as
    they were before its changes (``_out_of_date``)."""
    return [
        str(identifier)
        for identifier in ctx.session.scalars(
            select(PlanItemRow.id).where(
                PlanItemRow.kind == "session",
                PlanItemRow.state == "planned",
                PlanItemRow.start_at <= ctx.now,
                PlanItemRow.end_at > ctx.now,
            )
        )
    ]


def _out_of_date(ctx: OpContext, details: dict[str, Any]) -> bool:
    """A preview whose plan can no longer be published as it is (user's decisions of 19/12,
    issue #2): a session it places has begun, or a session that was still to come when it was
    computed and that it could move has begun since (one under way then is kept by both); a
    session under way then (``_sessions_under_way``) is over without being reported, even
    marked missed meanwhile by a re-plan (published as it is, the plan would let it be marked
    missed, its work never planned again: ``catalog.publish_plan``), unless the request itself
    reports its activity (« j'ai fini »: its plan was computed with it reported, user's
    decision of 21/12) and it is still planned (marked missed meanwhile, the report no longer
    applies: ``catalog.report_activity`` reads only planned sessions); a journey of its plan
    has left since it was computed (one under way then, or the one the user is on,
    ``engine.under_way``, does not count); or a preview saved without its plan (before 19/12).
    Its agreement is refused as obsolete."""
    if _replan(_asked(details), details["plan_changes"]) is None:
        return False  # nothing to publish: the plan stays as it is
    publication = details.get("publication")
    if publication is None:
        return True
    if any(datetime.fromisoformat(s["start"]) <= ctx.now for s in publication["sessions"]):
        return True
    planned_at = _planned_at(details)
    if any(
        planned_at < datetime.fromisoformat(trip["start_at"]) <= ctx.now
        and not under_way(trip["origin_id"], trip["anchor"])
        for trip in publication["journeys"]
    ):
        return True
    reported = {
        parse_id(step["arguments"]["activity_id"], "activity")
        for step in details["plan_changes"]
        if step["name"] == "report_activity"
    }
    begun_or_over = ctx.session.scalar(
        select(PlanItemRow.id)
        .where(
            PlanItemRow.kind == "session",
            or_(
                and_(
                    PlanItemRow.state == "planned",
                    PlanItemRow.start_at > planned_at,
                    PlanItemRow.start_at <= ctx.now,
                ),
                and_(
                    PlanItemRow.id.in_([uuid.UUID(i) for i in details["sessions_under_way"]]),
                    PlanItemRow.state.in_(("planned", "missed")),
                    or_(PlanItemRow.state == "missed", PlanItemRow.activity_id.not_in(reported)),
                    PlanItemRow.end_at <= ctx.now,
                ),
            ),
        )
        .limit(1)
    )
    return begun_or_over is not None


def decide_request(ctx: OpContext, row: ProposalRow, body: DecideIn) -> tuple[Decided, str]:
    """Apply the user's decision with ``proposals.decide`` under the planner lock (§9): owner,
    thread, expiry and revision checked again, a compound change replayed, everything or
    nothing. Returns the outcome (``completed``, ``rejected``, ``obsolete`` or
    ``interrupted``) and its fact, in Tempo's words."""
    lock_replan(ctx.session)
    # The plan of a preview, published as it is, answers only the re-plan request read now.
    hold_replan_request(ctx.session)
    done: list[str] = []
    try:
        with ctx.session.begin_nested():
            state = decide_proposal(
                ctx.session,
                row.id,
                body.approve,
                actor=ctx.actor,
                now=ctx.now,
                tz=ctx.tz,
                user_id=ctx.user_id,
                conversation_id=ctx.conversation_id,
                apply_plan_changes=(
                    (lambda details: done.append(replay(ctx, details)))
                    if row.kind == "plan_changes"
                    else None
                ),
                out_of_date=(
                    (lambda details: _out_of_date(ctx, details))
                    if row.kind == "plan_changes"
                    else None
                ),
            )["status"]
    except (OpError, ValidationError, DomainError) as exc:
        return (
            "interrupted",
            f"{_sentence(validation_detail(exc)).rstrip('.')}. Aucune modification.",
        )
    preview = row.kind == "plan_changes"
    if state == "obsolete":
        again = " Demandez un nouvel aperçu." if preview else ""
        return "obsolete", f"Cette demande n'est plus valable ; aucune modification.{again}"
    if state == "rejected" and row.kind == CONVERSATION_DRAFT_KIND:
        return "rejected", "Demande abandonnée."
    subject = "les changements de l'aperçu" if preview else f"« {row.title.rstrip(' .?!')} »"
    if state == "approved":
        return "completed", f"Confirmé : {done[0] if done else subject + '.'}"
    return "rejected", f"Refusé : {subject}."


def change_names() -> list[str]:
    """The catalogue operations a request can hold (a re-plan is its option, not a step)."""
    return sorted(
        name for name, op in CATALOG.items() if op.mutates and op.tool and name != "plan_now"
    )


def _step(name: str, arguments: dict[str, Any], ids: list[str]) -> dict[str, Any]:
    """A step of a request, checked against the model's tools (a re-plan is not a step)."""
    if name not in CATALOG:
        raise OpError(f"opération inconnue : {name} (changements : {', '.join(change_names())})")
    op = CATALOG[name]
    if name not in change_names():
        raise OpError(
            "étape impossible dans une demande : une consultation ou un recalcul n'en est pas une"
        )
    op.model.model_validate(arguments)
    return {"name": name, "arguments": arguments, "ids": ids}


def _declared(steps: list[dict[str, Any]], changes: list[Change]) -> list[dict[str, Any]]:
    """``steps`` followed by the changes the model declares that are not among them."""
    return _added(steps, [_step(change.name, change.arguments, []) for change in changes])


def _added(steps: list[dict[str, Any]], more: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``steps`` followed by those of ``more`` not among them (same operation, same arguments)."""
    for step in more:
        if not any(
            s["name"] == step["name"] and s["arguments"] == step["arguments"] for s in steps
        ):
            steps.append(step)
    return steps


def _join(
    turn: Turn, steps: list[dict[str, Any]], keep: list[str]
) -> tuple[list[dict[str, Any]], list[str], ProposalRow | None]:
    """One request waits in a thread (ARCHITECTURE.md §4): the turn's ``steps`` (those it does
    not hold yet) and activities to ``keep`` join the request waiting there, unless decided in
    the turn, after its own; its re-plan holds unless the turn asks more. Returns them with that
    request (none: unchanged)."""
    previous = turn.request
    if previous is None or previous.status != "pending":
        return list(steps), keep, None
    details = previous.details
    if (held := _asked(details)) is not None and turn.plan in (None, PlanIn()):
        turn.plan = held
    keep = list(dict.fromkeys([*details["keep_activities"], *keep]))
    return _added(list(details["plan_changes"]), steps), keep, previous


def _stored(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{key: step[key] for key in ("name", "arguments", "ids")} for step in steps]


def _asked(details: dict[str, Any]) -> PlanIn | None:
    """The re-plan asked in a request (``Turn.plan``), as it was saved."""
    return None if details["plan"] is None else PlanIn.model_validate(details["plan"])


def _saved(plan: PlanIn | None) -> dict[str, Any] | None:
    return None if plan is None else plan.model_dump(mode="json", exclude_defaults=True)


def _replan(plan: PlanIn | None, steps: Sequence[dict[str, Any]]) -> PlanIn | None:
    """The re-plan of a request: the one asked, else the default one when a change needs it
    (``Operation.replan``); none for changes that leave the plan as it is, a reminder (user's
    decision of 19/12: neither for the preview nor at the confirmation)."""
    if plan is None and any(CATALOG[step["name"]].replan for step in steps):
        return PlanIn()
    return plan


def _propose(
    turn: Turn, kept: list[dict[str, Any]], keep: list[str], previous: ProposalRow | None
) -> Reply:
    """Preview the changes of the turn: re-plan them when they need it (``_replan``; the last
    re-plan of the turn when nothing followed it), check the activities to keep, tell the
    changes, everything the re-plan changes and its new problems, roll everything back and save
    the request to confirm."""
    ctx = turn.ctx
    plan = _replan(turn.plan, turn.steps)
    result = turn.planned
    _prepare(turn)  # its revision read, even without a change (``Turn.revision``)
    if result is None and plan is not None:
        lock_replan(ctx.session)
        result = plan_now(ctx, plan)
    if result is None:
        result = {}  # the plan stays as it is
    elif result.get("state") != "active":
        why = "; ".join(result.get("violations") or result.get("issues") or ())
        raise OpError(f"le calcul n'a pas produit de planning valide à confirmer ({why})")
    if kept != kept_activities(ctx, keep):
        raise OpError("le lot déplacerait ou modifierait une activité à conserver")
    effects = _replanned(plan) + [
        line
        for step in turn.steps
        for line in _effect(step["name"], step["result"], ctx.tz, ctx.session)
    ]
    for activity in kept:
        at = datetime.fromisoformat(activity["planned_start"]).astimezone(ctx.tz)
        effects.append(f"Conserver « {activity['title']} » le {at:%d/%m à %H:%M}")
    told = _told(effects, result, True)
    horizon = ctx.now + timedelta(days=int(get_setting(ctx.session, "horizon_days")))
    last_day = horizon.astimezone(ctx.tz).date()
    window = (ctx.now, end_of_day(last_day, ctx.tz))  # the planner's horizon
    after = schedule_items(ctx.session, *window, tz=ctx.tz, as_of=ctx.now)
    written = ctx.written()
    _rollback(turn)
    before = schedule_items(ctx.session, *window, tz=ctx.tz, as_of=ctx.now)
    details = {
        "plan_changes": _stored(turn.steps),
        "plan": _saved(turn.plan),
        "keep_activities": keep,
        "kept_activities": kept,
        "diff": result.get("diff"),
        # The plan published once agreed, as it is (user's decision of 19/12, issue #2).
        "publication": None if plan is None else ctx.published,
        "sessions_under_way": _sessions_under_way(ctx),
        "answers": turn.waiting,  # the re-plan request that plan answers (``Turn.waiting``)
    }
    reply = Reply(
        f"Aperçu à confirmer. {told} Êtes-vous d'accord ?",
        turn.operations,
        status="pending_confirmation",
    )
    reply.proposal_id = _save(turn, "plan_changes", details, previous)
    reply.display = [_plan_preview(reply, changes_by_day(before, after, ctx.tz))]
    reply.problems = result.get("new_problems") or []
    reply.asks = bool(reply.problems) or _asks(before, after, written)
    return _close(turn, reply)


def _asks(before: list[dict[str, Any]], after: list[dict[str, Any]], written: set[str]) -> bool:
    """Whether a change made by hand is shown before it is applied (user's decision of 26/12):
    something it does not write moves, appears or disappears, or Tempo chose a time. A journey
    follows its activity: it does not count."""

    def times(items: list[dict[str, Any]]) -> set[tuple[str, str, str, bool]]:
        return {
            (item["activity_id"], item["start"], item["end"], item["fixed"])
            for item in items
            if item["type"] != "travel"
        }

    old, new = times(before), times(after)
    return any(activity not in written for activity, *_ in old ^ new) or any(
        not fixed for *_, fixed in new - old
    )


def _plan_preview(reply: Reply, days: list[dict[str, Any]]) -> dict[str, Any]:
    """The block of Lia's card for a preview (decision of 08/12: Lia knows nothing of Tempo;
    Tempo's element ``tempo-plan-preview``, from its Home Assistant integration, draws the plan
    before and after; a card without it shows ``text``). Its answers are said in the
    conversation, as the user would."""
    return {
        "element": "tempo-plan-preview",
        "title": "Aperçu du planning",
        "text": reply.text,
        "data": {"proposal_id": reply.proposal_id, "days": days},
        "actions": [{"label": "Accepter", "say": "oui"}, {"label": "Refuser", "say": "non"}],
    }


def _replanned(plan: PlanIn | None) -> list[str]:
    """A re-plan of the whole plan, named first in a preview and its report (08/12)."""
    return ["Recalcul de tout le planning"] if plan is not None and plan.mode == "global" else []


def _told(effects: list[str], result: dict[str, Any], diff: bool) -> str:
    """The words of a request, previewed or applied: its changes (``effects``), with ``diff``
    everything its re-plan changes, then the new problems of the re-plan."""
    if diff:
        effects = [*effects, *(result.get("changes") or ["Aucun autre changement du planning"])]
    problems = result.get("new_problems") or []
    warning = f" Attention : {' ; '.join(problems)}." if problems else ""
    return ". ".join(_sentence(effect) for effect in effects) + "." + warning


def _suspend(
    turn: Turn,
    reply: Reply,
    steps: list[dict[str, Any]],
    keep: list[str],
    previous: ProposalRow | None,
    question: str,
) -> Reply:
    """Keep the steps in a draft that waits for the answer to ``question`` (nothing applied)."""
    _rollback(turn)
    details = {
        "plan_changes": _stored(steps),
        "plan": _saved(turn.plan),
        "keep_activities": keep,
        "kept_activities": kept_activities(turn.ctx, keep),
        "question": question,
        "reason": reply.status,
        "messages": [*(previous.details.get("messages", []) if previous else []), turn.message],
    }
    reply.draft_id = _save(turn, CONVERSATION_DRAFT_KIND, details, previous)
    reply.text = "Demande en attente. Aucune modification appliquée."
    reply.text += f" {question} Pour abandonner la demande, dites-le simplement."
    return _close(turn, reply)


def _save(turn: Turn, kind: str, details: dict[str, Any], previous: ProposalRow | None) -> str:
    """Write the request of the thread: on the row of the draft it continues (``previous``),
    its own row for a revised preview."""
    ctx = turn.ctx
    title = (
        "Demande en attente de précision"
        if kind == CONVERSATION_DRAFT_KIND
        else "Changements de planning à confirmer"
    )
    validity = (
        CONVERSATION_DRAFT_VALIDITY if kind == CONVERSATION_DRAFT_KIND else PLAN_PROPOSAL_VALIDITY
    )
    revision = turn.revision if kind == "plan_changes" else None  # a draft has none
    if previous is not None and previous.kind == CONVERSATION_DRAFT_KIND:  # same owner, thread
        previous.kind, previous.title, previous.details = kind, title, details
        previous.input_revision = revision
        previous.expires_at = ctx.now + validity
        return str(previous.id)
    if ctx.user_id is None and kind == CONVERSATION_DRAFT_KIND:
        raise OpError("un brouillon nécessite un utilisateur et un fil de conversation")
    identifier = propose(
        ctx.session,
        kind,
        title,
        details,
        f"{kind}:{uuid.uuid4()}",
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        expires_at=ctx.now + validity,
        revision=revision,
    )
    if identifier is None:
        raise OpError("la demande n'a pas pu être enregistrée")
    return str(identifier)


def _prepare(turn: Turn) -> None:
    """Open the savepoint of the turn's changes, at the first one; the revision of the plan's
    inputs is read before the first, under the planner lock (``Turn.revision``)."""
    if turn.working is None:
        if turn.revision is None:
            lock_replan(turn.ctx.session)
            turn.revision = proposal_revision(turn.ctx.session, "plan_changes", {})
            waiting = replan_state(turn.ctx.session).revision
            turn.waiting = None if waiting is None else str(waiting)
        turn.start = len(turn.ctx.changed)
        turn.working = turn.ctx.session.begin_nested()


def _rollback(turn: Turn) -> None:
    """Undo the changes of the turn (a decision taken before them stays)."""
    if turn.working is not None:
        turn.working.rollback()
        turn.working = None
        del turn.ctx.changed[turn.start :]
    for operation in turn.operations:
        entry = CATALOG.get(operation["name"])
        if operation["ok"] and entry is not None and entry.mutates:
            operation.pop("summary", None)
            operation["rolled_back"] = True


def _close(turn: Turn, reply: Reply) -> Reply:
    """End a turn that kept none of its changes, the decisions first (and what a refusal left
    unprepared). The request waiting in the thread, saved again under another id (a preview
    revised or joined), is replaced."""
    ctx = turn.ctx
    current = reply.draft_id or reply.proposal_id
    revised = turn.request
    if (
        current is not None
        and revised is not None
        and revised.status == "pending"
        and str(revised.id) != current
    ):
        revised.status, revised.decided_at = "obsolete", ctx.now
        audit(
            ctx.session,
            ctx.actor,
            "proposal_obsolete",
            "proposal",
            str(revised.id),
            kind=revised.kind,
            superseded_by=current,
        )
    told = [
        op["summary"]
        for op in turn.operations
        if op["name"] == "decide_proposal" or op.get("summary") == _AFTER_REFUSAL
    ]
    reply.text = "\n".join([*told, reply.text])
    return reply


def _nothing(reason: str) -> str:
    return f"{_sentence(reason).rstrip('.')}. Aucune modification appliquée."


def _sentence(text: str) -> str:
    """``text`` as a sentence of its own: its first letter in capital."""
    return text[:1].upper() + text[1:]


# --- a turn driven call by call ----------------------------------------------------------------


def act(turn: Turn, name: str, arguments: dict[str, Any], calls: int) -> dict[str, Any] | Reply:
    """One tool the model calls, among ``calls`` in its answer: the outcome it reads (times in
    local time), or the reply that ends the turn (a request paused or resumed, an interruption).
    An error of ``clarify_request`` or ``resume_request`` is the model's to correct, like that of
    any other tool."""
    try:
        if name in {"clarify_request", "resume_request"}:
            try:
                return _control(turn, name, arguments, calls)
            except (OpError, ValidationError) as exc:
                return {"ok": False, "error": validation_detail(exc)}
        outcome = (
            decide(turn, arguments) if name == "decide_proposal" else stage(turn, name, arguments)
        )
    except TurnInterruptedError as exc:
        return abort(turn, str(exc))
    timed: dict[str, Any] = local_times(outcome, turn.ctx.tz)
    return timed


def _control(turn: Turn, name: str, arguments: dict[str, Any], calls: int) -> Reply:
    """``clarify_request`` or ``resume_request``: called alone, a resumed request before any
    change of the turn."""
    refused(turn, name)
    if calls != 1 or (turn.steps and name == "resume_request"):
        raise OpError(
            "clarify_request ou resume_request s'appelle seul, avec toutes les étapes du lot ; "
            "resume_request avant tout autre changement"
        )
    control = ask if name == "clarify_request" else resume
    return control(turn, arguments)


def local_times(value: Any, tz: ZoneInfo) -> Any:
    """``value`` with every timestamp in local time: the model misreads UTC times as local."""
    if isinstance(value, dict):
        return {k: local_times(v, tz) for k, v in value.items()}
    if isinstance(value, list):
        return [local_times(v, tz) for v in value]
    if isinstance(value, str) and len(value) > 10 and value[10:11] == "T":
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return value
        return moment.astimezone(tz).isoformat() if moment.tzinfo else value
    return value


def prompt(turn: Turn) -> str:
    """The user's message as the model receives it: local time and what waits for the user
    (as data)."""
    ctx = turn.ctx
    local = ctx.now.astimezone(ctx.tz)
    note = ""
    if (row := turn.request) is not None:
        data: dict[str, Any] = {
            "id": str(row.id),
            "state": "draft" if row.kind == CONVERSATION_DRAFT_KIND else "pending_preview",
            "changes": [
                {"name": step["name"], "arguments": step["arguments"]}
                for step in row.details["plan_changes"]
            ],
            **{
                key: row.details[key]
                for key in ("plan", "kept_activities", "question", "messages", "reason")
                if key in row.details
            },
        }
        note += (
            "\nDemande en attente de ce fil, à laquelle s'ajoute toute nouvelle demande "
            "(données) : " + json.dumps(data, ensure_ascii=False) + "\n"
        )
    if turn.decidable:
        decisions = [
            {"id": request_id, "kind": row.kind, "title": row.title}
            for request_id, row in turn.decidable.items()
        ]
        note += (
            "\nEn attente de la décision de l'utilisateur (données ; son accord sur un aperçu "
            "ou son refus dans ce message s'enregistre par decide_proposal avec l'id, en premier, "
            "avant toute lecture, jamais "
            "par un recalcul) : " + json.dumps(decisions, ensure_ascii=False) + "\n"
        )
    return f"[{local:%A} {local.isoformat(timespec='minutes')} {ctx.tz}]{note} {turn.message}"


class TurnCall(Strict):
    """A call of the turn, as the turn's state keeps it."""

    name: str
    arguments: dict[str, Any]
    calls: int = Field(default=1, ge=1, description="Calls in the model's answer.")
    answer: int | None = Field(default=1, ge=1, description="The model's answer, from 1.")
    ids: list[str] = Field(default_factory=list)
    """Identifiers its changes created: the same ones when it runs again."""
    facts: list[dict[str, Any]] = Field(default_factory=list)
    """What it added to the turn's operations: kept as is for a call that does not run again."""
    opens: bool = False
    """It opened the turn's changes (``_prepare``), even without changing anything."""


class TurnState(Strict):
    """A turn kept by its client between calls (``turn_call``): the message, what waited
    before it, and the calls so far. Produced by Tempo, given back as it was."""

    user_id: str | None
    conversation_id: str
    message: str
    request: str | None = None
    decidable: list[str] = Field(default_factory=list)
    calls: list[TurnCall] = Field(default_factory=list)


def start_turn(ctx: OpContext, message: str) -> tuple[str, TurnState]:
    """A turn for a client that keeps it: what the model receives, and the turn's state."""
    turn = open_turn(ctx, message)
    state = TurnState(
        user_id=ctx.user_id,
        conversation_id=ctx.conversation_id,
        message=message,
        request=None if turn.request is None else str(turn.request.id),
        decidable=list(turn.decidable),
    )
    return prompt(turn), state


def turn_call(
    ctx: OpContext,
    state: TurnState,
    name: str,
    arguments: dict[str, Any],
    calls: int,
    answer: int | None = 1,
) -> tuple[dict[str, Any] | Reply, TurnState]:
    """One tool the model calls, in a turn its client keeps: the turn runs again from its
    state, then the call; everything is undone and the outcome is given back with the new
    state. A call that ends the turn (``act``: a request paused or resumed, an interruption)
    runs once more for real (``deferred`` off) and is kept: its reply. ``ctx`` is a fresh
    context of ``state``'s thread."""
    controls = name in {"clarify_request", "resume_request"}
    if not controls:  # ends the turn only when interrupted: simulated first
        simulated = replace(ctx, changed=[], created=[], replay=[])
        with _undone(simulated) as turn:
            _rebuild(turn, state, deferred=True)
            turn.answer = answer
            created, start, closed = (
                len(simulated.created),
                len(turn.operations),
                turn.working is None,
            )
            outcome = act(turn, name, arguments, calls)
            if not isinstance(outcome, Reply):
                ids = [str(value) for value in simulated.created[created:]]
                call = TurnCall(name=name, arguments=arguments, calls=calls, answer=answer, ids=ids)
                return outcome, _logged(state, call, turn, start, opened=closed)
    # A control (or an interruption) runs for real, every re-plan of the turn with it: a control
    # that fails costs them again (rare; a successful one would cost one more if simulated).
    savepoint, before = ctx.session.begin_nested(), len(ctx.changed)
    turn = Turn(ctx, state.message, None, {})
    _rebuild(turn, state, deferred=False)
    turn.answer = answer
    start, closed = len(turn.operations), turn.working is None
    outcome = act(turn, name, arguments, calls)
    if isinstance(outcome, Reply):
        savepoint.commit()
        return outcome, state
    savepoint.rollback()  # a control the model must correct: nothing kept
    ctx.session.expire_all()
    del ctx.changed[before:]
    call = TurnCall(name=name, arguments=arguments, calls=calls, answer=answer)
    return outcome, _logged(state, call, turn, start, opened=closed)


def end_turn(ctx: OpContext, state: TurnState, text: str) -> Reply:
    """The model's answer ends the turn its client kept (``finish``), for real."""
    turn = Turn(ctx, state.message, None, {})
    _rebuild(turn, state, deferred=False)
    return finish(turn, text)


def interrupt_turn(ctx: OpContext, state: TurnState, reason: str) -> Reply:
    """The turn its client kept stops (``abort``): out of time, an answer cut or empty."""
    turn = Turn(ctx, state.message, None, {})
    _rebuild(turn, state, deferred=False)
    return abort(turn, reason)


@contextmanager
def _undone(ctx: OpContext) -> Iterator[Turn]:
    """A turn of ``ctx`` whose every change is undone at the end."""
    savepoint = ctx.session.begin_nested()
    try:
        yield Turn(ctx, "", None, {})
    finally:
        savepoint.rollback()
        ctx.session.expire_all()  # nothing loaded in the call is kept


def _rebuild(turn: Turn, state: TurnState, *, deferred: bool) -> None:
    """``turn`` as ``state`` left it: what waited before the message, then its calls. A change,
    a re-plan to publish, a decision and a control run again (with the identifiers they
    created); a read or a simulation gives back its facts as they were."""
    session = turn.ctx.session
    turn.message = state.message
    turn.request = None if state.request is None else session.get(ProposalRow, state.request)
    rows = ((value, session.get(ProposalRow, value)) for value in state.decidable)
    turn.decidable = {value: row for value, row in rows if row is not None}
    turn.deferred, turn.quiet = deferred, True
    for call in state.calls:
        turn.answer = call.answer
        op = CATALOG.get(call.name)
        if call.name in {"clarify_request", "resume_request"}:
            act(turn, call.name, call.arguments, call.calls)
        elif call.name == "decide_proposal":
            decide(turn, call.arguments)
        elif (
            op is not None
            and op.mutates
            and (call.name != "plan_now" or _publishes(call.name, call.arguments))
        ):
            stage(turn, call.name, call.arguments, call.ids)
        else:
            if call.opens:  # a simulation opens the changes, as it ran
                _prepare(turn)
            # The very facts of the state, not copies: a later step of the turn completes them
            # as it does in one process (``stage`` marks a step rolled back, drops a summary),
            # and the next state keeps them so (``_logged``).
            turn.operations.extend(call.facts)
    turn.quiet = False


def _logged(state: TurnState, call: TurnCall, turn: Turn, start: int, *, opened: bool) -> TurnState:
    """``state`` with the ``call`` that just ran: the facts it added to ``turn`` from ``start``,
    and whether it opened the changes (``opened``: none were open before it)."""
    call.facts = deepcopy(turn.operations[start:])
    call.opens = opened and turn.working is not None
    return state.model_copy(update={"calls": [*state.calls, call]})


# --- the words of the facts --------------------------------------------------------------------


def _operation_fact(name: str, outcome: dict[str, Any], ctx: OpContext) -> dict[str, Any]:
    """An operation run, with what it did in the user's words (``summary``): the failure of a
    change, a re-plan, a journey. A change that succeeds is told by its preview (``_effect``);
    a failed read is the model's to explain."""
    tz = ctx.tz
    fact = {"name": name, "ok": outcome["ok"], "error": outcome.get("error")}
    operation = CATALOG.get(name)
    if not outcome["ok"]:
        if operation is None or not operation.mutates:
            return fact
        return {**fact, "summary": f"Impossible : {str(outcome['error']).rstrip('.')}."}
    result = outcome["result"]
    if name == "plan_now":
        changes = ", ".join(result.get("changes") or [])
        if result.get("state") == "rejected":
            message = "Le nouveau planning a été rejeté ; le planning actif est conservé."
        elif result.get("status") == "requested":
            message = "Recalcul du planning en cours."
        elif result.get("published"):
            message = f"Planning mis à jour : {changes}." if changes else "Planning inchangé."
        else:
            message = f"Simulation : {changes}." if changes else "Simulation : rien ne changerait."
        if problems := result.get("new_problems"):
            message += f" Attention : {' ; '.join(problems)}."
        return {**fact, "summary": message}
    if name == "search_journey":
        if result.get("status") != "ok":
            detail = _sentence(result.get("detail", "recherche sans résultat")).rstrip(".")
            return {**fact, "summary": f"{detail}."}
        lines = []
        for route in (result, result.get("return")):
            if not route:
                continue
            if route["status"] != "ok":
                lines.append(f"Retour : {route['detail']}.")
                continue
            journey = route["best"]
            dep = datetime.fromisoformat(journey["departure"]).astimezone(tz)
            arr = datetime.fromisoformat(journey["arrival"]).astimezone(tz)
            label = f"{result['from']} → {result['to']}" if route is result else "Retour"
            lines.append(
                f"{label}, le {dep:%d/%m} à {dep:%H:%M}, arrivée le {arr:%d/%m} à {arr:%H:%M}."
            )
            lines.append(describe_travel({**journey, "alternatives": route["alternatives"]}, tz))
        return {**fact, "summary": "\n".join(lines)}
    return fact


def _effect(name: str, result: dict[str, Any], tz: ZoneInfo, session: Session) -> list[str]:
    """One change in words: what, on which item (activity, the first one of a new series,
    what the occurrences of a series share, reminder, place and its aliases, class, planned
    location), with its duration (per period for a recurring goal) and time (an activity
    fixed or placed; the period of a class or a planned location), the occurrences of a
    series it changes and how, the attendance stated, then its journeys (``_journeys``)."""
    items = (result.get(key) for key in ("activity", "first", "series", "reminder"))
    entity: dict[str, Any] = next((item for item in items if item), {})
    if "undone" in result:
        kept = [f"Reste : {said}" for said in result["kept"]]
        return [f"Annulation : {result['undone'].rstrip('.')}", *kept]
    label = entity.get("title") or result.get("title") or result.get("name") or result.get("class")
    # An element a service sends again (``create_event``) is changed, not added.
    said = "update_event" if result.get("outcome") == "updated" else name
    action = "restauration de l'activité" if result.get("restored") else CATALOG[said].label
    if label:
        action += f" « {label} »"
    if name == "create_event" and result.get("part_of"):
        action += f", séance de « {result['part_of']} »"
    if condition := result.get("condition") or result.get("removed"):  # set, or deleted
        action += f" : {_condition(condition, session)}"
    if entity.get("message"):  # a reminder: what it says, and when (#67)
        action += f" « {entity['message']} »"
        if at := entity.get("at"):
            action += f" le {datetime.fromisoformat(at).astimezone(tz):%d/%m à %H:%M}"
    # Reported so (``report_activity`` alone: other results have an outcome of their own), or
    # work said done.
    reported = result.get("outcome") if name == "report_activity" else None
    if reported := reported or ("cancelled_sessions" in result and "done"):
        action += f" : {_REPORTED[reported]}"
    per = f" {_PER[result['per']]}" if result.get("per") else ""
    # The work logged, not the whole of the activity (#67).
    logged = result.get("logged_minutes")
    minutes = entity.get("duration_minutes") if logged is None else logged
    if minutes is not None:
        action += f" ({minutes} min{per})"
    work = entity.get("kind") in WORK_CATEGORIES  # its window starts when it was created
    fixed = entity.get("scheduling") == "fixed"
    # Split in sessions, it has no time of its own: its first session is not one.
    whole = entity.get("session_minutes") is None and logged is None
    start = (entity.get("planned_start") if whole else None) or (
        entity.get("window_start") if fixed else None
    )
    if not entity and result.get("start") and result.get("end"):
        begin, until = (datetime.fromisoformat(result[key]) for key in ("start", "end"))
        action += f" {span_words(begin, until, tz)}"
        if result.get("travel_to") is False:  # a planned location (``set_planned_location``)
            action += ", sans trajet aller"
        if result.get("travel_back") is False:
            action += ", retour par ses propres moyens"
    if start is not None:
        at = datetime.fromisoformat(start)
        if fixed and (end := entity.get("window_end")):
            action += f" {span_words(at, datetime.fromisoformat(end), tz)}"
            if entity.get("all_day"):
                action += " (journée entière)"
        else:
            action += f" le {at.astimezone(tz):%d/%m à %H:%M}"
    if work and not per and (end := entity.get("window_end")):
        action += f", échéance {deadline_words(datetime.fromisoformat(end), tz)}"
    if exceeded := result.get("deadline_exceeded"):
        action += (
            f", échéance dépassée (prévue {deadline_words(datetime.fromisoformat(exceeded), tz)})"
        )
    action += _sessions(entity, result.get("changed") or ())
    if rule := result.get("rrule"):
        action += f", {_recurrence(rule, tz)}"
    action += _occurrences(result)
    if grouped := result.get("grouped_sessions"):
        action += f", {grouped} séance(s) déjà fixée(s) regroupée(s)"
    if over := result.get("minutes_over_work"):
        action += f", {over} min de plus que le travail restant"
    if "windows" in result:
        action += f" ({result['windows']} créneau(x))"
    if "aliases" in result:
        named = ", ".join(f"« {alias} »" for alias in result["aliases"])
        action += f" (alias : {named or 'aucun'})"
    if (stated := result.get("attendance")) is not None:
        action += f" : {_attendance(stated, tz)}"
    journeys = _journeys(name, entity, result.get("changed") or (), session)
    return [_sentence(action), *journeys]


_DAYS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_EVERY = {"DAILY": "chaque jour", "WEEKLY": "chaque semaine", "MONTHLY": "chaque mois"}
_SCOPE = {
    "study": "l'étude",
    "training": "les entraînements",
    "task": "les tâches",
    "personal": "les activités personnelles",
}


def _condition(condition: dict[str, Any], session: Session) -> str:
    """A condition in the words of a preview: wanted or avoided, strict or not, what it is for
    and when (#67)."""
    kind = ("voulu" if condition["wanted"] else "évité") + (
        " (strict)" if condition["strict"] else ""
    )
    if condition["trips"]:
        scope = f"les trajets ({Criteria.model_validate(condition['criteria']).describe()})"
    elif condition["category"]:
        scope = _SCOPE[condition["category"]]
    else:
        scope = "tout"
    if condition["activity_id"]:
        row = session.get(ActivityRow, uuid.UUID(condition["activity_id"]))
        named = "" if row is None else f" « {row.title} »"
        scope = (
            scope.replace("trajets", f"trajets de{named}", 1)
            if condition["trips"]
            else (named.strip() or scope)
        )
    when = []
    for item in condition["ranges"]:
        parts = []
        if after := item.get("after"):
            before = session.get(ActivityRow, uuid.UUID(after))
            parts.append(f"avant la fin de « {after if before is None else before.title} »")
        if item.get("days"):
            parts.append("le " + ", ".join(_DAYS[day] for day in item["days"]))
        if item.get("start") or item.get("end"):
            parts.append(f"de {item.get('start') or '00:00'} à {item.get('end') or '24:00'}")
        if item.get("from") and item.get("from") == item.get("to"):
            parts.append(f"le {_dated(item['from'])}")
        elif item.get("from") or item.get("to"):
            parts.append(
                " ".join(f"{word} {_dated(item[key])}" for key, word in _DATED if item.get(key))
            )
        when.append(" ".join(parts))
    return f"{kind} pour {scope}" + (f", {' ou '.join(filter(None, when))}" if any(when) else "")


_DATED = (("from", "du"), ("to", "au"))


def _dated(value: str) -> str:
    """A bound of a dated range (a local day, or a local day and time) as the user reads it."""
    day, _, hour = value.partition("T")
    return f"{day[8:10]}/{day[5:7]}" + (f" à {hour[:5]}" if hour else "")


def _recurrence(rule: str, tz: ZoneInfo) -> str:
    """The rule of a series in the words of a preview: how often, which days and until when
    (#67); a rule these words would not tell exactly is only said to be a series."""
    parts = dict(item.split("=", 1) for item in rule.split(";") if "=" in item)
    days = [_BYDAY[day] for day in parts.get("BYDAY", "").split(",") if day in _BYDAY]
    words = "chaque " + ", ".join(days) if days else _EVERY.get(parts.get("FREQ", ""), "")
    if not words or parts.get("INTERVAL", "1") != "1" or set(parts) - _TOLD:
        words = "en série"
    if until := parts.get("UNTIL"):
        stamp = until[:15] if "T" in until else f"{until[:8]}T000000"
        last = datetime.strptime(stamp, "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
        day = last.astimezone(tz) if until.endswith("Z") else last  # UTC, or a local day
        words += f" jusqu'au {day:%d/%m}"
    elif count := parts.get("COUNT"):
        words += f", {count} fois"
    return words


_BYDAY = dict(zip(("MO", "TU", "WE", "TH", "FR", "SA", "SU"), _DAYS, strict=True))
_TOLD = {"FREQ", "BYDAY", "UNTIL", "COUNT", "INTERVAL", "WKST"}
"""The parts of a rule ``_recurrence`` tells (or that change nothing to its words)."""


def _attendance(stated: str | dict[str, Any], tz: ZoneInfo) -> str:
    """The attendance stated for a class (``set_class_attendance``), in words."""
    if stated == "full" or not isinstance(stated, dict):
        return "présence complète"
    if stated.get("absent"):
        return "absent"
    arrive, leave = (
        datetime.fromisoformat(stated[key]).astimezone(tz) for key in ("arrive_at", "leave_at")
    )
    return f"arrivée {arrive:%H:%M}, départ {leave:%H:%M}"


def _occurrences(result: dict[str, Any]) -> str:
    """Which occurrences of a series a change is for (``scope``) and what it changes
    (``changed``), in words; nothing for a single item."""
    if (scope := result.get("scope")) is None:
        return ""
    fields = result.get("changed", ())
    changed = dict.fromkeys(_CHANGED[field] for field in fields if field in _CHANGED)
    return f", {_SCOPES[scope]}" + (f" : {', '.join(changed)}" if changed else "")


def _sessions(entity: dict[str, Any], changed: Collection[str]) -> str:
    """The new session lengths of an activity whose splitting changed, in words (#67)."""
    if "sessions" not in changed:
        return ""
    bounds = entity.get("session_minutes")
    return ", en un seul bloc" if bounds is None else f", séances de {bounds[1]} min au plus"


_REPORTED = {"done": "terminée", "partial": "faite en partie", "missed": "manquée"}
"""What a report says of an activity (``report_activity``, work said done), in a preview."""
_PER = {"day": "par jour", "week": "par semaine", "month": "par mois"}
"""The period of a recurring goal (``per``), in the words of a preview."""
_SCOPES = {"series": "toutes les occurrences à venir", "following": "celle-ci et les suivantes"}
"""Which occurrences of a series a change is for, in the words of a preview."""
_CHANGED = {
    "title": "titre",
    "duration_minutes": "durée",
    "start": "heure",
    "scheduling": "fixe ou flexible",
    "place_id": "lieu",
    "session_min": "séances",
    "session_max": "séances",
    "busy": "journée occupée ou non",
    "indoor": "intérieur ou extérieur",
    "late_allowed": "retard toléré",
    "notes": "notes",
}
"""What a change to a series changes (its journeys aside: ``_journeys``), in the words of a
preview."""


def _journeys(
    name: str, entity: dict[str, Any], changed: Collection[str], session: Session
) -> list[str]:
    """The journeys of a change to an activity, when not the default ones: those a creation
    leaves out and the place it leaves from, or those an update (``changed``: the fields it
    changes) removes or brings back and its new place of departure (``session``: to name
    it)."""
    label, ways = entity.get("title"), {"travel_to": "aller", "travel_back": "retour"}
    created, told = name == "create_event", set(changed)
    if created:  # what departs from the default journeys
        told = {key for key in ways if entity.get(key) is False}
        if entity.get("depart_from"):
            told.add("depart_place_id")
    lines = []
    for key, way in ways.items():
        done = "retiré" if entity.get(key) is False else "rétabli"
        if key in told:
            lines.append(
                f"Pas de trajet {way} ajouté pour « {label} »"
                if created
                else f"Trajet {way} {done} pour « {label} »"
            )
    if created and len(lines) == 2:
        lines = [f"Aucun trajet ajouté pour « {label} »"]
    if "depart_place_id" not in told:
        return lines
    if origin := entity.get("depart_from"):
        place = session.get(PlaceRow, origin)
        lines.append(
            f"Trajet vers « {label} » au départ de {origin if place is None else place.name}"
        )
    else:
        lines.append(f"Trajet vers « {label} » sans point de départ imposé")
    return lines
