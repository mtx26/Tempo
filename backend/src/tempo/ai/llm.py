"""Gemini on Google Cloud Vertex AI (the only provider), for the conversation.

``build_gemini_client``: Google Gen AI SDK on Vertex AI, service-account credentials
(``tempo_gcp_credentials``), billed by the Google Cloud project; ``None`` when Vertex AI is not
configured (the conversation then reports that Gemini is unavailable). The models of the project
(``list_models``), the one chosen in Home Assistant (``selected_model``) and the usage line of
each call (``log_usage``) are shared by the conversation's adapter and the API.
"""

import logging
import time
from typing import Any

from sqlalchemy.orm import Session

from tempo.config import LlmSettings
from tempo.const import LLM_MODEL_SETTING
from tempo.db.store import get_setting

logger = logging.getLogger(__name__)

NOT_TEXT_MODELS = (
    "tts",
    "image",
    "embedding",
    "live",
    "transcribe",
    "translate",
    "audio",
    "banana",
    "omni",
    "-exp-",
)
"""Name fragments of Gemini models that are not plain text-generation/tool-use models."""
VERTEX_SCOPES = ("https://www.googleapis.com/auth/cloud-platform",)


def build_gemini_client(settings: LlmSettings) -> Any | None:
    """Google Gen AI client on Vertex AI, or None when the project id or the service-account
    key file is missing (logged: Tempo then works without LLM, nothing is guessed)."""
    path = settings.vertex_credentials_file
    if settings.vertex_project_id is None or not path.is_file():
        logger.warning(
            "LLM disabled: Vertex AI needs TEMPO_VERTEX_PROJECT_ID and the service-account "
            "key file (secret tempo_gcp_credentials)"
        )
        return None
    from google import genai
    from google.oauth2 import service_account

    credentials = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(path), scopes=list(VERTEX_SCOPES)
    )
    return genai.Client(
        vertexai=True,
        project=settings.vertex_project_id,
        location=settings.vertex_region,
        credentials=credentials,
    )


def log_usage(purpose: str, model: str, response: Any, started: float) -> None:
    """One line per model call: tokens (prompt, of which served from Gemini's implicit cache,
    output, thinking) and latency. Never the prompt, the answer or tool arguments."""
    usage = getattr(response, "usage_metadata", None)

    def count(name: str) -> int:
        return int(getattr(usage, name, None) or 0)

    logger.info(
        "llm usage purpose=%s model=%s latency_ms=%d prompt=%d cached=%d output=%d thoughts=%d",
        purpose,
        model,
        round((time.monotonic() - started) * 1000),
        count("prompt_token_count"),
        count("cached_content_token_count"),
        count("candidates_token_count"),
        count("thoughts_token_count"),
    )


def selectable_models(names: list[str]) -> list[str]:
    """Gemini text-generation models (2.x and later) among ``names``, sorted."""
    keep = {
        name
        for name in names
        if name.startswith("gemini-")
        and not name.startswith("gemini-1.")
        and not any(fragment in name for fragment in NOT_TEXT_MODELS)
    }
    return sorted(keep)


def list_models(client: Any) -> list[str]:
    """Selectable Gemini models visible to the Vertex AI project."""
    listed = client.models.list(config={"query_base": True, "page_size": 100})
    return selectable_models([str(m.name).rsplit("/", 1)[-1] for m in listed])


def selected_model(session: Session, default: str) -> str:
    """The model chosen in Home Assistant, else the deployment default."""
    value = get_setting(session, LLM_MODEL_SETTING)
    return value if isinstance(value, str) and value else default
