"""Travel profiles on a REAL PostgreSQL with a simulated MOTIS: which profiles are built, what
invalidates them, which version is read, and what a MOTIS outage leaves in place."""

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import REPLAN_RETRY_AFTER
from tempo.db.models import (
    ActivityRow,
    Base,
    FixedEventRow,
    JobRunRow,
    PlaceAliasRow,
    PlaceRow,
    PlannedLocationRow,
    TemporaryAccessRow,
    TravelProfileRow,
)
from tempo.db.store import access_routing, job_statuses, set_setting
from tempo.domain.models import EventStatus
from tempo.planning.profiles import reader
from tempo.sync.ics_repository import get_or_create_source
from tempo.transport.itinerary import TransportPreference, TransportPreferences
from tempo.transport.motis import MotisClient, ServedTimetable
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import PlanPage, PlanRequest, RoutingUnavailableError
from tempo.worker import __main__ as worker
from tempo.worker import jobs
from tempo.worker.jobs import PROFILES_JOB, run_job, travel_profile_job, travel_profiles_due
from tests.test_travel_profile import Network

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)
"""Monday; the horizon (3 days) runs to Thursday 10."""
V1 = ServedTimetable("v1", date(2027, 1, 31))


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


class Motis(Network):
    """The simulated network, failing from its ``fail_from``-th request."""

    def __init__(self, fail_from: int | None = None) -> None:
        super().__init__()
        self.fail_from = fail_from

    def plan(self, request: PlanRequest) -> PlanPage:
        if self.fail_from is not None and len(self.calls) >= self.fail_from:
            self.calls.append(request)
            raise RoutingUnavailableError("MOTIS down")
        return super().plan(request)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


def configure(sessions: sessionmaker[Session]) -> None:
    """Classes at the campus on Monday and Wednesday, a training at the gym that may take
    place Tuesday or Wednesday, a stay at Dad's from Thursday evening, a remote meeting and an
    all-day event (neither travels)."""
    with sessions() as s:
        s.add_all(
            [
                PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
                PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
                PlaceRow(id="gym", name="Salle", latitude=50.80, longitude=4.40),
                PlaceRow(id="dad", name="Papa", latitude=50.50, longitude=4.50),
                PlaceRow(id="stop", name="Arrêt", latitude=50.669, longitude=4.613),
            ]
        )
        s.flush()
        s.add(PlaceAliasRow(alias="auditoire a.1", place_id="campus"))
        source = get_or_create_source(s, "université")
        for day, start in ((7, 10), (9, 14)):
            s.add(
                FixedEventRow(
                    source_id=source.id,
                    uid=f"c{day}",
                    start_at=at(day, start),
                    end_at=at(day, start + 2),
                    summary="Analyse",
                    location="Auditoire A.1",
                    status=EventStatus.CONFIRMED,
                    first_seen_at=NOW,
                    updated_at=NOW,
                )
            )
        s.add_all(
            [
                ActivityRow(
                    kind="training",
                    title="Fractionné",
                    duration_minutes=60,
                    earliest_start_at=at(8, 8),
                    latest_end_at=at(9, 20),
                    place_id="gym",
                ),
                ActivityRow(
                    kind="personal",
                    title="Réunion",
                    duration_minutes=60,
                    earliest_start_at=at(10, 9),
                    latest_end_at=at(10, 10),
                    place_id="campus",
                    scheduling="fixed",
                    remote=True,
                ),
                ActivityRow(
                    kind="personal",
                    title="Salon",
                    duration_minutes=1440,
                    earliest_start_at=at(8, 0),
                    latest_end_at=at(9, 0),
                    place_id="campus",
                    scheduling="fixed",
                    all_day=True,
                ),
                PlannedLocationRow(place_id="dad", start_at=at(10, 18), end_at=at(11, 18)),
            ]
        )
        set_setting(
            s,
            "residence_alternation",
            {"residences": ["home"], "first_day": "2026-01-02", "period_days": 7},
        )
        set_setting(s, "horizon_days", 3)
        s.commit()


PLACES = {
    6: {"home"},
    7: {"home", "campus"},
    8: {"home", "gym"},
    9: {"home", "campus", "gym"},
    10: {"home", "dad"},
    11: {"home", "dad"},
}
"""Places used each day (``useful_places``)."""


def pairs(day: int) -> set[tuple[str, str]]:
    """The profiles of a day: to a place used that day, from one used that day or the day
    before (the first journey of a day leaves from where the previous one ended)."""
    return {(a, b) for a in PLACES[day] | PLACES[day - 1] for b in PLACES[day] if a != b}


EXPECTED = {day: pairs(day) for day in (7, 8, 9, 10)}


def using(place: str) -> dict[int, set[tuple[str, str]]]:
    return {day: {p for p in found if place in p} for day, found in EXPECTED.items()}


def stored(sessions: sessionmaker[Session]) -> dict[tuple[str, str, str, int], TravelProfileRow]:
    with sessions() as s:
        return {
            (r.feed_version, r.origin_place_id, r.destination_place_id, r.service_date.day): r
            for r in s.scalars(select(TravelProfileRow))
        }


def build(
    sessions: sessionmaker[Session],
    routing: Motis,
    now: datetime = NOW,
    served: ServedTimetable = V1,
    **kw: Any,
) -> dict[str, int]:
    return travel_profile_job(sessions, routing, lambda: served, now, TZ, **kw)


def keys(pairs: dict[int, set[tuple[str, str]]], version: str = "v1") -> set[Any]:
    return {(version, a, b, day) for day, found in pairs.items() for a, b in found}


def test_one_whole_day_search_per_pair_of_places_used_each_day(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    routing = Motis()
    assert build(sessions, routing) == {"built": 18, "missing": 0, "removed": 0}
    assert set(stored(sessions)) == keys(EXPECTED)
    assert len(routing.calls) == 18
    assert all(r.first is None and not r.realtime for r in routing.calls)
    assert {r.window for r in routing.calls} == {timedelta(hours=24, minutes=1)}
    assert build(sessions, routing)["built"] == 0  # incremental: nothing missing
    assert len(routing.calls) == 18
    with sessions() as s:
        places = {p.id: Place(p.id, p.name, p.coordinates) for p in s.scalars(select(PlaceRow))}
        access = access_routing(s, routing)
        read = reader(s, date(2026, 12, 7), date(2026, 12, 7), TZ)
        monday = read(access, places["home"], places["campus"], date(2026, 12, 7))
        assert monday is not None and monday.reserve(at(7, 9, 50)) is not None
        assert read(access, places["home"], places["gym"], date(2026, 12, 7)) is None


def test_reading_applies_strict_and_soft_transport_preferences(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    build(sessions, Motis())
    with sessions() as s:
        home, campus = (
            Place(p.id, p.name, p.coordinates)
            for p in (s.get(PlaceRow, "home"), s.get(PlaceRow, "campus"))
            if p is not None
        )
        found = reader(s, date(2026, 12, 7), date(2026, 12, 7), TZ)(
            access_routing(s, Motis()), home, campus, date(2026, 12, 7)
        )
    assert found is not None

    def rules(**rule: Any) -> Any:
        return TransportPreferences({"rule": TransportPreference(**rule)}, (), TZ).for_route(
            "Kot", "Campus"
        )

    deadline = at(7, 9, 40)
    plain = found.reserve(deadline)
    soft = found.reserve(deadline, rules(line="2"))
    strict = found.reserve(deadline, rules(max_transfers=0, strict=True))
    # bus 9:00 -> 9:40 leaves last; the train arriving in time leaves at 8:10, the walk at 8:45
    assert plain is not None and plain.legs[0].line == "1" and plain.departure == at(7, 9)
    assert soft is not None and soft.legs[0].line == "2" and soft.departure == at(7, 8, 10)
    assert strict is not None and strict.transfers == 0 and strict.departure == plain.departure
    assert found.reserve(deadline, rules(max_transfers=0)) == plain
    assert found.reserve(deadline, rules(line="9", strict=True)) is None


@pytest.mark.parametrize(
    ("change", "rebuilt", "regimes"),
    [
        pytest.param(
            lambda s: s.execute(
                update(PlaceRow).where(PlaceRow.id == "gym").values(latitude=50.81)
            ),
            using("gym"),
            1,
            id="coordinates of a place",
        ),
        pytest.param(
            lambda s: s.execute(
                update(PlaceRow).where(PlaceRow.id == "campus").values(motis_stop_id="sncb_9")
            ),
            using("campus"),
            1,
            id="MOTIS stop of a place",
        ),
        pytest.param(
            lambda s: s.execute(
                update(PlaceRow)
                .where(PlaceRow.id == "home")
                .values(access_place_id="stop", access_minutes=10)
            ),
            using("home"),
            1,
            id="access point of a place",
        ),
        pytest.param(
            lambda s: s.add(
                TemporaryAccessRow(
                    place_id="campus",
                    access_place_id="stop",
                    access_minutes=5,
                    start_at=at(9, 13),
                    end_at=at(9, 17),
                )
            ),
            {9: {p for p in EXPECTED[9] if "campus" in p}},
            3,  # before, during and after the access at the campus: one search each
            id="temporary access on one date",
        ),
        pytest.param(
            lambda s: set_setting(s, "max_journey_minutes", 120),
            EXPECTED,
            1,
            id="door-to-door limit",
        ),
    ],
)
def test_a_changed_context_rebuilds_only_its_profiles(
    sessions: sessionmaker[Session],
    change: Any,
    rebuilt: dict[int, set[tuple[str, str]]],
    regimes: int,
) -> None:
    configure(sessions)
    build(sessions, Motis())
    before = stored(sessions)
    with sessions() as s:
        change(s)
        s.commit()
    routing = Motis()
    later = NOW + timedelta(minutes=1)
    count = sum(len(pairs) for pairs in rebuilt.values())
    assert build(sessions, routing, later) == {"built": count, "missing": 0, "removed": count}
    assert len(routing.calls) == count * regimes
    after = stored(sessions)
    assert set(after) == set(before)
    assert {k for k, row in after.items() if row.computed_at == later} == keys(rebuilt)
    changed = {k for k in after if after[k].context_hash != before[k].context_hash}
    assert changed == keys(rebuilt)


def test_a_new_date_is_added_and_a_past_one_removed(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    build(sessions, Motis())
    routing = Motis()
    tomorrow = NOW + timedelta(days=1)
    assert build(sessions, routing, tomorrow) == {"built": 2, "missing": 0, "removed": 2}
    # Friday 11: home, and Dad's until the end of the stay
    assert set(stored(sessions)) == keys({**EXPECTED, 11: pairs(11)}) - keys({7: EXPECTED[7]})


def test_a_deleted_place_takes_its_profiles(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    build(sessions, Motis())
    assert any("dad" in key for key in stored(sessions))
    with sessions() as s:
        s.execute(update(PlannedLocationRow).values(place_id="home"))
        s.delete(s.get(PlaceRow, "dad"))
        s.commit()
    assert not any("dad" in key for key in stored(sessions))


class Closed(Motis):
    """A timetable without any journey: what a profile of it gives is easy to tell apart."""

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        return PlanPage()


def read(sessions: sessionmaker[Session], day: int = 7) -> bool | None:
    """Whether the stored profile home -> campus of that day has a journey; None: absent."""
    with sessions() as s:
        home, campus = (s.get(PlaceRow, i) for i in ("home", "campus"))
        assert home is not None and campus is not None
        origin, destination = (Place(p.id, p.name, p.coordinates) for p in (home, campus))
        when = date(2026, 12, day)
        found = reader(s, when, when, TZ)(access_routing(s, Motis()), origin, destination, when)
    return None if found is None else found.reserve(at(day, 9, 50)) is not None


def test_a_new_timetable_replaces_the_previous_one_at_the_start_of_a_round(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(sessions)
    build(sessions, Motis())
    clock = iter(range(1000))
    monkeypatch.setattr(jobs, "monotonic", lambda: float(next(clock)))
    v2 = ServedTimetable("v2", V1.last_day)
    later = NOW + timedelta(hours=1)
    partial = build(sessions, Closed(), later, v2, budget=4)
    assert partial == {"built": 3, "missing": 15, "removed": 18}
    assert set(stored(sessions)) == keys({7: EXPECTED[7], 8: {("campus", "gym")}}, "v2")
    assert read(sessions) is False  # the new timetable, without any journey
    assert read(sessions, 9) is None  # not built yet: routed directly
    assert build(sessions, Closed(), later, v2, budget=100) == {
        "built": 15,
        "missing": 0,
        "removed": 0,
    }
    assert set(stored(sessions)) == keys(EXPECTED, "v2")


def test_a_motis_outage_deletes_nothing_and_the_profiles_stay_readable(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    build(sessions, Motis())
    found = {key: (row.context_hash, row.computed_at) for key, row in stored(sessions).items()}

    def down() -> ServedTimetable:
        raise RoutingUnavailableError("MOTIS down")

    later = NOW + timedelta(hours=1)
    assert not run_job(
        sessions, PROFILES_JOB, lambda: travel_profile_job(sessions, Motis(), down, later, TZ)
    )
    assert {k: (r.context_hash, r.computed_at) for k, r in stored(sessions).items()} == found
    assert read(sessions) is True  # the theoretical timetable in cache
    with sessions() as s:
        (status,) = [j for j in job_statuses(s) if j["name"] == PROFILES_JOB]
    assert status["status"] == "error" and status["last_error"] == "RoutingUnavailableError"


def test_a_failed_search_keeps_what_was_built_and_fails_the_job(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    routing = Motis(fail_from=3)
    assert not run_job(sessions, PROFILES_JOB, lambda: build(sessions, routing))
    assert set(stored(sessions)) == keys({7: EXPECTED[7], 8: {("campus", "gym")}})
    # 3 searches, then one failed search per remaining pair (a pair is not tried twice)
    assert len(routing.calls) == 13
    with sessions() as s:
        (run,) = [j for j in s.scalars(select(JobRunRow)) if j.name == PROFILES_JOB]
    assert run.last_status == "error" and run.last_error is not None
    assert "Kot" not in run.last_error and "home" not in run.last_error  # no place named


class Refusing(Motis):
    """The simulated network refusing its first request (HTTP 429): no journey, no outage."""

    def plan(self, request: PlanRequest) -> PlanPage:
        if not self.calls:
            self.calls.append(request)
            return PlanPage(refused="MOTIS returned HTTP 429: too many requests")
        return super().plan(request)


def test_a_refused_search_is_never_stored(sessions: sessionmaker[Session]) -> None:
    """Review of R5 (M4): a refused search (a passing 4xx) is not stored: its pair is not
    impossible until the next timetable; the calculation searches it directly, and the next
    round builds it."""
    configure(sessions)
    assert run_job(sessions, PROFILES_JOB, lambda: build(sessions, Refusing()))
    with sessions() as s:
        (run,) = [j for j in s.scalars(select(JobRunRow)) if j.name == PROFILES_JOB]
    assert run.last_status == "ok"
    assert len(stored(sessions)) == 17
    assert build(sessions, Motis()) == {"built": 1, "missing": 0, "removed": 0}
    assert set(stored(sessions)) == keys(EXPECTED)


class Deleting(Motis):
    """A place is deleted by another transaction while its first profile is searched."""

    def __init__(self, sessions: sessionmaker[Session], place: str) -> None:
        super().__init__()
        self.sessions, self.place = sessions, place

    def plan(self, request: PlanRequest) -> PlanPage:
        if len(self.calls) == 2:  # Tuesday campus -> gym, the first search with the gym
            with self.sessions.begin() as s:
                s.delete(s.get(PlaceRow, self.place))
        return super().plan(request)


def test_a_place_deleted_during_a_round_drops_its_profiles_without_failing(
    sessions: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    configure(sessions)
    routing = Deleting(sessions, "gym")
    assert run_job(sessions, PROFILES_JOB, lambda: build(sessions, routing))
    without_gym = {day: {p for p in pairs if "gym" not in p} for day, pairs in EXPECTED.items()}
    assert set(stored(sessions)) == keys(without_gym)
    with sessions() as s:
        (run,) = [j for j in s.scalars(select(JobRunRow)) if j.name == PROFILES_JOB]
    assert run.last_status == "ok" and run.last_error is None
    assert "gym" not in caplog.text and "Salle" not in caplog.text
    assert build(sessions, Motis()) == {"built": 0, "missing": 0, "removed": 0}


def test_a_failed_round_waits_like_an_automatic_replan(sessions: sessionmaker[Session]) -> None:
    def fails() -> None:
        raise RoutingUnavailableError("MOTIS down")

    now = datetime.now(UTC)
    assert travel_profiles_due(sessions, now)
    run_job(sessions, PROFILES_JOB, fails)
    assert not travel_profiles_due(sessions, now)
    assert not travel_profiles_due(sessions, now + REPLAN_RETRY_AFTER - timedelta(seconds=5))
    assert travel_profiles_due(sessions, now + REPLAN_RETRY_AFTER + timedelta(seconds=5))


def motis_body(page: PlanPage) -> dict[str, Any]:
    """A MOTIS v6 answer carrying the simulated journeys (fields the client reads)."""

    def stamp(value: datetime) -> str:
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    def itinerary(journey: Any) -> dict[str, Any]:
        return {
            "startTime": stamp(journey.departure),
            "endTime": stamp(journey.arrival),
            "transfers": journey.transfers,
            "id": str(uuid.uuid4()),
            "legs": [
                {
                    "mode": leg.mode,
                    "from": {"name": leg.origin_name},
                    "to": {"name": leg.destination_name},
                    "startTime": stamp(leg.start),
                    "endTime": stamp(leg.end),
                    "scheduledStartTime": stamp(leg.scheduled_start),
                    "scheduledEndTime": stamp(leg.scheduled_end),
                    "realTime": False,
                    "routeShortName": leg.line,
                }
                for leg in journey.legs
            ],
        }

    return {
        "itineraries": [itinerary(j) for j in page.itineraries],
        "direct": [itinerary(j) for j in page.direct],
    }


def test_profiles_are_the_last_job_of_a_worker_round(
    sessions: sessionmaker[Session],
) -> None:
    """The real round with a MOTIS client (the served timetable comes from its metrics): the
    departure check, the reminders and the re-plan never wait for the profiles."""
    configure(sessions)
    network = Network()
    nowhere = Coordinates(0, 0)

    def motis(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/metrics":
            last = 'nigiri_timetable_last_day_timestamp_seconds{tag="x"} 1801439999'
            return httpx2.Response(200, text=last)
        params = request.url.params
        window = timedelta(seconds=int(params.get("searchWindow", "7200")))
        query = PlanRequest(
            nowhere,
            nowhere,
            datetime.fromisoformat(params["time"]),
            params["arriveBy"] == "true",
            window,
        )
        return httpx2.Response(200, json=motis_body(network.plan(query)))

    client = MotisClient(
        "http://routing:8080", http_client=httpx2.Client(transport=httpx2.MockTransport(motis))
    )
    settings = worker.WorkerSettings(database_url=SecretStr("postgresql://unused"))
    with httpx2.Client() as http:
        worker.tick(sessions, http, client, settings, TZ, NOW, due_ics=False, due_departure=True)
    with sessions() as s:
        runs = {j.name: j for j in s.scalars(select(JobRunRow))}
    assert runs[PROFILES_JOB].last_status == "ok"
    started = {name: run.last_started_at for name, run in runs.items()}
    others = ("replan", "reminders", "departure_check", "retention", "conversation_retention")
    assert all(started[name] < started[PROFILES_JOB] for name in others)  # type: ignore[operator]
    assert len(stored(sessions)) == 18
