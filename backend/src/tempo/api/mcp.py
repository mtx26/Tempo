"""Tempo's MCP server (``/mcp``, ARCHITECTURE.md §2, step 7.3.2): the operations of the
catalogue for Claude, with the same inputs, words and results as ``/v1/operations``. Streamable
HTTP without session state (each call its own transaction); Claude's token only (Lia's opens
its own server, ``api/lia.py``). The read
operations as they are; a change is never applied directly (user's decisions of 08/12): Claude
prepares a request (``propose_changes``) previewed like Lia's, and confirms it only after the
user's yes given to Claude (``confirm_changes``), within the validity of a preview."""

import hmac
import json
import logging
from typing import Any

from fastapi import FastAPI
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker
from starlette.types import Receive, Scope, Send

from tempo import __version__
from tempo.application.requests import (
    DecideIn,
    ProposeIn,
    active_requests,
    change_names,
    confirm,
    prepare,
)
from tempo.assistant.catalog import (
    CATALOG,
    OpContext,
    OpError,
    Strict,
    run_operation,
    tool_definitions,
    validation_detail,
)
from tempo.const import CLAUDE, PLAN_PROPOSAL_VALIDITY

ACTOR = CLAUDE
logger = logging.getLogger(__name__)


def token_client(tokens: dict[str, bytes], given: str) -> str | None:
    """The client whose token is ``given`` (constant-time comparison), ``None`` for an empty or
    unknown one: the one identification of ``/mcp`` and the REST API (``require_token``)."""
    if not given:
        return None
    raw = given.encode("latin-1", "replace")
    found = [client for client, token in tokens.items() if hmac.compare_digest(raw, token)]
    return found[0] if found else None


INSTRUCTIONS = (
    "Tempo plans the user's week. Read with the read tools. Changes are never applied "
    "directly: propose_changes previews them, show that preview to the user, then call "
    "confirm_changes only when the user's last message clearly agrees (approve) or refuses "
    "(not approve), first, before any other Tempo tool: any tool but propose_changes makes "
    "the waiting preview lapse (prepare all its changes again and show it). Never confirm on "
    "your own initiative. A preview stays valid "
    f"{PLAN_PROPOSAL_VALIDITY.seconds // 60} minutes."
)
REQUEST_TOOLS: dict[str, tuple[type[Strict], str]] = {
    "propose_changes": (
        ProposeIn,
        "Prepare changes as one request: each change is a catalogue operation that changes "
        "something (not plan_now), with its exact arguments (use identifiers from the read "
        "tools). They are run, re-planned when one changes the plan (not a reminder), "
        "previewed and rolled back: nothing is applied. "
        "A re-plan the user asks for goes in plan (previewed too, even alone). "
        "Returns the preview and the proposal_id that waits for the user's decision. A new "
        "request joins the one still waiting (another tool makes it lapse). A failing change "
        "stops the batch: nothing "
        "waits.",
    ),
    "confirm_changes": (
        DecideIn,
        "Record the user's decision on the request prepared with propose_changes, only after "
        "the user's explicit answer, before any other Tempo tool (any but propose_changes "
        "makes the preview lapse): approve applies the previewed changes (obsolete if the "
        "plan changed since, a session of the preview began or one under way ended, or one of "
        "its journeys left: prepare it again), refusing discards them. Only your own requests.",
    ),
}


def _propose_schema() -> dict[str, Any]:
    """``ProposeIn`` with each change spelled out. Claude gets no tool per change (nothing is
    applied directly), so their names and arguments are given here, or it guesses them (#74)."""
    schema = ProposeIn.model_json_schema()
    tools = {tool["name"]: tool for tool in tool_definitions()}
    changes = []
    for name in change_names():
        arguments = dict(tools[name]["input_schema"])
        schema["$defs"].update(arguments.pop("$defs", {}))
        changes.append(
            {
                "type": "object",
                "description": tools[name]["description"],
                "properties": {"name": {"const": name}, "arguments": arguments},
                "required": ["name", "arguments"],
                "additionalProperties": False,
            }
        )
    schema["$defs"]["Change"] = {"oneOf": changes}
    return schema


def _served() -> list[dict[str, Any]]:
    reads = [tool for tool in tool_definitions() if not CATALOG[tool["name"]].mutates]
    schemas = {"propose_changes": _propose_schema()}
    requests = [
        {
            "name": name,
            "description": text,
            "input_schema": schemas.get(name) or model.model_json_schema(),
        }
        for name, (model, text) in REQUEST_TOOLS.items()
    ]
    return sorted(reads + requests, key=lambda tool: tool["name"])


def mcp_manager(app: FastAPI) -> StreamableHTTPSessionManager:
    """The MCP server of ``app``: the read operations, each call run like
    ``POST /v1/operations/{name}`` (``run_operation``), and Claude's requests (``prepare``,
    ``confirm``), serialised in Claude's thread; each call in its own session, actor
    ``claude``."""
    served = {tool["name"] for tool in _served()}

    async def list_tools(_: Any, __: Any) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=tool["name"],
                    description=tool["description"],
                    inputSchema=tool["input_schema"],
                )
                for tool in _served()
            ]
        )

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        factory: sessionmaker[Session] = app.state.sessions
        with factory() as session, session.begin():
            ctx = OpContext(
                session=session,
                now=app.state.clock(),
                tz=app.state.timezone,
                actor=ACTOR,
                routing=getattr(app.state, "routing", None),
                user_id=ACTOR,  # Claude's requests wait in its own thread
            )
            if name not in REQUEST_TOOLS:
                # Tempo does not see Claude's messages: what Claude reads after its preview
                # (an agenda title) must not confirm it, so the preview lapses (#44).
                for request in active_requests(ctx):
                    request.expires_at = ctx.now
                return run_operation(ctx, name, arguments)
            # One request at a time in Claude's thread, as the turns of a thread of Lia.
            session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('conversation'), hashtext(:scope))"),
                {"scope": f"mcp:{ACTOR}"},
            )
            try:
                if name == "propose_changes":
                    reply = prepare(ctx, ProposeIn.model_validate(arguments))
                    told = {"status": reply.status, "text": reply.text}
                    if reply.proposal_id is not None:
                        told["proposal_id"] = reply.proposal_id
                    status = reply.status
                else:
                    status, said = confirm(ctx, DecideIn.model_validate(arguments))
                    told = {"status": status, "text": said}
            except (OpError, ValidationError) as exc:
                return {"ok": False, "error": validation_detail(exc)}
            if status == "interrupted":
                return {"ok": False, "error": told["text"]}
            return {"ok": True, "result": told}

    async def call_tool(_: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        if params.name not in served:
            outcome: dict[str, Any] = {"ok": False, "error": f"opération inconnue : {params.name}"}
        else:
            arguments = dict(params.arguments or {})
            try:
                outcome = await run_in_threadpool(call, params.name, arguments)
            except Exception:
                # As the REST API's 500: the detail stays in the log, not with the client.
                logger.exception("mcp tool=%s failed", params.name)
                outcome = {"ok": False, "error": "Internal Server Error"}
        if not outcome["ok"]:
            text = types.TextContent(type="text", text=str(outcome["error"]))
            return types.CallToolResult(content=[text], isError=True)
        result = jsonable_encoder(outcome["result"])
        text = types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))
        return types.CallToolResult(content=[text], structuredContent=result)

    server: Server[Any] = Server(
        "tempo",
        version=__version__,
        instructions=INSTRUCTIONS,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)


class McpClients:
    """The ASGI endpoint of ``/mcp``: the server of the client the bearer token names
    (constant-time comparison), Claude's or Lia's (``managers``), else 401; a known token of
    another client (``tokens``) is refused here (403)."""

    def __init__(
        self, tokens: dict[str, bytes], managers: dict[str, StreamableHTTPSessionManager]
    ) -> None:
        self.tokens, self.managers = tokens, managers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope.get("headers") or [])
        scheme, _, given = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        client = token_client(self.tokens, given.strip()) if scheme.lower() == "bearer" else None
        if client in self.managers:
            await self.managers[client].handle_request(scope, receive, send)
            return
        response = (
            JSONResponse({"detail": "token not allowed here"}, status_code=403)
            if client is not None
            else JSONResponse(
                {"detail": "invalid or missing token"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        )
        await response(scope, receive, send)
