"""Read-only iCalendar feeds of the published plan (subscribed by a phone calendar app):
« Planning Tempo », « Trajets Tempo » (issue #28) and « Entraînements Tempo » (issue #38)."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from icalendar import Calendar
from pydantic import SecretStr
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.api.app import create_app
from tempo.api.calendar_feed import to_ical
from tempo.config import Settings
from tempo.planning.service import replan
from tests.integration.conftest import class_rows, reset
from tests.integration.test_planning_service import NOW, TZ, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
API_TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
FEED_TOKEN = "Zp4Rk8Wn2Qx6Tb1Mv5Jc9Hd3Ls7Gf0YaEu"
FEEDS = ("planning", "trajets", "entrainements")


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def client(database_url: str, calendar_token: str | None = None) -> TestClient:
    feed = None if calendar_token is None else SecretStr(calendar_token)
    settings = Settings(
        api_token=SecretStr(API_TOKEN), database_url=SecretStr(database_url), calendar_token=feed
    )
    app = create_app(settings)
    app.state.clock = lambda: NOW
    return TestClient(app)


def feeds(api: TestClient) -> dict[str, Calendar]:
    """Every feed by path name, each a valid calendar."""
    out = {}
    for name in FEEDS:
        response = api.get(f"/calendar/{FEED_TOKEN}/{name}.ics")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/calendar")
        assert API_TOKEN not in response.text and FEED_TOKEN not in response.text
        out[name] = Calendar.from_ical(response.content)
    return out


def test_feeds_publish_only_what_tempo_creates_each_item_in_one_calendar(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    """Issues #28 and #38: the journeys alone, the trainings alone, and the rest of the plan (a
    race included); an imported class is used to plan but never published again; no event in two
    feeds; each journey linked to its activity."""
    with sessions() as s:
        seed(s)
        replan(s, FakeRouting(), NOW, TZ, reason="test")
        classes = {f"activity:{row.id}@tempo" for row in class_rows(s)}
        s.commit()
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        calendars = feeds(api)
    planning, trips, trainings = (list(calendars[n].walk("VEVENT")) for n in FEEDS)
    assert [str(calendars[n]["X-WR-CALNAME"]) for n in FEEDS] == [
        "Planning Tempo",
        "Trajets Tempo",
        "Entraînements Tempo",
    ]
    assert any(str(e["SUMMARY"]).startswith("Étude : ") for e in planning)  # study blocks
    kinds = {str(e.decoded("CATEGORIES")[0]) for e in planning}
    assert kinds == {"study", "race"}, kinds  # no class: provenance, not title
    assert classes and not classes & {str(e["UID"]) for e in planning}
    assert trips and {str(e.decoded("CATEGORIES")[0]) for e in trips} == {"travel"}
    # A training, its instructions as its whole description.
    assert [(str(e["SUMMARY"]), str(e["DESCRIPTION"])) for e in trainings] == [
        ("Fractionné", "6 x 800 m")
    ]
    uids = [str(e["UID"]) for e in planning + trips + trainings]
    assert len(uids) == len(set(uids)) and all(u.endswith("@tempo") for u in uids)
    for event in planning + trips + trainings:
        start, end = event.decoded("DTSTART"), event.decoded("DTEND")
        assert end > start
        assert NOW - timedelta(days=15) < end and start < NOW + timedelta(days=61)
    # Each journey: its activity (a class, which is in no feed of Tempo, or a published item).
    related = {str(e["RELATED-TO"]) for e in trips if "RELATED-TO" in e}
    assert related and related <= classes | set(uids), related
    assert related & classes  # the journey to a class: only the journey is published
    # Title: only the lines to take; description: departure and arrival, one line per step
    # (``describe_travel``, Home Assistant's text too).
    assert {str(e["SUMMARY"]) for e in trips} == {"BUS"}
    details = [str(e.get("DESCRIPTION", "")) for e in trips]
    assert all(d.startswith("Départ ") for d in details), details
    assert any("  Bus" in d and "de a à b" in d for d in details), details
    assert not any("+00:00" in d or "UTC" in d for d in details)  # local times only


def test_a_day_without_journey_gives_a_valid_empty_feed(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        calendars = feeds(api)
    assert [list(c.walk("VEVENT")) for c in calendars.values()] == [[], [], []]
    assert str(calendars["trajets"]["VERSION"]) == "2.0"


def test_a_journey_after_midnight_and_across_the_change_of_time_keeps_its_instants() -> None:
    """Times are written in UTC: a journey leaving before midnight, the night clocks go
    forward (Brussels, 28/03/2027), arrives at the right instant."""
    leave = datetime(2027, 3, 27, 23, 40, tzinfo=TZ)
    arrive = datetime(2027, 3, 28, 3, 10, tzinfo=TZ)  # summer time: +02:00
    item = {"type": "travel", "id": "travel:x", "title": "Trajet", "legs": []}
    item |= {"start": leave.isoformat(), "end": arrive.isoformat(), "status": "routed"}
    [event] = Calendar.from_ical(to_ical([item], NOW, TZ)).walk("VEVENT")
    assert event.decoded("DTSTART") == datetime(2027, 3, 27, 22, 40, tzinfo=UTC)
    assert event.decoded("DTEND") == datetime(2027, 3, 28, 1, 10, tzinfo=UTC)
    assert event.decoded("DTEND") - event.decoded("DTSTART") == timedelta(hours=2, minutes=30)


def test_wrong_or_missing_token_reveals_nothing(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        assert api.get("/calendar/not-the-token/planning.ics").status_code == 404
        assert api.get(f"/calendar/{API_TOKEN}/trajets.ics").status_code == 404  # not this token
        assert api.get(f"/calendar/{FEED_TOKEN}/other.ics").status_code == 404
        assert api.get(f"/calendar/{FEED_TOKEN}.ics").status_code == 404  # the former feed
    with client(database_url) as api:  # feed not configured: the route does not exist
        assert api.get(f"/calendar/{FEED_TOKEN}/planning.ics").status_code == 404


def test_a_tap_on_the_phone_subscribes_to_a_feed(
    sessions: sessionmaker[Session], database_url: str
) -> None:
    """Home Assistant keeps only https links (its markdown drops ``webcal:``): its options link
    to ``<feed>.webcal``, which sends the phone to the feed in ``webcal:``, where iOS offers to
    subscribe (user's request of 21/12). The same token guards it."""
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        for name in FEEDS:
            response = api.get(
                f"https://tempo.example/calendar/{FEED_TOKEN}/{name}.webcal",
                follow_redirects=False,
            )
            assert response.status_code == 302, response.text
            assert response.headers["location"] == (
                f"webcal://tempo.example/calendar/{FEED_TOKEN}/{name}.ics"
            )
        for path in (f"{API_TOKEN}/planning", f"{FEED_TOKEN}/other"):
            assert api.get(f"/calendar/{path}.webcal", follow_redirects=False).status_code == 404


def test_home_assistant_gets_the_feed_paths_with_its_service_token(database_url: str) -> None:
    auth = {"Authorization": f"Bearer {API_TOKEN}"}
    with client(database_url, calendar_token=FEED_TOKEN) as api:
        assert api.get("/v1/status").status_code == 401
        assert api.get("/v1/status", headers=auth).json()["calendar_paths"] == {
            name: f"/calendar/{FEED_TOKEN}/{name}.ics" for name in FEEDS
        }
    with client(database_url) as api:
        assert api.get("/v1/status", headers=auth).json()["calendar_paths"] is None
