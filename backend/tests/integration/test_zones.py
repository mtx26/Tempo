"""Known places from the zones of Home Assistant (issue #34): pushed by the integration
(``PUT /v1/zones``), the only source of their name, position and radius; Tempo keeps their
MOTIS stop, aliases and accesses."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from tempo.api.app import create_app
from tempo.assistant.catalog import OpContext, run_operation
from tempo.config import Settings
from tempo.db.models import PlaceAccessRow, PlaceAliasRow, PlaceRow
from tempo.db.store import get_setting, phone_position, replan_request, set_setting
from tempo.planning.views import summary
from tempo.worker.trip_tracking import _follow_phone_place
from tests.integration.conftest import reset, residences

pytestmark = pytest.mark.integration
TOKEN = "Hq8Wm2Zr5Tx9Lb3Nc7Vd1Kf4Gs6Pj0YeUa"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
TZ = ZoneInfo("Europe/Brussels")
HOME = {"entity_id": "zone.home", "name": "Maison", "latitude": 50.668, "longitude": 4.612}
PAPA = {"entity_id": "zone.chez_papa", "name": "Chez papa", "latitude": 50.45, "longitude": 3.95}


@pytest.fixture
def api(database_url: str, engine: Engine) -> Iterator[TestClient]:
    with Session(engine) as s:  # a place of Tempo, with its stop, alias and access
        s.add_all(
            [
                PlaceRow(
                    id="home", name="Kot", latitude=50.668, longitude=4.612, motis_stop_id="s1"
                ),
                PlaceRow(id="gare", name="Gare", latitude=50.67, longitude=4.61),
            ]
        )
        s.flush()
        s.add(PlaceAliasRow(alias="chez moi", place_id="home"))
        s.add(PlaceAccessRow(place_id="home", access_place_id="gare", access_minutes=6))
        residences(s, "home")
        s.commit()
    with TestClient(create_app(Settings(api_token=TOKEN, database_url=database_url))) as client:
        yield client
    reset(engine)


def push(api: TestClient, *zones: dict[str, Any]) -> list[str]:
    response = api.put("/v1/zones", headers=AUTH, json={"zones": list(zones)})
    assert response.status_code == 200, response.text
    changed: list[str] = response.json()["changed"]
    return changed


def places(engine: Engine) -> dict[str, PlaceRow]:
    with Session(engine) as s:
        return {row.id: row for row in s.scalars(select(PlaceRow))}


def op(engine: Engine, operation: str, /, **args: Any) -> dict[str, Any]:
    with Session(engine) as s:
        ctx = OpContext(session=s, now=datetime.now(TZ), tz=TZ, actor="assistant")
        outcome = run_operation(ctx, operation, args)
        s.commit()
        return outcome


def test_zones_become_the_known_places_keeping_stops_and_accesses(
    api: TestClient, engine: Engine
) -> None:
    assert api.put("/v1/zones", json={"zones": []}).status_code == 401
    with Session(engine) as s:
        before = replan_request(s)
    assert sorted(push(api, {**HOME, "radius_m": 100}, {**PAPA, "radius_m": 250})) == [
        "chez_papa",
        "home",
    ]
    known = places(engine)
    home, papa = known["home"], known["chez_papa"]
    assert (home.zone, home.name, home.radius_m, home.motis_stop_id) == (
        "zone.home",
        "Maison",
        100,
        "s1",
    )
    assert (papa.zone, papa.name, papa.latitude, papa.radius_m) == (
        "zone.chez_papa",
        "Chez papa",
        50.45,
        250,
    )
    with Session(engine) as s:
        aliases = set(
            s.scalars(select(PlaceAliasRow.alias).where(PlaceAliasRow.place_id == "home"))
        )
        assert {"kot", "chez moi"} <= aliases  # its former name still names it
        assert s.scalars(select(PlaceAccessRow)).one().place_id == "home"
        assert replan_request(s) not in (None, before)  # the journeys follow the zones
    assert push(api, {**HOME, "radius_m": 100}, {**PAPA, "radius_m": 250}) == []  # unchanged

    # A zone moved in Home Assistant moves its place (the stop stays Tempo's).
    assert push(api, {**HOME, "latitude": 50.669, "radius_m": 100}) == ["chez_papa", "home"]
    known = places(engine)
    assert known["home"].latitude == 50.669 and known["home"].motis_stop_id == "s1"
    assert known["chez_papa"].zone is None and known["chez_papa"].name == "Chez papa"  # unlinked


def test_a_place_of_a_zone_changes_only_in_home_assistant(api: TestClient, engine: Engine) -> None:
    push(api, {**HOME, "radius_m": 100})
    refused = op(engine, "upsert_place", place_id="home", name="Kot", latitude=50.0, longitude=4.0)
    assert not refused["ok"] and "zone.home de Home Assistant" in refused["error"]
    assert op(engine, "upsert_place", place_id="home", add_aliases=["le kot"])["ok"]
    assert not op(engine, "delete_place", place_id="home")["ok"]
    listed = op(engine, "list_places")["result"]["places"]
    assert [(p["id"], p["zone"], p["radius_m"]) for p in listed if p["zone"]] == [
        ("home", "zone.home", 100.0)
    ]


def test_the_home_of_the_day_is_the_residence_where_the_phone_is(
    api: TestClient, engine: Engine
) -> None:
    push(api, {**HOME, "radius_m": 100}, {**PAPA, "radius_m": 250})
    with Session(engine) as s:
        residences(s, "home", "chez_papa")
        now = datetime(2026, 12, 8, 7, tzinfo=TZ)
        set_setting(s, "phone_place", {"id": "chez_papa", "at": now.isoformat()})
        s.commit()
        assert summary(s, now, TZ)["home"] == {"id": "chez_papa", "name": "Chez papa"}
        set_setting(s, "phone_place", {"id": "gare", "at": now.isoformat()})  # not a residence
        assert summary(s, now, TZ)["home"]["id"] != "gare"


def test_home_assistant_says_which_zone_the_phone_is_in(api: TestClient, engine: Engine) -> None:
    """Presence is decided once, by Home Assistant (``in_zones``): the place reached, hence the
    morning's origin, is the zone the phone is really in."""
    push(api, {**HOME, "radius_m": 100}, {**PAPA, "radius_m": 250})
    with Session(engine) as s:
        set_setting(s, "tracker_entity_id", "device_tracker.phone")
        s.commit()
    now = datetime.now(UTC)
    fix = {"entity_id": "device_tracker.phone", "latitude": 50.4535, "longitude": 3.95}
    fix |= {"accuracy_m": 30, "observed_at": now.isoformat()}  # ~390 m from the zone's centre
    sent = api.post("/v1/location", headers=AUTH, json={**fix, "in_zones": ["zone.chez_papa"]})
    assert sent.status_code == 204, sent.text
    with Session(engine) as s:
        seen = phone_position(s)
        assert seen is not None and seen.zones == ("zone.chez_papa",)
        _follow_phone_place(s, seen, now)
        assert get_setting(s, "phone_place")["id"] == "chez_papa"  # HA's verdict, not 390 m
    later = (now + timedelta(seconds=1)).isoformat()
    sent = api.post("/v1/location", headers=AUTH, json={**fix, "observed_at": later})
    assert sent.status_code == 204  # an older integration says nothing: Tempo measures
    with Session(engine) as s:
        seen = phone_position(s)
        assert seen is not None and seen.zones is None
    bad = api.post("/v1/location", headers=AUTH, json={**fix, "in_zones": ["home"]})
    assert bad.status_code == 422
