"""The conversation without Gemini configured, on a REAL PostgreSQL: the outage is reported as
is and nothing changes."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.const import WORK_CATEGORIES
from tempo.db.models import ActivityRow
from tests.integration.conftest import reset

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def clean(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


@pytest.fixture
def api(database_url: str, clean: sessionmaker[Session]) -> Iterator[TestClient]:
    with TestClient(create_app(Settings(api_token=TOKEN, database_url=database_url))) as client:
        yield client


def test_conversation_without_gemini_reports_the_error_and_changes_nothing(
    api: TestClient, clean: sessionmaker[Session]
) -> None:
    """No deterministic conversational path: the outage is reported as is."""
    response = api.post("/v1/conversation", json={"text": "ajoute 5h de maths"}, headers=AUTH)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["used_llm"] is False and result["error"] == "llm_unavailable"
    assert result["changed"] is False and "Rien n'a été modifié" in result["reply"]
    with clean() as s:
        assert (
            list(s.scalars(select(ActivityRow).where(ActivityRow.kind.in_(WORK_CATEGORIES)))) == []
        )
