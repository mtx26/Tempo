"""Operation routes (bearer token required, mounted in ``api.app``), and what the turn of a
conversation shares with them (idempotency, the thread's lock, the reply), served to Lia by
``api.lia``: Tempo calls no model, Lia holds the conversation (ARCHITECTURE.md §2, §4).

- ``GET /v1/operations`` / ``POST /v1/operations/{name}``: the typed operation catalogue for
  authenticated clients (same validation and rules as the conversation). An ``Idempotency-Key``
  header makes a mutation safe to retry. The services the token authorises write their own
  elements (``source`` + ``external_id``) through the same operations; the OpenAPI schema
  (``GET /v1/openapi.json``, ``api.app``) documents each operation with its input.
- ``POST /v1/changes`` / ``POST /v1/changes/{proposal_id}``: a change made by hand in Home
  Assistant (issue #77), applied at once unless its preview must be shown, then the decision on
  that preview.
"""

import hashlib
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from pydantic.json_schema import models_json_schema
from sqlalchemy import text
from sqlalchemy.orm import Session

from tempo.api.location import SessionDep
from tempo.application.requests import (
    Change,
    DecideIn,
    Reply,
    apply_together,
    run_change,
    settle,
    submit,
)
from tempo.assistant.catalog import (
    CATALOG,
    OpContext,
    OpError,
    tool_definitions,
    validation_detail,
)
from tempo.const import IDEMPOTENCY_RETENTION, PAGE, SERVICE_SOURCES
from tempo.db.models import ProposalRow, column_length
from tempo.db.store import get_setting, set_setting
from tempo.planning.history import words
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
    outcome, _ = run_change(_context(request, session, client), name, body)
    if not outcome["ok"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, outcome["error"])
    if key is not None:
        remember_response(session, key, fingerprint, outcome)
    return outcome


class ChangesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    changes: list[Change] = Field(min_length=1)
    at_once: bool = Field(
        default=False, description="Never previewed: the calendar's form, which shows none"
    )


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approve: bool


@router.post("/changes")
def make_changes(body: ChangesIn, request: Request, session: SessionDep) -> dict[str, Any]:
    ctx = _by_hand(request, session)
    try:
        if body.at_once:
            return _made(ctx, Reply("", status="completed"), apply_together(ctx, body.changes))
        return _made(ctx, *submit(ctx, body.changes))
    except (OpError, ValidationError) as exc:
        raise _refusal(exc) from exc


@router.post("/changes/{proposal_id}")
def decide_changes(
    proposal_id: uuid.UUID, body: DecisionIn, request: Request, session: SessionDep
) -> dict[str, Any]:
    ctx = _by_hand(request, session)
    try:
        return _made(ctx, *settle(ctx, DecideIn(proposal_id=proposal_id, approve=body.approve)))
    except (OpError, ValidationError) as exc:
        raise _refusal(exc) from exc


def _by_hand(request: Request, session: Session) -> OpContext:
    """The page's own thread, one request at a time."""
    thread_scope(session, PAGE, PAGE)
    ctx = _context(request, session, request.state.client)
    ctx.user_id = PAGE
    return ctx


def _refusal(exc: OpError | ValidationError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, validation_detail(exc))


def _made(ctx: OpContext, reply: Reply, change: uuid.UUID | None) -> dict[str, Any]:
    """What the page shows: the change made, in the history's words, or the preview to decide."""
    if reply.proposal_id is not None:
        return {
            "status": reply.status,
            "proposal_id": reply.proposal_id,
            "text": reply.text,
            "problems": reply.problems,
            "days": reply.display[0]["data"]["days"],
        }
    if change is None:
        return {"status": reply.status, "text": reply.text}
    said = words(ctx.session, change)
    return {"status": reply.status, "change_id": str(change), "text": said}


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


def conversation_payload(body: ConversationIn) -> dict[str, Any]:
    """What an idempotency key of a turn is kept for (``idempotency``)."""
    payload = body.model_dump(mode="json")
    if body.user_id == "tempo":
        payload.pop("user_id")
    return payload


def thread_scope(session: Session, user_id: str, conversation_id: str) -> str:
    """The key of a conversation thread, its lock taken: one call of a turn at a time in a
    thread, whichever agent it comes from."""
    # A stable, unambiguous key serializing the calls of turns in the same thread.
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
