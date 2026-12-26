"""A confirmed preview is published as it is (issue #2, user's decisions of 19/12): no
calculation at the agreement; refused once a session of the preview has begun; a real-time
change of the journeys meanwhile never makes it obsolete. Claude's requests (``prepare``,
``confirm``) on a REAL PostgreSQL: the same path as Lia's, without a model."""

import re
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any, NoReturn

import pytest
from sqlalchemy import delete, insert, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from tempo.application import requests
from tempo.application.requests import Change, DecideIn, ProposeIn, confirm, prepare
from tempo.assistant.catalog import OpContext, kept_activities, run_operation
from tempo.db.models import (
    ActivityRow,
    ConditionRow,
    NotificationRow,
    PhonePositionRow,
    PlanItemRow,
    ProposalRow,
    ReplanStateRow,
)
from tempo.db.store import (
    active_version,
    get_setting,
    replan_state,
    request_replan,
    set_setting,
)
from tempo.planning.service import replan
from tempo.planning.views import changes_by_day, schedule_items
from tempo.timeutil import end_of_day
from tests.integration.conftest import add_class
from tests.integration.test_planning_service import NOW, TZ, at, seed, study_rows
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration

STUDY = {
    "kind": "study",
    "title": "Physique",
    "duration_minutes": 240,
    "splittable": True,
    "deadline": "2026-12-11",
}
LATER = {**STUDY, "title": "Chimie", "duration_minutes": 60, "deadline": "2026-12-12"}
CLUB = {
    "title": "Rendez-vous au club",
    "scheduling": "fixed",
    "start": "2026-12-07T14:45",
    "duration_minutes": 60,
    "place_id": "club",
}
"""An event at the club on Monday at 14:45: its journey there leaves at 14:05."""
OBSOLETE = "Cette demande n'est plus valable ; aucune modification. Demandez un nouvel aperçu."


def context(session: Session, now: datetime = NOW) -> OpContext:
    return OpContext(session, now, TZ, "claude", FakeRouting(), user_id="claude")


def plan_items(session: Session, now: datetime = NOW) -> list[dict[str, Any]]:
    """The plan as a preview reads it: from ``now`` to the end of the horizon."""
    horizon = now + timedelta(days=int(get_setting(session, "horizon_days")))
    return schedule_items(
        session, now, end_of_day(horizon.astimezone(TZ).date(), TZ), tz=TZ, as_of=now
    )


def preview(
    session: Session, changes: list[dict[str, Any]], now: datetime = NOW
) -> tuple[uuid.UUID, list[dict[str, Any]], str]:
    """A request of these changes previewed: its id, the days it changes and its words."""
    body = ProposeIn.model_validate({"changes": changes})
    reply = prepare(context(session, now), body)
    assert reply.status == "pending_confirmation" and reply.proposal_id, reply.text
    return uuid.UUID(reply.proposal_id), reply.display[0]["data"]["days"], reply.text


def agree(session: Session, proposal: uuid.UUID, now: datetime = NOW) -> tuple[str, str]:
    return confirm(context(session, now), DecideIn(proposal_id=proposal, approve=True))


def nothing_begins(session: Session, asked: datetime, end: datetime, agreed: datetime) -> None:
    """No session is placed from ``end`` (the end of the session under way) to the agreement: a
    strict condition of everything flexible, set at ``asked``. The solver returns any of several
    plans of equal cost (issue #40): in some, a session of another activity begins right at that
    end, which makes the preview obsolete for itself (a session it places has begun), as its
    rule wants, and hides what the test is about. Sessions only: a condition never holds a
    journey nor a fixed event, and the plan already published is not computed again."""
    gap = {
        "from": f"{agreed.astimezone(TZ):%Y-%m-%d}",
        "to": f"{agreed.astimezone(TZ):%Y-%m-%d}",
        "start": f"{end.astimezone(TZ):%H:%M}",
        "end": f"{agreed.astimezone(TZ) + timedelta(minutes=1):%H:%M}",
    }
    avoided = {"wanted": False, "strict": True, "ranges": [gap]}
    assert run_operation(context(session, asked), "set_condition", avoided)["ok"]


def no_calculation(*_: Any, **__: Any) -> NoReturn:
    raise AssertionError("aucun calcul à l'accord : l'aperçu est publié tel quel")


def agreed_as_previewed(
    session: Session, monkeypatch: pytest.MonkeyPatch, changes: list[dict[str, Any]]
) -> tuple[str, str]:
    """``changes`` previewed then agreed: the plan published is the preview's, day by day,
    without any calculation at the agreement. Returns the words of the preview and of the
    agreement."""
    before = plan_items(session)
    proposal, days, words = preview(session, changes)
    assert days, words
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert changes_by_day(before, plan_items(session), TZ) == days
    return words, told


def planned(session: Session) -> None:
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="test")


Placed = set[tuple[str, datetime, datetime]]


def activities(session: Session, title: str) -> dict[str, ActivityRow]:
    rows = session.scalars(select(ActivityRow).where(ActivityRow.title == title))
    return {str(row.id): row for row in rows}


def previewed(session: Session, proposal: uuid.UUID, title: str | None = None) -> Placed:
    """The sessions the plan of a preview places (``details.publication``), of the activities
    titled ``title`` (None: all)."""
    sessions = session.get_one(ProposalRow, proposal).details["publication"]["sessions"]
    titled = None if title is None else set(activities(session, title))
    return {
        (s["activity"], datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]))
        for s in sessions
        if titled is None or s["activity"] in titled
    }


def published(session: Session, title: str | None = None) -> Placed:
    """The planned sessions of the published plan, of the activities titled ``title`` (None:
    all), each within the window of its activity."""
    rows = session.scalars(
        select(PlanItemRow).where(PlanItemRow.kind == "session", PlanItemRow.state == "planned")
    )
    titled = None if title is None else activities(session, title)
    found = set()
    for row in rows:
        if titled is not None and str(row.activity_id) not in titled:
            continue
        activity = session.get_one(ActivityRow, row.activity_id)
        start, end = row.start_at, row.end_at
        assert start is not None and end is not None
        assert activity.earliest_start_at is None or activity.earliest_start_at <= start
        assert activity.latest_end_at is None or end <= activity.latest_end_at
        found.add((str(row.activity_id), start, end))
    return found


def journeys(session: Session) -> set[tuple[str | None, datetime, datetime]]:
    rows = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
    return {(row.anchor, row.start_at, row.end_at) for row in rows}


def leaving(session: Session, proposal: uuid.UUID, after: datetime, by: datetime) -> list[str]:
    """The anchors of the journeys of a preview's plan leaving after ``after``, by ``by``."""
    trips = session.get_one(ProposalRow, proposal).details["publication"]["journeys"]
    return [t["anchor"] for t in trips if after < datetime.fromisoformat(t["start_at"]) <= by]


def test_the_agreement_publishes_the_sessions_of_the_preview(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 1: the plan the user agreed to is the one published, never a new calculation
    (which could place the sessions elsewhere at an equal score)."""
    planned(session)
    agreed_as_previewed(session, monkeypatch, [{"name": "create_event", "arguments": STUDY}])
    version = active_version(session)
    assert version is not None and version.summary["status"] == "complete"
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Physique")).one()


def test_a_series_is_published_as_previewed(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A series created by the request: its occurrences take the identifiers of the preview,
    and the sessions it moves are those the preview showed."""
    planned(session)
    series = {
        "title": "Atelier",
        "scheduling": "fixed",
        "start": "2026-12-07T14:00",
        "duration_minutes": 180,
        "travel_to": False,
        "travel_back": False,
        "rrule": "FREQ=DAILY;COUNT=3",
    }
    agreed_as_previewed(
        session,
        monkeypatch,
        [
            {"name": "create_event", "arguments": series},
            {"name": "create_event", "arguments": STUDY},
        ],
    )
    occurrences = session.scalars(select(ActivityRow).where(ActivityRow.title == "Atelier"))
    assert len(occurrences.all()) == 3


def test_a_partial_plan_is_published_with_its_problems(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview whose plan is partial (an activity without a possible slot, another placed)
    is published as it is: the same problems, told at the agreement as in the preview."""
    planned(session)
    blocked = {
        "title": "Bloquée",
        "scheduling": "flexible",
        "duration_minutes": 120,
        "window_start": "2026-12-09T10:00",
        "window_end": "2026-12-09T12:00",
        "travel_to": False,
        "travel_back": False,
    }
    words, told = agreed_as_previewed(
        session,
        monkeypatch,
        [
            {"name": "create_event", "arguments": blocked},
            {"name": "create_event", "arguments": STUDY},
        ],
    )
    problem = "Attention : « Bloquée » sans créneau possible (120 min)."
    assert problem in words and problem in told, (words, told)
    version = active_version(session)
    assert version is not None and version.summary["status"] == "partial"
    row = session.scalars(select(ActivityRow).where(ActivityRow.title == "Bloquée")).one()
    assert str(row.id) in version.summary["unplaced_activities"]


@pytest.mark.parametrize(
    ("late", "moved"), [("started", False), ("ended", False), ("started", True)]
)
def test_an_agreement_once_a_session_of_the_preview_began_is_refused(
    session: Session, late: str, moved: bool
) -> None:
    """Decision 2: a session of the preview has begun (or is over) at the agreement, whether
    the preview kept it or moved it: the preview is out of date, refused as obsolete (nothing
    applied); the same request made again is previewed and agreed."""
    planned(session)
    first = study_rows(session)[0]
    start, end = first.start_at.astimezone(TZ), first.end_at.astimezone(TZ)
    changes = [{"name": "create_event", "arguments": LATER}]
    if moved:  # a fixed event over it: the preview moves it later
        minutes = int((end - start).total_seconds() // 60)
        meeting = {
            "title": "Rendez-vous",
            "scheduling": "fixed",
            "start": start.replace(tzinfo=None).isoformat(timespec="minutes"),
            "duration_minutes": minutes,
            "travel_to": False,
            "travel_back": False,
        }
        changes.insert(0, {"name": "create_event", "arguments": meeting})
    asked = start - timedelta(minutes=5)
    proposal, _, _ = preview(session, changes, asked)
    agreed = (start if late == "started" else end) + timedelta(minutes=1)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    assert agree(session, proposal, agreed) == ("obsolete", OBSOLETE)
    assert row.status == "obsolete"
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Chimie")) is None
    again, _, _ = preview(session, changes, agreed)
    status, told = agree(session, again, agreed)
    assert status == "completed", told
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Chimie")).one()


@pytest.mark.parametrize("cause", ["transport", "departure"])
def test_a_real_time_change_meanwhile_never_makes_the_preview_obsolete(
    session: Session, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Decision 3: a delay observed, then a journey compromised (or a departure missed) and
    the plan published again for it by the worker, between the preview and the agreement: the
    agreement holds and publishes the preview's sessions; the journeys are not part of it and
    follow the usual mechanism (a re-plan stays requested for that cause)."""
    planned(session)
    before = plan_items(session)
    proposal, days, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    trip = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel")).first()
    assert trip is not None
    trip.observed = {"refresh_status": "checked", "refresh_attempt_at": NOW.isoformat()}
    request_replan(session, NOW, cause)
    replan(session, FakeRouting(), NOW, TZ, reason="requested")  # the worker's
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert changes_by_day(before, plan_items(session), TZ) == days
    state = replan_state(session)
    assert state.revision is not None and state.reasons == [cause]


def test_a_change_of_the_inputs_meanwhile_still_makes_the_preview_obsolete(
    session: Session,
) -> None:
    """Only real time is tolerated: another change of the plan between the preview and the
    agreement makes it obsolete, as before."""
    planned(session)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    request_replan(session, NOW, "ics")
    assert agree(session, proposal) == ("obsolete", OBSOLETE)


def test_a_change_already_waiting_at_the_preview_never_makes_it_obsolete(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #68: a service's change waits for its re-plan when the preview is prepared, so
    the preview counts it; the worker publishes that re-plan before the agreement. Nothing
    changed that the preview did not see: the agreement holds. A change made after it still
    makes it obsolete."""
    planned(session)
    request_replan(session, NOW, "operation")  # a service's change, not planned yet
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    replan(session, FakeRouting(), NOW, TZ, reason="requested")  # the worker's
    assert replan_state(session).revision is None
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    monkeypatch.undo()
    again, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY | {"title": "B"}}])
    request_replan(session, NOW, "operation")
    replan(session, FakeRouting(), NOW, TZ, reason="requested")
    assert agree(session, again) == ("obsolete", OBSOLETE)


def test_an_older_preview_is_refused_then_the_request_is_made_again(session: Session) -> None:
    """A preview saved before its plan was kept with it (before #2) cannot be published as it
    is: refused as obsolete, nothing applied; the request made again is agreed."""
    planned(session)
    changes = [{"name": "create_event", "arguments": STUDY}]
    proposal, _, _ = preview(session, changes)
    row = session.get_one(ProposalRow, proposal)
    row.details = {key: value for key, value in row.details.items() if key != "publication"}
    session.flush()
    assert agree(session, proposal) == ("obsolete", OBSOLETE)
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Physique")) is None
    again, _, _ = preview(session, changes)
    status, told = agree(session, again)
    assert status == "completed", told
    assert session.scalars(select(ActivityRow).where(ActivityRow.title == "Physique")).one()


def test_a_preview_saved_without_subject_still_publishes_its_questions(session: Session) -> None:
    """Issue #36: the plan of a preview keeps the subject of its questions and conflicts; one
    saved without it (before 0.24) is still published as it is, its questions and conflicts
    then without subject."""
    planned(session)
    add_class(session, "quiz", at(9, 14), at(9, 16), "Test de chimie")  # maybe an exam: asked
    add_class(session, "lab-8", at(8, 11), at(8, 13), "Labo")  # over Monday's « Analyse »
    session.flush()
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    row = session.get_one(ProposalRow, proposal)
    publication = row.details["publication"]
    about = {
        n["key"]: n["kind"]
        for n in publication["notices"] + publication["conflicts"]
        if n.get("subject")
    }
    assert sorted(about.values()) == ["fixed_conflict", "question"]
    row.details = {
        **row.details,
        "publication": {
            **publication,
            **{
                part: [{k: v for k, v in n.items() if k != "subject"} for n in publication[part]]
                for part in ("notices", "conflicts")
            },
        },
    }
    session.flush()
    status, told = agree(session, proposal)
    assert status == "completed", told
    published = session.scalars(
        select(NotificationRow).where(NotificationRow.dedupe_key.in_(about))
    )
    assert {n.dedupe_key: n.subject for n in published} == dict.fromkeys(about)


def test_a_goal_previewed_before_midnight_keeps_the_periods_of_its_preview(
    session: Session,
) -> None:
    """The steps run again as they ran for the preview, at the time its plan was computed: a
    goal for each day previewed before midnight and agreed after it gets the occurrences the
    preview showed, under the same identifiers, each session within the day of its own
    occurrence (never tied to the next one)."""
    planned(session)
    evening = datetime(2026, 12, 7, 23, 50, tzinfo=TZ)
    goal = {
        "kind": "study",
        "title": "Vocabulaire",
        "duration_minutes": 30,
        "splittable": False,
        "per": "day",
    }
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": goal}], evening)
    status, told = agree(session, proposal, evening + timedelta(minutes=14))
    assert status == "completed", told
    shown = previewed(session, proposal, "Vocabulaire")
    assert shown and published(session, "Vocabulaire") == shown


def test_a_series_whose_first_window_opens_meanwhile_is_published_as_previewed(
    session: Session,
) -> None:
    """A series created by the request whose first window opens between the preview and the
    agreement: the agreement recreates its three occurrences, as the preview did, and publishes
    their sessions where the preview placed them."""
    planned(session)
    noon = datetime(2026, 12, 7, 13, tzinfo=TZ)
    series = {
        "title": "Lecture",
        "kind": "personal",
        "scheduling": "flexible",
        "window_start": "2026-12-07T13:05",
        "window_end": "2026-12-07T19:00",
        "duration_minutes": 60,
        "rrule": "FREQ=DAILY;COUNT=3",
        "travel_to": False,
        "travel_back": False,
    }
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": series}], noon)
    status, told = agree(session, proposal, noon + timedelta(minutes=10))
    assert status == "completed", told
    shown = previewed(session, proposal, "Lecture")
    assert len(shown) == 3 and published(session, "Lecture") == shown


@pytest.fixture
def shared_request(engine: Engine) -> Iterator[Engine]:
    """The re-plan request row committed, as in production, for another connection to write it
    while the test's own transaction runs; removed afterwards (after that transaction)."""
    with engine.begin() as conn:
        conn.execute(insert(ReplanStateRow).values(singleton=True))
    yield engine
    with engine.begin() as conn:
        conn.execute(delete(ReplanStateRow))


def request_meanwhile(engine: Engine, cause: str) -> str:
    """A re-plan request written by another transaction (the departure check, which takes no
    planner lock): ``waits`` while the row is held, else ``written``."""
    with Session(engine) as other:
        other.execute(text("SET LOCAL lock_timeout = '300ms'"))
        try:
            request_replan(other, NOW, cause)
            other.commit()
        except OperationalError:
            return "waits"
    return "written"


@pytest.mark.parametrize("cause", ["place", "departure"])
def test_a_re_plan_asked_during_the_agreement_waits_for_it(
    shared_request: Engine, session: Session, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """The plan published at the agreement was computed for the preview: it answers the
    re-plan request read when the agreement starts, never one written during it. A request of
    the departure check written meanwhile waits for the agreement, and stays asked after it
    (else the publication would acknowledge it, merged with the request of the steps)."""
    planned(session)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    told: list[str] = []

    def departure_check_meanwhile(ctx: OpContext, keep: list[str]) -> list[dict[str, Any]]:
        if not told:
            told.append(request_meanwhile(shared_request, cause))
        return kept_activities(ctx, keep)

    # Read first by the agreement, once the revision checked.
    monkeypatch.setattr("tempo.application.requests.kept_activities", departure_check_meanwhile)
    status, words = agree(session, proposal)
    assert status == "completed", words
    assert told == ["waits"]


def test_a_re_plan_asked_while_the_preview_is_computed_is_never_acknowledged_by_it(
    shared_request: Engine, session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision of a preview is read when its changes begin. A re-plan the departure check
    asks while the preview is computed waits for the row the steps hold, and is written as soon
    as they are undone, before the preview is saved; merged with a request of another cause
    waiting before (``ics``), it is no real time alone. It is not part of the preview: the
    agreement finds the inputs changed, is refused, and the request stays asked (else the
    agreement would acknowledge it with a plan computed before it)."""
    planned(session)
    assert request_meanwhile(shared_request, "ics") == "written"
    calls: list[str] = []

    def departure_check_meanwhile(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        calls.append("schedule_items")
        if len(calls) == 2:  # the plan without the changes, read once they are undone
            calls.append(request_meanwhile(shared_request, "departure"))
        return schedule_items(*args, **kwargs)

    monkeypatch.setattr("tempo.application.requests.schedule_items", departure_check_meanwhile)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    monkeypatch.undo()
    assert calls[-1] == "written", calls
    assert agree(session, proposal) == ("obsolete", OBSOLETE)
    state = replan_state(session)
    assert state.revision is not None and state.reasons == ["ics", "departure"]


@pytest.mark.parametrize("cause", ["transport", "departure"])
def test_a_real_time_request_still_waiting_at_the_agreement_stays_asked(
    session: Session, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """Decision 3: a journey compromised (or a departure missed) after the preview, its re-plan
    not yet computed by the worker: the agreement publishes the preview's plan and the re-plan
    stays asked for that cause alone."""
    planned(session)
    before = plan_items(session)
    proposal, days, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    request_replan(session, NOW, cause)
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert changes_by_day(before, plan_items(session), TZ) == days
    state = replan_state(session)
    assert state.revision is not None and state.reasons == [cause]


@pytest.mark.parametrize("worker", [False, True])
def test_a_real_time_request_the_preview_answered_is_not_asked_again(
    session: Session, monkeypatch: pytest.MonkeyPatch, worker: bool
) -> None:
    """A journey compromised before the preview, its re-plan still waiting when the preview is
    computed: the plan of the preview answers it. Whether the worker has published its own
    plan for it meanwhile (``worker``) or not, the agreement does not ask it again; only real
    time arrived after the preview is asked again (one re-plan of the worker less)."""
    planned(session)
    request_replan(session, NOW, "transport")
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    if worker:
        replan(session, FakeRouting(), NOW, TZ, reason="requested")
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert replan_state(session).revision is None


def test_a_real_time_plan_that_moved_the_plan_meanwhile_gives_way_to_the_preview(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 3: the worker publishes, for slower journeys, a plan that changes the one the
    preview started from. The agreement publishes the preview's sessions, every one, and its
    journeys (those of the preview, until the worker follows the real-time re-plan asked again
    after the agreement: ARCHITECTURE.md §2)."""
    planned(session)
    original = (published(session), journeys(session))
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    request_replan(session, NOW, "transport")
    slower = FakeRouting({frozenset({"home", "campus"}): 45, frozenset({"home", "club"}): 45})
    replan(session, slower, NOW, TZ, reason="requested")  # the worker's
    assert (published(session), journeys(session)) != original
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert published(session) == previewed(session, proposal)
    trips = session.get_one(ProposalRow, proposal).details["publication"]["journeys"]
    assert journeys(session) == {
        (t["anchor"], datetime.fromisoformat(t["start_at"]), datetime.fromisoformat(t["end_at"]))
        for t in trips
    }
    state = replan_state(session)
    assert state.revision is not None and state.reasons == ["transport"]


def test_a_session_under_way_at_the_preview_is_kept_at_the_agreement(session: Session) -> None:
    """A session under way when the preview was computed, still under way at the agreement:
    the preview kept it, the agreement keeps it as it is (decision 2 refuses a session begun
    after the preview, never this one)."""
    planned(session)
    first = study_rows(session)[0]
    start, end = first.start_at, first.end_at
    asked = start + timedelta(minutes=10)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": LATER}], asked)
    status, told = agree(session, proposal, asked + timedelta(minutes=5))
    assert status == "completed", told
    session.refresh(first)
    assert (first.start_at, first.end_at, first.state) == (start, end, "planned")


def test_a_time_given_to_a_task_of_one_block_is_published_as_previewed(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2 (user's decisions of 21/12 and 22/12): « mets le rapport mercredi à 15 h », previewed
    then agreed, publishes the task held there as the preview showed it."""
    seed(session)
    report = {**STUDY, "title": "Rapport", "kind": "task", "splittable": False}
    created = run_operation(context(session), "create_event", {**report, "duration_minutes": 60})
    assert created["ok"], created
    replan(session, FakeRouting(), NOW, TZ, reason="test")
    (task,) = activities(session, "Rapport")
    start = {"activity_id": task, "start": "2026-12-09T15:00"}
    agreed_as_previewed(session, monkeypatch, [{"name": "update_event", "arguments": start}])
    row = session.get_one(ActivityRow, uuid.UUID(task))
    assert row.start_at == datetime(2026, 12, 9, 15, tzinfo=TZ)


@pytest.mark.parametrize("worker", [False, True])
def test_an_agreement_once_a_session_under_way_at_the_preview_is_over_is_refused(
    session: Session, worker: bool
) -> None:
    """User's decision of 19/12 (evening): a session under way when the preview was computed,
    over before the agreement without being reported done. Published as it is, the plan of the
    preview would let it be marked missed without planning its work again: the preview is out
    of date, refused as obsolete, nothing applied; the session stays as it was. So too when a
    real-time plan of the worker, published once it is over (``worker``), has marked it missed
    meanwhile: that plan never makes the preview obsolete by itself (decision 3)."""
    planned(session)
    first = study_rows(session)[0]
    asked = first.end_at - timedelta(minutes=10)
    agreed = first.end_at + timedelta(minutes=2)
    assert first.start_at <= asked
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": LATER}], asked)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    if worker:
        over = first.end_at + timedelta(minutes=1)
        request_replan(session, over, "transport")
        replan(session, FakeRouting(), over, TZ, reason="requested")
        session.refresh(first)
        assert first.state == "missed"
    state = first.state
    assert agree(session, proposal, agreed) == ("obsolete", OBSOLETE)
    assert row.status == "obsolete"
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == "Chimie")) is None
    session.refresh(first)
    assert first.state == state


@pytest.mark.parametrize(
    ("prefix", "outcome"), [("", "done"), ("activity:", "done"), ("", "partial")]
)
def test_a_session_the_request_reports_never_makes_it_obsolete(
    session: Session, prefix: str, outcome: str
) -> None:
    """User's decision of 21/12 (issue #2): a request that itself reports the session under way
    at the preview (« j'ai fini », done or partly), agreed once that session is over, is not out
    of date: its plan was computed with the session reported. The agreement holds and the report
    is applied, whichever form of the activity's id the request gives (``activity:<id>`` as
    ``get_schedule`` lists it)."""
    planned(session)
    first = study_rows(session)[0]
    asked = first.end_at - timedelta(minutes=10)
    agreed = first.end_at + timedelta(minutes=2)
    assert first.start_at <= asked
    reported: dict[str, Any] = {"activity_id": f"{prefix}{first.activity_id}", "outcome": outcome}
    if outcome == "partial":  # all but its last 10 minutes: too short a remainder to plan now
        reported["actual_minutes"] = (asked - first.start_at) // timedelta(minutes=1)
    nothing_begins(session, asked, first.end_at, agreed)
    proposal, _, _ = preview(session, [{"name": "report_activity", "arguments": reported}], asked)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    status, told = agree(session, proposal, agreed)
    assert status == "completed", told
    session.refresh(first)
    assert first.state == outcome


def test_a_session_the_request_reports_but_the_worker_marked_missed_makes_it_obsolete(
    session: Session,
) -> None:
    """The session the request reports done was marked missed meanwhile, by a real-time plan of
    the worker published once it was over: the report can no longer be applied as previewed
    (``report_activity`` reads only planned sessions). The preview is out of date, refused as
    obsolete like any other, nothing applied."""
    planned(session)
    first = study_rows(session)[0]
    asked = first.end_at - timedelta(minutes=10)
    agreed = first.end_at + timedelta(minutes=2)
    done = {"activity_id": str(first.activity_id), "outcome": "done"}
    proposal, _, _ = preview(session, [{"name": "report_activity", "arguments": done}], asked)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    over = first.end_at + timedelta(minutes=1)
    request_replan(session, over, "transport")
    replan(session, FakeRouting(), over, TZ, reason="requested")
    session.refresh(first)
    assert first.state == "missed"
    assert agree(session, proposal, agreed) == ("obsolete", OBSOLETE)
    session.refresh(first)
    assert first.state == "missed"


@pytest.mark.parametrize(("declared", "status"), [("club", "obsolete"), ("study", "completed")])
def test_a_request_reporting_another_activity_leaves_the_session_under_way_obsolete(
    session: Session, declared: str, status: str
) -> None:
    """Only the session the request reports is exempt: a request that reports another activity
    (an event over before the preview) still finds the study session under way at the preview,
    over and not reported, out of date: refused as obsolete. The same request reporting the
    study session instead holds, so nothing else makes the preview obsolete."""
    planned(session)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": CLUB}])
    agreed_club, told = agree(session, proposal)
    assert agreed_club == "completed", told
    (club,) = activities(session, "Rendez-vous au club").values()
    assert club.start_at is not None
    first = next(s for s in study_rows(session) if s.start_at >= club.start_at + timedelta(hours=1))
    asked = first.end_at - timedelta(minutes=10)
    agreed = first.end_at + timedelta(minutes=2)
    assert first.start_at <= asked
    activity = club.id if declared == "club" else first.activity_id
    done = {"activity_id": str(activity), "outcome": "done"}
    nothing_begins(session, asked, first.end_at, agreed)
    proposal, _, _ = preview(session, [{"name": "report_activity", "arguments": done}], asked)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    assert agree(session, proposal, agreed)[0] == status
    session.refresh(club)
    assert club.status == "active"  # refused, or not the activity reported


def test_a_session_reported_missed_before_the_preview_never_makes_it_obsolete(
    session: Session,
) -> None:
    """A session under way when the preview was computed, but reported missed before it (an
    earlier request agreed): the plan of the preview does not keep it, its work is planned
    again. Over before the agreement, it leaves the preview valid: the agreement holds."""
    planned(session)
    first = study_rows(session)[0]
    reported = first.start_at + timedelta(minutes=10)
    missed = {"activity_id": str(first.activity_id), "outcome": "missed"}
    proposal, _, _ = preview(session, [{"name": "report_activity", "arguments": missed}], reported)
    status, told = agree(session, proposal, reported + timedelta(minutes=1))
    assert status == "completed", told
    session.refresh(first)
    assert first.state == "missed"
    asked = first.end_at - timedelta(minutes=10)
    agreed = first.end_at + timedelta(minutes=2)
    later = {**CLUB, "start": "2026-12-10T16:00"}  # no journey of its plan leaves before agreed
    nothing_begins(session, asked, first.end_at, agreed)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": later}], asked)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    status, told = agree(session, proposal, agreed)
    assert status == "completed", told


def test_an_agreement_once_a_journey_of_the_preview_left_is_refused(session: Session) -> None:
    """User's decision of 19/12 (evening): a journey of the preview's plan has left between the
    preview and the agreement (preview at 14:00, journey to the club at 14:05, agreement at
    14:14): the preview is out of date, refused as obsolete, nothing applied."""
    planned(session)
    asked = datetime(2026, 12, 7, 14, tzinfo=TZ)
    agreed = asked + timedelta(minutes=14)
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": CLUB}], asked)
    assert leaving(session, proposal, asked, agreed)
    row = session.get_one(ProposalRow, proposal)
    row.expires_at = agreed + timedelta(minutes=1)  # within its validity
    session.flush()
    assert agree(session, proposal, agreed) == ("obsolete", OBSOLETE)
    assert row.status == "obsolete"
    assert session.scalar(select(ActivityRow).where(ActivityRow.title == CLUB["title"])) is None


def test_the_journey_the_user_is_on_never_makes_the_preview_obsolete(session: Session) -> None:
    """A journey under way when the preview was computed does not count, as a session under way
    then: the user on the bus to a planned location (« je suis sur le trajet », 11/12), its
    journey leaving from the next stop when the bus gets there, after the preview, agrees once
    it has got there. The agreement holds."""
    planned(session)
    asked = datetime(2026, 12, 7, 14, tzinfo=TZ)
    agreed = asked + timedelta(minutes=10)
    seen = asked - timedelta(minutes=1)
    set_setting(session, "tracker_entity_id", "device_tracker.phone")
    session.add(
        PhonePositionRow(
            entity_id="device_tracker.phone",
            latitude=50.69,
            longitude=4.50,
            accuracy_m=15,
            observed_at=seen,
            received_at=asked,
        )
    )
    ride = {
        "next_stop": {"lat": 50.68, "lon": 4.55, "stop_id": "s1"},
        "arrival": (asked + timedelta(minutes=5)).isoformat(),
        "seen": seen.isoformat(),
    }
    set_setting(session, "vehicle_sighting", {"ride": ride})
    stay = {
        "place_id": "club",
        "start": asked.isoformat(),
        "end": (asked + timedelta(hours=2)).isoformat(),
    }
    changes = [{"name": "set_planned_location", "arguments": stay}]
    proposal, _, _ = preview(session, changes, asked)
    left = leaving(session, proposal, asked, agreed)
    assert len(left) == 1 and left[0].startswith("stay-in:"), left
    status, told = agree(session, proposal, agreed)
    assert status == "completed", told


def test_a_plan_published_before_this_version_still_takes_real_time_plans_after_it(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plan published before the plans kept why they were published (no ``causes`` nor
    ``previous`` in its summary): a real-time plan published after it, between the preview and
    the agreement, is traced back to it and the preview stays valid."""
    planned(session)
    version = active_version(session)
    assert version is not None
    version.summary = {
        key: value for key, value in version.summary.items() if key not in ("causes", "previous")
    }
    session.flush()
    proposal, _, _ = preview(session, [{"name": "create_event", "arguments": STUDY}])
    request_replan(session, NOW, "transport")
    replan(session, FakeRouting(), NOW, TZ, reason="requested")  # the worker's
    monkeypatch.setattr("tempo.planning.service.plan", no_calculation)
    status, told = agree(session, proposal)
    assert status == "completed", told
    assert published(session) == previewed(session, proposal)


def test_a_preview_says_what_changes_in_the_words_of_the_request(session: Session) -> None:
    """Issue #67: a condition is told (what, for what, when), work split in sessions shows no
    time of its own, the work logged is the minutes logged, a series says how often and until
    when, a cancelled occurrence is named, and the periods of a goal are one line."""
    seed(session)

    def told(name: str, **arguments: Any) -> str:
        reply = prepare(
            context(session), ProposeIn(changes=[Change(name=name, arguments=arguments)])
        )
        assert reply.status == "pending_confirmation", reply.text
        for row in session.scalars(select(ProposalRow).where(ProposalRow.status == "pending")):
            row.status = "rejected"  # each request alone
        session.flush()
        return reply.text

    sunday = told("set_condition", wanted=False, category="study", ranges=[{"days": [6]}])
    assert "Condition : évité pour l'étude, le dimanche." in sunday
    mornings = [{"start": "08:00", "end": "12:00", "from": "2026-12-10", "to": "2026-12-12"}]
    dated = told("set_condition", wanted=True, strict=True, ranges=mornings)
    assert "Condition : voulu (strict) pour tout, de 08:00 à 12:00 du 10/12 au 12/12." in dated
    one_day = [{"from": "2026-12-25", "to": "2026-12-25"}]
    assert "évité (strict) pour tout, le 25/12." in told(
        "set_condition", wanted=False, strict=True, ranges=one_day
    )
    night = session.scalars(select(ConditionRow).where(ConditionRow.category.is_(None))).first()
    assert night is not None
    assert "Retrait de la condition : évité (strict) pour tout, de " in told(
        "delete_condition", id=str(night.id)
    )
    study = ok_op(session, "create_event", kind="study", title="Chimie", duration_minutes=600)
    short = told("update_event", activity_id=study["activity"]["id"], session_max_minutes=60)
    assert "« Chimie » (600 min), séances de 60 min au plus." in short
    exam = told("update_event", activity_id=study["activity"]["id"], window_end="2026-12-11T14:00")
    assert "« Chimie » (600 min), échéance le 11/12 à 13:59." in exam  # its own time (#69)
    longer = told("update_event", activity_id=study["activity"]["id"], duration_minutes=700)
    assert "Modification de l'activité « Chimie » (700 min)." in longer
    logged = told("log_work", activity_id=study["activity"]["id"], minutes=60)
    assert "Travail enregistré sur « Chimie » (60 min)." in logged
    weekly = {"scheduling": "fixed", "start": "2026-12-08T18:00", "duration_minutes": 60}
    series = told(
        "create_event", kind="personal", title="Guitare", rrule="FREQ=WEEKLY;COUNT=4", **weekly
    )
    assert "« Guitare » (60 min) le 08/12 de 18:00 à 19:00, chaque semaine, 4 fois." in series
    ok_op(session, "create_event", kind="personal", title="Guitare", rrule="FREQ=WEEKLY", **weekly)
    third = session.scalars(
        select(ActivityRow)
        .where(ActivityRow.title == "Guitare")
        .order_by(ActivityRow.earliest_start_at)
    ).all()[2]
    one = told("cancel_event", activity_id=str(third.id), scope="occurrence")
    assert "Annulation de « Guitare » (60 min) le 22/12 de 18:00 à 19:00." in one
    rest = told("cancel_event", activity_id=str(third.id), scope="following")
    assert "le 22/12 de 18:00 à 19:00, celle-ci et les suivantes." in rest
    words = requests._recurrence
    assert words("FREQ=WEEKLY;BYDAY=TU,TH;UNTIL=20270131T225959Z", TZ) == (
        "chaque mardi, jeudi jusqu'au 31/01"
    )
    assert words("FREQ=WEEKLY;INTERVAL=2", TZ) == "en série"  # not told exactly: not said
    assert words("FREQ=MONTHLY;BYMONTHDAY=1;UNTIL=20270131", TZ) == "en série jusqu'au 31/01"
    footing = ok_op(
        session,
        "create_event",
        kind="training",
        title="Footing",
        scheduling="flexible",
        duration_minutes=45,
        window_start="2026-12-09T06:00",
        window_end="2026-12-09T22:00",
        start="2026-12-09T17:00",
    )["activity"]["id"]
    flexible = told("cancel_event", activity_id=footing)
    assert "Annulation de « Footing » (45 min) le 09/12 à 17:00." in flexible
    note = told("create_reminder", message="Carte d'étudiant", at="2026-12-08T07:00:00+01:00")
    assert "Ajout du rappel « Carte d'étudiant » le 08/12 à 07:00." in note
    missed = told("report_activity", activity_id=footing, outcome="done", actual_minutes=45)
    assert "Compte rendu de « Footing » : terminée (45 min)" in missed
    for name, result in (
        ("delete_event", {"outcome": "absent"}),
        ("create_event", {"outcome": "created"}),
    ):
        assert requests._effect(name, result, TZ, session)  # an outcome of their own: no report
    done = told("update_event", activity_id=study["activity"]["id"], completed=True)
    assert "Modification de l'activité « Chimie » : terminée (600 min)" in done
    goal = told("create_event", kind="study", title="Anglais", duration_minutes=120, per="week")
    assert goal.count("« Anglais » :") == 1, goal


def ok_op(session: Session, name: str, **arguments: Any) -> dict[str, Any]:
    outcome = run_operation(context(session), name, arguments)
    assert outcome["ok"], outcome
    result: dict[str, Any] = outcome["result"]
    return result


def test_a_preview_warns_of_the_journeys_its_change_makes_impossible(session: Session) -> None:
    """Essai du 23/12: « plus jamais le bus » (strict) leaves no journey to the classes. The
    preview names the condition with its criteria and warns of each journey now impossible,
    instead of « Trajets recalculés » alone."""
    seed(session)
    replan(session, FakeRouting(), NOW, TZ, reason="before")
    change = Change(
        name="set_condition",
        arguments={"wanted": False, "strict": True, "trips": True, "criteria": {"mode": "BUS"}},
    )
    reply = prepare(context(session), ProposeIn(changes=[change]))
    assert reply.status == "pending_confirmation", reply.text
    assert "Condition : évité (strict) pour les trajets (BUS)." in reply.text
    assert "Attention : " in reply.text and "Correspondance impossible" in reply.text
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", reply.text)  # no identifier for the user


def _without_slot(session: Session, minutes: int = 210) -> str:
    """A study of one block that the plan leaves without a slot: held at 15:45 on Thursday, it
    ends after 18:00, the end of the hours of study (strict). Returns its id."""
    seed(session)
    hours = [{"start": "08:00", "end": "18:00"}]
    ok_op(session, "set_condition", wanted=True, strict=True, category="study", ranges=hours)
    study = ok_op(
        session,
        "create_event",
        kind="study",
        title="Chimie",
        duration_minutes=minutes,
        splittable=False,
        deadline="2026-12-11",
        start="2026-12-10T15:45",
    )["activity"]["id"]
    version = replan(session, FakeRouting(), NOW, TZ, reason="before")
    assert version.summary["unplanned_minutes"].get(study) == minutes
    return str(study)


def test_a_changed_activity_still_without_a_slot_is_told(session: Session) -> None:
    """Issue #87: an activity the request changes and that stays without a slot is told with its
    minutes, in the preview and at the agreement, even when it already had none; it had no
    session, none is said removed."""
    study = _without_slot(session)
    change = {
        "name": "update_event",
        "arguments": {"activity_id": study, "start": "2026-12-10T16:00"},
    }
    proposal, _, words = preview(session, [change])
    status, told = agree(session, proposal)
    assert status == "completed", told
    for said in (words, told):
        assert "Attention : « Chimie » : 210 min non planifiées" in said, said
        assert "retirée" not in said, said


def test_an_activity_without_a_slot_left_alone_is_not_told(session: Session) -> None:
    """Issue #87: the request does not touch it, its preview does not repeat it."""
    _without_slot(session)
    _, _, words = preview(session, [{"name": "create_event", "arguments": CLUB}])
    assert "Chimie" not in words, words


def test_a_study_ending_with_the_hours_of_study_is_placed(session: Session) -> None:
    """Issue #87: 135 min from 15:45 end at 18:00, the last minute allowed: placed there, and
    nothing is told missing."""
    study = _without_slot(session)
    shorter = {"activity_id": study, "duration_minutes": 135, "start": "2026-12-10T15:45"}
    proposal, _, words = preview(session, [{"name": "update_event", "arguments": shorter}])
    assert "« Chimie » (135 min) le 10/12 à 15:45" in words, words
    assert "Attention" not in words, words
    assert agree(session, proposal)[0] == "completed"
    (block,) = session.scalars(select(PlanItemRow).where(PlanItemRow.activity_id == study))
    assert (block.start_at, block.end_at) == (at(10, 15, 45), at(10, 18))
    longer = {"activity_id": study, "duration_minutes": 210}  # its session was in the plan
    _, _, words = preview(session, [{"name": "update_event", "arguments": longer}])
    assert "« Chimie » : 1 séance(s) retirée(s)" in words, words
    assert "Attention : « Chimie » : 210 min non planifiées" in words, words


def test_the_page_shows_a_changed_activity_still_without_a_slot(session: Session) -> None:
    """Issue #87: made by hand in the page, the same change is shown before it is applied."""
    study = _without_slot(session)
    later = {"activity_id": study, "start": "2026-12-10T16:00"}
    reply, applied = requests.submit(
        context(session), [Change(name="update_event", arguments=later)]
    )
    assert reply.asks and applied is None
    assert any("210 min non planifiées" in problem for problem in reply.problems)


def test_an_undone_change_still_without_a_slot_is_told(session: Session) -> None:
    """Issue #87: what an undo puts back is changed by the request too."""
    study = _without_slot(session)
    ctx = context(session)
    assert run_operation(ctx, "update_event", {"activity_id": study, "start": "2026-12-10T16:00"})[
        "ok"
    ]
    replan(session, FakeRouting(), NOW, TZ, reason="moved")
    assert ctx.entry is not None
    undo = {"name": "undo_change", "arguments": {"change_id": str(ctx.entry.change_id)}}
    proposal, _, words = preview(session, [undo])
    session.expire_all()  # read again from the database, as another call does
    for said in (words, agree(session, proposal)[1]):
        assert "Attention : « Chimie » : 210 min non planifiées" in said, said


def test_a_training_still_without_a_slot_is_told_with_its_minutes(session: Session) -> None:
    """Issue #87: not work either, an activity of one block is told with its minutes."""
    seed(session)
    window = {"window_start": "2026-12-09T10:00", "window_end": "2026-12-09T12:00"}
    blocked = ok_op(  # over the class of Wednesday
        session,
        "create_event",
        kind="training",
        title="Gainage",
        scheduling="flexible",
        duration_minutes=60,
        travel_to=False,
        travel_back=False,
        **window,
    )["activity"]["id"]
    replan(session, FakeRouting(), NOW, TZ, reason="before")
    change = {"activity_id": blocked, "duration_minutes": 45}
    _, _, words = preview(session, [{"name": "update_event", "arguments": change}])
    assert "Attention : « Gainage » sans créneau possible (45 min)." in words, words
