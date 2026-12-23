"""What Home Assistant reads for the tablet and Lia (issue #22): the first departure of today
and of tomorrow (advised time, steps, freshness, « no journey » told apart from « failing »),
the home it leaves from, and the class changes with a stable identifier."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.db.models import JobRunRow
from tempo.planning.service import replan
from tempo.planning.views import summary
from tests.integration.conftest import class_rows, reset, sync_classes
from tests.integration.test_worker import class_events, configure
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def planned(
    sessions: sessionmaker[Session], feed: list[dict[str, Any]], now: datetime
) -> dict[str, Any]:
    """``feed`` synchronised and planned at ``now``: the summary Home Assistant reads."""
    sync_classes(sessions, feed, now, TZ)
    with sessions() as s:
        replan(s, FakeRouting(), now, TZ, reason="test")
        s.commit()
        return summary(s, now, TZ)


def local(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(TZ)


def test_an_evening_journey_then_tomorrow_s_first_departure(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    now = datetime(2026, 12, 8, 17, tzinfo=TZ)
    feed = class_events(
        ("eve@u", "20261208T190000", "20261208T210000", "Auditoire A.1"),
        ("mor@u", "20261209T100000", "20261209T120000", "Auditoire A.1"),
    )
    days = planned(sessions, feed, now)["departures"]
    today, tomorrow = days["today"], days["tomorrow"]
    assert today["status"] == "planned" and local(today["leave_at"]).date().day == 8
    assert local(today["leave_at"]) < datetime(2026, 12, 8, 19, tzinfo=TZ)
    assert today["event_title"] == "Analyse" and today["home"] == {"id": "home", "name": "Kot"}
    assert tomorrow["status"] == "planned" and tomorrow["date"] == "2026-12-09"
    assert datetime(2026, 12, 9, tzinfo=TZ) <= local(tomorrow["leave_at"])
    assert local(tomorrow["arrive_at"]) <= datetime(2026, 12, 9, 10, tzinfo=TZ)
    assert tomorrow["steps"] and {"mode", "from", "to", "start", "end"} <= set(tomorrow["steps"][0])
    assert tomorrow["computed_at"] and tomorrow["plan_failing"] is False
    assert tomorrow["activity_ref"].startswith("activity:")


def test_no_journey_is_told_apart_from_a_failing_computation(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    now = datetime(2026, 12, 8, 17, tzinfo=TZ)
    with sessions() as s:  # never planned: failing, never « no journey »
        assert {d["status"] for d in summary(s, now, TZ)["departures"].values()} == {"unavailable"}
    days = planned(sessions, class_events(), now)["departures"]
    assert days["today"]["status"] == days["tomorrow"]["status"] == "none"
    assert days["tomorrow"]["home"] == {"id": "home", "name": "Kot"}  # the base of the day
    with sessions() as s:  # the last computation failed: the plan kept is not « no journey »
        s.add(JobRunRow(name="replan", last_status="error", last_error="RoutingUnavailableError"))
        s.commit()
        assert summary(s, now, TZ)["departures"]["tomorrow"]["status"] == "unavailable"


@pytest.mark.parametrize("day", ["20270328", "20271031"], ids=["summer time", "winter time"])
def test_tomorrow_s_departure_on_a_change_of_time(
    sessions: sessionmaker[Session], day: str
) -> None:
    configure(sessions)
    the_day = datetime.strptime(day, "%Y%m%d").replace(tzinfo=TZ)
    now = the_day - timedelta(hours=4)  # 20:00 the evening before
    feed = class_events(("dst@u", f"{day}T100000", f"{day}T120000", "Auditoire A.1"))
    days = planned(sessions, feed, now)["departures"]
    tomorrow = days["tomorrow"]
    assert tomorrow["status"] == "planned" and tomorrow["date"] == the_day.date().isoformat()
    assert local(tomorrow["leave_at"]).date() == the_day.date()
    assert local(tomorrow["arrive_at"]) <= the_day.replace(hour=10)
    assert days["today"]["status"] == "none"


def test_class_changes_carry_a_stable_identifier(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    now = datetime(2026, 12, 7, 8, tzinfo=TZ)
    first = class_events(
        ("a@u", "20261209T100000", "20261209T120000", "Auditoire A.1"),
        ("b@u", "20261210T100000", "20261210T120000", "Auditoire A.1"),
    )
    assert planned(sessions, first, now)["class_changes"] == []
    with sessions() as s:
        ids = {(r.source_ref or "").split("|")[1]: f"activity:{r.id}" for r in class_rows(s)}
    moved = class_events(
        ("a@u", "20261209T140000", "20261209T160000", "Auditoire A.1")
    )  # b@u is gone
    changes = planned(sessions, moved, now + timedelta(hours=1))["class_changes"]
    by_id = {c["id"]: c for c in changes}
    assert by_id[ids["a@u"]]["change"] == "moved"
    assert local(by_id[ids["a@u"]]["start"]).hour == 14
    old_times = [local(by_id[ids["a@u"]][key]).hour for key in ("previous_start", "previous_end")]
    assert old_times == [10, 12]  # issue #38: « the class of tomorrow morning is moved »
    assert by_id[ids["b@u"]]["change"] == "disappeared"  # to check: never « cancelled »
    assert local(by_id[ids["b@u"]]["previous_start"]) == local(by_id[ids["b@u"]]["start"])
    # A failing download never removes anything: an empty feed is suspect, no new change.
    again = planned(sessions, class_events(), now + timedelta(hours=2))["class_changes"]
    assert {c["id"]: c["change"] for c in again} == {c["id"]: c["change"] for c in changes}
    back = planned(sessions, first, now + timedelta(hours=3))["class_changes"]
    kinds = {
        c["id"]: (c["change"], c["previous_start"] and local(c["previous_start"]).hour)
        for c in back
    }
    assert kinds == {ids["a@u"]: ("moved", 14), ids["b@u"]: ("restored", None)}


def test_a_change_of_room_is_published_with_the_room(sessions: sessionmaker[Session]) -> None:
    """Issue #38: another room of the same building, the same place, is a change of the class,
    published with the room as its calendar writes it."""
    configure(sessions)
    now = datetime(2026, 12, 7, 8, tzinfo=TZ)
    planned(
        sessions, class_events(("a@u", "20261209T100000", "20261209T120000", "Auditoire A.1")), now
    )
    other = class_events(("a@u", "20261209T100000", "20261209T120000", "Auditoire A.2"))
    (change,) = planned(sessions, other, now + timedelta(hours=1))["class_changes"]
    assert (change["change"], change["fields"]) == ("changed", ["room"])
    assert change["room"] == "Auditoire A.2"
    assert local(change["previous_start"]) == local(change["start"])
