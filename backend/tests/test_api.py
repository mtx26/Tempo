from fastapi.testclient import TestClient

from tempo import __version__
from tempo.api.app import _problems, create_app
from tempo.config import Settings

TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"


def make_client() -> TestClient:
    return TestClient(create_app(Settings(api_token=TOKEN)))


def test_health_is_public_and_reports_ok() -> None:
    response = make_client().get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_status_requires_token() -> None:
    assert make_client().get("/v1/status").status_code == 401


def test_status_rejects_wrong_token() -> None:
    response = make_client().get("/v1/status", headers={"Authorization": "Bearer " + "w" * 40})
    assert response.status_code == 401


def test_status_rejects_non_bearer_scheme() -> None:
    response = make_client().get("/v1/status", headers={"Authorization": f"Basic {TOKEN}"})
    assert response.status_code == 401


def test_status_with_valid_token_returns_version_and_timezone() -> None:
    response = make_client().get("/v1/status", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    body = response.json()
    assert body["timezone"] == "Europe/Brussels"
    assert body["version"] == __version__


def test_openapi_schema_is_served_behind_the_token_only() -> None:
    client = make_client()
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/v1/openapi.json").status_code == 401
    schema = client.get("/v1/openapi.json", headers={"Authorization": f"Bearer {TOKEN}"}).json()
    # Each operation with its input: what a service sends is documented.
    create = schema["paths"]["/v1/operations/create_event"]["post"]
    assert create["requestBody"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/EventIn"
    }
    event = schema["components"]["schemas"]["EventIn"]["properties"]
    assert {"source", "external_id", "suggested_day", "after"} <= set(event)
    assert "/v1/operations/delete_event" in schema["paths"]
    assert "/v1/operations/{name}" not in schema["paths"]


def test_lowercase_bearer_scheme_is_accepted() -> None:
    response = make_client().get("/v1/status", headers={"Authorization": f"bearer {TOKEN}"})
    assert response.status_code == 200


def test_unauthorized_response_never_contains_token() -> None:
    response = make_client().get("/v1/status", headers={"Authorization": f"Basic {TOKEN}"})
    assert TOKEN not in response.text
    assert all(TOKEN not in value for value in response.headers.values())


HA, COACHBOX, CLAUDE = ("A" + TOKEN[1:], "C" + TOKEN[1:], "K" + TOKEN[1:])


def service_client() -> TestClient:
    settings = Settings(api_token=TOKEN, ha_token=HA, coachbox_token=COACHBOX, claude_token=CLAUDE)
    return TestClient(create_app(settings))


def test_each_service_token_opens_only_its_own_use() -> None:
    """One token per service (user's decision of 07/12): Home Assistant and the shared token
    open the API; coachbox only writes and reads its elements (create_event, delete_event,
    list_activities with its source, #42); Claude's token opens nothing of the REST API (only
    /mcp, tests/integration/test_mcp.py)."""
    client = service_client()
    for token in (TOKEN, HA):
        assert client.get("/v1/status", headers={"Authorization": f"Bearer {token}"}).is_success
    for token in (COACHBOX, CLAUDE):
        denied = client.get("/v1/status", headers={"Authorization": f"Bearer {token}"})
        assert denied.status_code == 403
        assert token not in denied.text
    other = client.post(
        "/v1/operations/get_schedule",
        json={"source": "coach"},
        headers={"Authorization": f"Bearer {COACHBOX}"},
    )
    assert other.status_code == 403  # its reads: tests/integration/test_services.py


def test_without_the_shared_token_only_dedicated_tokens_open_the_api() -> None:
    """Issue #33: no shared token configured, Home Assistant's own token opens the API."""
    client = TestClient(create_app(Settings(ha_token=HA)))
    assert client.get("/v1/status", headers={"Authorization": f"Bearer {HA}"}).is_success
    assert client.get("/v1/status", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401


def test_problems_name_what_is_configured_and_failing() -> None:
    """Issue #20: a feed that is not served is a problem, a degraded one is not."""
    healthy = {
        "postgresql": {"status": "ok", "jobs": [{"name": "replan", "status": "ok"}]},
        "worker": {"status": "active"},
        "motis": {"status": "unconfigured"},
        "gtfs_realtime": {"status": "unconfigured", "feeds": {}},
    }
    assert _problems(healthy) == []
    unreachable = {**healthy, "gtfs_realtime": {"status": "unavailable", "reachable": False}}
    assert _problems(unreachable) == ["Relais temps réel indisponible"]
    feeds = {
        "tec/gtfs-rt-trip-updates": {"state": "degraded"},
        "delijn/gtfs-rt-trip-updates": {"state": "invalid"},
        "nmbssncb/gtfs-rt-alerts": {"state": "stale"},
    }
    relay = {"status": "degraded", "feeds": feeds}
    assert _problems({**healthy, "gtfs_realtime": relay}) == [
        "Horaires temps réel De Lijn indisponibles",
        "Alertes temps réel SNCB indisponibles",
    ]
