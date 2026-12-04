"""Gemini access on Vertex AI: configuration and a real client whose token cannot be refreshed
(no network)."""

import json
import socket
from pathlib import Path
from typing import Any

import pytest

from tempo.ai.llm import build_gemini_client
from tempo.application.conversation import LLMUnavailableError
from tempo.application.gemini import GeminiChat, GeminiConversation
from tempo.config import LlmSettings

MODEL = "gemini-model-under-test"


def settings(**values: Any) -> LlmSettings:
    return LlmSettings(_env_file=None, **values)


def service_account_file(folder: Path) -> Path:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    pem = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )
    key = folder / "sa.json"
    key.write_text(
        json.dumps(
            {
                "type": "service_account",
                "project_id": "tempo-project",
                "private_key_id": "test",
                "private_key": pem,
                "client_email": "tempo@tempo-project.iam.gserviceaccount.com",
                "client_id": "1",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        ),
        encoding="utf-8",
    )
    return key


def test_incomplete_settings_mean_no_llm(tmp_path: Path) -> None:
    key = service_account_file(tmp_path)
    assert build_gemini_client(settings()) is None
    no_project = settings(vertex_credentials_file=key)
    assert build_gemini_client(no_project) is None
    no_key = settings(
        vertex_project_id="tempo-project",
        llm_model=MODEL,
        vertex_credentials_file=tmp_path / "absent.json",
    )
    assert build_gemini_client(no_key) is None


def test_complete_settings_build_a_vertex_client(tmp_path: Path) -> None:
    complete = settings(
        vertex_project_id="tempo-project",
        llm_model=MODEL,
        vertex_credentials_file=service_account_file(tmp_path),
    )
    client = build_gemini_client(complete)
    assert client is not None and client.vertexai


def test_vertex_token_refresh_outage_is_an_announced_outage(tmp_path: Path) -> None:
    """A real Vertex AI client refreshes its service-account token inside the request: with the
    token endpoint unreachable (closed local port), google-auth raises TransportError, which the
    conversation's adapter reports as Gemini unreachable."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    key = service_account_file(tmp_path)
    info = json.loads(key.read_text(encoding="utf-8"))
    key.write_text(
        json.dumps({**info, "token_uri": f"http://127.0.0.1:{port}/token"}), encoding="utf-8"
    )
    client = build_gemini_client(
        settings(vertex_project_id="tempo-project", llm_model=MODEL, vertex_credentials_file=key)
    )
    with pytest.raises(LLMUnavailableError, match="injoignable"):
        GeminiChat(client, MODEL).step(GeminiConversation(["x"], MODEL), 5)


def test_default_model_is_configurable() -> None:
    assert settings().llm_model == "gemini-3.5-flash-lite"
    assert settings(llm_model="gemini-3.5-flash").llm_model == "gemini-3.5-flash"
    with pytest.raises(ValueError):
        settings(llm_model="Bad Model!")
