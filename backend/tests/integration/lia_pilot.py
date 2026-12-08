"""The conversation corpus driven by Lia's own loop (``TEMPO_TEST_LIA_REPO``: the ``lia``
project of the maison repository, installed with ``uv run --with-editable <repo>/lia``).

Lia's loop and Gemini adapter run as in Lia, over the turn kept call by call
(``ProtocolTurn``, what Tempo's MCP server runs for each call) instead of HTTP; the scripted
Gemini client answers Lia's asynchronous calls. Its reply is Tempo's ``Reply``, as the tests
read it."""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from lia.gemini import GeminiChat as LiaChat
from lia.loop import LLMUnavailableError as LiaUnavailable
from lia.loop import ToolLoopAssistant as LiaLoop
from lia.tempo import Tools

from tempo.ai.llm import selected_model
from tempo.application.conversation import SERVICE, LLMUnavailableError, ProtocolTurn
from tempo.application.requests import Reply, model_tools
from tempo.assistant.catalog import OpContext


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
        outcome = self._turn.act(call, calls)
        self._ended = isinstance(outcome, Reply)
        return outcome

    async def finish(self, text: str, said: list[str]) -> Reply:
        return self._turn.finish(text, said)

    async def abort(self, reason: str) -> Reply:
        return self._turn.abort(reason)


class LiaAssistant:
    """What the tests call ``assistant()``: ``reply(ctx, text, history)``."""

    def __init__(self, client: Any, default_model: str, **options: Any) -> None:
        options.pop("turns", None)
        self._client = SimpleNamespace(aio=SimpleNamespace(models=AsyncModels(client.models)))
        self._default = default_model
        self._options = options

    def reply(self, ctx: OpContext, text: str, history: list[dict[str, str]]) -> Reply:
        tools = Tools(SERVICE, model_tools(), frozenset({"decide_proposal"}))
        chat = LiaChat(self._client, tools, selected_model(ctx.session, self._default))
        before = len(ctx.changed)
        try:
            with ctx.session.begin_nested():
                loop = LiaLoop(chat, first=tools.first, **self._options)
                turn = LiaTurn(ProtocolTurn(ctx, text))
                reply: Reply = asyncio.run(loop.reply(turn, history))
                return reply
        except LiaUnavailable as exc:
            del ctx.changed[before:]
            raise LLMUnavailableError(str(exc)) from exc
