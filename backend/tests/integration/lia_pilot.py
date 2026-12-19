"""The conversation corpus driven by Lia's own loop (issue #32: Tempo calls no model, Lia holds
the conversation). Lia is the ``lia`` project of the maison repository, installed with the
tests: ``TEMPO_TEST_LIA_REPO=<maison> uv run --with-editable <maison>/lia pytest``; without it
the corpus is skipped (``conftest.pilot``).

Lia's loop and Gemini adapter run as in Lia, over the turn kept call by call
(``ProtocolTurn``: what Tempo's MCP server runs for each call, ``api.lia``) instead of HTTP; the
scripted Gemini client answers Lia's asynchronous calls. Its reply is Tempo's ``Reply``, as the
tests read it."""

import asyncio
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
from lia.gemini import GeminiChat
from lia.loop import LLMUnavailableError
from lia.loop import ToolLoopAssistant as LiaLoop
from lia.server import Tools

from tempo.api.assistant import ConversationIn, conversation_response, thread_scope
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
from tempo.assistant.catalog import OpContext

__all__ = ["LLMUnavailableError", "LiaAssistant", "ProtocolTurn", "converse"]
MODEL = "gemini-model-under-test"


class ProtocolTurn:
    """A turn kept by its client between calls (``requests.turn_call``), in this process: its
    state goes through JSON at each call, as between Lia and Tempo's MCP server (``api.lia``),
    without HTTP."""

    def __init__(self, ctx: OpContext, text: str) -> None:
        self._ctx = ctx
        self._prompt, state = start_turn(ctx, text)
        self._state = json.loads(state.model_dump_json())

    def prompt(self) -> str:
        return self._prompt

    def act(self, name: str, arguments: dict[str, Any], calls: int) -> dict[str, Any] | Reply:
        state = TurnState.model_validate(self._state)
        outcome, state = turn_call(self._ctx, state, name, arguments, calls)
        self._state = json.loads(state.model_dump_json())
        return outcome

    def finish(self, text: str, said: list[str]) -> Reply:
        return end_turn(self._ctx, TurnState.model_validate(self._state), text, said)

    def abort(self, reason: str) -> Reply:
        return interrupt_turn(self._ctx, TurnState.model_validate(self._state), reason)


@dataclass
class AsyncModels:
    """The scripted ``client.models`` answering Lia's ``client.aio.models``."""

    models: Any

    async def generate_content(self, **kwargs: Any) -> Any:
        return self.models.generate_content(**kwargs)


class LiaTurn:
    """``ProtocolTurn`` as Lia's ``TurnPort``: a reply ends the turn."""

    def __init__(self, turn: ProtocolTurn) -> None:
        self._turn = turn
        self._ended = False

    def prompt(self) -> str:
        return self._turn.prompt()

    def ended(self) -> bool:
        return self._ended

    async def act(self, call: Any, calls: int) -> Any:
        outcome = self._turn.act(call.name, call.arguments, calls)
        self._ended = isinstance(outcome, Reply)
        return outcome

    async def finish(self, text: str, said: list[str]) -> Reply:
        return self._turn.finish(text, said)

    async def abort(self, reason: str) -> Reply:
        return self._turn.abort(reason)


class LiaAssistant:
    """What the tests call ``assistant()``: ``reply(ctx, text, history)`` by Lia's loop with
    Tempo's instructions and tools, as Lia receives them from Tempo's MCP server. ``chat``: a
    model of Lia's ``ChatModel`` protocol in place of the scripted Gemini client. A model that
    cannot answer leaves nothing of the turn (Lia reports the outage)."""

    def __init__(self, client: Any = None, *, chat: Any = None, **options: Any) -> None:
        self._tools = Tools(SERVICE, model_tools(), frozenset({"decide_proposal"}), leads=True)
        if chat is None:
            aio = SimpleNamespace(models=AsyncModels(client.models))
            chat = GeminiChat(SimpleNamespace(aio=aio), self._tools, MODEL)
        self._chat = chat
        self._options = options

    def reply(self, ctx: OpContext, text: str, history: list[dict[str, str]]) -> Reply:
        before = len(ctx.changed)
        try:
            with ctx.session.begin_nested():
                loop = LiaLoop(self._chat, first=self._tools.first, **self._options)
                turn = LiaTurn(ProtocolTurn(ctx, text))
                reply: Reply = asyncio.run(loop.reply(turn, history))
                return reply
        except LLMUnavailableError:
            del ctx.changed[before:]
            raise


def converse(api: TestClient, body: dict[str, Any]) -> dict[str, Any]:
    """One message of the user as Lia delivers it: the reply (``lia/reply``) of the turn run by
    ``api.app.state.assistant`` under the thread's lock, in its own transaction; Lia's answer
    when the model is unavailable (nothing of the turn kept)."""
    state = api.app.state  # type: ignore[attr-defined]
    asked = ConversationIn.model_validate(body)
    with state.sessions() as session, session.begin():
        thread_scope(session, asked.user_id, asked.conversation_id)
        ctx = OpContext(
            session=session,
            now=state.clock(),
            tz=state.timezone,
            actor="assistant",
            routing=getattr(state, "routing", None),
            user_id=asked.user_id,
            conversation_id=asked.conversation_id,
        )
        try:
            if state.assistant is None:  # Lia without a model
                raise LLMUnavailableError("Gemini n'est pas configuré")
            reply = state.assistant.reply(ctx, asked.text, [])
        except LLMUnavailableError as exc:
            return {  # Lia's own answer: nothing changed
                "reply": f"Je ne peux pas traiter la demande pour l'instant : {exc}. Rien n'a "
                "été modifié ; réessayez dans un moment.",
                "used_llm": False,
                "operations": [],
                "changed": False,
                "status": "interrupted",
                "error": "llm_unavailable",
            }
        return conversation_response(reply, ctx)
