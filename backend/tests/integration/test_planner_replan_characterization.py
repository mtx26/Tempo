"""Characterisation of the planner through ``replan``, the catalogue and the worker, before
step 6 of the refonte (ARCHITECTURE.md §13): transport preferences, published anchors and
``Issue`` keys, outages, the observed cancellation, and the targets of step 6 as
``step6`` (expected to fail with the current planner; every test runs with both).

Complements ``tests/test_planner_characterization.py`` (same rules, without a database)."""

from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.db.models import (
    ActivityRow,
    Base,
    FixedEventRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
    StudyTaskRow,
)
from tempo.db.store import digest, replan_request, set_setting
from tempo.planning.service import replan
from tempo.transport.motis import ServedTimetable
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest
from tempo.worker import jobs
from tempo.worker.jobs import travel_profile_job
from tests.integration.conftest import cache_profiles
from tests.integration.test_operations import ok
from tests.integration.test_plan_characterization import assert_coherent, bare_week, local, schedule
from tests.integration.test_planning_service import NOW, TZ, at, published_trips
from tests.test_engine import FakeRouting, Timetable
from tests.test_travel_profile import Network

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("planner")]


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} CASCADE"))


def ride(
    start: datetime, minutes: int, line: str, *, transfers: int = 0, mode: str = "BUS"
) -> Journey:
    """A journey leaving at ``start``; with a transfer, its second half is another line."""
    end = start + timedelta(minutes=minutes)
    middle = start + timedelta(minutes=minutes // 2)
    legs = (
        (Leg(mode, "a", "b", start, end, start, end, False, line=line),)
        if not transfers
        else (
            Leg(mode, "a", "m", start, middle, start, middle, False, line=line),
            Leg(mode, "m", "b", middle, end, middle, end, False, line=f"{line}-bis"),
        )
    )
    return Journey(legs, start, end, transfers, "menu", f"it-{line}-{start:%H%M}")


class Menu:
    """Any pair of places: exactly these journeys."""

    def __init__(self, journeys: list[Journey]) -> None:
        self.journeys = journeys
        self.calls: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        if request.arrive_by:
            found = [j for j in self.journeys if j.arrival <= request.time]
            return PlanPage(tuple(sorted(found, key=lambda j: j.arrival)[::-1]))
        return PlanPage(tuple(j for j in self.journeys if j.departure >= request.time))


class Counting:
    """Routing that counts the requests it receives."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        page: PlanPage = self.inner.plan(request)
        return page


def class_trip(session: Session, now: datetime = NOW) -> dict[str, Any]:
    (trip,) = [
        i
        for i in schedule(session, now, start=at(9, 0), days=1)
        if i["type"] == "travel" and i["destination"] == "campus"
    ]
    return trip


# --- transport preferences and max_transfers, through the published plan ----

PREFERRED = ride(at(9, 8, 20), 40, "E110")  # direct, arrives 9:00
LATE = ride(at(9, 9, 10), 30, "Z", transfers=1)  # one transfer, arrives 9:40: the default choice


@pytest.mark.parametrize(
    ("rules", "expected"),
    [
        ({}, "09:10"),
        ({"k": {"line": "E110"}}, "08:20"),  # soft: ranks before the departure time
        ({"k": {"line": "E110", "strict": True}}, "08:20"),
        ({"k": {"line": "NOPE"}}, "09:10"),  # soft, nobody matches: nothing is excluded
        ({"k": {"line": "NOPE", "strict": True}}, "impossible"),  # strict: nothing left
        ({"k": {"max_transfers": 0, "strict": True}}, "08:20"),
        ({"k": {"max_transfers": 0}}, "08:20"),  # soft: the direct journey ranks first
        ({"k": {"line": "E110", "origin": "Campus"}}, "09:10"),  # another route: not applicable
        ({"k": {"line": "E110", "origin": "Kot", "destination": "Campus"}}, "08:20"),
    ],
    ids=[
        "none",
        "soft line",
        "strict line",
        "soft nobody",
        "strict nobody",
        "strict max_transfers",
        "soft max_transfers",
        "other route",
        "this route",
    ],
)
def test_transport_preferences_choose_the_published_journey(
    session: Session, rules: dict[str, Any], expected: str
) -> None:
    bare_week(session)
    set_setting(session, "transport_preferences", rules)
    replan(session, Menu([PREFERRED, LATE]), NOW, TZ, reason="preferences")
    trip = class_trip(session)
    summary = ok(session, "get_summary")
    if expected == "impossible":
        assert trip["status"] == "impossible" and trip["legs"] == []
        assert summary["plan_status"] == "partial"
        assert any(i.startswith("impossible connection Kot -> Campus") for i in summary["issues"])
    else:
        assert trip["status"] == "routed"
        assert local(trip["departure"]).strftime("%H:%M") == expected
        assert summary["plan_status"] == "complete"


# --- planned locations through the catalogue: anchors and journeys of the published plan ----


def _stay_week(session: Session) -> None:
    bare_week(session)
    session.add(PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60))
    session.flush()
    ok(
        session,
        "set_planned_location",
        place_id="club",
        start="2026-12-08T18:00",
        end="2026-12-09T07:00",
    )


def test_a_planned_location_is_reached_before_it_starts_and_left_when_it_ends(
    session: Session,
) -> None:
    _stay_week(session)
    replan(session, FakeRouting(), NOW, TZ, reason="stay")
    rows = {
        r.anchor: r
        for r in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    }
    assert all(a and a.split(":")[0] in {"stay-in", "stay-out", "to", "home"} for a in rows)
    (into,) = [r for a, r in rows.items() if a and a.startswith("stay-in:")]
    assert (into.origin_id, into.destination_id) == ("home", "club")
    assert into.end_at == at(8, 18)  # arrives by the start of the stay
    (out,) = [r for r in rows.values() if r.origin_id == "club" and r.destination_id != "campus"]
    assert out.start_at == at(9, 7)  # leaves when the stay ends
    assert any(a and a.startswith("to:") and r.destination_id == "campus" for a, r in rows.items())
    assert_coherent(schedule(session, start=at(8, 0), days=3))


def test_published_journeys_keep_their_row_through_an_unchanged_recalculation(
    session: Session,
) -> None:
    """One row per anchor: the identifier of a journey survives a recalculation that changes
    nothing (the calendar UID and the observation depend on it)."""
    _stay_week(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    first = {
        r.anchor: (r.id, r.start_at, r.end_at, r.state)
        for r in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    }
    replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="second")
    again = {
        r.anchor: (r.id, r.start_at, r.end_at, r.state)
        for r in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    }
    assert first and again == first


# --- Issue keys as published ----


def _keys(session: Session) -> dict[str, str]:
    return {n.dedupe_key: n.kind for n in session.scalars(select(NotificationRow))}


def test_issue_keys_are_the_code_and_the_subject_never_the_wording(session: Session) -> None:
    """An impossible connection is notified as ``issue:<code>:<digest(subject)>``; the same
    connection at another recalculation (other wording of its figures) keeps its key."""
    bare_week(session)
    replan(session, Timetable([]), NOW, TZ, reason="no service")
    label = "Kot -> Campus (2026-12-09T08:50:00+00:00)"
    key = f"issue:impossible_connection:{digest(label)}"
    assert _keys(session)[key] == "plan_issue"
    count = len(_keys(session))
    replan(session, Timetable([]), NOW + timedelta(minutes=5), TZ, reason="again")
    assert len(_keys(session)) == count and key in _keys(session)
    (note,) = [n for n in session.scalars(select(NotificationRow)) if n.dedupe_key == key]
    assert note.message == f"impossible connection {label}" and note.resolved_at is None
    replan(session, FakeRouting(), NOW + timedelta(minutes=10), TZ, reason="service back")
    session.refresh(note)
    assert note.resolved_at is not None  # no longer raised: resolved, not repeated


def test_unknown_location_and_unplaced_session_keys(session: Session) -> None:
    """An unknown place is asked as a question (never an ``issue:`` key); a session without
    slot is ``issue:unplaced:<digest(title)>``."""
    bare_week(session)
    session.add(
        FixedEventRow(
            source_id=session.scalars(select(FixedEventRow)).one().source_id,
            uid="tp",
            start_at=at(10, 14),
            end_at=at(10, 16),
            summary="TP",
            location="Salle Z.99",
            status="confirmed",
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )
    session.add(
        ActivityRow(
            kind="training",
            title="Footing",
            duration_minutes=120,
            earliest_start_at=at(9, 10),
            latest_end_at=at(9, 12),
            place_id="campus",
        )
    )
    session.flush()
    replan(session, FakeRouting(), NOW, TZ, reason="keys")
    keys = _keys(session)
    asked = "Où a lieu « TP » (lieu indiqué : « Salle Z.99 ») ? Donnez le lieu ou son adresse "
    asked += "pour que je planifie le trajet."
    assert keys[f"question:{digest(asked)}"] == "question"
    assert not any(k.startswith("issue:unknown_location") for k in keys)
    assert keys[f"issue:unplaced:{digest('Footing')}"] == "plan_issue"


# --- MOTIS outage ----


def test_outage_without_previous_plan_publishes_unknown_journeys_and_one_outage_notice(
    session: Session,
) -> None:
    bare_week(session)
    version = replan(session, FakeRouting(fail=True), NOW, TZ, reason="outage")
    assert version.state == "active"
    trip = class_trip(session)
    assert trip["status"] == "unknown" and trip["legs"] == []
    # With the default class tolerance (10 min) the blocked gap is measured from the attended
    # start (10:10), not the official one (10:00): the longest journey (180 min) before it.
    assert (local(trip["start"]).strftime("%H:%M"), local(trip["end"]).strftime("%H:%M")) == (
        "07:00",
        "10:10",
    )
    summary = ok(session, "get_summary")
    assert summary["plan_status"] == "partial" and summary["unconfirmed_journeys"] == 1
    keys = _keys(session)
    assert keys == {"routing_outage:2026-12-07": "routing_outage"}  # nothing else is raised
    assert version.summary["journeys_to_refresh"] == 1


def test_outage_keeps_the_previous_itinerary_only_when_it_still_reaches_the_class_in_time(
    session: Session,
) -> None:
    bare_week(session)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    assert class_trip(session)["status"] == "routed"
    event = session.scalars(select(FixedEventRow)).one()
    event.start_at, event.end_at = at(9, 9), at(9, 11)  # an hour earlier: the kept train is late
    session.flush()
    replan(session, FakeRouting(fail=True), NOW + timedelta(minutes=1), TZ, reason="outage")
    trip = class_trip(session, NOW + timedelta(minutes=1))
    assert trip["status"] == "unknown" and trip["legs"] == []


def test_no_answer_from_the_solver_rejects_the_attempt_and_keeps_the_previous_plan(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare_week(session)
    previous = replan(session, FakeRouting(), NOW, TZ, reason="first")
    monkeypatch.setattr(cp_model.CpSolver, "solve", lambda self, *a, **k: cp_model.UNKNOWN)
    attempt = replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="slow")
    assert attempt.state == "rejected" and attempt.summary["status"] == "no_solution"
    session.refresh(previous)
    assert previous.state == "active"
    assert any(n.kind == "plan_rejected" for n in session.scalars(select(NotificationRow)))
    assert class_trip(session)["status"] == "routed"


# --- a locked block on a mandatory journey ----


def test_a_locked_study_block_on_a_mandatory_journey_raises_nothing(session: Session) -> None:
    """Decision kept until the user asks otherwise: no proposal, no notification; the journey
    and the locked block both stay where they are."""
    bare_week(session)
    task = StudyTaskRow(subject="maths", effort_minutes=30, target_date=date(2026, 12, 11))
    session.add(task)
    session.flush()
    block = PlanItemRow(
        kind="study",
        task_id=task.id,
        start_at=at(9, 9, 10),
        end_at=at(9, 9, 40),
        state="planned",
        locked=True,
    )
    session.add(block)
    session.flush()
    version = replan(session, Timetable([at(9, 9), at(9, 12, 30)]), NOW, TZ, reason="locked")
    assert version.summary["status"] == "complete" and version.summary["conflicts"] == []
    assert list(session.scalars(select(ProposalRow))) == []
    trip = class_trip(session)
    assert (trip["status"], local(trip["departure"]).strftime("%H:%M")) == ("routed", "09:00")
    session.refresh(block)
    assert block.locked and block.start_at == at(9, 9, 10)
    assert not any(
        n.kind in ("plan_issue", "question") for n in session.scalars(select(NotificationRow))
    )


# --- the worker observes a cancellation, then the plan is recalculated ----


def _cancellation_setup(sessions: sessionmaker[Session]) -> Menu:
    with sessions() as s:
        bare_week(s, class_at=(14, 17))
        s.add(PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60))
        s.flush()
        event = s.scalars(select(FixedEventRow)).one()
        event.start_at, event.end_at = at(8, 14), at(8, 17)
        s.add(
            ActivityRow(
                kind="training",
                title="Footing",
                duration_minutes=60,
                earliest_start_at=at(8, 17),
                latest_end_at=at(8, 21),
                preferred_start_at=at(8, 17, 30),
                place_id="club",
            )
        )
        s.commit()
    return Menu(
        [ride(at(8, h, m), 30, f"T{h}{m:02d}") for h, m in ((9, 0), (13, 30), (17, 0), (18, 30))]
    )


def test_a_cancelled_train_observed_by_the_worker_gives_a_proposal_and_moves_nothing(
    sessions: sessionmaker[Session], planner: str
) -> None:
    """Today's training was reached by the 17:00 train, now cancelled; the next one arrives
    18:30+. After the recalculation the session keeps its hour and a same-day proposal carries
    the alternative: nothing is moved, the user decides."""
    menu = _cancellation_setup(sessions)
    today = at(8, 6)
    with sessions() as s:
        replan(s, menu, today, TZ, reason="first")
        s.commit()
        training = s.scalars(select(ActivityRow)).one()
        held = training.start_at
        assert held is not None and held >= at(8, 17, 30)
        assert any(t["destination"] == "club" for t in published_trips(s))
    cancelled = next(j for j in menu.journeys if j.departure == at(8, 17))
    leg = replace(cancelled.legs[0], realtime=True, cancelled=True)
    seen = replace(cancelled, legs=(leg,))

    def fetch(itinerary: str) -> Journey:
        return (
            seen
            if itinerary == cancelled.itinerary_id
            else next(j for j in menu.journeys if j.itinerary_id == itinerary)
        )

    assert jobs.refresh_travel(sessions, fetch, at(8, 12)) >= 1
    with sessions() as s:
        assert replan_request(s) is not None  # the worker asks for the recalculation
    after = Menu([j for j in menu.journeys if j.departure != at(8, 17)])
    with sessions() as s:
        version = replan(s, after, at(8, 12, 5), TZ, reason="cancellation")
        s.commit()
        training = s.scalars(select(ActivityRow)).one()
        assert training.start_at == held  # not moved
        (proposal,) = s.scalars(select(ProposalRow).where(ProposalRow.status == "pending"))
        assert proposal.kind == "move_activity" and proposal.details["reason"] == "same_day"
        assert datetime.fromisoformat(proposal.details["to_start"]) >= at(8, 19)
        assert version.summary["status"] == "pending_approval"
        assert any(t["destination"] == "campus" for t in published_trips(s))
        club = [t for t in published_trips(s) if t["destination"] == "club"]
        if planner == "new":  # D2: it keeps its way at its slot, now impossible
            assert [t["status"] for t in club] == ["impossible"]
        else:  # DEFECT discovered: the session waits for its proposal without its journey
            assert club == []


# --- targets of step 6 ----


@pytest.mark.step6(
    reason="étape 6 : panne MOTIS = horaire théorique en cache, trajets non confirmés "
    "(`unconfirmed` remplace `stale`)",
)
def test_a_journey_kept_from_the_cache_during_an_outage_is_unconfirmed(session: Session) -> None:
    """The cache is the stored timetable: the travel profiles the worker built."""
    bare_week(session)
    cache_profiles(session, FakeRouting(), NOW, TZ)
    replan(session, FakeRouting(), NOW, TZ, reason="first")
    later = NOW + timedelta(minutes=1)
    replan(session, FakeRouting(fail=True), later, TZ, reason="outage")
    assert class_trip(session, later)["status"] == "unconfirmed"
    assert ok(session, "get_summary", now=later)["plan_status"] == "partial"


def _profiled_week(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        bare_week(s)
        s.commit()
    built = travel_profile_job(
        sessions, Network(), lambda: ServedTimetable("v1", date(2027, 1, 31)), NOW, TZ
    )
    assert built["built"] > 0 and built["missing"] == 0


def test_a_pair_without_profile_is_routed_during_the_calculation(
    sessions: sessionmaker[Session],
) -> None:
    with sessions() as s:
        bare_week(s)
        routing = Counting(FakeRouting())
        replan(s, routing, NOW, TZ, reason="no profile")
        assert routing.calls  # kept by step 6 for the pairs no profile covers


@pytest.mark.step6(
    reason="étape 6 : aucun appel de routage dans le calcul quand les profils des paires sont "
    "présents (aujourd'hui `replan` ignore la table travel_profile)",
)
def test_no_routing_request_during_the_calculation_when_every_profile_is_present(
    sessions: sessionmaker[Session],
) -> None:
    _profiled_week(sessions)
    routing = Counting(FakeRouting())
    with sessions() as s:
        replan(s, routing, NOW, TZ, reason="profiles")
        s.commit()
    assert routing.calls == []
