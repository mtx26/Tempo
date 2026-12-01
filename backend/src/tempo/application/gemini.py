"""Gemini on Google Cloud Vertex AI as the model of the conversation (``ChatModel``).

Only this adapter knows the provider: the conversation and its requests do not import it
(import contract of ``backend/pyproject.toml``, ARCHITECTURE.md §3)."""

import json
import time
from dataclasses import dataclass
from typing import Any

import httpx2
from sqlalchemy.orm import Session

from tempo.ai.llm import log_usage, selected_model
from tempo.application.conversation import (
    SYSTEM,
    LLMUnavailableError,
    ModelTurn,
    ToolCall,
    ToolLoopAssistant,
    dump_result,
)
from tempo.application.requests import CONTROL_TOOLS
from tempo.assistant.catalog import tool_definitions

VERTEX_ACCESS_DENIED = "accès Vertex AI refusé (compte de service)"
"""Reason reported when Vertex AI refuses the service account (HTTP 401/403, token refresh)."""

GEMINI_BLOCKED = frozenset(
    {"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "RECITATION", "IMAGE_SAFETY"}
)
"""Finish reasons meaning the model declined: a refusal (reported to the user, with the honest
account of what was already done)."""


@dataclass(slots=True)
class GeminiConversation:
    contents: list[Any]
    model: str


class GeminiChat:
    def __init__(self, client: Any, default_model: str) -> None:
        from google.genai import types

        self._client = client
        self._types = types
        self._default_model = default_model
        """Deployment default; the model chosen in Home Assistant is read per request."""
        # Built once, in catalogue order: every request starts with the same instructions and
        # tools, which Gemini's implicit context cache reuses (measured: most input tokens cached).
        self._tools = [
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name=t["name"],
                        description=t["description"],
                        parameters_json_schema=inline_refs(t["input_schema"]),
                    )
                    for t in [
                        *tool_definitions(),
                        *(
                            {
                                "name": name,
                                "description": description,
                                "input_schema": model.model_json_schema(),
                            }
                            for name, (model, description) in CONTROL_TOOLS.items()
                        ),
                    ]
                ]
            )
        ]

    def open(
        self, session: Session, history: list[dict[str, str]], text: str
    ) -> GeminiConversation:
        types = self._types
        contents = [
            types.Content(
                role="model" if h["role"] == "assistant" else "user",
                parts=[types.Part.from_text(text=h["content"])],
            )
            for h in history
        ]
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=text)]))
        return GeminiConversation(contents, selected_model(session, self._default_model))

    def step(self, conversation: GeminiConversation, seconds: float) -> ModelTurn:
        from google.auth import exceptions as auth_errors
        from google.genai import errors

        types = self._types
        config = types.GenerateContentConfig(
            system_instruction=SYSTEM,
            tools=self._tools,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            # Enough reasoning to notice a missing or ambiguous value before acting.
            thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MEDIUM),
            http_options=types.HttpOptions(timeout=int(seconds * 1000)),
        )
        started = time.monotonic()
        try:
            response = self._client.models.generate_content(
                model=conversation.model, contents=conversation.contents, config=config
            )
        except errors.ClientError as exc:
            if exc.code in (401, 403):
                raise LLMUnavailableError(VERTEX_ACCESS_DENIED) from exc
            if exc.code == 429:
                raise LLMUnavailableError("quota LLM atteint") from exc
            raise LLMUnavailableError(f"erreur LLM {exc.code}") from exc
        except errors.APIError as exc:
            raise LLMUnavailableError(f"erreur LLM {exc.code}") from exc
        except auth_errors.RefreshError as exc:  # Vertex AI token refresh refused
            raise LLMUnavailableError(VERTEX_ACCESS_DENIED) from exc
        # The token refresh runs inside the request: google-auth reports its network failure
        # as TransportError, not as an httpx2 error.
        except (httpx2.HTTPError, OSError, auth_errors.TransportError) as exc:
            raise LLMUnavailableError("LLM injoignable") from exc
        log_usage("conversation", conversation.model, response, started)
        feedback = getattr(response, "prompt_feedback", None)
        if feedback is not None and feedback.block_reason:
            return ModelTurn([], refused=True)
        candidate = (response.candidates or [None])[0]
        if candidate is None:
            return ModelTurn([], refused=True)
        reason = str(getattr(candidate.finish_reason, "name", candidate.finish_reason or ""))
        if reason == "MAX_TOKENS":
            return ModelTurn([], truncated=True)
        if candidate.content is None:
            return ModelTurn([], refused=True)
        if reason in GEMINI_BLOCKED:
            return ModelTurn([], refused=True)
        conversation.contents.append(candidate.content)  # unchanged: keeps thought signatures
        parts = candidate.content.parts or []
        calls = [
            ToolCall(
                p.function_call.id or p.function_call.name,
                p.function_call.name,
                dict(p.function_call.args or {}),
            )
            for p in parts
            if p.function_call is not None and p.function_call.name
        ]
        text = "\n".join(p.text for p in parts if p.text and not p.thought).strip()
        return ModelTurn(calls, text)

    def add_results(
        self, conversation: GeminiConversation, results: list[tuple[ToolCall, dict[str, Any]]]
    ) -> None:
        types = self._types
        conversation.contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=call.id if call.id != call.name else None,
                            name=call.name,
                            response=json.loads(dump_result(outcome)),
                        )
                    )
                    for call, outcome in results
                ],
            )
        )


def inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """JSON Schema with ``$ref`` to ``$defs`` resolved in place (Pydantic emits them for nested
    models; function declarations are safest without references)."""
    defs = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return resolve(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    resolved: dict[str, Any] = resolve(schema)
    return resolved


def build_assistant(client: Any | None, default_model: str) -> ToolLoopAssistant | None:
    """The conversation over a Gemini client (None: no LLM configured)."""
    return None if client is None else ToolLoopAssistant(GeminiChat(client, default_model))
