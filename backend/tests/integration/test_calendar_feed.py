"""Read-only iCalendar feed of the published plan (subscribed by a phone calendar app)."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from icalendar import Calendar
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.config import Settings
from tempo.db.models import Base
from tempo.planning.service import replan
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
API_TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
FEED_TOKEN = "Zp4Rk8Wn2Qx6Tb1Mv5Jc9Hd3Ls7Gf0YaEu"


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


def client(database_url: str, calendar_token: str | None = None) -> TestClient:
    feed = None if calendar_token is None else SecretStr(calendar_token)
    settings = Settings(
        api_token=SecretStr(API_TOKEN), database_url=SecretStr(database_url), calendar_token=feed
    )
    app = create_app(settings)
    app.state.clock = lambda: NOW
    return TestClient(app)


def test_feed_lists_the_published_plan(sessions: sessionmaker[Session], database_url: str) -> None:
    with sessions() as s:
        seed(s)
        replan(s, FakeRouting(), NOW, TZ, reason="test")
        s.commit()
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        response = api.get(f"/calendar/{FEED_TOKEN}.ics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/calendar")
    calendar = Calendar.from_ical(response.content)
    events = list(calendar.walk("VEVENT"))
    assert events, "the published plan has items"
    titles = {str(e["SUMMARY"]) for e in events}
    assert any(t.startswith("Étude : ") for t in titles)  # study blocks
    uids = [str(e["UID"]) for e in events]
    assert len(uids) == len(set(uids)) and all(u.endswith("@tempo") for u in uids)
    for event in events:
        start, end = event.decoded("DTSTART"), event.decoded("DTEND")
        assert end > start
        assert NOW - timedelta(days=15) < end and start < NOW + timedelta(days=61)
    assert str(calendar["X-WR-CALNAME"]) == "Tempo"
    # Classes are left out: the phone already subscribes to the university calendar.
    assert "CATEGORIES:class" not in response.text
    trips = [e for e in events if "CATEGORIES:travel" in e.to_ical().decode()]
    assert trips, "journeys are in the feed"
    # Title: only the lines to take; description: one short line per leg.
    assert {str(e["SUMMARY"]) for e in trips} == {"BUS"}
    details = [str(e.get("DESCRIPTION", "")) for e in trips]
    assert any(d.startswith("BUS ") and " a → " in d and " b" in d for d in details), details
    assert not any("+00:00" in d or "UTC" in d for d in details)  # local times only
    assert API_TOKEN not in response.text and FEED_TOKEN not in response.text


def test_wrong_or_missing_token_reveals_nothing(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        assert api.get("/calendar/not-the-token.ics").status_code == 404
        assert api.get(f"/calendar/{API_TOKEN}.ics").status_code == 404  # API token is not it
        for _ in range(12):
            api.get("/calendar/guess.ics")
        locked = api.get(f"/calendar/{FEED_TOKEN}.ics")
        assert locked.status_code == 429  # repeated guesses lock the client out
    with client(database_url) as api:  # feed not configured: the route does not exist
        assert api.get(f"/calendar/{FEED_TOKEN}.ics").status_code == 404


def test_feed_guesses_do_not_lock_the_api_out(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    """Behind the Cloudflare tunnel every public request has the same client address: noise on
    /calendar/ must not lock Home Assistant out of the API, nor the reverse."""
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        for _ in range(12):
            api.get("/calendar/guess.ics")
        assert api.get(f"/calendar/{FEED_TOKEN}.ics").status_code == 429
        assert api.get("/v1/status", headers=auth).status_code == 200
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        for _ in range(12):
            api.get("/v1/status", headers={"Authorization": f"Bearer {'wrong' * 8}"})
        assert api.get("/v1/status", headers=auth).status_code == 429
        assert api.get(f"/calendar/{FEED_TOKEN}.ics").status_code == 200


def test_calendar_token_must_differ_from_the_api_token() -> None:
    with pytest.raises(ValueError, match="calendar_token"):
        Settings(api_token=SecretStr(API_TOKEN), calendar_token=SecretStr(API_TOKEN))


def test_home_assistant_gets_the_feed_path_with_its_service_token(database_url: str) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        assert api.get("/v1/status").status_code == 401
        assert api.get("/v1/status", headers=auth).json()["calendar_path"] == (
            f"/calendar/{FEED_TOKEN}.ics"
        )
    with client(database_url) as api:
        assert api.get("/v1/status", headers=auth).json()["calendar_path"] is None
