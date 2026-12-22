"""The journeys of an activity, end to end (ARCHITECTURE.md §5, §7, §8): there (« aller »),
back (« retour ») and the place the journey there leaves from (« départ depuis »), through the
operations, the planner (the fixed chain, and the CP-SAT model for a flexible activity) and
the publication, on a REAL PostgreSQL with the fake routing of ``test_engine`` (30 minutes a
journey, 10 minutes of margin)."""

from contextlib import nullcontext
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from tempo.application.requests import _effect
from tempo.assistant.catalog import run_operation
from tempo.db.models import ActivityRow, PhonePositionRow, PlaceAliasRow, PlaceRow
from tempo.db.store import get_setting, set_setting
from tempo.planning.service import replan
from tempo.worker.trip_tracking import departure_job
from tests.integration.conftest import add_class, class_rows, residences
from tests.integration.test_decisions import ctx, ok
from tests.integration.test_planning_service import NOW, TZ, at, published_trips
from tests.test_engine import CLUB, FRIEND, FakeRouting

pytestmark = pytest.mark.integration

BOTH = pytest.mark.parametrize("scheduling", ["fixed", "flexible"])
"""A fixed appointment (the fixed chain), or a flexible one in a window of its own length (the
model places it there)."""


def week(session: Session) -> None:
    """One residence (home), a class at the campus on Monday and Tuesday 10:00-12:00."""
    session.add_all(
        [
            PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
            PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
            # The places of ``test_engine.FakeRouting``: its journey times may be set by pair.
            PlaceRow(
                id="pool",
                name="Piscine",
                latitude=CLUB.coordinates.lat,
                longitude=CLUB.coordinates.lon,
            ),
            PlaceRow(
                id="friend",
                name="Chez Léa",
                latitude=FRIEND.coordinates.lat,
                longitude=FRIEND.coordinates.lon,
            ),
        ]
    )
    session.flush()
    session.add(PlaceAliasRow(alias="auditoire a", place_id="campus"))
    residences(session, "home")
    set_setting(session, "horizon_days", 2)
    for day in (7, 8):
        add_class(session, f"class-{day}", at(day, 10), at(day, 12), "Analyse", "Auditoire A.1")
    session.flush()


def legs(session: Session) -> list[tuple[str, str, str]]:
    """The published journeys: (local day and departure, origin, destination)."""
    return [
        (
            f"{datetime.fromisoformat(t['start']).astimezone(TZ):%d %H:%M}",
            t["origin"],
            t["destination"],
        )
        for t in published_trips(session)
        if t["status"] == "routed"
    ]


def reason(session: Session, title: str) -> str | None:
    """Why the item ``title`` of the published plan has no journey (``get_schedule``)."""
    items = ok(session, "get_schedule", start=at(7, 0).isoformat(), end=at(9, 0).isoformat())
    (item,) = [i for i in items["items"] if i.get("title") == title]
    why: str | None = item.get("no_journey")
    return why


def physio(session: Session, scheduling: str = "fixed", **fields: Any) -> dict[str, Any]:
    """An appointment at the pool on Monday 14:00-15:00."""
    times: dict[str, Any] = (
        {"start": at(7, 14).isoformat()}
        if scheduling == "fixed"
        else {"window_start": at(7, 14).isoformat(), "window_end": at(7, 15).isoformat()}
    )
    made: dict[str, Any] = ok(
        session,
        "create_event",
        title="Kiné",
        scheduling=scheduling,
        duration_minutes=60,
        place_id="pool",
        **times,
        **fields,
    )["activity"]
    return made


def status(session: Session, routing: FakeRouting | None = None, now: datetime = NOW) -> str:
    """The status of a new calculation (``invalid``: the validator rejected the plan)."""
    version = replan(session, routing or FakeRouting(), now, TZ, reason="t")
    plan_status: str = version.summary["status"]
    return plan_status


@BOTH
def test_by_default_the_journeys_go_directly_from_one_activity_to_the_next(
    session: Session, scheduling: str
) -> None:
    """Characterisation: there and back, directly within the day, and back to the base each
    evening (decision of 06/12; before, the chain went on from the pool the next day)."""
    week(session)
    made = physio(session, scheduling)
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "campus", "pool"),
        ("07 15:00", "pool", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    assert reason(session, "Kiné") is None
    assert not {"travel_to", "travel_back", "depart_from"} & made.keys()  # the defaults


@BOTH
def test_back_by_own_means_the_next_journey_leaves_from_the_base(
    session: Session, scheduling: str
) -> None:
    """« Je rentre par mes propres moyens »: no journey back is reserved, the user is at their
    base after it (where the next journey leaves from, and where they are said to be)."""
    week(session)
    assert physio(session, scheduling, travel_back=False)["travel_back"] is False
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "campus", "pool"),
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    where = ok(session, "get_location", now=at(7, 16))
    assert (where["source"], where["place_id"]) == ("residence_alternation", "home")


@BOTH
def test_there_by_own_means_no_journey_reaches_it(session: Session, scheduling: str) -> None:
    """« J'y vais par mes propres moyens »: no journey there, the chain breaks before it (as
    before an unknown start) and the plan stays valid; back home from the pool that evening.
    Home after the class (12:30), an hour and a half before the user leaves by their own means
    at 14:00 (rule of the way back, review of 07/12, M1 A: before, left on campus)."""
    week(session)
    physio(session, scheduling, travel_to=False)
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 12:00", "campus", "home"),
        ("07 15:00", "pool", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    assert reason(session, "Kiné") == "aller par ses propres moyens : pas de trajet"


@BOTH
def test_a_planned_location_left_by_own_means_has_no_return(
    session: Session, scheduling: str
) -> None:
    """At Léa's from 12:30 to 13:00, then to the pool by the user's own means: no return from
    Léa's (the model and the publication agree), back home from the pool that evening."""
    week(session)
    ok(
        session,
        "set_planned_location",
        place_id="friend",
        start=at(7, 12, 30).isoformat(),
        end=at(7, 13).isoformat(),
    )
    physio(session, scheduling, travel_to=False)
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 12:00", "campus", "friend"),
        ("07 15:00", "pool", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]


def test_a_trip_with_nothing_to_do_there_is_a_planned_location(session: Session) -> None:
    """« L'aller en bus, le retour en voiture » with nothing to do there (decision of 07/12): a
    planned location with its journey there and none back (``travel_back`` false), never an
    activity; the preview and the list say so. At Léa's from 14:00 to 17:00 after the class:
    directly from the campus once it ends (no hour and a half at home in between), no journey
    back at 17:00."""
    week(session)
    activities = set(session.scalars(select(ActivityRow.id)))
    stated = ok(
        session,
        "set_planned_location",
        place_id="friend",
        start=at(7, 14).isoformat(),
        end=at(7, 17).isoformat(),
        travel_back=False,
    )
    assert set(session.scalars(select(ActivityRow.id))) == activities
    assert stated["planned_locations"] == [
        {
            "place_id": "friend",
            "start": at(7, 14).isoformat(),
            "end": at(7, 17).isoformat(),
            "travel_back": False,
        }
    ]
    assert _effect("set_planned_location", stated, TZ, session) == [
        "Lieu prévu « Chez Léa » le 07/12 de 14:00 à 17:00, retour par ses propres moyens"
    ]
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 12:00", "campus", "friend"),
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    driven = ok(
        session,
        "set_planned_location",
        place_id="friend",
        start=at(8, 14).isoformat(),
        end=at(8, 17).isoformat(),
        travel_to=False,
        travel_back=False,
    )
    assert _effect("set_planned_location", driven, TZ, session) == [
        "Lieu prévu « Chez Léa » le 08/12 de 14:00 à 17:00, sans trajet aller, retour par ses "
        "propres moyens"
    ]


def test_a_planned_location_cut_keeps_the_journeys_described(session: Session) -> None:
    """Review of 07/12 (m5): a new period cuts a planned location described « on m'y conduit,
    je rentre avec ma mère » (no journey there nor back): the part before keeps no journey there
    and has one back, the part after has one there and keeps none back; the ends the cut makes
    were never described."""
    week(session)
    ok(
        session,
        "set_planned_location",
        place_id="friend",
        start=at(7, 14).isoformat(),
        end=at(7, 20).isoformat(),
        travel_to=False,
        travel_back=False,
    )
    stated = ok(
        session,
        "set_planned_location",
        place_id="home",
        start=at(7, 16).isoformat(),
        end=at(7, 17).isoformat(),
    )
    assert stated["planned_locations"] == [
        {
            "place_id": "friend",
            "start": at(7, 14).isoformat(),
            "end": at(7, 16).isoformat(),
            "travel_to": False,
        },
        {"place_id": "home", "start": at(7, 16).isoformat(), "end": at(7, 17).isoformat()},
        {
            "place_id": "friend",
            "start": at(7, 17).isoformat(),
            "end": at(7, 20).isoformat(),
            "travel_back": False,
        },
    ]


@BOTH
def test_neither_there_nor_back_is_on_site_then_at_the_base(
    session: Session, scheduling: str
) -> None:
    """What a remote activity became (migration 0029, an inexact equivalence): no journey,
    the user on site during it and at their base after it. Before T2 the chain went on from
    the campus (``remote``: never there), so Tuesday's class had no journey. Home after the
    class, as before any start by the user's own means (rule of the way back, review of
    07/12, M1 A)."""
    week(session)
    physio(session, scheduling, travel_to=False, travel_back=False)
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 12:00", "campus", "home"),
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    assert reason(session, "Kiné") == "aller par ses propres moyens : pas de trajet"


@BOTH
def test_the_journey_there_leaves_from_its_departure_place(
    session: Session, scheduling: str
) -> None:
    """« Je pars de chez Léa » (a place's name or id): the journey there leaves from that
    place, after the previous event, with no journey to that place before it. The departure
    counted by the rule of the way back is that journey (13:20, the user at Léa's then): home
    at 12:30 leaves less than an hour and a half, so no way home after the class (counter
    review of 07/12, M3: the start of the appointment, 14:00, was counted)."""
    week(session)
    assert physio(session, scheduling, depart_from="Chez Léa")["depart_from"] == "friend"
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "friend", "pool"),
        ("07 15:00", "pool", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
    # Only once the class is over: a journey of 2:30 would have to leave during it.
    slow = FakeRouting({frozenset({"friend", "club"}): 150})
    assert status(session, slow) == "partial"
    assert ("07 11:20", "friend", "pool") not in legs(session)


def test_every_field_of_place_names_a_place_and_it_stays_in_use(session: Session) -> None:
    """The departure place is a use of its place (never deleted silently), told by its name;
    the places of a condition of the journeys are translated as every field of place."""
    week(session)
    made = physio(session, depart_from="Chez Léa")
    refused = run_operation(ctx(session), "delete_place", {"place_id": "friend"})
    assert not refused["ok"] and "Kiné" in refused["error"]
    told = _effect("create_event", {"activity": made}, TZ, session)
    assert "Trajet vers « Kiné » au départ de Chez Léa" in told
    condition = ok(
        session,
        "set_condition",
        wanted=False,
        trips=True,
        criteria={"mode": "BUS", "from_place": "Chez Léa", "to_place": "auditoire a"},
    )["condition"]
    assert condition["criteria"] == {"mode": "BUS", "from_place": "friend", "to_place": "campus"}
    unknown = run_operation(
        ctx(session),
        "set_condition",
        {"wanted": False, "trips": True, "criteria": {"mode": "BUS", "from_place": "Nulle part"}},
    )
    assert not unknown["ok"] and "lieu inconnu" in unknown["error"]


@pytest.mark.parametrize(("fresh", "origin"), [(True, "gps"), (False, "friend")])
def test_a_fresh_phone_position_comes_before_the_departure_place(
    session: Session, fresh: bool, origin: str
) -> None:
    """As for any first journey of the plan: a fresh position away from the departure place,
    the departure close, is where the journey leaves from."""
    week(session)
    physio(session, depart_from="friend")
    now = at(7, 13)  # the class is over: the appointment is the first event of the plan
    set_setting(session, "tracker_entity_id", "device_tracker.phone")
    session.add(
        PhonePositionRow(
            entity_id="device_tracker.phone",
            latitude=50.75,
            longitude=4.55,
            accuracy_m=15,
            observed_at=now - timedelta(minutes=1 if fresh else 60),
            received_at=now,
        )
    )
    session.flush()
    replan(session, FakeRouting(), now, TZ, reason="t")
    assert [o for _, o, d in legs(session) if d == "pool"] == [origin]


def test_a_class_back_by_own_means(session: Session) -> None:
    """A class: only its journeys change (``update_event``), here on this occurrence."""
    week(session)
    physio(session)
    monday = class_rows(session)[0]
    changed = ok(session, "update_event", activity_id=str(monday.id), travel_back=False)
    assert changed["changed"] == ["travel_back"] and changed["occurrences"] == 1
    assert [r.travel_back for r in class_rows(session)] == [False, True]
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "home", "pool"),
        ("07 15:00", "pool", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]


def test_a_trip_condition_applies_to_the_journey_that_remains(session: Session) -> None:
    """Back from the appointment by the user's own means, Tuesday's class is reached from home:
    a strict condition avoiding the bus from home on its journeys removes that journey (an
    impossible connection)."""
    week(session)
    physio(session, travel_back=False)
    tuesday = class_rows(session)[1]
    ok(
        session,
        "set_condition",
        wanted=False,
        strict=True,
        trips=True,
        activity_id=str(tuesday.id),
        criteria={"mode": "BUS", "from_place": "home"},
    )
    assert status(session) == "partial"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "campus", "pool"),
        ("08 12:00", "campus", "home"),  # the evening return (decision of 06/12)
    ]


@pytest.mark.parametrize(
    ("fields", "checked"),
    [({"travel_to": False}, None), ({"depart_from": "friend"}, "Kiné")],
)
def test_the_departure_check_follows_the_journey_there(
    session: Session, fields: dict[str, Any], checked: str | None
) -> None:
    """The worker checks the departure of the next journey there as planned: none when the
    user goes by their own means, the one from the departure place otherwise."""
    week(session)
    physio(session, **fields)
    now = at(7, 13)
    replan(session, FakeRouting(), now, TZ, reason="t")
    departure_job(lambda: nullcontext(session), FakeRouting(), now, TZ)  # type: ignore[arg-type]
    state = get_setting(session, "departure_check")
    assert (state or {}).get("event_title") == checked


@pytest.mark.parametrize(
    ("first", "second", "between"),
    [
        ({"travel_back": False}, {}, [("07 15:20", "home", "friend")]),
        ({}, {"depart_from": "campus"}, [("07 15:20", "campus", "friend")]),
        ({}, {"travel_to": False}, []),
    ],
    ids=["back by own means", "from elsewhere", "there by own means"],
)
def test_two_flexible_activities_follow_each_other_by_their_journeys(
    session: Session, first: dict[str, Any], second: dict[str, Any], between: list[Any]
) -> None:
    """Two activities the model links directly (the pool at 14:00, Léa's at 16:00): the way
    between them follows the journeys of each."""
    week(session)
    physio(session, "flexible", **first)
    ok(
        session,
        "create_event",
        title="Visite",
        scheduling="flexible",
        duration_minutes=60,
        window_start=at(7, 16).isoformat(),
        window_end=at(7, 17).isoformat(),
        place_id="friend",
        **second,
    )
    assert status(session) == "complete"
    assert legs(session) == [
        ("07 09:20", "home", "campus"),
        ("07 13:20", "campus", "pool"),
        *between,
        ("07 17:00", "friend", "home"),  # the evening return (decision of 06/12)
        ("08 09:20", "home", "campus"),
        ("08 12:00", "campus", "home"),
    ]
