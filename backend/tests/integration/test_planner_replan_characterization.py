"""Characterisation of the planner through ``replan``, the catalogue and the worker, before
step 6 of the refonte (ARCHITECTURE.md §13): trip conditions, published anchors and
``Issue`` keys, the observed cancellation, and the targets of step 6 (``replan``
runs the new planner since step 6d).

Complements ``tests/test_planner_characterization.py`` (same rules, without a database)."""

import uuid
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.const import PREFERRED_WEIGHT
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ConditionRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
    ProposalRow,
)
from tempo.db.store import digest, replan_request
from tempo.planning.service import replan
from tempo.transport.motis import ServedTimetable
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest
from tempo.worker import jobs
from tempo.worker.jobs import travel_profile_job
from tests.integration.conftest import class_rows, reset, study_task
from tests.integration.test_operations import ok
from tests.integration.test_plan_characterization import assert_coherent, bare_week, local, schedule
from tests.integration.test_planning_service import NOW, TZ, at, published_trips
from tests.test_engine import FakeRouting, Timetable
from tests.test_travel_profile import Network

pytestmark = pytest.mark.integration


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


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


# --- trip conditions and max_transfers, through the published plan ----

PREFERRED = ride(at(9, 8, 20), 40, "E110")  # direct, arrives 9:00
LATE = ride(at(9, 9, 10), 30, "Z", transfers=1)  # one transfer, arrives 9:40: the default choice


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        (None, "09:10"),
        ({"criteria": {"line": "E110"}}, "08:20"),  # soft: ranks before the departure time
        ({"criteria": {"line": "E110"}, "strict": True}, "08:20"),
        ({"criteria": {"line": "NOPE"}}, "09:10"),  # soft, nobody matches: nothing is excluded
        ({"criteria": {"line": "NOPE"}, "strict": True}, "impossible"),  # strict: nothing left
        ({"criteria": {"max_transfers": 0}, "strict": True}, "08:20"),
        ({"criteria": {"max_transfers": 0}}, "08:20"),  # soft: the direct journey ranks first
        ({"criteria": {"line": "E110", "from_place": "campus"}}, "09:10"),  # another route
        ({"criteria": {"line": "E110", "from_place": "home", "to_place": "campus"}}, "08:20"),
        ({"criteria": {"line": "Z"}, "wanted": False}, "08:20"),  # « plutôt pas le Z »
        ({"criteria": {"line": "Z"}, "wanted": False, "strict": True}, "08:20"),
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
        "avoided soft line",
        "avoided strict line",
    ],
)
def test_trip_conditions_choose_the_published_journey(
    session: Session, condition: dict[str, Any] | None, expected: str
) -> None:
    bare_week(session)
    made = (
        None
        if condition is None
        else ok(session, "set_condition", **{"wanted": True, "trips": True, **condition})[
            "condition"
        ]
    )
    replan(session, Menu([PREFERRED, LATE]), NOW, TZ, reason="conditions")
    trip = class_trip(session)
    summary = ok(session, "get_summary")
    if expected == "impossible":
        # The class unreachable: an alert naming the condition, the plan valid (partial).
        assert made is not None and trip["status"] == "impossible" and trip["legs"] == []
        assert summary["plan_status"] == "partial"
        (issue,) = [i for i in summary["issues"] if i.startswith("Correspondance impossible : Kot")]
        named = f"condition de trajet stricte « seulement ligne NOPE » ({made['id']})"
        assert issue.endswith(named)
    else:
        assert trip["status"] == "routed"
        assert local(trip["departure"]).strftime("%H:%M") == expected
        # The menu has no evening journey back (a ``no_return``, decision of 06/12): only that.
        assert [i for i in summary["issues"] if not i.startswith("Aucun trajet de retour")] == []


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
    (out,) = [r for r in rows.values() if r.origin_id == "club"]
    # Left at its end, back home first: 1 h 50 there before leaving for the class at 9:20
    # (``HOME_STAY``, rule of 07/12; before, directly from there, C2).
    assert (out.destination_id, out.start_at) == ("home", at(9, 7))
    assert any(
        a and a.startswith("to:") and (r.origin_id, r.destination_id) == ("home", "campus")
        for a, r in rows.items()
    )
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
    connection at another recalculation (other wording of its figures) keeps its key. The
    subject stays in UTC; the message is in French and local time."""
    bare_week(session)
    replan(session, Timetable([]), NOW, TZ, reason="no service")
    label = "Kot -> Campus (2026-12-09T08:50:00+00:00)"
    key = f"issue:impossible_connection:{digest(label)}"
    assert _keys(session)[key] == "plan_issue"
    count = len(_keys(session))
    replan(session, Timetable([]), NOW + timedelta(minutes=5), TZ, reason="again")
    assert len(_keys(session)) == count and key in _keys(session)
    (note,) = [n for n in session.scalars(select(NotificationRow)) if n.dedupe_key == key]
    assert note.message == "Correspondance impossible : Kot → Campus, le 09/12 à 09:50"
    assert note.resolved_at is None
    replan(session, FakeRouting(), NOW + timedelta(minutes=10), TZ, reason="service back")
    session.refresh(note)
    assert note.resolved_at is not None  # no longer raised: resolved, not repeated


def test_unplaced_session_key(session: Session) -> None:
    """A session without slot is ``issue:unplaced:<digest(title)>`` (an unknown place is the
    synchronisation's question since the location is translated before it is written)."""
    bare_week(session)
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
    assert keys[f"issue:unplaced:{digest('Footing')}"] == "plan_issue"


# --- no answer from the solver ----


def test_no_answer_from_the_solver_rejects_the_attempt_and_keeps_the_previous_plan(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare_week(session)
    previous = replan(session, FakeRouting(), NOW, TZ, reason="first")
    monkeypatch.setattr(cp_model.CpSolver, "solve", lambda self, *a, **k: cp_model.UNKNOWN)
    attempt = replan(session, FakeRouting(), NOW + timedelta(minutes=5), TZ, reason="slow")
    assert attempt.state == "rejected" and attempt.summary["status"] == "no_solution"
    # Issue #9: an attempt stopped at the time limit is measured too (no objective, no bound).
    (audited,) = session.scalars(
        select(AuditEntry).where(
            AuditEntry.action == "replan", AuditEntry.entity_id == str(attempt.id)
        )
    )
    assert audited.details["solver_status"] == "UNKNOWN"
    assert audited.details["objective"] is None and audited.details["bound"] is None
    assert audited.details["prepared_seconds"] >= 0 and audited.details["solver_seconds"] >= 0
    session.refresh(previous)
    assert previous.state == "active"
    assert any(n.kind == "plan_rejected" for n in session.scalars(select(NotificationRow)))
    assert class_trip(session)["status"] == "routed"


# --- a locked block on a mandatory journey ----


def test_a_locked_study_block_on_a_mandatory_journey_raises_nothing(session: Session) -> None:
    """Decision kept until the user asks otherwise: no proposal, no notification; the journey
    and the locked block both stay where they are."""
    bare_week(session)
    task = study_task("maths", 30, date(2026, 12, 11))
    session.add(task)
    session.flush()
    block = PlanItemRow(
        kind="session",
        activity_id=task.id,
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
        (event,) = class_rows(s)
        event.earliest_start_at, event.latest_end_at = at(8, 14), at(8, 17)
        footing = ActivityRow(
            id=uuid.uuid4(),
            kind="training",
            title="Footing",
            duration_minutes=60,
            earliest_start_at=at(8, 17),
            latest_end_at=at(8, 21),
            place_id="club",
        )
        s.add(footing)
        s.add(  # wished on Tuesday at 17:30
            ConditionRow(
                wanted=True,
                weight=PREFERRED_WEIGHT,
                activity_id=footing.id,
                ranges=[{"days": [1], "start": "17:30", "end": "18:30"}],
            )
        )
        s.commit()
    return Menu(
        [
            ride(at(8, h, m), 30, f"T{h}{m:02d}")
            # 21:30: the way home after the training (the evening return, decision of 06/12)
            for h, m in ((9, 0), (13, 30), (17, 0), (18, 30), (21, 30))
        ]
    )


def test_a_cancelled_train_observed_by_the_worker_moves_todays_training(
    sessions: sessionmaker[Session],
) -> None:
    """Today's training was reached by the 17:00 train, now cancelled; the next one arrives
    18:30+. The recalculation moves the session (not locked, not begun) after that train,
    without a proposal."""
    menu = _cancellation_setup(sessions)
    today = at(8, 6)
    with sessions() as s:
        replan(s, menu, today, TZ, reason="first")
        s.commit()
        training = s.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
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
        training = s.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
        assert training.start_at is not None and training.start_at >= at(8, 19)
        assert list(s.scalars(select(ProposalRow))) == []
        assert version.state == "active"
        assert any(t["destination"] == "campus" for t in published_trips(s))
        club = [t for t in published_trips(s) if t["destination"] == "club"]
        assert [t["status"] for t in club] == ["routed"]


# --- targets of step 6 ----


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


def test_no_routing_request_during_the_calculation_when_every_profile_is_present(
    sessions: sessionmaker[Session],
) -> None:
    _profiled_week(sessions)
    routing = Counting(FakeRouting())
    with sessions() as s:
        replan(s, routing, NOW, TZ, reason="profiles")
        s.commit()
    assert routing.calls == []
