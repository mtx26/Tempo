"""Conversation and operation routes (bearer token required, mounted in ``api.app``).

- ``POST /v1/conversation``: the natural-language interface used by Home Assistant (text or
  voice). The Gemini assistant runs catalogue operations and records the user's own decision on
  a waiting request (``decide_proposal``, outside the catalogue); when Gemini is unavailable
  (not configured, outage, refusal) the error is reported to the user as is: there is no second
  conversational path. Planning and background jobs never depend on it.
- ``GET /v1/operations`` / ``POST /v1/operations/{name}``: the typed operation catalogue for
  authenticated clients (same validation and rules as the assistant). An ``Idempotency-Key``
  header makes a mutation safe to retry. The services the token authorises write their own
  elements (``source`` + ``external_id``) through the same operations; the OpenAPI schema
  (``GET /v1/openapi.json``, ``api.app``) documents each operation with its input.
"""

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import models_json_schema
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from tempo.api.location import SessionDep
from tempo.application.conversation import LLMUnavailableError, ToolLoopAssistant
from tempo.application.requests import Reply
from tempo.assistant.catalog import CATALOG, OpContext, run_operation, tool_definitions
from tempo.const import HISTORY_TURNS, HISTORY_WINDOW, IDEMPOTENCY_RETENTION, SERVICE_SOURCES
from tempo.db.models import ConversationTurnRow, ProposalRow, column_length
from tempo.db.store import get_setting, set_setting
from tempo.transport.routing import RoutingProvider

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/v1")
IdempotencyKey = Annotated[str | None, Header()]


def _context(request: Request, session: Any, actor: str) -> OpContext:
    routing: RoutingProvider | None = getattr(request.app.state, "routing", None)
    return OpContext(
        session=session,
        now=request.app.state.clock(),
        tz=request.app.state.timezone,
        actor=actor,
        routing=routing,
    )


@router.get("/operations")
def list_operations() -> list[dict[str, Any]]:
    """The model's tools (same order, same exclusions), each with its ``mutates`` flag."""
    return [
        {
            "name": tool["name"],
            "description": tool["description"],
            "mutates": CATALOG[tool["name"]].mutates,
            "input_schema": tool["input_schema"],
        }
        for tool in tool_definitions()
    ]


def document_operations(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` (FastAPI's OpenAPI) with one path per catalogue operation, its input model as
    the request body, in place of the generic ``/v1/operations/{name}``."""
    models = sorted({op.model for op in CATALOG.values()}, key=lambda model: model.__name__)
    refs, definitions = models_json_schema(
        [(model, "validation") for model in models], ref_template="#/components/schemas/{model}"
    )
    schema.setdefault("components", {}).setdefault("schemas", {}).update(definitions["$defs"])
    generic = schema["paths"].pop("/v1/operations/{name}")["post"]
    for op in sorted(CATALOG.values(), key=lambda op: op.name):
        body = {"application/json": {"schema": refs[(op.model, "validation")]}}
        schema["paths"][f"/v1/operations/{op.name}"] = {
            "post": {
                **generic,
                "summary": op.name,
                "description": op.description,
                "operationId": op.name,
                "parameters": [
                    p for p in generic["parameters"] if p["in"] == "header" and op.mutates
                ],
                "requestBody": {"required": True, "content": body},
                "responses": {
                    **generic["responses"],
                    "422": {"description": 'Refused: {"detail": "<the reason, in French>"}'},
                },
            }
        }
    return schema


@router.post("/operations/{name}")
def call_operation(
    name: str,
    body: dict[str, Any],
    request: Request,
    session: SessionDep,
    idempotency_key: IdempotencyKey = None,
) -> dict[str, Any]:
    operation = CATALOG.get(name)
    if operation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown operation")
    client: str = request.state.client
    if client in SERVICE_SOURCES and body.get("source") != SERVICE_SOURCES[client]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "token not allowed for this source")
    key = fingerprint = None
    if idempotency_key and operation.mutates:
        key, fingerprint, previous = idempotency(session, name, idempotency_key, body)
        if previous is not None:
            return previous
    outcome = run_operation(_context(request, session, client), name, body)
    if not outcome["ok"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, outcome["error"])
    if key is not None:
        remember_response(session, key, fingerprint, outcome)
    return outcome


def idempotency(
    session: Session, operation: str, identifier: str, body: dict[str, Any]
) -> tuple[str, str, dict[str, Any] | None]:
    digest = hashlib.sha256(f"{operation}:{identifier}".encode()).hexdigest()[:40]
    key = f"idem:{digest}"
    fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return key, fingerprint, remembered(session, key, fingerprint)


def remembered(session: Session, key: str, fingerprint: str | None) -> dict[str, Any] | None:
    """The response kept for ``key`` (``idempotency``), ``None`` if none is kept or it expired;
    409 if it was kept for another payload."""
    # A retry waits for the response and writes to commit together.
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
    previous = get_setting(session, key)
    if previous is None or (
        datetime.now(UTC) - datetime.fromisoformat(previous["at"]) >= IDEMPOTENCY_RETENTION
    ):
        return None
    if previous.get("fingerprint") != fingerprint:
        raise HTTPException(status.HTTP_409_CONFLICT, "idempotency key already used")
    return dict(previous["response"])


def remember_response(
    session: Session, key: str, fingerprint: str | None, response: dict[str, Any]
) -> None:
    stored = {"at": datetime.now(UTC).isoformat(), "fingerprint": fingerprint, "response": response}
    set_setting(session, key, json.loads(json.dumps(stored, default=str)))


class ConversationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1)
    conversation_id: str = Field(
        default="default", min_length=1, max_length=column_length(ProposalRow.conversation_id)
    )
    user_id: str = Field(
        default="tempo", min_length=1, max_length=column_length(ProposalRow.user_id)
    )


def _history(session: Session, scope: str, now: datetime) -> list[dict[str, str]]:
    rows = list(
        session.scalars(
            select(ConversationTurnRow)
            .where(
                ConversationTurnRow.conversation_id == scope,
                ConversationTurnRow.created_at >= now - HISTORY_WINDOW,
            )
            .order_by(ConversationTurnRow.created_at.desc())
            .limit(HISTORY_TURNS)
        )
    )
    turns = [{"role": r.role, "content": r.content} for r in reversed(rows)]
    while turns and turns[0]["role"] != "user":
        turns.pop(0)  # the API requires the first message to be the user's
    return turns


def _remember(session: Session, scope: str, role: str, content: str) -> None:
    session.add(
        ConversationTurnRow(
            conversation_id=scope,
            role=role,
            content=content,
            created_at=datetime.now(UTC),
        )
    )
    session.flush()


@router.post("/conversation")
def conversation(
    body: ConversationIn,
    request: Request,
    session: SessionDep,
    idempotency_key: IdempotencyKey = None,
) -> dict[str, Any]:
    key = fingerprint = None
    if idempotency_key:
        payload = conversation_payload(body)
        key, fingerprint, previous = idempotency(session, "conversation", idempotency_key, payload)
        if previous is not None:
            return previous
    ctx = _context(request, session, "assistant")
    ctx.user_id = body.user_id
    ctx.conversation_id = body.conversation_id
    scope = thread_scope(session, body.user_id, body.conversation_id)
    assistant: ToolLoopAssistant | None = getattr(request.app.state, "assistant", None)
    if assistant is None:
        return _unavailable("assistant Gemini non configuré (compte de service Vertex AI)")
    history = _history(session, scope, ctx.now)
    try:
        reply = assistant.reply(ctx, body.text, history)
    except LLMUnavailableError as exc:
        logger.warning("assistant unavailable: %s", exc)
        return _unavailable(str(exc))
    response = conversation_response(reply, ctx)
    _remember(session, scope, "user", body.text)
    _remember(session, scope, "assistant", response["reply"])
    if key is not None:
        remember_response(session, key, fingerprint, response)
    return response


def conversation_payload(body: ConversationIn) -> dict[str, Any]:
    """What an idempotency key of a turn is kept for (``idempotency``)."""
    payload = body.model_dump(mode="json")
    if body.user_id == "tempo":
        payload.pop("user_id")
    return payload


def thread_scope(session: Session, user_id: str, conversation_id: str) -> str:
    """The key of a conversation thread (history), its lock taken: one turn or call of a turn
    at a time in a thread, whichever agent it comes from."""
    # A stable, unambiguous key for both history and serialization of turns in the same thread.
    scope = "scope:" + hashlib.sha256(json.dumps([user_id, conversation_id]).encode()).hexdigest()
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('conversation'), hashtext(:scope))"),
        {"scope": scope},
    )
    return scope


def conversation_response(reply: Reply, ctx: OpContext) -> dict[str, Any]:
    """The response of a turn, as Home Assistant reads it."""
    response: dict[str, Any] = {
        "reply": reply.text,
        "used_llm": True,
        "operations": reply.operations,
        "changed": bool(ctx.changed),
        "status": reply.status,
    }
    if reply.proposal_id is not None:
        response["proposal_id"] = reply.proposal_id
    if reply.draft_id is not None:
        response["draft_id"] = reply.draft_id
    if reply.display:
        response["display"] = reply.display
    return response


def _unavailable(reason: str) -> dict[str, Any]:
    """Gemini could not answer: nothing was changed, the user is told so."""
    return {
        "reply": f"Je ne peux pas traiter la demande pour l'instant : {reason}. Rien n'a été "
        "modifié ; réessayez dans un moment.",
        "used_llm": False,
        "operations": [],
        "changed": False,
        "status": "interrupted",
        "error": "llm_unavailable",
    }
