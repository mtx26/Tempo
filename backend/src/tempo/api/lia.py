"""Tempo's MCP server for Lia (``/mcp`` with Lia's token, ARCHITECTURE.md §2): Lia holds the
conversation with its model, Tempo keeps every rule of the turn and calls no model.

Lia receives the instructions (``SERVICE``: no identity, Lia keeps its own) and the model's tools
(``model_tools``), plus the turn's own tools (``_meta`` ``lia/protocol``, never given to the
model): ``start_turn``, ``end_turn`` and ``interrupt_turn``. ``decide_proposal`` carries
``lia/first``: Lia runs it before the other calls of an answer, and Tempo refuses it after the
model's first answer, or when Lia does not say which answer it is (``lia/answer``, from 1: the
model may have read another server since).

The turn is kept by Lia between calls (``requests.turn_call``): ``start_turn`` gives the
model's prompt and ``lia/turn``; each call gives ``lia/turn`` back with ``lia/calls`` (calls in
the model's answer) and receives the outcome the model reads with the next ``lia/turn``. A call
that ends the turn, ``end_turn`` and ``interrupt_turn`` receive ``lia/reply``: the reply Home
Assistant reads (``conversation_response``), kept for the idempotency key given to
``start_turn``. Each call is its own transaction under the lock of the thread
(``thread_scope``); a turn that never ends leaves nothing."""

import json
import logging
import uuid
from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session, sessionmaker

from tempo import __version__
from tempo.api.assistant import (
    ConversationIn,
    conversation_payload,
    conversation_response,
    idempotency,
    remember_response,
    remembered,
    thread_scope,
)
from tempo.application import questions
from tempo.application.conversation import SERVICE
from tempo.application.requests import (
    Reply,
    TurnState,
    end_turn,
    interrupt_turn,
    model_tools,
    start_turn,
    turn_call,
)
from tempo.assistant.catalog import OpContext, OpError, Strict, validation_detail
from tempo.const import LIA
from tempo.db.models import ActivityRow, ReminderRow

ACTOR = "assistant"
"""The actor of the conversation's changes; Lia's own answer in a review is ``LIA``'s."""
TURN, CALLS, ANSWER, REPLY = "lia/turn", "lia/calls", "lia/answer", "lia/reply"
logger = logging.getLogger(__name__)


class StartIn(ConversationIn):
    idempotency_key: str | None = Field(
        default=None, min_length=1, description="Home Assistant's, relayed: same key, same reply."
    )


class EndIn(Strict):
    text: str = Field(min_length=1, description="The model's answer.")
    said: list[str] = Field(
        default_factory=list,
        description="Ignored (#8, 19/12): Tempo no longer adds an open question to the answer. "
        "Accepted while Lia still sends it.",
    )


class InterruptIn(Strict):
    reason: str = Field(min_length=1, description="Why the turn stops, as the user hears it.")


class InboxIn(Strict):
    pass


class ReviewIn(Strict):
    item: dict[str, Any] = Field(description="An item of the inbox, as served (its id read).")


PROTOCOL: dict[str, tuple[type[Strict] | type[ConversationIn], str]] = {
    "start_turn": (StartIn, "Start a turn: the user's message as the model receives it."),
    "end_turn": (EndIn, "End the turn with the model's answer: Tempo's reply."),
    "interrupt_turn": (InterruptIn, "Stop the turn (out of time, an answer cut or empty)."),
    "inbox": (InboxIn, "The questions and problems not yet handed over to Lia."),
    "start_review": (ReviewIn, "Start the review of an item, without the user."),
}


class LiaTurnState(TurnState):
    user_id: str  # always given by ``start_turn``


class KeptTurn(Strict):
    """``lia/turn``: the turn's state, its instant and its idempotency key."""

    state: LiaTurnState
    now: datetime
    key: str | None = None
    fingerprint: str | None = None


class KeptCall(BaseModel):
    """The ``_meta`` of a call of the turn (other keys of the client ignored)."""

    turn: KeptTurn = Field(alias=TURN)
    calls: int = Field(default=1, ge=1, alias=CALLS)
    answer: int | None = Field(default=None, ge=1, alias=ANSWER)
    """The model's answer in the turn, from 1: a decision is taken in the first (#44); not
    given, a decision is refused."""


def _marks(name: str) -> dict[str, Any] | None:
    if name == "decide_proposal":
        return {"lia/first": True}
    return {"lia/review": True} if name in questions.REVIEW_TOOLS else None


def _tools() -> list[types.Tool]:
    served = [
        types.Tool(
            name=tool["name"],
            description=tool["description"],
            inputSchema=tool["input_schema"],
            meta=_marks(tool["name"]),
        )
        for tool in model_tools()
    ]
    answer = types.Tool(  # a review's answer, never given in a conversation (Lia)
        name=questions.ANSWER_TOOL,
        description=questions.ANSWER,
        inputSchema=questions.Answer.model_json_schema(),
        meta={"lia/first": True, "lia/proofs": True},
    )
    return [*served, answer] + [
        types.Tool(
            name=name,
            description=text,
            inputSchema=model.model_json_schema(),
            meta={"lia/protocol": True},
        )
        for name, (model, text) in PROTOCOL.items()
    ]


def lia_manager(app: FastAPI) -> StreamableHTTPSessionManager:
    """The MCP server of ``app`` for Lia, actor ``assistant``."""

    def context(
        session: Session, now: datetime, user_id: str | None, thread: str, actor: str = ACTOR
    ) -> OpContext:
        return OpContext(
            session=session,
            now=now,
            tz=app.state.timezone,
            actor=actor,
            routing=getattr(app.state, "routing", None),
            user_id=user_id,
            conversation_id=thread,
        )

    def start(session: Session, arguments: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
        body = StartIn.model_validate(arguments)
        asked = ConversationIn.model_validate(body.model_dump(exclude={"idempotency_key"}))
        key = fingerprint = None
        if body.idempotency_key is not None:  # the key's lock, then the thread's: as the route
            payload = conversation_payload(asked)
            key, fingerprint, previous = idempotency(
                session, "conversation", body.idempotency_key, payload
            )
            if previous is not None:
                return previous, {REPLY: previous}
        thread_scope(session, asked.user_id, asked.conversation_id)
        ctx = context(session, app.state.clock(), asked.user_id, asked.conversation_id)
        found = questions.of_thread(session, asked.conversation_id)
        if found is not None and asked.text.strip() in found.choices:  # a button, no model
            reply, note = questions.press(ctx, found, asked.text.strip())
            notes = [] if note is None else [note]  # none: the trip's notification says it
            response = conversation_response(reply, ctx) | {"used_llm": False, "notify": notes}
            if key is not None:
                remember_response(session, key, fingerprint, response)
            return response, {REPLY: response}
        prompt, state = start_turn(ctx, asked.text)
        if found is not None:
            prompt = f"{questions.context(found)}\n{prompt}"
        kept = KeptTurn(state=state.model_dump(), now=ctx.now, key=key, fingerprint=fingerprint)
        return {"prompt": prompt}, {TURN: kept.model_dump(mode="json")}

    def review(
        session: Session, name: str, arguments: dict[str, Any], kept: Any
    ) -> tuple[Any, dict[str, Any]]:
        """A call of a review, without the user (``questions``)."""
        if name == "start_review":
            item_id = str(ReviewIn.model_validate(arguments).item.get("id", ""))
            started = questions.start_review(context(session, app.state.clock(), None, ""), item_id)
            if isinstance(started, dict):
                return started, {REPLY: started}
            prompt, state = started
            return {"prompt": prompt}, {TURN: state.model_dump(mode="json")}
        state = questions.Review.model_validate(kept)
        ctx = context(session, state.now, None, "", LIA)
        if name in ("end_turn", "interrupt_turn"):
            if name == "interrupt_turn":
                state = state.model_copy(update={"answer": None})
            reply = questions.end_review(ctx, state)
            return reply, {REPLY: reply}
        outcome, after = questions.review_call(ctx, state, name, arguments)
        return outcome, {TURN: after.model_dump(mode="json")}

    def call(
        name: str, arguments: dict[str, Any], meta: dict[str, Any]
    ) -> tuple[Any, dict[str, Any]]:
        factory: sessionmaker[Session] = app.state.sessions
        with factory() as session, session.begin():
            if name == "start_turn":
                return start(session, arguments)
            if name == "inbox":
                return {"items": [found.served() for found in questions.inbox(session)]}, {}
            held = meta.get(TURN)
            if name == "start_review" or (isinstance(held, dict) and "review" in held):
                return review(session, name, arguments, held)
            given = KeptCall.model_validate(meta)
            kept, state = given.turn, given.turn.state
            if kept.key is not None and (
                previous := remembered(session, kept.key, kept.fingerprint)
            ):
                return previous, {REPLY: previous}  # the turn already ended (a retry)
            thread_scope(session, state.user_id, state.conversation_id)
            ctx = context(session, kept.now, state.user_id, state.conversation_id)
            if name == "end_turn":
                body = EndIn.model_validate(arguments)
                reply = end_turn(ctx, state, body.text)
            elif name == "interrupt_turn":
                reply = interrupt_turn(ctx, state, InterruptIn.model_validate(arguments).reason)
            else:
                outcome, after = turn_call(ctx, state, name, arguments, given.calls, given.answer)
                if not isinstance(outcome, Reply):
                    turn = kept.model_copy(update={"state": after})
                    return outcome, {TURN: turn.model_dump(mode="json")}
                reply = outcome
            response = conversation_response(reply, ctx)
            if notes := confirmed_reminders(ctx):
                response["notify"] = notes
            if kept.key is not None:
                remember_response(session, kept.key, kept.fingerprint, response)
            return response, {REPLY: response}

    async def list_tools(_: Any, __: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=_tools())

    async def call_tool(_: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        meta = dict(params.meta or {})
        try:
            result, more = await run_in_threadpool(
                call, params.name, dict(params.arguments or {}), meta
            )
        except (OpError, ValidationError) as exc:
            return _error(validation_detail(exc))
        except HTTPException as exc:  # an idempotency key given for another message
            return _error(str(exc.detail))
        except Exception:
            logger.exception("mcp lia tool=%s failed", params.name)
            return _error("Internal Server Error")
        encoded = jsonable_encoder(result)
        text = types.TextContent(type="text", text=json.dumps(encoded, ensure_ascii=False))
        return types.CallToolResult(content=[text], structuredContent=encoded, meta=more)

    server: Server[Any] = Server(
        "tempo-lia",
        version=__version__,
        instructions=SERVICE,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)


def confirmed_reminders(ctx: OpContext) -> list[dict[str, Any]]:
    """What Lia sends through the home's notification gateway (``script.notifier``) for the
    reminders the turn really created: those of a request the person confirmed (a preview is
    undone, so it leaves none). One note per reminder, only in this reply (Lia never sends it
    again); the reminder itself is still sent at its time by the worker and Tempo's integration.
    """
    notes: list[dict[str, Any]] = []
    for value in ctx.created:
        row = ctx.session.get(ReminderRow, value)
        if row is None or row.status != "active":
            continue
        if row.remind_at is not None:
            when = f"le {row.remind_at.astimezone(ctx.tz):%d/%m à %H:%M}"
            when += ", puis selon sa récurrence" if row.rrule else ""
        else:
            target = ctx.session.get(ActivityRow, uuid.UUID(row.target_id or ""))
            title = "l'activité" if target is None else f"« {target.title} »"
            when = f"{row.offset_minutes} min avant {title}"
        notes.append(
            {
                "title": "Rappel programmé",
                "message": f"{row.message} : {when}.",
                "sujet": "rappel",
                "urgence": "info",
                "data": {"tag": f"tempo_reminder_set_{row.id}"},
            }
        )
    return notes


def _error(detail: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=detail)], isError=True)
