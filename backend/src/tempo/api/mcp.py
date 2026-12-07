"""Tempo's MCP server (``/mcp``, ARCHITECTURE.md §2, step 7.3.2): the operations of the
catalogue for Claude, with the same inputs, words and results as ``/v1/operations``. Streamable
HTTP without session state (each call its own transaction); Claude's token only. Step S2: the
read operations; the changes come with the user's decisions on how Claude applies them."""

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
from sqlalchemy.orm import Session, sessionmaker
from starlette.types import Receive, Scope, Send

from tempo import __version__
from tempo.assistant.catalog import CATALOG, OpContext, run_operation, tool_definitions

ACTOR = "claude"
logger = logging.getLogger(__name__)


def token_client(tokens: dict[str, bytes], given: str) -> str | None:
    """The client whose token is ``given`` (constant-time comparison), ``None`` for an empty or
    unknown one: the one identification of ``/mcp`` and the REST API (``require_token``)."""
    if not given:
        return None
    raw = given.encode("latin-1", "replace")
    found = [client for client, token in tokens.items() if hmac.compare_digest(raw, token)]
    return found[0] if found else None


def _served() -> list[dict[str, Any]]:
    return [tool for tool in tool_definitions() if not CATALOG[tool["name"]].mutates]


def mcp_manager(app: FastAPI) -> StreamableHTTPSessionManager:
    """The MCP server of ``app``: its tools are the read operations, each call run like
    ``POST /v1/operations/{name}`` (``run_operation``) in its own session, actor ``claude``."""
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
            )
            return run_operation(ctx, name, arguments)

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
        "tempo", version=__version__, on_list_tools=list_tools, on_call_tool=call_tool
    )
    return StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)


class ClaudeOnly:
    """The ASGI endpoint of ``/mcp``: Claude's bearer token (constant-time comparison), else 401;
    a known token of another client (``tokens``) is refused here (403)."""

    def __init__(self, tokens: dict[str, bytes], manager: StreamableHTTPSessionManager) -> None:
        self.tokens, self.manager = tokens, manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = dict(scope.get("headers") or [])
        scheme, _, given = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
        client = token_client(self.tokens, given.strip()) if scheme.lower() == "bearer" else None
        if client == ACTOR:
            await self.manager.handle_request(scope, receive, send)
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
