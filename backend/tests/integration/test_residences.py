"""Residences, alternation and transport access points through the operation catalogue
(what the AI uses in conversation), on a real PostgreSQL. Generic test data only."""

import uuid
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.assistant.catalog import OpContext, run_operation
from tempo.db.models import ConditionRow, NotificationRow
from tempo.db.store import access_routing, digest, notify, set_setting
from tempo.planning.service import build_input, replan
from tempo.transport.itinerary import TripQuery, find_trips
from tempo.transport.routing import PlanPage, PlanRequest
from tests.integration.conftest import add_class
from tests.integration.test_planning_service import NOW, TZ, at, seed
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration


def op(session: Session, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting())
    return run_operation(ctx, name, arguments or {})


def place(session: Session, place_id: str, lat: float, lon: float, **extra: Any) -> dict[str, Any]:
    return op(
        session,
        "upsert_place",
        {
            "place_id": place_id,
            "name": place_id.title(),
            "latitude": lat,
            "longitude": lon,
            **extra,
        },
    )


def set_access(session: Session, place_id: str, **fields: Any) -> dict[str, Any]:
    return op(session, "set_place_access", {"place_id": place_id, **fields})


def test_access_point_needs_a_known_place_and_a_stated_duration(session: Session) -> None:
    seed(session)
    place(session, "house_b", 50.30, 4.20)
    missing = set_access(session, "house_b", access_place_id="stop_b", access_minutes=5)
    assert not missing["ok"] and "lieu inconnu" in missing["error"]
    place(session, "stop_b", 50.32, 4.18)
    no_duration = set_access(session, "house_b", access_place_id="stop_b")
    assert (
        not no_duration["ok"]
        and "durée pour rejoindre le point d'accès non précisée" in no_duration["error"]
    )
    itself = set_access(session, "house_b", access_place_id="house_b", access_minutes=5)
    assert not itself["ok"]
    ok = set_access(session, "house_b", access_place_id="stop_b", access_minutes=12)
    assert ok["ok"], ok
    listed = {p["id"]: p for p in op(session, "list_places")["result"]["places"]}
    assert (listed["house_b"]["access_place_id"], listed["house_b"]["access_minutes"]) == (
        "stop_b",
        12,
    )
    kept = place(session, "house_b", 50.30, 4.20)  # a place update keeps its access point
    assert kept["ok"] and session.get_bind() is not None
    blocked = op(session, "delete_place", {"place_id": "stop_b"})
    assert not blocked["ok"] and "point d'accès" in blocked["error"]
    cleared = op(session, "clear_place_access", {"place_id": "house_b"})
    assert cleared["ok"]
    assert op(session, "delete_place", {"place_id": "stop_b"})["ok"]


def test_an_access_point_always_needs_its_place_and_goes_with_its_place(
    session: Session,
) -> None:
    """A duration alone is refused, even when the place already has an access point (answer
    10 of the user); the former access fields of ``upsert_place`` and the former operations are
    unknown, so a pending request using them is refused at its confirmation. A deleted place
    takes its own access point along, which then no longer protects the access place."""
    seed(session)
    place(session, "stop_b", 50.32, 4.18)
    place(session, "house_b", 50.30, 4.20)
    assert set_access(session, "house_b", access_place_id="stop_b", access_minutes=12)["ok"]
    alone = set_access(session, "house_b", access_minutes=7)
    assert not alone["ok"] and "access_place_id" in alone["error"]
    former = op(session, "upsert_place", {"place_id": "house_b", "access_minutes": 7})
    assert not former["ok"] and "access_minutes" in former["error"]
    assert "opération inconnue" in op(session, "set_temporary_access", {})["error"]
    listed = {p["id"]: p for p in op(session, "list_places")["result"]["places"]}
    assert [(listed[p]["access_place_id"], listed[p]["access_minutes"]) for p in listed] == [
        ("stop_b", 12) if p == "house_b" else (None, None) for p in listed
    ]
    assert op(session, "delete_place", {"place_id": "house_b"})["ok"]
    assert op(session, "delete_place", {"place_id": "stop_b"})["ok"]


def test_permanent_and_dated_access_points_are_independent(session: Session) -> None:
    """Replacing or removing the permanent access point of a place leaves its dated ones as
    they are, and stating or clearing a period never touches the permanent one. One operation
    states both: without dates the permanent one, with dates a period (both dates or none)."""
    seed(session)
    place(session, "stop_a", 50.66, 4.60)
    place(session, "station", 50.60, 4.55)
    assert set_access(session, "home", access_place_id="stop_a", access_minutes=10)["ok"]
    period = {"start": "2026-12-08T00:00", "end": "2026-12-09T00:00"}
    dated = set_access(session, "home", access_place_id="station", access_minutes=15, **period)
    assert dated["ok"], dated

    def state() -> tuple[tuple[Any, Any], list[tuple[str, str, int]]]:
        listed = {p["id"]: p for p in op(session, "list_places")["result"]["places"]}
        rules = op(session, "get_rules")["result"]["temporary_access"]
        return (listed["home"]["access_place_id"], listed["home"]["access_minutes"]), [
            (a["place_id"], a["access_place_id"], a["access_minutes"]) for a in rules
        ]

    assert state() == (("stop_a", 10), [("home", "station", 15)])
    replaced = set_access(session, "home", access_place_id="station", access_minutes=20)
    assert {k: v for k, v in replaced["result"].items() if k != "temporary_access"} == {
        "place_id": "home",
        "name": "Kot",
        "access_place_id": "station",
        "access_minutes": 20,
    }
    assert state() == (("station", 20), [("home", "station", 15)])
    assert op(session, "clear_place_access", {"place_id": "home"})["ok"]
    assert state() == ((None, None), [("home", "station", 15)])
    assert set_access(session, "home", access_place_id="stop_a", access_minutes=10)["ok"]
    cleared = op(session, "clear_place_access", {"place_id": "home", **period})
    assert cleared["ok"] and state() == (("stop_a", 10), [])
    half = set_access(
        session, "home", access_place_id="station", access_minutes=15, start=period["start"]
    )
    assert not half["ok"] and "période incomplète" in half["error"]


def test_access_routing_reads_places_and_the_journey_limit(session: Session) -> None:
    seed(session)
    place(session, "stop_b", 50.32, 4.18)
    place(session, "house_b", 50.30, 4.20)
    set_access(session, "house_b", access_place_id="stop_b", access_minutes=12)
    assert op(session, "update_settings", {"max_journey_minutes": 150})["ok"]
    wrapped = access_routing(session, FakeRouting())
    assert wrapped.max_journey == timedelta(minutes=150)
    assert [(a.place.id, a.point.id, a.duration) for a in wrapped.accesses] == [
        ("house_b", "stop_b", timedelta(minutes=12))
    ]


def test_one_dated_statement_sets_the_weekly_alternation(session: Session) -> None:
    seed(session)  # NOW = Monday 07/12/2026 06:00 local
    place(session, "house_b", 50.30, 4.20)
    result = op(
        session,
        "set_residence_alternation",
        {"residences": ["house_b", "home"], "from_date": "2026-12-04"},
    )
    assert result["ok"], result
    periods = result["result"]["periods"]
    assert [p["place_id"] for p in periods] == ["house_b", "home", "house_b", "home"]
    assert periods[0]["end"].startswith("2026-12-11T12:00")  # next Friday noon, no class
    where = op(session, "get_location", {"at": "2026-12-07T06:30"})["result"]
    assert (where["source"], where["place_id"]) == ("residence_alternation", "house_b")
    assert where["position"] == "residence"
    friday_evening = op(session, "get_location", {"at": "2026-12-11T20:00"})["result"]
    assert friday_evening["place_id"] == "home"
    # One-off exception: it wins for its night, the recurrence is not shifted.
    exception = op(
        session,
        "set_planned_location",
        {"place_id": "home", "start": "2026-12-09T18:00", "end": "2026-12-10T08:00"},
    )
    assert exception["ok"]
    assert op(session, "get_location", {"at": "2026-12-09T20:00"})["result"]["place_id"] == "home"
    assert (
        op(session, "get_location", {"at": "2026-12-10T20:00"})["result"]["place_id"] == "house_b"
    )
    schedule = op(session, "get_residence_schedule", {"periods": 2})["result"]
    assert schedule["periods"][0]["exceptions"][0]["place_id"] == "home"
    # The planner uses the same schedule.
    loaded = build_input(session, NOW, TZ)
    residence = loaded.data.alternation.residence_at(NOW + timedelta(days=2))
    assert residence is not None and residence.id == "house_b"
    assert replan(session, FakeRouting(), NOW, TZ, reason="test").state == "active"
    # Permanent change = a new statement; then removal.
    assert op(
        session,
        "set_residence_alternation",
        {"residences": ["home", "house_b"], "from_date": "2026-12-04"},
    )["ok"]
    assert (
        op(session, "get_residence_schedule", {"periods": 1})["result"]["periods"][0]["place_id"]
        == "home"
    )
    assert op(session, "clear_residence_alternation")["ok"]
    assert op(session, "get_residence_schedule")["result"] == {
        "base_locations": [],
        "residence_change_times": {},
        "periods": [],
    }


def test_a_change_day_without_class_changes_at_noon(session: Session) -> None:
    """Decision of the user on issue #8 (19/12): with no time stated for that day, a change
    day without class (Friday 11/12) changes at 12:00 and Tempo asks nothing; the question an
    earlier version left open about it is resolved by the next plan (the questions it no longer
    raises, ``_publish_issues``)."""
    seed(session)  # classes from Monday to Wednesday only; NOW = Monday 07/12/2026 06:00
    place(session, "house_b", 50.30, 4.20)
    alternation = {"residences": ["house_b", "home"], "from_date": "2026-12-04"}
    assert op(session, "set_residence_alternation", alternation)["ok"]
    before = op(session, "get_location", {"at": "2026-12-11T11:59"})["result"]
    after = op(session, "get_location", {"at": "2026-12-11T12:00"})["result"]
    assert (before.get("place_id"), after.get("place_id")) == ("house_b", "home")
    asked = (
        "Le 11/12 est un jour de changement de résidence sans cours : à quelle heure "
        "changez-vous de résidence ? L'heure donnée vaudra pour tous les changements."
    )
    notify(
        session, "question", "Tempo a besoin d'une précision", asked, f"question:{digest(asked)}"
    )
    assert replan(session, FakeRouting(), NOW, TZ, reason="test").state == "active"
    questions = session.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
    assert [(q.message, q.resolved_at is not None) for q in questions] == [(asked, True)]


def test_residences_in_order_and_their_next_periods(session: Session) -> None:
    """``get_context.residences`` (Home Assistant) lists the residences in rotation order; the
    schedule gives each period from the one in force now, its exceptions, the change moments
    (here the time stated for each change day, the period in force starting now)."""
    seed(session)  # NOW = Monday 07/12/2026 06:00 local
    place(session, "house_b", 50.30, 4.20)
    assert op(
        session,
        "set_residence_alternation",
        {"residences": ["house_b", "home"], "from_date": "2026-12-11"},
    )["ok"]
    for day in ("2026-12-11", "2026-12-18"):
        assert op(session, "set_residence_switch", {"day": day, "at": "18:00"})["ok"]
    assert op(session, "get_context")["result"]["residences"] == ["house_b", "home"]
    stay = {"place_id": "campus", "start": "2026-12-12T09:00", "end": "2026-12-12T12:00"}
    assert op(session, "set_planned_location", stay)["ok"]
    periods = op(session, "get_residence_schedule", {"periods": 2})["result"]["periods"]
    assert periods == [
        {
            "start": NOW.isoformat(),
            "start_day": "2026-12-04",
            "end": "2026-12-11T18:00:00+01:00",
            "end_day": "2026-12-11",
            "place_id": "home",
            "place_name": "Kot",
            "exceptions": [],
        },
        {
            "start": "2026-12-11T18:00:00+01:00",
            "start_day": "2026-12-11",
            "end": "2026-12-18T18:00:00+01:00",
            "end_day": "2026-12-18",
            "place_id": "house_b",
            "place_name": "House_B",
            "exceptions": [
                {
                    "place_id": "campus",
                    "start": "2026-12-12T09:00:00+01:00",
                    "end": "2026-12-12T12:00:00+01:00",
                }
            ],
        },
    ]
    where = op(session, "get_location", {"at": "2026-12-06T12:00"})["result"]
    assert (where["source"], where["place_id"], where["position"]) == (
        "residence_alternation",
        "home",
        "residence",
    )


def test_a_time_stated_for_one_change_day_is_the_time_of_that_change_only(
    session: Session,
) -> None:
    """Decision of the user on issue #8 (19/12): a time the user states for one change day is
    the time of that change, with or without class, before the end of the last class and noon;
    the other change days keep the rule (after the last class, noon without class). Omitted,
    the stated time is removed. A day that is no change day is refused; the times of days gone
    are forgotten when one is stated."""
    seed(session)  # NOW = Monday 07/12/2026 06:00 local
    place(session, "house_b", 50.30, 4.20)
    add_class(session, "friday-18", at(18, 14), at(18, 16))
    alternation = {"residences": ["house_b", "home"], "from_date": "2026-12-11"}
    assert op(session, "set_residence_alternation", alternation)["ok"]

    def ends() -> list[datetime]:
        periods = op(session, "get_residence_schedule", {"periods": 2})["result"]["periods"]
        return [datetime.fromisoformat(p["end"]) for p in periods]

    assert ends() == [at(11, 12), at(18, 16)]
    set_setting(session, "residence_switches", {"2026-12-04": "10:00"})  # a day gone
    stated = op(session, "set_residence_switch", {"day": "2026-12-11", "at": "15:00"})
    assert stated["ok"], stated
    assert stated["result"] == {"residence_change_times": {"2026-12-11": "15:00"}}
    assert op(session, "set_residence_switch", {"day": "2026-12-18", "at": "09:00"})["ok"]
    assert ends() == [at(11, 15), at(18, 9)]
    before = op(session, "get_location", {"at": "2026-12-11T14:59"})["result"]["place_id"]
    after = op(session, "get_location", {"at": "2026-12-11T15:00"})["result"]["place_id"]
    assert (before, after) == ("home", "house_b")
    times = {"2026-12-11": "15:00", "2026-12-18": "09:00"}
    assert op(session, "get_context")["result"]["residence_change_times"] == times
    assert op(session, "get_rules")["result"]["residence_change_times"] == times
    assert op(session, "set_residence_switch", {"day": "2026-12-18"})["ok"]  # removed
    assert ends() == [at(11, 15), at(18, 16)]
    refused = op(session, "set_residence_switch", {"day": "2026-12-12", "at": "15:00"})
    assert not refused["ok"] and "pas un jour de changement" in refused["error"], refused
    assert "residence_switch_at" not in op(session, "get_context")["result"]


def test_alternation_refuses_unknown_or_repeated_residences(session: Session) -> None:
    seed(session)
    unknown = op(
        session, "set_residence_alternation", {"residences": ["nowhere"], "from_date": "2026-12-04"}
    )
    assert not unknown["ok"] and "inconnu" in unknown["error"]
    twice = op(
        session,
        "set_residence_alternation",
        {"residences": ["home", "home"], "from_date": "2026-12-04"},
    )
    assert not twice["ok"]


class Geocoding(FakeRouting):
    def __init__(self, matches: list[Any]) -> None:
        super().__init__()
        self.matches = matches
        self.queries: list[tuple[str, Any]] = []

    def geocode(self, text: str, *, near: Any = None) -> list[Any]:
        self.queries.append((text, near))
        return self.matches


def test_find_address_returns_matches_to_confirm(session: Session) -> None:
    from tempo.transport.motis import AddressMatch
    from tempo.transport.places import Coordinates

    seed(session)
    found = AddressMatch("Rue X 1, 6500 Ville", Coordinates(50.2, 4.3), "ADDRESS")
    routing = Geocoding([found])
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=routing)
    result = run_operation(ctx, "find_address", {"text": "rue x 1 ville"})["result"]
    assert result["status"] == "ok"
    assert result["matches"] == [
        {"label": "Rue X 1, 6500 Ville", "kind": "ADDRESS", "latitude": 50.2, "longitude": 4.3}
    ]
    assert routing.queries[0][1] is not None  # biased toward the home place
    nothing = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=Geocoding([]))
    assert run_operation(nothing, "find_address", {"text": "nulle part"})["result"]["status"] == (
        "not_found"
    )
    plain = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=FakeRouting())
    assert run_operation(plain, "find_address", {"text": "rue x 1"})["result"]["status"] == (
        "unavailable"
    )


class RefusedGeocoding(FakeRouting):
    def geocode(self, text: str, *, near: Any = None) -> list[Any]:
        from tempo.transport.routing import RoutingRefusedError

        raise RoutingRefusedError("MOTIS returned HTTP 404: geocoding not enabled", 404)


def test_a_refused_address_search_is_not_a_routing_outage(session: Session) -> None:
    """Review of R5 (M5): the geocoder refusing a request (HTTP 4xx) is not announced as the
    routing being unavailable."""
    seed(session)
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=RefusedGeocoding())
    result = run_operation(ctx, "find_address", {"text": "rue x 1"})["result"]
    assert result["status"] == "refused" and "HTTP 404" in result["detail"]


class Recording(FakeRouting):
    def __init__(self) -> None:
        super().__init__()
        self.origins: list[Any] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        origin = request.origin
        self.origins.append(origin)
        return super().plan(request)


def test_one_off_access_point_for_a_single_journey_is_never_saved(session: Session) -> None:
    from tempo.transport.places import Coordinates

    seed(session)  # home has no default access point
    place(session, "other_stop", 50.60, 4.55)
    routing = Recording()
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=routing)
    journey = {
        "origin": "place:home",
        "destination": "place:campus",
        "arrive_before": "2026-12-08T09:00",
        "access_place_id": "other_stop",
        "access_minutes": 15,
    }
    result = run_operation(ctx, "search_journey", journey)
    assert result["ok"], result
    assert routing.origins[0] == Coordinates(50.60, 4.55)  # routed from the one-off stop
    listed = {p["id"]: p for p in op(session, "list_places")["result"]["places"]}
    assert listed["home"]["access_place_id"] is None  # nothing saved
    no_duration = run_operation(ctx, "search_journey", {**journey, "access_minutes": None})
    assert not no_duration["ok"] and "non précisée" in no_duration["error"]


def test_one_off_access_point_wins_over_a_dated_access(session: Session) -> None:
    """The access stated for one search wins over every saved one, dated included."""
    from tempo.transport.places import Coordinates

    seed(session)
    place(session, "station", 50.60, 4.55)
    place(session, "other_stop", 50.66, 4.60)
    dated = op(
        session,
        "set_place_access",
        {
            "place_id": "home",
            "access_place_id": "station",
            "access_minutes": 15,
            "start": "2026-12-08T00:00",
            "end": "2026-12-09T00:00",
        },
    )
    assert dated["ok"], dated
    routing = Recording()
    ctx = OpContext(session=session, now=NOW, tz=TZ, actor="assistant", routing=routing)
    journey = {
        "origin": "place:home",
        "destination": "place:campus",
        "arrive_before": "2026-12-08T09:00",
        "access_place_id": "other_stop",
        "access_minutes": 5,
    }
    result = run_operation(ctx, "search_journey", journey)
    assert result["ok"], result
    assert routing.origins and set(routing.origins) == {Coordinates(50.66, 4.60)}


def test_overlapping_exceptions_keep_their_unaffected_parts(session: Session) -> None:
    seed(session)
    place(session, "house_b", 50.30, 4.20)
    op(
        session,
        "set_planned_location",
        {"place_id": "house_b", "start": "2026-12-08T00:00", "end": "2026-12-12T00:00"},
    )
    stays = op(
        session,
        "set_planned_location",
        {"place_id": "home", "start": "2026-12-09T12:00", "end": "2026-12-10T12:00"},
    )["result"]["planned_locations"]
    assert [(s["place_id"], s["start"][:16], s["end"][:16]) for s in stays] == [
        ("house_b", "2026-12-08T00:00", "2026-12-09T12:00"),
        ("home", "2026-12-09T12:00", "2026-12-10T12:00"),
        ("house_b", "2026-12-10T12:00", "2026-12-12T00:00"),
    ]
    cleared = op(
        session,
        "clear_planned_location",
        {"start": "2026-12-11T00:00", "end": "2026-12-13T00:00"},
    )["result"]["planned_locations"]
    assert cleared[-1]["end"][:16] == "2026-12-11T00:00"  # trimmed, not deleted


def test_temporary_access_serves_planned_journeys_and_keeps_the_default(session: Session) -> None:
    from tempo.transport.places import Coordinates

    seed(session)
    place(session, "stop_a", 50.66, 4.60)
    place(session, "station", 50.60, 4.55)
    set_access(session, "home", access_place_id="stop_a", access_minutes=10)
    result = op(
        session,
        "set_place_access",
        {
            "place_id": "home",
            "access_place_id": "station",
            "access_minutes": 15,
            "start": "2026-12-08T00:00",
            "end": "2026-12-09T00:00",
        },
    )
    assert result["ok"], result
    rules = op(session, "get_rules")["result"]
    assert rules["temporary_access"][0]["access_place_id"] == "station"
    listed = {p["id"]: p for p in op(session, "list_places")["result"]["places"]}
    assert listed["home"]["access_place_id"] == "stop_a"  # permanent default unchanged
    routing = Recording()
    wrapped = access_routing(session, routing)
    home = Coordinates(50.668, 4.612)
    campus = Coordinates(50.85, 4.35)
    find_trips(
        wrapped, TripQuery(home, campus, depart_after=NOW + timedelta(days=1, hours=2))
    )  # 08/12
    find_trips(wrapped, TripQuery(home, campus, depart_after=NOW + timedelta(days=3)))  # 10/12
    # through the access point in force (the direct way from home searched too)
    assert [o for o in routing.origins if o != home] == [
        Coordinates(50.60, 4.55),
        Coordinates(50.66, 4.60),
    ]
    assert (
        op(
            session,
            "clear_place_access",
            {"place_id": "home", "start": "2026-12-01T00:00", "end": "2026-12-31T00:00"},
        )["result"]["temporary_access"]
        == []
    )


def test_question_blocks_only_the_affected_item(session: Session) -> None:
    """C5: the rest is planned and published; only the class whose location no alias
    translates waits, without journey, its time blocked: the synchronisation asks where it
    is, and the next one places it once an alias says so."""
    from contextlib import nullcontext

    from sqlalchemy import select

    from tempo.db.models import ActivityRow, NotificationRow
    from tempo.db.store import active_version
    from tests.integration.conftest import sync_classes
    from tests.integration.test_class_characterization import feed, vevent

    seed(session)
    first = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert first.state == "active"
    mystery = vevent(
        "mystery",
        "20261208T080000",
        "20261208T100000",
        summary="Cours mystère",
        location="NiInconnu.42",
    )
    sessions = lambda: nullcontext(session)  # noqa: E731
    sync_classes(sessions, feed(mystery), NOW, TZ, source_name="autre")  # type: ignore[arg-type]
    second = replan(session, FakeRouting(), NOW, TZ, reason="test")
    assert second.state == "active" and "kept_previous_plan" not in second.summary
    current = active_version(session)
    assert current is not None and current.id == second.id
    assert second.summary["unplanned_minutes"] == {}  # everything else is still planned
    questions = list(
        session.scalars(select(NotificationRow).where(NotificationRow.kind == "question"))
    )
    assert questions and "(lieu indiqué : « NiInconnu »)" in questions[0].message
    kinds = {n.kind for n in session.scalars(select(NotificationRow))}
    assert "plan_rejected" not in kinds
    run_operation(
        OpContext(session=session, now=NOW, tz=TZ, actor="t"),
        "upsert_place",
        {"place_id": "campus", "add_aliases": ["NiInconnu"]},
    )
    sync_classes(sessions, feed(mystery), NOW, TZ, source_name="autre")  # type: ignore[arg-type]
    lesson = session.scalars(select(ActivityRow).where(ActivityRow.title == "Cours mystère")).one()
    assert lesson.place_id == "campus"
    session.refresh(questions[0])
    assert questions[0].resolved_at is not None


class NoBusAtHome(FakeRouting):
    """No transport near home: only its access point reaches it."""

    def plan(self, request: PlanRequest) -> PlanPage:
        home = (50.668, 4.612)
        ends = {(p.lat, p.lon) for p in (request.origin, request.destination)}
        return PlanPage() if home in ends else super().plan(request)


def test_planned_journey_from_a_place_with_access_starts_before_the_first_transport(
    session: Session,
) -> None:
    """The published journey of the plan opens with the access leg, as long as stated, and the
    text shown to the user opens with it (« Rejoindre … »)."""
    from datetime import datetime

    from tempo.transport.itinerary import describe_travel

    seed(session)
    place(session, "stop_a", 50.66, 4.60)
    set_access(session, "home", access_place_id="stop_a", access_minutes=10)
    replan(session, NoBusAtHome(), NOW, TZ, reason="access")
    items = op(session, "get_schedule", {"start": "2026-12-07T00:00", "end": "2026-12-14T00:00"})
    trips = [
        i
        for i in items["result"]["items"]
        if i["type"] == "travel" and i["origin"] == "home" and i["status"] == "routed"
    ]
    assert trips
    for trip in trips:
        access, *rest = trip["legs"]
        assert access["mode"] == "ACCESS" and access["to"] == "Stop_A"
        minutes = (
            datetime.fromisoformat(access["end"]) - datetime.fromisoformat(access["start"])
        ).total_seconds() / 60
        assert minutes == 10
        first_transit = next(leg for leg in rest if leg["mode"] not in ("WALK", "ACCESS"))
        assert access["end"] <= first_transit["start"]
        start = datetime.fromisoformat(access["start"]).astimezone(TZ)
        assert describe_travel(trip, TZ).splitlines()[2].startswith(f"{start:%H:%M} → ")
        assert "  Rejoindre " in describe_travel(trip, TZ).splitlines()[2]


def test_unequal_base_locations_and_the_base_location_of_the_day(session: Session) -> None:
    """« Chez Est un week-end sur deux » (Friday 11/12, 2 days every 14), home the rest: the
    rows are written whole or refused with the reason; Home Assistant gets the places by start
    day; the schedule goes from change to change; the daylight of an outdoor training without
    place and the geocoding focus follow the base location of the day concerned (answer 13)."""
    seed(session)  # home only, a time for every change (12:00); NOW = Monday 07/12 06:00
    place(session, "east", 50.0, 15.0)  # far east: an earlier sunrise
    weekend = {"place_id": "east", "start_day": "2026-12-11", "length_days": 2, "every_days": 14}
    rest = {"place_id": "home", "start_day": "2026-12-13", "length_days": 12, "every_days": 14}
    overlap = op(session, "set_base_locations", {"bases": [weekend, {**rest, "length_days": 13}]})
    assert not overlap["ok"] and "se chevauchent" in overlap["error"]
    gap = op(session, "set_base_locations", {"bases": [weekend, {**rest, "length_days": 11}]})
    assert not gap["ok"] and "sans lieu de base" in gap["error"]
    stated = op(session, "set_base_locations", {"bases": [rest, weekend]})
    assert stated["ok"], stated
    assert stated["result"]["base_locations"] == [weekend, rest]
    assert op(session, "get_context")["result"]["residences"] == ["east", "home"]
    periods = op(session, "get_residence_schedule", {"periods": 2})["result"]["periods"]
    assert [(p["place_id"], p["start_day"], p["end_day"]) for p in periods] == [
        ("home", "2026-11-29", "2026-12-11"),
        ("east", "2026-12-11", "2026-12-13"),
    ]
    assert periods[1]["end"] == "2026-12-13T12:00:00+01:00"
    training = op(
        session,
        "create_event",
        {
            "kind": "training",
            "title": "Footing",
            "scheduling": "flexible",
            "duration_minutes": 45,
            "window_start": "2026-12-12T06:00",
            "window_end": "2026-12-13T22:00",
            "travel_to": False,
            "travel_back": False,
        },
    )["result"]["activity"]["id"]
    light = {
        c.ranges[0]["from"]: c.ranges[0]["start"]
        for c in session.scalars(
            select(ConditionRow).where(
                ConditionRow.activity_id == uuid.UUID(training), ConditionRow.source == "daylight"
            )
        )
    }
    assert light["2026-12-12"] < "08:00" < light["2026-12-13"]  # east, then home
    routing = Geocoding([])
    for now, where in ((NOW, "home"), (NOW + timedelta(days=5), "east")):
        ctx = OpContext(session=session, now=now, tz=TZ, actor="assistant", routing=routing)
        run_operation(ctx, "find_address", {"text": "rue x 1 ville"})
        near = routing.queries[-1][1]
        assert near is not None and near.lon == (15.0 if where == "east" else 4.612)
