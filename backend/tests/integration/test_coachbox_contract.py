"""Contract test: the REAL coachbox client (``coachbox/src/coachbox/tempo.py`` of the neighbour
repository, built with the element of ``coachbox.coach``) against the REAL backend (uvicorn +
PostgreSQL).

Requires TEMPO_TEST_DATABASE_URL and TEMPO_TEST_COACHBOX_REPO (path of the coachbox repository);
SKIPPED otherwise. Catches any drift between the two repositories (path, payload, outcomes,
statuses): created, unchanged, updated, proposed, deleted, refused (422) and unavailable.
"""

import importlib.util
import os
import socket
import sys
import threading
import time
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from datetime import time as clock
from pathlib import Path
from typing import Any

import httpx2
import pytest
import uvicorn
from sqlalchemy.engine import Engine

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.const import MAX_NOTES_CHARS
from tests.integration.conftest import reset

COACHBOX_REPO = os.environ.get("TEMPO_TEST_COACHBOX_REPO")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not COACHBOX_REPO, reason="TEMPO_TEST_COACHBOX_REPO not set: contract not tested"
    ),
]
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
COACHBOX = "C" + TOKEN[1:]
"""coachbox's own token (one token per service): it writes only the elements of its source."""


def load_coachbox() -> tuple[Any, Any]:
    """The real ``coachbox.coach`` and ``coachbox.tempo`` modules. ``coachbox.mail`` (IMAP and
    python-docx, not installed here) is replaced by a stub: ``coach`` only uses its ``Mail`` type
    in an annotation."""
    assert COACHBOX_REPO is not None
    folder = Path(COACHBOX_REPO) / "src" / "coachbox"
    package = types.ModuleType("coachbox")
    package.__path__ = [str(folder)]
    sys.modules["coachbox"] = package
    mail = types.ModuleType("coachbox.mail")
    mail.Mail = object  # type: ignore[attr-defined]
    sys.modules["coachbox.mail"] = mail
    for name in ("coach", "tempo"):
        spec = importlib.util.spec_from_file_location(f"coachbox.{name}", folder / f"{name}.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"coachbox.{name}"] = module
        spec.loader.exec_module(module)
    return sys.modules["coachbox.coach"], sys.modules["coachbox.tempo"]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def server(database_url: str, engine: Engine) -> Iterator[str]:
    port = free_port()
    app = create_app(Settings(api_token=TOKEN, coachbox_token=COACHBOX, database_url=database_url))
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not instance.started and time.monotonic() < deadline:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    instance.should_exit = True
    thread.join(timeout=10)
    reset(engine)


def test_every_coachbox_call_matches_the_backend(server: str) -> None:
    coach, tempo_module = load_coachbox()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    # A Wednesday of next week, whatever the day the test runs: the training is flexible in its
    # week, which is still to come.
    today = datetime.now(UTC).date()
    day = today - timedelta(days=today.weekday()) + timedelta(days=9)

    def element(**changes: Any) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "kind": "training",
            "title": "Footing",
            "day": day,
            "week": None,
            "start_time": clock(18, 0),
            "duration_minutes": 60,
            "notes": "10' d'échauffement puis 3 x 10' allure semi",
            "replaces": None,
        } | changes
        return dict(coach.element("m1#2", coach.Session(**fields), day, []))

    service = {"Authorization": f"Bearer {COACHBOX}"}
    with (
        httpx2.Client(base_url=server, headers=headers, timeout=60.0) as http,
        httpx2.Client(base_url=server, headers=service, timeout=60.0) as own,
    ):
        tempo = tempo_module.Tempo(own)
        # Its token writes only its own elements: another source, or none, is forbidden.
        alien = {**element(), "source": "other"}
        assert own.post("/v1/operations/create_event", json=alien).status_code == 403
        mine = {k: v for k, v in element().items() if k not in {"source", "external_id"}}
        assert own.post("/v1/operations/create_event", json=mine).status_code == 403

        def operation(name: str, **arguments: Any) -> Any:
            response = http.post(f"/v1/operations/{name}", json=arguments)
            assert response.status_code == 200, response.text
            return response.json()["result"]

        def coach_activities() -> list[dict[str, Any]]:
            found = operation("list_activities")["activities"]
            return [a for a in found if a.get("source") == coach.SOURCE]

        assert coach.SOURCE == "coach"
        assert tempo.create(element()) == "created"
        (created,) = coach_activities()
        assert created["title"] == "Footing" and created["duration_minutes"] == 60
        assert tempo.create(element()) == "unchanged"
        assert tempo.create(element(duration_minutes=75)) == "updated"
        assert [a["duration_minutes"] for a in coach_activities()] == [75]

        # The user changed the element in the conversation's operations: the coach's next
        # version is proposed, not written.
        activity_id = coach_activities()[0]["id"]
        operation("update_event", activity_id=activity_id, notes="ma version")
        assert tempo.create(element(duration_minutes=90)) == "proposed"
        (kept,) = coach_activities()
        assert kept["duration_minutes"] == 75 and kept["notes"] == "ma version"
        assert len(operation("list_proposals")["proposals"]) == 1

        # Refused (422): the reason of the backend travels in the exception, nothing changes.
        with pytest.raises(tempo_module.RefusedError) as refused:
            tempo.create(element(notes="n" * (MAX_NOTES_CHARS + 1)))
        assert str(refused.value) not in ("", "None") and "notes" in str(refused.value)
        assert len(coach_activities()) == 1

        # Removal: the element the user changed is kept (told), an unchanged one is deleted.
        tempo.delete("m1#2")
        assert len(coach_activities()) == 1
        tempo.create(
            element(title="Fractionné", day=day + timedelta(days=1)) | {"external_id": "m1#3"}
        )
        assert len(coach_activities()) == 2
        tempo.delete("m1#3")
        assert [a["title"] for a in coach_activities()] == ["Footing"]
        tempo.delete("m1#3")  # already absent: not an error

    # Not available: a rejected token (HTTP 401) and a server that does not answer.
    wrong = {"Authorization": "Bearer x" * 6}
    with (
        httpx2.Client(base_url=server, headers=wrong) as bad,
        pytest.raises(tempo_module.TempoUnavailableError, match="HTTP 401"),
    ):
        tempo_module.Tempo(bad).create(element())
    with (
        httpx2.Client(base_url=f"http://127.0.0.1:{free_port()}", headers=headers) as down,
        pytest.raises(tempo_module.TempoUnavailableError, match="Tempo:"),
    ):
        tempo_module.Tempo(down).delete("m1#2")
