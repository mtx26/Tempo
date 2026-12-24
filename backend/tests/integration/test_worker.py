"""Worker jobs on a REAL PostgreSQL (classes read from a calendar, re-plan scheduling, departure
check, job runs)."""

import multiprocessing
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from multiprocessing.synchronize import Event as ProcessEvent
from threading import Event
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from tempo.assistant.catalog import OpContext, run_operation
from tempo.const import BUFFER_MINUTES, REPLAN_RETRY_AFTER
from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    ConditionRow,
    JobRunRow,
    NotificationRow,
    PhonePositionRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    ScheduleVersion,
)
from tempo.db.store import (
    TripNotice,
    acknowledge_replan,
    active_version,
    digest,
    for_lia,
    get_setting,
    notification_tag,
    notify,
    notify_trip,
    replan_request,
    replan_state,
    request_replan,
    resolve_absent,
    set_setting,
)
from tempo.planning import service
from tempo.planning.engine import OutcomeStatus, PlanningInput, PlanningOutcome
from tempo.planning.planner import plan
from tempo.planning.service import replan
from tempo.planning.views import summary
from tempo.transport.access import Access, AccessRouting
from tempo.transport.departure import DepartureAdvice, DepartureStatus
from tempo.transport.itinerary import journey_payload
from tempo.transport.motis import ServedTimetable, Vehicle
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import (
    BrokenChangeError,
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingProvider,
    RoutingUnavailableError,
)
from tempo.transport.travel import Issue, TravelBlock, TravelStatus
from tempo.worker import jobs, trip_tracking
from tempo.worker.jobs import JobError, replan_job, run_job
from tempo.worker.trip_tracking import departure_job
from tests.integration.conftest import (
    add_class,
    class_event,
    class_rows,
    one_class,
    reset,
    residences,
    study_task,
    sync_classes,
)
from tests.integration.test_planning_service import published_trips
from tests.test_engine import FakeRouting, Timetable
from tests.test_travel_profile import Network

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
NOW = datetime(2026, 12, 7, 6, tzinfo=TZ)


def requested_at(session: Session) -> datetime | None:
    """When the re-plan still waiting for a published plan was requested (None: none)."""
    return replan_state(session).requested_at


FEED_EVENTS = (
    ("a@u", "20261207T100000", "20261207T120000", "Auditoire A.1"),
    ("b@u", "20261208T100000", "20261208T120000", "Auditoire A.1"),
    ("c@u", "20261209T140000", "20261209T160000", "Auditoire A.1"),
)


def class_events(*events: tuple[str, str, str, str]) -> list[dict[str, Any]]:
    """The events of a calendar of courses (Home Assistant): ``(uid, start, end, location)``."""
    return [class_event(uid, start, end, location=place) for uid, start, end, place in events]


FEED = class_events(*FEED_EVENTS)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def configure(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        s.add_all(
            [
                PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
                PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
            ]
        )
        s.flush()
        s.add(PlaceAliasRow(alias="auditoire a", place_id="campus"))
        residences(s, "home")
        set_setting(s, "horizon_days", 4)
        set_setting(s, "tracker_entity_id", "device_tracker.phone")
        s.commit()


def test_class_sync_reconciles_notifies_and_requests_a_replan(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)  # « Auditoire A » (building of A.1) is an alias of the campus
    counts = sync_classes(sessions, FEED, NOW, TZ)
    assert counts["added"] == 3
    with sessions() as s:
        assert len(class_rows(s)) == 3
        assert requested_at(s) == NOW
        kinds = [n.kind for n in s.scalars(select(NotificationRow))]
        assert kinds == ["ics_changed"]
    assert sum(sync_classes(sessions, FEED, NOW, TZ).values()) == 0
    moved = class_events(
        ("a@u", "20261207T100000", "20261207T120000", "Auditoire A.1"),
        ("b@u", "20261208T130000", "20261208T150000", "Auditoire A.1"),
        ("c@u", "20261209T140000", "20261209T160000", "Auditoire A.1"),
    )
    assert sync_classes(sessions, moved, NOW + timedelta(hours=1), TZ)["changed"] == 1
    with sessions() as s:  # the class that moved, its old and new times (no bare counts)
        changes = [n.message for n in s.scalars(select(NotificationRow))]
        moved_class = "« Analyse » du 08/12 13:00 : 08/12 10:00-12:00 → 08/12 13:00-15:00."
        assert any(message.startswith(moved_class) for message in changes), changes
        assert not any(" 0 " in message for message in changes)


def test_an_ics_change_outside_what_the_plan_reads_requests_no_replan(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #9 (O1): the plan reads the classes up to the end of the day of its horizon, or of
    the latest deadline of flexible work beyond it. A change whose old and new times both start
    later (a class entering the rolling import window, one moved or removed far ahead) asks for
    no new plan: the next periodic plan reads it when it matters. One moved into what is read does,
    and so does a change of a class already over (the residence change of its day)."""
    configure(sessions)  # horizon: 4 days
    far = ("f@u", "20270115T100000", "20270115T120000", "Auditoire A.1")
    sync_classes(sessions, FEED, NOW, TZ)

    def requested(feed: list[dict[str, Any]], hours: int) -> bool:
        with sessions.begin() as s:
            if (waiting := replan_request(s)) is not None:
                acknowledge_replan(s, waiting)
        assert sum(sync_classes(sessions, feed, NOW + timedelta(hours=hours), TZ).values()) == 1
        with sessions() as s:
            return replan_request(s) is not None

    assert not requested(class_events(*FEED_EVENTS, far), 1)  # entering the window, far ahead
    later = ("f@u", "20270116T100000", "20270116T120000", "Auditoire A.1")
    assert not requested(class_events(*FEED_EVENTS, later), 2)  # moved, still far
    assert requested(
        class_events(*FEED_EVENTS, ("f@u", "20261209T080000", "20261209T090000", "x")), 3
    )
    assert requested(class_events(*FEED_EVENTS, later), 4)  # moved back out: its old time was read
    assert not requested(class_events(*FEED_EVENTS), 5)  # removed far ahead
    assert not requested(class_events(*FEED_EVENTS, later), 6)  # back in the feed (restored), far
    with sessions.begin() as s:  # work not read yet (it starts after the horizon)
        s.add(
            ActivityRow(
                kind="study",
                title="Plus tard",
                duration_minutes=600,
                earliest_start_at=datetime(2027, 1, 10, tzinfo=TZ),
                latest_end_at=datetime(2027, 1, 30, tzinfo=TZ),
            )
        )
    elsewhere = (*later[:3], "Auditoire B.2")
    assert not requested(class_events(*FEED_EVENTS, elsewhere), 6)  # its place only, far
    assert not requested(class_events(*FEED_EVENTS), 6)
    # A class over (today's residence change is the end of its last class) still counts.
    assert requested(class_events(*FEED_EVENTS[1:]), 7)
    with sessions.begin() as s:  # work due that day: the plan reads up to the end of it
        s.add(
            ActivityRow(
                kind="study",
                title="Mémoire",
                duration_minutes=600,
                earliest_start_at=NOW,
                latest_end_at=datetime(2027, 1, 15, 12, tzinfo=TZ),
            )
        )
    evening = ("g@u", "20270115T160000", "20270115T180000", "Auditoire A.1")
    assert requested(class_events(*FEED_EVENTS[1:], evening), 8)
    next_day = ("h@u", "20270116T080000", "20270116T100000", "Auditoire A.1")
    assert not requested(class_events(*FEED_EVENTS[1:], evening, next_day), 9)


def test_an_ics_change_told_to_the_user_is_always_replanned(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #9 (O1): « Horaire universitaire modifié » covers the coming 7 days and says the
    plan is recalculated, even past a shorter horizon (here 4 days)."""
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    with sessions.begin() as s:
        waiting = replan_request(s)
        assert waiting is not None
        acknowledge_replan(s, waiting)
    sixth = ("n@u", "20261212T100000", "20261212T120000", "Auditoire A.1")
    sync_classes(sessions, class_events(*FEED_EVENTS, sixth), NOW + timedelta(hours=1), TZ)
    with sessions() as s:
        assert any(n.kind == "ics_changed" for n in s.scalars(select(NotificationRow)))
        assert replan_request(s) is not None


def test_empty_feed_is_suspect_and_deletes_nothing(sessions: sessionmaker[Session]) -> None:
    sync_classes(sessions, FEED, NOW, TZ)
    sync_classes(sessions, class_events(), NOW + timedelta(hours=1), TZ)
    with sessions() as s:
        assert all(e.status == "active" for e in class_rows(s))
        assert any(n.kind == "ics_suspect" for n in s.scalars(select(NotificationRow)))


def test_a_feed_that_still_has_classes_applies_its_removals(
    sessions: sessionmaker[Session],
) -> None:
    """One rule (decision 14): only an empty feed is withheld; real cancellations apply, even
    most of the remaining classes (end of term)."""
    a, b = (
        ("a@u", "20261207T100000", "20261207T120000", "Auditoire A.1"),
        ("b@u", "20261208T100000", "20261208T120000", "Auditoire A.1"),
    )
    sync_classes(sessions, FEED, NOW, TZ)
    assert sync_classes(sessions, class_events(a, b), NOW + timedelta(hours=1), TZ)["removed"] == 1
    assert sync_classes(sessions, class_events(a), NOW + timedelta(hours=2), TZ)["removed"] == 1


def test_replan_scheduling(sessions: sessionmaker[Session]) -> None:
    # Not configured: the user is told, and the job does not loop every tick.
    assert replan_job(sessions, FakeRouting(), NOW, TZ) == "first plan"
    with sessions() as s:
        setup = next(n for n in s.scalars(select(NotificationRow)) if n.kind == "setup")
        assert "conversation" in setup.message and "service" not in setup.message
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=1), TZ) is None
    configure(sessions)
    later = NOW + timedelta(minutes=20)
    assert replan_job(sessions, FakeRouting(), later, TZ) == "first plan"
    with sessions() as s:  # #59: said until a plan is published, not after
        setup = next(n for n in s.scalars(select(NotificationRow)) if n.kind == "setup")
        assert setup.resolved_at is not None
    assert replan_job(sessions, FakeRouting(), later + timedelta(minutes=1), TZ) is None
    with sessions() as s:
        request_replan(s, later + timedelta(minutes=2), "test")
        s.commit()
    assert replan_job(sessions, FakeRouting(), later + timedelta(minutes=3), TZ) == "requested"
    night = datetime(2026, 12, 8, 3, 1, tzinfo=TZ)
    assert replan_job(sessions, FakeRouting(), night, TZ) == "stale"
    with sessions() as s:
        assert len(list(s.scalars(select(ScheduleVersion)))) == 3


def test_interrupted_replan_keeps_request_and_retry_delay(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(sessions)
    with sessions.begin() as session:
        request_replan(session, NOW, "test")

    def interrupted(*args: object, **kwargs: object) -> ScheduleVersion:
        raise KeyboardInterrupt

    monkeypatch.setattr(jobs, "replan", interrupted)
    with pytest.raises(KeyboardInterrupt):
        replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as session:
        assert requested_at(session) == NOW
        assert active_version(session) is None
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=1), TZ) is None
    monkeypatch.setattr(jobs, "replan", replan)
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=20), TZ) == "requested"
    with sessions() as session:
        assert requested_at(session) is None
        assert active_version(session) is not None


def test_busy_planner_leaves_the_worker_request_and_attempt_untouched(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    with sessions.begin() as session:
        request_replan(session, NOW, "test")
    with sessions.begin() as api:
        api.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": service.REPLAN_LOCK})
        assert replan_job(sessions, FakeRouting(), NOW, TZ) is None
        assert replan_state(api).attempt_at is None
        assert requested_at(api) == NOW
    assert replan_job(sessions, FakeRouting(), NOW, TZ) == "requested"


def test_worker_and_api_wait_in_the_same_lock_order(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    configure(sessions)
    with sessions.begin() as session:
        ctx = OpContext(session=session, now=NOW, tz=TZ, actor="api")
        outcome = run_operation(
            ctx,
            "create_event",
            {
                "title": "Repos",
                "scheduling": "fixed",
                "start": "2026-12-07T22:00",
                "duration_minutes": 30,
                "travel_to": False,
                "travel_back": False,
            },
        )
        activity_id = outcome["result"]["activity"]["id"]
    started, release, api_started = Event(), Event(), Event()

    def held(data: PlanningInput, routing: RoutingProvider) -> PlanningOutcome:
        started.set()
        assert release.wait(timeout=10)
        return plan(data, routing)

    def cancel() -> bool:
        with sessions.begin() as session:
            session.execute(text("SET LOCAL statement_timeout = '8s'"))
            api_started.set()
            ctx = OpContext(session=session, now=NOW, tz=TZ, actor="api")
            result = run_operation(ctx, "cancel_event", {"activity_id": activity_id})
            return result["ok"] is True

    monkeypatch.setattr(service, "plan", held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(replan_job, sessions, FakeRouting(), NOW, TZ)
        try:
            assert started.wait(8)
            api = pool.submit(cancel)
            assert api_started.wait(8)
            assert replan_job(sessions, FakeRouting(), NOW, TZ) is None
            with sessions.begin() as witness:
                assert witness.scalar(select(ActivityRow).with_for_update(nowait=True)) is not None
            assert not api.done()
        finally:
            release.set()
        assert worker.result(timeout=12) == "requested"
        assert api.result(timeout=12)
    # The API just recorded a fresh revision at exactly the previous attempt's timestamp.
    assert replan_job(sessions, FakeRouting(), NOW, TZ) == "requested"


def _worker_parked_before_commit(database_url: str, phase: str, ready: ProcessEvent) -> None:
    engine = create_engine(database_url, pool_pre_ping=True)
    stop = Event()

    def park(*args: object, **kwargs: object) -> None:
        ready.set()
        stop.wait()

    if phase == "calculation":
        service.plan = park  # type: ignore[attr-defined, assignment]
    else:
        jobs.record_run = park
    replan_job(sessionmaker(engine), FakeRouting(), NOW, TZ)


@pytest.mark.parametrize("phase", ["calculation", "history"])
def test_killed_worker_rolls_back_publication_and_history(
    sessions: sessionmaker[Session], database_url: str, phase: str
) -> None:
    configure(sessions)
    assert replan_job(sessions, FakeRouting(), NOW - timedelta(hours=1), TZ) == "first plan"
    with sessions.begin() as session:
        version = active_version(session)
        assert version is not None
        request_replan(session, NOW, "test")
        previous_id = version.id
        previous_run = session.get(JobRunRow, "replan")
        assert previous_run is not None
        finished = previous_run.last_finished_at
    context = multiprocessing.get_context("spawn")
    ready = context.Event()
    process = context.Process(
        target=_worker_parked_before_commit, args=(database_url, phase, ready)
    )
    process.start()
    deadline = monotonic() + 20
    try:
        # Same 20 s budget, but an early exit is told apart from a slow start.
        while not ready.wait(timeout=0.2):
            assert process.is_alive(), f"worker exited before parking (code {process.exitcode})"
            assert monotonic() < deadline, "worker did not reach the parked phase within 20 s"
        assert process.is_alive()
    finally:
        if process.is_alive():
            process.kill()
        process.join(timeout=10)
    assert process.exitcode not in (None, 0)
    with sessions() as session:
        version = active_version(session)
        assert version is not None and version.id == previous_id
        assert replan_request(session) is not None
        latest_run = session.get(JobRunRow, "replan")
        assert latest_run is not None and latest_run.last_finished_at == finished
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=1), TZ) is None
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=16), TZ) == "requested"
    with sessions() as session:
        version = active_version(session)
        latest_run = session.get(JobRunRow, "replan")
        assert version is not None and version.id != previous_id
        assert latest_run is not None and latest_run.last_finished_at != finished
        assert latest_run.last_success_at == latest_run.last_finished_at


def test_worker_reconnects_after_a_postgres_restart(
    sessions: sessionmaker[Session], engine: Engine, database_url: str
) -> None:
    container = os.environ.get("TEMPO_TEST_POSTGRES_CONTAINER", "")
    docker = shutil.which("docker")
    if not container.startswith("tempo-audit-") or docker is None:
        pytest.skip("restart requires a dedicated tempo-audit-* PostgreSQL container")
    if os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1") != "1":
        # The restart drops the connections of every other test using the same database.
        pytest.skip("restart breaks the other xdist workers: run this test alone, without -n")
    configure(sessions)
    worker_engine = create_engine(database_url, pool_pre_ping=True)
    worker_sessions = sessionmaker(worker_engine)
    try:
        with worker_sessions.begin() as session:
            request_replan(session, NOW, "test")
        subprocess.run(  # noqa: S603
            [docker, "restart", "--time", "1", container], check=True, timeout=35
        )
        subprocess.run(  # noqa: S603
            [
                docker,
                "exec",
                container,
                "sh",
                "-c",
                "for i in $(seq 1 10); do pg_isready -U postgres && exit 0; sleep 1; done; exit 1",
            ],
            check=True,
            timeout=20,
        )
        assert replan_job(worker_sessions, FakeRouting(), NOW, TZ) == "requested"
        with worker_sessions() as session:
            assert replan_request(session) is None
            assert active_version(session) is not None
    finally:
        worker_engine.dispose()
        engine.dispose()


def test_unknown_replan_does_not_acknowledge_request(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with sessions.begin() as session:
        request_replan(session, NOW, "test")

    def unknown(session: Session, *args: object, **kwargs: object) -> ScheduleVersion:
        version = ScheduleVersion(state="rejected", solver_status="UNKNOWN", summary={})
        session.add(version)
        return version

    monkeypatch.setattr(jobs, "replan", unknown)
    assert replan_job(sessions, FakeRouting(), NOW, TZ) == "requested"
    with sessions() as session:
        assert requested_at(session) == NOW
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=1), TZ) is None


def test_a_motis_outage_keeps_the_published_plan_and_tries_again(
    sessions: sessionmaker[Session],
) -> None:
    """Refonte U, R4: MOTIS down when the requested re-plan runs: no new plan, the published one
    stays as it is and the request is tried again after ``REPLAN_RETRY_AFTER``. A short outage
    is silent; still down at the retry, it is notified in plain words (11/12); MOTIS back, the
    plan is published and the notice resolved."""
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    assert replan_job(sessions, FakeRouting(), NOW, TZ) is not None

    def published(s: Session) -> list[tuple[object, ...]]:
        rows = s.scalars(select(PlanItemRow).order_by(PlanItemRow.id))
        return [
            (r.id, r.kind, r.start_at, r.end_at, r.state, r.journey, r.version_id) for r in rows
        ]

    with sessions() as s:
        version = active_version(s)
        assert version is not None
        plan_before = published(s)
        assert any(row[1] == "travel" for row in plan_before)
        request_replan(s, NOW + timedelta(minutes=1), "test")
        s.commit()
    down = NOW + timedelta(minutes=2)
    assert replan_job(sessions, FakeRouting(fail=True), down, TZ) == "requested"
    with sessions() as s:
        assert published(s) == plan_before
        assert [v.id for v in s.scalars(select(ScheduleVersion))] == [version.id]
        assert replan_request(s) is not None
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "routing_outage"]
        run = s.get(JobRunRow, "replan")
        assert run is not None and (run.last_error or "").startswith("RoutingUnavailableError")
        request_replan(s, down, "test")  # a change meanwhile: tried again at once, still silent
        s.commit()
    soon = down + timedelta(minutes=1)
    assert replan_job(sessions, FakeRouting(fail=True), soon, TZ) == "requested"
    with sessions() as s:
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "routing_outage"]
    assert replan_job(sessions, FakeRouting(), soon + timedelta(minutes=1), TZ) is None
    still = soon + REPLAN_RETRY_AFTER
    assert replan_job(sessions, FakeRouting(fail=True), still, TZ) == "requested"
    with sessions() as s:
        (notice,) = [n for n in s.scalars(select(NotificationRow)) if n.kind == "routing_outage"]
        assert notice.title == "Trajets indisponibles" and notice.resolved_at is None
        assert notice.message == (
            "Tempo ne peut pas calculer les trajets pour le moment. Ton planning actuel est "
            "gardé et sera mis à jour dès que possible."
        )
    assert replan_job(sessions, FakeRouting(), still + REPLAN_RETRY_AFTER, TZ) == "requested"
    with sessions() as s:
        again = active_version(s)
        assert again is not None and again.id != version.id
        assert replan_request(s) is None
        notice = s.scalars(
            select(NotificationRow).where(NotificationRow.kind == "routing_outage")
        ).one()
        assert notice.resolved_at is not None


def test_a_session_missed_during_an_outage_is_counted_by_the_next_plan(
    sessions: sessionmaker[Session],
) -> None:
    """Review of R4 (m1): a calculation stopped by an outage keeps nothing, as ``plan_now``: a
    study session over by then stays planned, without notice; the next plan finds it missed,
    notifies it once and counts it."""

    configure(sessions)
    with sessions() as s:
        task = study_task("maths", 600)
        s.add(task)
        s.flush()
        past = PlanItemRow(
            kind="session",
            activity_id=task.id,
            start_at=NOW + timedelta(hours=1),
            end_at=NOW + timedelta(hours=2),
            state="planned",
        )
        s.add(past)
        request_replan(s, NOW, "test")
        s.commit()
        past_id = past.id
    down = NOW + timedelta(hours=3)
    assert replan_job(sessions, FakeRouting(fail=True), down, TZ) == "requested"
    with sessions() as s:
        row = s.get(PlanItemRow, past_id)
        assert row is not None and row.state == "planned"
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "missed_block"]
    assert replan_job(sessions, FakeRouting(), down + REPLAN_RETRY_AFTER, TZ) == "requested"
    with sessions() as s:
        row = s.get(PlanItemRow, past_id)
        assert row is not None and row.state == "missed"
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "missed_block"]
        version = active_version(s)
        assert version is not None and version.summary["missed_blocks"] == 1


@pytest.mark.parametrize("from_assistant", [False, True])
@pytest.mark.parametrize("writer_commits_before_publication", [False, True])
def test_replan_preserves_another_transactions_new_revision(
    sessions: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    from_assistant: bool,
    writer_commits_before_publication: bool,
) -> None:
    configure(sessions)
    with sessions.begin() as session:
        request_replan(session, NOW, "test")

    with sessions.begin() as writer:

        def concurrent_request(data: PlanningInput, routing: RoutingProvider) -> PlanningOutcome:
            # The wall time can coincide. Only the revision distinguishes these requests.
            request_replan(writer, NOW, "test")
            if writer_commits_before_publication:
                writer.commit()
            return plan(data, routing)

        monkeypatch.setattr(service, "plan", concurrent_request)
        if from_assistant:
            with sessions.begin() as session:
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                ctx = OpContext(
                    session=session, now=NOW, tz=TZ, actor="test", routing=FakeRouting()
                )
                result = run_operation(ctx, "plan_now", {})
                assert result["ok"] and result["result"]["published"]
        else:

            def replan_with_timeout(
                session: Session,
                routing: RoutingProvider,
                now: datetime,
                tz: ZoneInfo,
                *,
                reason: str,
            ) -> ScheduleVersion:
                session.execute(text("SET LOCAL statement_timeout = '5s'"))
                return service.replan(session, routing, now, tz, reason=reason)

            monkeypatch.setattr(jobs, "replan", replan_with_timeout)
            assert replan_job(sessions, FakeRouting(), NOW, TZ) == "requested"

    with sessions() as session:
        assert active_version(session) is not None
        assert requested_at(session) == NOW
    monkeypatch.setattr(service, "plan", plan)
    assert replan_job(sessions, FakeRouting(), NOW + timedelta(minutes=20), TZ) == "requested"
    with sessions() as session:
        assert requested_at(session) is None


@pytest.mark.parametrize("dry_run", [False, True])
def test_assistant_does_not_acknowledge_unpublished_replan(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    configure(sessions)
    with sessions.begin() as session:
        request_replan(session, NOW, "test")

    def inconclusive(*args: object) -> PlanningOutcome:
        return PlanningOutcome(OutcomeStatus.NO_SOLUTION, None)

    if not dry_run:
        monkeypatch.setattr(service, "plan", inconclusive)
    with sessions.begin() as session:
        ctx = OpContext(session=session, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        result = run_operation(ctx, "plan_now", {"dry_run": dry_run})
        assert result["ok"] and not result["result"]["published"]
    with sessions() as session:
        assert requested_at(session) == NOW
        assert active_version(session) is None


def exact_class_times(sessions: sessionmaker[Session]) -> None:
    """No class tolerance: these checks are about the margin before the exact start."""
    with sessions() as s:
        set_setting(s, "class_tolerance_minutes", 0)
        s.commit()


def test_departure_check_from_fresh_phone_position(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 21, tzinfo=TZ)  # outbound planned 09:20 -> 09:50
    assert departure_job(sessions, FakeRouting(), now, TZ) == "unknown_position"
    with sessions() as s:
        # An unknown position has no alert of its own: the reminders say it (10/12).
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "departure"]
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.668,
                longitude=4.612,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()
    status = departure_job(sessions, FakeRouting(), now, TZ)
    assert status == "at_risk"  # 30 min trip, arrives 09:51 < 10:00 but inside the 10 min margin
    with sessions() as s:
        assert replan_request(s) is None  # the phone is at the planned origin
        state = get_setting(s, "departure_check")
        assert state["status"] == "at_risk" and state["event_title"] == "Analyse"
        official = datetime.fromisoformat(state["event_start"])
        assert official == datetime(2026, 12, 7, 10, 0, tzinfo=TZ)  # official start (C18)
        # The planned departure, from which Home Assistant asks for the position (#4).
        assert datetime.fromisoformat(state["departure"]) == datetime(2026, 12, 7, 9, 20, tzinfo=TZ)
        alerts = [
            n
            for n in s.scalars(select(NotificationRow))
            if n.kind == "departure" and "ce sera juste" in n.message
        ]
        assert len(alerts) == 1 and alerts[0].title == "Analyse à 10h00"
    departure_job(sessions, FakeRouting(), now + timedelta(seconds=30), TZ)
    with sessions() as s:
        assert len([n for n in s.scalars(select(NotificationRow)) if n.kind == "departure"]) == 1


def test_the_departure_check_applies_the_trip_conditions(sessions: sessionmaker[Session]) -> None:
    """« Jamais en bus » (avoided strict, every journey) after the plan: from the same position,
    the check finds no acceptable journey any more."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 21, tzinfo=TZ)
    with sessions() as s:
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.668,
                longitude=4.612,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.add(ConditionRow(wanted=False, trips=True, criteria={"mode": "BUS"}, ranges=[]))
        s.commit()
    assert departure_job(sessions, FakeRouting(), now, TZ) == "impossible"


@pytest.mark.parametrize("scope", ["reached", "left", "origin", "other"])
def test_the_departure_check_applies_the_conditions_of_the_planned_journey(
    sessions: sessionmaker[Session], scope: str
) -> None:
    """The check applies to the planned journey (campus -> club, directly from one activity to
    the next) the conditions the model applied: those of both activities it serves and of its
    planned origin, whatever the phone position (here at home): « jamais en bus » then leaves
    no journey. Another activity's condition leaves it unchanged."""
    configure(sessions)
    day = datetime(2026, 12, 7, tzinfo=TZ)
    with sessions() as s:
        s.add(PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60))
        s.flush()
        rows = [
            ActivityRow(
                kind="personal",
                title=title,
                scheduling="fixed",
                duration_minutes=30,
                earliest_start_at=start,
                latest_end_at=start + timedelta(minutes=30),
                place_id=place,
            )
            for title, place, start in (
                ("Réunion", "campus", day.replace(hour=8)),
                ("Visite", "club", day.replace(hour=10)),
                ("Plus tard", "club", day.replace(hour=10) + timedelta(days=2)),
            )
        ]
        s.add_all(rows)
        s.commit()
        meeting, visit, later = (row.id for row in rows)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = day.replace(hour=9, minute=19)  # campus -> club planned 09:20 -> 09:50
    owners: dict[str, Any] = {"reached": visit, "left": meeting, "other": later}
    scoped = (
        {"criteria": {"mode": "BUS", "from_place": "campus"}}
        if scope == "origin"
        else {"activity_id": owners[scope], "criteria": {"mode": "BUS"}}
    )
    with sessions() as s:
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.668,
                longitude=4.612,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.add(ConditionRow(wanted=False, trips=True, ranges=[], **scoped))
        s.commit()
    status = departure_job(sessions, FakeRouting(), now, TZ)
    assert (status == "impossible") is (scope != "other"), status


@pytest.mark.parametrize("known", [True, False])
def test_phone_away_from_the_planned_origin_requests_a_replan(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, known: bool
) -> None:
    """An origin the check cannot tell (``_origin``: the phone position, a place deleted since
    the plan) is never left: nothing is planned again for it."""
    if not known:
        monkeypatch.setattr(trip_tracking, "_origin", lambda session, trip: None)
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 21, tzinfo=TZ)
    with sessions() as s:
        assert replan_request(s) is None
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.5,
                longitude=4.5,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()
    assert departure_job(sessions, FakeRouting(), now, TZ) == "at_risk"
    with sessions() as s:
        assert (replan_request(s) is not None) is known


def test_reaching_another_known_place_replans_from_there(
    sessions: sessionmaker[Session],
) -> None:
    """Decision of 09/12: the phone reaching a known place other than the last one reached asks
    for a new plan at once, the 10:00 class still 4 h away; the next journey leaves from that
    place. The same place again asks nothing; an unknown spot neither."""
    configure(sessions)
    exact_class_times(sessions)
    with sessions() as s:
        s.add(PlaceRow(id="papa", name="Chez papa", latitude=50.70, longitude=4.40))
        s.add(PlaceRow(id="campus_b2", name="Bâtiment 2", latitude=50.8510, longitude=4.3510))
        s.commit()
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)

    def check(hour: int, minute: int, latitude: float, longitude: float) -> uuid.UUID | None:
        now = datetime(2026, 12, 7, hour, minute, tzinfo=TZ)
        with sessions() as s:
            s.merge(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=latitude,
                    longitude=longitude,
                    accuracy_m=15,
                    observed_at=now - timedelta(minutes=1),
                    received_at=now,
                )
            )
            s.commit()
        departure_job(sessions, FakeRouting(), now, TZ)
        with sessions() as s:
            return replan_request(s)

    def outbound(hour: int, minute: int) -> dict[str, Any]:
        """The first journey to the class, from a plan computed at that time."""
        with sessions() as s:
            request_replan(s, NOW, "test")
            s.commit()
        replan_job(sessions, FakeRouting(), datetime(2026, 12, 7, hour, minute, tzinfo=TZ), TZ)
        with sessions() as s:
            return next(t for t in published_trips(s) if not t["returning"])

    assert check(4, 0, 50.668, 4.612) is None  # at home, the first place seen
    assert check(5, 0, 50.6, 4.5) is None  # on the way: no known place
    assert check(6, 0, 50.7001, 4.4001) is not None  # at papa's
    assert (outbound(6, 0)["origin"], outbound(6, 0)["destination"]) == ("papa", "campus")
    assert check(7, 0, 50.7, 4.4) is None  # still there
    # The buildings of a campus (within 300 m) count as one place.
    with sessions() as s:
        set_setting(s, "phone_place", {"id": "campus", "at": NOW.isoformat()})
        s.commit()
    assert check(7, 10, 50.851, 4.351) is None
    with sessions() as s:
        assert get_setting(s, "phone_place")["id"] == "campus"
        set_setting(s, "phone_place", {"id": "papa", "at": NOW.isoformat()})
        s.commit()
    # The position grows old (no update while still): the user is still at papa's.
    assert outbound(7, 30)["origin"] == "papa"
    # Back home, then at papa's too late for the class: no journey leaving before now.
    assert check(8, 0, 50.668, 4.612) is not None
    assert check(9, 50, 50.7, 4.4) is not None
    late = outbound(9, 50)
    assert late["origin"] == "papa"
    assert late.get("departure") is None or datetime.fromisoformat(late["departure"]) >= datetime(
        2026, 12, 7, 9, 50, tzinfo=TZ
    ), late


def test_a_journey_under_way_is_planned_from_the_phone_and_the_bus(
    sessions: sessionmaker[Session],
) -> None:
    """Prod, 11/12: the phone last reached a known place (papa's); on the bus home, the user says
    « je vais au kot, je suis sur le trajet ». Lia records a planned location beginning now with
    its journey (``conversation.RULES``): that journey leaves from the phone position now, or
    from the next stop of the bus the departure check found the user on with that position,
    when it gets there; the next journey leaves from home once it has arrived. Once the phone
    is home, no journey there is left."""
    configure(sessions)
    exact_class_times(sessions)
    with sessions() as s:
        s.add(PlaceRow(id="papa", name="Chez papa", latitude=50.70, longitude=4.40))
        set_setting(s, "phone_place", {"id": "papa", "at": NOW.isoformat()})
        s.commit()
    sync_classes(sessions, FEED, NOW, TZ)
    now = NOW + timedelta(minutes=30)
    on_the_way = PhonePositionRow(
        entity_id="device_tracker.phone",
        latitude=50.69,
        longitude=4.50,
        accuracy_m=15,
        observed_at=now - timedelta(minutes=1),
        received_at=now,
    )

    def trips() -> list[dict[str, Any]]:
        with sessions() as s:
            request_replan(s, now, "test")
            s.commit()
        replan_job(sessions, FakeRouting(), now, TZ)
        with sessions() as s:
            return published_trips(s)

    assert trips()[0]["origin"] == "papa"
    with sessions() as s:
        s.add(on_the_way)
        ctx = OpContext(session=s, now=now, tz=TZ, actor="test")
        end = datetime(2026, 12, 7, 9, tzinfo=TZ).isoformat()
        where = {"place_id": "home", "start": now.isoformat(), "end": end}
        assert run_operation(ctx, "set_planned_location", where)["ok"]
        s.commit()
    heading, *after = trips()
    assert (heading["origin"], heading["destination"], heading["returning"]) == (
        "gps",
        "home",
        False,
    )
    assert datetime.fromisoformat(heading["start"]) >= now
    assert after[0]["origin"] == "home"
    assert datetime.fromisoformat(after[0]["start"]) >= datetime.fromisoformat(heading["end"])
    # Already left: no departure alert (review of 11/12), only the ride followed on board.
    assert departure_job(sessions, FakeRouting(), now, TZ) is None
    with sessions() as s:
        kinds = s.scalars(select(NotificationRow.kind)).all()
        assert not [k for k in kinds if k.startswith("departure")], kinds

    def ride(arrival: datetime) -> list[dict[str, Any]]:
        """The departure check finds the user on a bus (seen at two places, the phone at the
        second one as it is now) that gets to its next stop at ``arrival``."""
        stop = Coordinates(50.68, 4.55, "s1")

        def bus(
            point: Coordinates, when: datetime, radius: float, slack: timedelta
        ) -> tuple[Vehicle, ...]:
            path = (
                Coordinates(point.lat - 0.001, point.lon),
                Coordinates(point.lat + 0.001, point.lon),
            )
            left = arrival - timedelta(minutes=30)
            return (Vehicle("b", "BUS", None, path, left, stop, arrival),)

        def phone(where: Coordinates, seen: datetime) -> None:
            with sessions() as s:
                s.merge(
                    PhonePositionRow(
                        entity_id="device_tracker.phone",
                        latitude=where.lat,
                        longitude=where.lon,
                        accuracy_m=15,
                        observed_at=seen,
                        received_at=now,
                    )
                )
                s.commit()
            departure_job(sessions, FakeRouting(), now, TZ, bus)

        phone(Coordinates(50.69, 4.45), now - timedelta(minutes=3))  # first sighting
        phone(Coordinates(on_the_way.latitude, on_the_way.longitude), on_the_way.observed_at)
        return trips()

    # On board (the worker's departure check): from the bus's next stop, when it gets there;
    # a stop the bus has passed is no longer one.
    stop = datetime(2026, 12, 7, 6, 45, tzinfo=TZ)
    heading = ride(stop)[0]
    assert (heading["origin_name"], heading["destination"]) == ("Arrêt suivant", "home")
    assert datetime.fromisoformat(heading["start"]) >= stop
    assert ride(now - timedelta(minutes=1))[0]["origin_name"] == "Position actuelle"

    def reached(place: str) -> list[dict[str, Any]]:
        with sessions() as s:
            at = (now + timedelta(minutes=5)).isoformat()
            set_setting(s, "phone_place", {"id": place, "at": at})
            s.commit()
        return trips()

    # Another known place reached since it began: the user is there, no journey under way.
    assert [t["origin"] for t in reached("campus")][:1] != ["gps"]
    # Home: the phone reached it after the planned location began.
    assert reached("home")[0]["origin"] == "home"


def test_the_phone_at_another_known_place_ends_the_class_under_way(
    sessions: sessionmaker[Session],
) -> None:
    """Decision 1 of the user on issue #21 (19/12), as the worker records the place
    (``phone_place``): the phone reaches home during the class under way (10:00-12:00): the
    class is over for the planning, no way back from it. Reached before the class began, the
    class stays, the user there by the plan, its way back home at its end."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    now = datetime(2026, 12, 7, 10, 45, tzinfo=TZ)

    def back_from_class(reached: datetime) -> list[dict[str, Any]]:
        with sessions() as s:
            set_setting(s, "phone_place", {"id": "home", "at": reached.isoformat()})
            request_replan(s, now, "test")
            s.commit()
        replan_job(sessions, FakeRouting(), now, TZ)
        with sessions() as s:
            day = datetime(2026, 12, 8, tzinfo=TZ)
            return [
                t
                for t in published_trips(s)
                if t["returning"] and datetime.fromisoformat(t["start"]) < day
            ]

    assert back_from_class(datetime(2026, 12, 7, 9, 59, tzinfo=TZ))
    assert back_from_class(datetime(2026, 12, 7, 10, 30, tzinfo=TZ)) == []


def test_the_away_replan_waits_until_the_planner_uses_the_position(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prod, 09/12: a long journey enters the live check (its departure within 2 h) while its
    class is still more than 2 h away, and the planner uses the phone position only from 2 h
    before the class (``engine.first_origin``). A re-plan asked then keeps the planned origin;
    the same status later must still ask once the planner can use the position, and only
    once."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    late = DepartureAdvice(DepartureStatus.LATE, minutes_late=30)
    monkeypatch.setattr(trip_tracking, "check_departure", lambda *args, **kwargs: late)
    with sessions() as s:
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.5,
                longitude=4.5,
                accuracy_m=15,
                observed_at=datetime(2026, 12, 7, 7, 50, tzinfo=TZ),
                received_at=datetime(2026, 12, 7, 7, 50, tzinfo=TZ),
            )
        )
        s.commit()

    def check(hour: int, minute: int) -> uuid.UUID | None:
        now = datetime(2026, 12, 7, hour, minute, tzinfo=TZ)
        with sessions() as s:
            s.execute(update(PhonePositionRow).values(observed_at=now - timedelta(minutes=1)))
            s.commit()
        assert departure_job(sessions, FakeRouting(), now, TZ) == "late"
        with sessions() as s:
            request = replan_request(s)
            if request is not None:
                acknowledge_replan(s, request)
                s.commit()
            return request

    assert check(7, 58) is None  # the 10:00 class 2 h 02 away: the planner ignores the GPS
    assert check(8, 0) is not None  # 2 h before: asked, the status unchanged
    assert check(8, 2) is None  # once


def test_the_planned_ride_is_judged_like_the_check_from_the_phone(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #4 (0.21.1): whether the planned ride still gets there in time is judged door to
    door with the routing of the check from the phone, saved access points included."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    given: dict[str, object] = {}

    def check(target: object, position: object, routing: object, **kwargs: object) -> object:
        given["check"] = routing
        return DepartureAdvice(DepartureStatus.LATE, minutes_late=30)

    def ride(routing: object, *args: object) -> None:
        given["ride"] = routing

    monkeypatch.setattr(trip_tracking, "check_departure", check)
    monkeypatch.setattr(trip_tracking, "planned_ride", ride)
    now = datetime(2026, 12, 7, 9, 0, tzinfo=TZ)
    with sessions() as s:
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.5,
                longitude=4.5,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now - timedelta(minutes=1),
            )
        )
        s.commit()
    departure_job(sessions, FakeRouting(), now, TZ)
    assert isinstance(given["ride"], AccessRouting)
    assert given["ride"] is given["check"]


BEHIND_HOME = Coordinates(50.66764, 4.612)
"""40 m south of the point of « home » (``configure``)."""


class OnFoot(FakeRouting):
    """Every journey on foot all the way (no ride, so no boarding stop): 30 min, a minute more
    from ``BEHIND_HOME`` than from the point of home."""

    def __init__(self) -> None:
        super().__init__({frozenset({str(BEHIND_HOME), "campus"}): 31})

    def plan(self, request: PlanRequest) -> PlanPage:
        return PlanPage(
            tuple(
                replace(journey, legs=tuple(replace(leg, mode="WALK") for leg in journey.legs))
                for journey in super().plan(request).journeys
            )
        )


def test_a_journey_on_foot_is_checked_from_the_place_at_the_origin(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #6 (user's decision of 19/12): the phone at ``BEHIND_HOME``, behind the point of
    the place, before a journey on foot all the way: the check leaves from the place, as the plan
    does; never « Pars plus tôt » of a minute."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = OnFoot()
    replan_job(sessions, routing, NOW, TZ)
    now = datetime(2026, 12, 7, 9, 10, tzinfo=TZ)  # on foot, planned 09:20 -> 09:50
    with sessions() as s:
        planned = next(t for t in published_trips(s) if not t["returning"])
        assert planned["origin"] == "home"
        assert [leg["mode"] for leg in planned["legs"]] == ["WALK"]
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=BEHIND_HOME.lat,
                longitude=BEHIND_HOME.lon,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()
    assert departure_job(sessions, routing, now, TZ) == "on_time"
    with sessions() as s:
        state = get_setting(s, "departure_check")
        assert datetime.fromisoformat(state["leave_at"]) == datetime(2026, 12, 7, 9, 20, tzinfo=TZ)
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "departure"]


def test_a_deleted_origin_place_leaves_the_check_from_the_phone(
    sessions: sessionmaker[Session],
) -> None:
    """Review of issue #6: the place the published journey leaves from is deleted before the
    plan is computed again. The departure check still answers, from the phone position as for
    an origin ``gps``: the vehicles are looked for, no « Tu n'es pas parti » question."""
    configure(sessions)
    exact_class_times(sessions)
    with sessions() as s:
        s.add(PlaceRow(id="friend", name="Ami", latitude=50.50, longitude=4.50))
        s.commit()
    sync_classes(sessions, FEED, NOW, TZ)
    with sessions() as s:
        stay = {
            "place_id": "friend",
            "start": NOW.isoformat(),
            "end": NOW.replace(hour=9).isoformat(),
        }
        assert run_operation(OpContext(s, NOW, TZ, "test"), "set_planned_location", stay)["ok"]
        s.commit()
    replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as s:
        planned = next(t for t in published_trips(s) if not t["returning"])
        assert planned["origin"] == "friend"
        # Once the planned location is over (09:00), the place is no longer in use.
        later = NOW.replace(hour=9, minute=10)
        deleted = run_operation(
            OpContext(s, later, TZ, "test"), "delete_place", {"place_id": "friend"}
        )
        assert deleted["ok"], deleted
        s.commit()
    asked: list[Coordinates] = []

    def vehicles(
        near: Coordinates, moment: datetime, radius: float, slack: timedelta
    ) -> tuple[Vehicle, ...]:
        asked.append(near)
        return ()

    statuses = []
    for minute in (21, 45):
        now = datetime(2026, 12, 7, 9, minute, tzinfo=TZ)
        with sessions() as s:
            s.merge(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=50.50,
                    longitude=4.50,
                    accuracy_m=15,
                    observed_at=now - timedelta(minutes=1),
                    received_at=now,
                )
            )
            s.commit()
        statuses.append(departure_job(sessions, FakeRouting(), now, TZ, vehicles))
    assert statuses == ["at_risk", "late"]
    assert len(asked) == 2
    with sessions() as s:
        assert not [n for n in s.scalars(select(NotificationRow)) if n.kind == "attendance"]


def test_departure_reminder_follows_the_plan_without_gps(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 0, tzinfo=TZ)  # planned departure 09:20, no phone position
    assert departure_job(sessions, FakeRouting(), now, TZ) == "unknown_position"
    with sessions() as s:
        reminders = [
            n for n in s.scalars(select(NotificationRow)) if n.kind == "departure_reminder"
        ]
        assert len(reminders) == 1
        assert reminders[0].title == "Analyse à 10h00"
        assert reminders[0].message.startswith("Pars à 9h20 · ")
        assert reminders[0].message.endswith("(horaire prévu, sans suivi en direct)")
        # The only ways back are the evening returns from the classes (decision of 06/12).
        assert all(t["origin"] == "campus" for t in published_trips(s) if t["returning"])


def test_one_live_notification_per_trip(sessions: sessionmaker[Session]) -> None:
    """User's decision of 22/12 (issue #6): one notification per trip, under its tag, opened
    ``departure_notice_minutes`` (60) before the departure and kept current in place; only
    its last version is to be delivered; it sounds when it opens and when it gets more urgent
    (« ce sera juste », then late, here), silent otherwise. Closed once nothing is to be said,
    it opens anew. Any other notification is tagged by its id (``test_ha_contract``)."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    trip = "departure:2026-12-07T10:00:00+01:00"  # the outbound block, to the 10:00 class

    def check(hour: int, minute: int, delivered: bool = True) -> list[tuple[str, str, bool]]:
        """A departure check, then what Home Assistant lists to deliver (and acknowledges once
        ``delivered``): the start of the message, the tag and whether it is silent."""
        now = datetime(2026, 12, 7, hour, minute, tzinfo=TZ)
        departure_job(sessions, FakeRouting(), now, TZ)
        with sessions() as s:
            ctx = OpContext(s, now, TZ, "home_assistant")
            listed = run_operation(ctx, "list_notifications", {})["result"]["notifications"]
            for note in listed if delivered else ():
                assert run_operation(ctx, "acknowledge_notification", {"id": note["id"]})["ok"]
            s.commit()
        return [
            (n["message"].split(" · ")[0], n["tag"], n["silent"])
            for n in listed
            if n["kind"].startswith("departure")
        ]

    # No phone position: the planned departure (09:20), from 60 min before.
    assert check(9, 0, delivered=False) == [("Pars à 9h20", trip, False)]
    assert check(9, 2, delivered=False) == [("Pars à 9h20", trip, False)]
    assert check(9, 5) == [("Pars à 9h20", trip, False)]  # the same one, delivered once
    assert check(9, 7) == []  # nothing new: it stays shown

    def fresh_position(hour: int, minute: int) -> None:
        with sessions() as s:
            at = datetime(2026, 12, 7, hour, minute, tzinfo=TZ)
            s.merge(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=50.668,
                    longitude=4.612,
                    accuracy_m=15,
                    observed_at=at,
                    received_at=at,
                )
            )
            s.commit()

    fresh_position(9, 20)
    (alert,) = check(9, 21)
    assert alert[0].endswith("ce sera juste") and alert[1:] == (trip, False)
    # The position grows old and the planned departure is past: nothing to say, closed.
    assert check(9, 32) == []
    # Fresh again, now late: the trip's notification opens anew, with a sound.
    fresh_position(9, 33)
    assert check(9, 33) == [("Retard de 3 min : pars à 9h33", trip, False)]
    with sessions() as s:
        rows = [n for n in s.scalars(select(NotificationRow)) if n.kind.startswith("departure")]
    assert [(n.dedupe_key, n.resolved_at) for n in rows] == [(f"{trip}:live", None)]


HOME_STOP, CHANGE, CAMPUS_STOP = (
    Coordinates(50.668, 4.612),
    Coordinates(50.76, 4.48),
    Coordinates(50.85, 4.35),
)


class TwoRides(FakeRouting):
    """The bus from home to a change stop half-way (trip ``bus-1``), then the tram to the
    campus (``tram-1``). From the change stop: the tram ``tram`` at ``tram_at`` (15 min); from
    the campus stop: a walk."""

    tram, tram_at = "tram-1", datetime(2026, 12, 7, 9, 35, tzinfo=TZ)

    def plan(self, request: PlanRequest) -> PlanPage:
        here = (request.origin.lat, request.origin.lon)
        if here in ((CHANGE.lat, CHANGE.lon), (CAMPUS_STOP.lat, CAMPUS_STOP.lon)):
            at, mode = (
                (self.tram_at, "TRAM")
                if here == (CHANGE.lat, CHANGE.lon)
                else (request.time, "WALK")
            )
            end = at + timedelta(minutes=15 if mode == "TRAM" else 2)
            trip = self.tram if mode == "TRAM" else None
            leg = Leg(mode, "a", "b", at, end, at, end, realtime=False, trip_id=trip)
            return PlanPage((Journey((leg,), at, end, 0, "fake"),))

        def split(journey: Journey) -> Journey:
            (leg,) = journey.legs
            middle = leg.start + (leg.end - leg.start) / 2
            bus = replace(leg, end=middle, scheduled_end=middle, trip_id="bus-1")
            tram = replace(leg, mode="TRAM", start=middle, scheduled_start=middle, trip_id="tram-1")
            return replace(journey, legs=(bus, tram), transfers=1)

        return PlanPage(tuple(split(j) for j in super().plan(request).journeys))


def on_board_check(
    sessions: sessionmaker[Session], routing: RoutingProvider
) -> Callable[..., tuple[str | None, list[tuple[str, str]]]]:
    """A departure check at 09:<minute> with a fresh position there and the ``vehicles`` MOTIS
    has near it; what it says, and the open notifications of the trip."""

    def at(
        minute: int, here: Coordinates, *vehicles: Vehicle
    ) -> tuple[str | None, list[tuple[str, str]]]:
        now = datetime(2026, 12, 7, 9, minute, tzinfo=TZ)
        with sessions() as s:
            s.merge(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=here.lat,
                    longitude=here.lon,
                    accuracy_m=15,
                    observed_at=now,
                    received_at=now,
                )
            )
            s.commit()

        def near(
            point: Coordinates, when: datetime, radius: float, slack: timedelta
        ) -> tuple[Vehicle, ...]:
            assert point != HOME_STOP  # still at the trip's origin: MOTIS is not asked
            assert (point, when, radius, slack) == (here, now, 300.0, timedelta(minutes=2))
            return vehicles

        status = departure_job(sessions, routing, now, TZ, near)
        with sessions() as s:
            shown = [
                (n.kind, n.message)
                for n in s.scalars(select(NotificationRow))
                if n.dedupe_key.startswith("departure:") and n.resolved_at is None
            ]
        return status, shown

    return at


def vehicle(trip_id: str, at: Coordinates, mode: str = "BUS", line: str | None = None) -> Vehicle:
    """A vehicle MOTIS may have at ``at`` then (its stretch of line around it): a bus left the
    home stop (09:20) and runs to the change stop (09:35), a tram leaves the change stop (09:35)
    for the campus stop (09:50)."""
    path = around(at)
    if mode == "TRAM":
        return Vehicle(trip_id, mode, line, path, minute(35), CAMPUS_STOP, minute(50))
    return Vehicle(trip_id, mode, line, path, minute(20), CHANGE, minute(35))


def around(at: Coordinates) -> tuple[Coordinates, Coordinates]:
    """A stretch of line about 220 m long through ``at``."""
    return (Coordinates(at.lat - 0.001, at.lon), Coordinates(at.lat + 0.001, at.lon))


def minute(m: int) -> datetime:
    return datetime(2026, 12, 7, 9, m, tzinfo=TZ)


ON_THE_WAY = (Coordinates(50.70, 4.57), Coordinates(50.714, 4.546), Coordinates(50.805, 4.415))


def test_on_board_follows_the_ride_and_ends_the_live_notification(
    sessions: sessionmaker[Session],
) -> None:
    """User's requests of 10/12 and 11/12: the phone seen in two places with a vehicle of the
    planned journey where MOTIS may have it is on board; no departure check then (once only, or
    twice in the same place: passing by, waiting at a stop). Before a change the notification
    tells the next ride; after a wait at the change stop, that ride takes two positions in it
    too (issue #10, option b); on the last ride it ends (``departure_end``), and so does the
    check of the trip."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    at = on_board_check(sessions, routing)
    first, second, tram = ON_THE_WAY
    # The bus 09:20 -> 09:35, then the tram 09:35 -> 09:50 (FakeRouting: 30 min).
    status, _ = at(20, HOME_STOP, vehicle("bus-1", HOME_STOP))
    assert status != "on_board"
    for minute in (23, 25):
        status, _ = at(minute, first, vehicle("bus-1", first))
        assert status != "on_board"
    with sessions() as s:
        shown_check = summary(s, datetime(2026, 12, 7, 9, 25, tzinfo=TZ), TZ)["departure_check"]
        assert "vehicle" not in shown_check  # never shown
    status, shown = at(27, second, vehicle("bus-1", second))
    assert status == "on_board"
    assert shown == [("departure", "Dans le Bus · puis Tram de 9h35")]
    with sessions() as s:
        now = datetime(2026, 12, 7, 9, 27, tzinfo=TZ)
        assert summary(s, now, TZ)["departure_check"]["status"] == "on_board"
    # What the planning takes from it (``service._heading``): the user on the way to a planned
    # location leaves from the bus's next stop, when it gets there, as long as the position is
    # the one the bus was found with; with another one, from where the phone is.
    now = datetime(2026, 12, 7, 9, 27, tzinfo=TZ)
    with sessions() as s:
        stay = {
            "place_id": "campus",
            "start": now.isoformat(),
            "end": datetime(2026, 12, 7, 11, tzinfo=TZ).isoformat(),
        }
        assert run_operation(OpContext(s, now, TZ, "test"), "set_planned_location", stay)["ok"]
        heading = service.build_input(s, now, TZ).data.heading
        assert heading is not None and heading.origin.name == "Arrêt suivant"
        assert (heading.origin.coordinates.lat, heading.origin.coordinates.lon) == (
            CHANGE.lat,
            CHANGE.lon,
        )
        assert heading.leaves == datetime(2026, 12, 7, 9, 35, tzinfo=TZ)
        s.execute(update(PhonePositionRow).values(observed_at=now + timedelta(minutes=1)))
        later = service.build_input(s, now + timedelta(minutes=1), TZ).data.heading
        assert later is not None and later.origin.name == "Position actuelle"
        s.rollback()

    def delivery() -> uuid.UUID:
        """The id of the version of the trip's notification to deliver."""
        with sessions() as s:
            return s.scalars(
                select(NotificationRow.id).where(
                    NotificationRow.dedupe_key.startswith("departure:")
                )
            ).one()

    ids = [delivery()]
    # The bus late: the planned tram is missed, the next one said (and delivered anew); after
    # the start of the class, the delay too (user's request of 11/12).
    routing.tram, routing.tram_at = "tram-2", datetime(2026, 12, 7, 9, 45, tzinfo=TZ)
    status, shown = at(29, second, vehicle("bus-1", second))
    message = "Dans le Bus · puis Tram de 9h45 (correspondance ratée), arrivée 10h00"
    assert (status, shown) == ("on_board", [("departure", message)])
    ids.append(delivery())
    routing.tram, routing.tram_at = "tram-2b", datetime(2026, 12, 7, 9, 44, tzinfo=TZ)
    status, shown = at(30, second, vehicle("bus-1", second))
    message = "Dans le Bus · puis Tram de 9h44 (correspondance ratée), arrivée 9h59"
    assert (status, shown) == ("on_board", [("departure", message)])
    ids.append(delivery())
    routing.tram, routing.tram_at = "tram-3", datetime(2026, 12, 7, 9, 55, tzinfo=TZ)
    status, shown = at(31, second, vehicle("bus-1", second))
    message = "Retard de 10 min : Dans le Bus · puis Tram de 9h55 (correspondance ratée)"
    assert shown == [("departure", f"{message}, arrivée 10h10")]
    ids.append(delivery())
    assert len(set(ids)) == 4  # each delivered anew, under the trip's tag
    # On board the phone is no longer asked for its position (user's request of 11/12): without
    # a fresh one, the ride stays followed as it was.
    status = departure_job(sessions, routing, datetime(2026, 12, 7, 9, 42, tzinfo=TZ), TZ)
    assert status == "on_board"
    with sessions() as s:
        now = datetime(2026, 12, 7, 9, 42, tzinfo=TZ)
        assert summary(s, now, TZ)["departure_check"]["status"] == "on_board"
        assert [
            n.message
            for n in s.scalars(select(NotificationRow))
            if n.dedupe_key.startswith("departure:") and n.resolved_at is None
        ] == [f"{message}, arrivée 10h10"]
    routing.tram, routing.tram_at = "tram-1", datetime(2026, 12, 7, 9, 35, tzinfo=TZ)
    # At the change stop before the tram leaves, the tram is not taken yet, and that position
    # is not one of the two in it (issue #10, option b).
    status, shown = at(34, CHANGE, vehicle("tram-1", CHANGE, "TRAM"))
    assert status != "on_board" and all(kind != "departure_end" for kind, _ in shown)
    status, shown = at(42, tram, vehicle("tram-1", tram, "TRAM"))
    assert status != "on_board" and all(kind != "departure_end" for kind, _ in shown)
    farther = Coordinates(50.83, 4.38)
    status, shown = at(46, farther, vehicle("tram-1", farther, "TRAM"))
    assert status == "on_board"
    assert shown == [("departure_end", "Dans le Tram")]
    # Off the last ride (the walk to the class): the trip is over, nothing more is said.
    status, shown = at(51, Coordinates(50.851, 4.351))
    assert status == "on_board"
    assert shown == [("departure_end", "Dans le Tram")]
    with sessions() as s:
        assert summary(s, datetime(2026, 12, 7, 9, 51, tzinfo=TZ), TZ)["departure_check"] is None


def test_on_board_without_a_journey_on_says_nothing_new(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen in the vehicle in two places, but no journey on from its next stop (MOTIS finds
    none, ``_journey_on``): the ride is not followed, nothing is said on board and the status
    of the check before stays (issue #4)."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    monkeypatch.setattr(trip_tracking, "_journey_on", lambda *args: None)
    at = on_board_check(sessions, routing)
    first, second, _ = ON_THE_WAY
    before = at(20, HOME_STOP, vehicle("bus-1", HOME_STOP))
    assert before[0] != "on_board"
    assert at(25, first, vehicle("bus-1", first)) == before
    assert at(27, second, vehicle("bus-1", second)) == before


def test_on_board_another_vehicle_than_planned(sessions: sessionmaker[Session]) -> None:
    """User's request of 11/12: on another bus than planned, the journey goes on from its next
    stop (here the tram from the change stop); two vehicles there, unknown: the check goes
    on; one far from the phone is not that one."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    at = on_board_check(sessions, routing)
    first, second, _ = ON_THE_WAY
    status, _ = at(25, first, vehicle("E110-7h14", first, line="E110"), vehicle("E111", first))
    assert status != "on_board"
    status, _ = at(26, first, vehicle("E110-7h14", first, line="E110"), vehicle("E111", second))
    assert status != "on_board"  # E111 is elsewhere: E110 seen once here
    status, shown = at(28, second, vehicle("E110-7h14", second, line="E110"))
    assert status == "on_board"
    assert shown == [("departure", "Dans le Bus E110 · puis Tram de 9h35")]


def test_waiting_at_the_stop_a_bus_runs_to_is_not_in_it(sessions: sessionmaker[Session]) -> None:
    """User's decision of 20/12 (issue #10, option b): a position taken before the bus leaves
    the stop the phone is at never counts for « Dans le bus », which takes two positions in the
    vehicle itself (decision of 19/12). The phone waits at the stop another bus than planned
    runs to (09:23, the bus there at 09:24): not a place seen with it. Seen in it farther on
    (09:27), then once more (09:30): on board only then."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    at = on_board_check(sessions, routing)
    first, second, _ = ON_THE_WAY
    coming = Vehicle("E110-7h14", "BUS", "E110", around(first), minute(21), first, minute(24))
    status, _ = at(23, first, coming)
    assert status != "on_board"
    status, _ = at(27, second, vehicle("E110-7h14", second, line="E110"))
    assert status != "on_board"
    farther = Coordinates(50.74, 4.51)
    status, shown = at(30, farther, vehicle("E110-7h14", farther, line="E110"))
    assert status == "on_board"
    assert shown == [("departure", "Dans le Bus E110 · puis Tram de 9h35")]


@pytest.mark.parametrize(("trip", "line"), [("bus-1", None), ("E110-7h14", "E110")])
def test_on_board_a_position_near_the_next_stop_keeps_it(
    sessions: sessionmaker[Session], trip: str, line: str | None
) -> None:
    """Issue #10, option b, review of 21/12: once on board, the bus of the planned journey or
    another one, a position near the stop it runs to (55 m) is still taken in it: « Dans le
    bus » stays, with no alert and no re-plan. Only the positions before the user is on board
    are left out (``_inside``)."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    at = on_board_check(sessions, routing)
    first, second, _ = ON_THE_WAY
    status, _ = at(23, first, vehicle(trip, first, line=line))
    assert status != "on_board"
    status, shown = at(27, second, vehicle(trip, second, line=line))
    assert status == "on_board"
    near = Coordinates(CHANGE.lat - 0.0005, CHANGE.lon)
    assert 50 < near.distance_m(CHANGE) < 60
    with sessions() as s:  # the re-plan asked before, answered
        s.execute(text("UPDATE replan_state SET revision = NULL, requested_at = NULL"))
        s.commit()
    assert at(30, near, vehicle(trip, near, line=line)) == (status, shown)
    with sessions() as s:
        assert replan_request(s) is None


def test_the_ride_of_the_vehicle_at_the_time_of_the_position_is_taken(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #10, option b, review of 21/12: with the slack, MOTIS gives two rides of the same
    bus, the one to the stop it has just left and the one from it. The ride running at the time
    of the position is taken, whatever their order, the one leaving when both meet: a position
    at the very instant the bus arrives at the stop and leaves it (09:27), near that stop, is
    the second place in it."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    routing = TwoRides()
    replan_job(sessions, routing, NOW, TZ)
    at = on_board_check(sessions, routing)
    first, second, _ = ON_THE_WAY
    status, _ = at(23, first, vehicle("E110-7h14", first, line="E110"))
    assert status != "on_board"
    left = Coordinates(second.lat + 0.0005, second.lon)  # 55 m past the stop ``second``
    to_stop = Vehicle("E110-7h14", "BUS", "E110", around(left), minute(20), second, minute(27))
    from_stop = Vehicle("E110-7h14", "BUS", "E110", around(left), minute(27), CHANGE, minute(35))
    status, shown = at(27, left, to_stop, from_stop)
    assert status == "on_board"
    assert shown == [("departure", "Dans le Bus E110 · puis Tram de 9h35")]


def test_an_imminent_impossible_connection_is_left_to_the_departure_check(
    sessions: sessionmaker[Session],
) -> None:
    """Request of 10/12: the plan's « correspondance impossible » to the next commitment, the
    one the departure check follows, is not notified within ``DEPARTURE_LOOKAHEAD`` (the check
    tells the next ride that gets there); one to a later commitment (between two activities)
    or further away still is."""
    configure(sessions)
    home = Place("home", "Kot", Coordinates(50.668, 4.612))
    campus = Place("campus", "Campus", Coordinates(50.85, 4.35))
    first = NOW + timedelta(hours=1, minutes=10)
    outbound = TravelBlock(
        NOW + timedelta(minutes=30), first, home, campus, TravelStatus.IMPOSSIBLE, event_start=first
    )
    issues = [
        Issue("impossible_connection", subject, "Correspondance impossible", NOW + delay)
        for subject, delay in (
            ("soon", timedelta(hours=1)),
            ("between", timedelta(hours=1, minutes=30)),
            ("later", timedelta(hours=3)),
        )
    ]
    outcome = PlanningOutcome(OutcomeStatus.NO_SOLUTION, None, travel=[outbound], issues=issues)
    with sessions.begin() as s:
        service._publish_notices(s, service._notices(outcome, [], NOW), NOW)
    with sessions() as s:
        keys = {n.dedupe_key for n in s.scalars(select(NotificationRow))}
    assert {k for k in keys if k.startswith("issue:")} == {
        f"issue:impossible_connection:{digest(subject)}" for subject in ("between", "later")
    }


@pytest.mark.parametrize(
    ("given", "alert"),
    [(None, False), ("10:00", True), ("08:00", False)],
    ids=["movable", "time-given", "time-gone"],
)
def test_a_session_the_planner_may_move_has_no_lateness_alert(
    sessions: sessionmaker[Session], given: str | None, alert: bool
) -> None:
    """Decision of 10/12: arriving just in time or late at a flexible session the planner may
    move gives no alert (the plan moves it, its reminder follows); its trip is the activity.
    At the time the user gave it (#43), it cannot move: the alert is given; a time given and
    gone (another time) no longer holds it."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 21, tzinfo=TZ)  # at_risk from the planned origin
    start = datetime(2026, 12, 7, 10, 0, tzinfo=TZ)
    with sessions() as s:
        act = next(a for a in class_rows(s) if a.start_at == start)
        s.add(
            PlanItemRow(
                kind="session",
                activity_id=act.id,
                start_at=start,
                end_at=start + timedelta(hours=1),
            )
        )
        if given is not None:
            time = {"from": f"2026-12-07T{given}", "to": "2026-12-07T11:00"}
            s.add(ConditionRow(wanted=True, activity_id=act.id, ranges=[time], source="time"))
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.668,
                longitude=4.612,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()
        activity = str(act.id)
    assert departure_job(sessions, FakeRouting(), now, TZ) == "at_risk"
    with sessions() as s:
        notes = [n for n in s.scalars(select(NotificationRow)) if n.kind.startswith("departure")]
        assert bool([n for n in notes if n.kind == "departure"]) is alert
        assert alert or all(n.dedupe_key.startswith(f"departure:{activity}:") for n in notes)


def test_a_moved_commitment_notifies_its_trip_anew(sessions: sessionmaker[Session]) -> None:
    """Decision of 10/12: an activity the planner moves keeps one trip (one notification on the
    phone, updated); its new time is delivered again, never left as the old text."""
    configure(sessions)
    first, moved = NOW + timedelta(hours=1), NOW + timedelta(hours=3)
    reminder = TripNotice("departure_reminder", "Séance à 9h00", "Pars à 8h20", "on_time")
    with sessions.begin() as s:
        notify_trip(s, "activity-1", reminder, NOW, first)
    with sessions.begin() as s:
        (row,) = s.scalars(
            select(NotificationRow).where(NotificationRow.kind == "departure_reminder")
        )
        row.acknowledged_at = NOW  # delivered
    with sessions.begin() as s:
        notify_trip(s, "activity-1", reminder, NOW, first)  # the same: not delivered again
        (row,) = s.scalars(
            select(NotificationRow).where(NotificationRow.kind == "departure_reminder")
        )
        assert row.acknowledged_at == NOW
    later = TripNotice("departure_reminder", "Séance à 11h00", "Pars à 10h20", "on_time")
    with sessions.begin() as s:
        notify_trip(s, "activity-1", later, NOW, moved)
    with sessions() as s:
        (row,) = s.scalars(
            select(NotificationRow).where(NotificationRow.kind == "departure_reminder")
        )
        assert (row.acknowledged_at, row.resolved_at, row.due_at) == (None, None, moved)
        assert row.message == "Pars à 10h20" and row.subject is not None
        assert not row.subject["silent"]  # opened anew: it sounds


@pytest.mark.parametrize(
    ("severity", "leave", "loud"),
    [
        pytest.param(1, 20, False, id="later-departure"),
        pytest.param(1, None, False, id="no-departure"),
        pytest.param(1, 10, False, id="same-departure"),
        pytest.param(1, 9.5, False, id="earlier-by-less-than-a-minute"),
        pytest.param(1, 9, True, id="earlier-by-a-minute"),
        pytest.param(0, 20, False, id="less-pressing"),
        pytest.param(0, 9, True, id="less-pressing-but-earlier"),
        pytest.param(2, 20, True, id="more-pressing"),
        pytest.param(3, None, True, id="no-journey"),
    ],
)
def test_a_trip_notification_sounds_only_when_more_urgent(
    sessions: sessionmaker[Session], severity: int, leave: float | None, loud: bool
) -> None:
    """User's decision of 22/12 (issue #6): delivered, the trip's notification shown (« leave
    at 8h10, it will be tight ») is updated in place; the update sounds only if it is more
    pressing, or leaves a minute or more earlier."""
    configure(sessions)
    due = NOW + timedelta(hours=1)

    def at(minutes: float | None) -> datetime | None:
        return None if minutes is None else NOW + timedelta(minutes=minutes)

    shown = TripNotice("departure", "Séance à 9h00", "Pars à 8h10, juste", "at_risk", 1, at(10))
    with sessions.begin() as s:
        notify_trip(s, "activity-1", shown, NOW, due)
    with sessions.begin() as s:
        s.execute(update(NotificationRow).values(acknowledged_at=NOW))  # delivered
    update_ = TripNotice("departure", "Séance à 9h00", "Pars ...", "x", severity, at(leave))
    with sessions.begin() as s:
        notify_trip(s, "activity-1", update_, NOW, due)
        (row,) = s.scalars(select(NotificationRow))
        assert row.acknowledged_at is None and row.subject is not None
        assert row.subject["silent"] is not loud


def test_the_question_a_trip_asks_is_never_lia_s_and_never_asked_again(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #6: « Tu vas au cours ? » asked by the trip's notification is handed over at once
    (never in Lia's inbox) and carried by that notification while open; answered (closed), it
    is neither carried nor asked again."""
    configure(sessions)
    trip = "2026-12-07T10:00:00+01:00"
    with sessions.begin() as s:
        lesson = add_class(s, "q@u", NOW + timedelta(hours=1), NOW + timedelta(hours=3), "Analyse")
        s.flush()
        trip_tracking._ask_attendance(
            s, lesson, "Tu n'es pas parti. Tu vas au cours ?", NOW, TZ, trip
        )
    with sessions.begin() as s:
        assert for_lia(s) == []
        carried = trip_tracking._carried(s, trip)
        assert carried is not None and carried["choices"] == ["J'y vais", "Je n'y vais pas"]
        (asked,) = s.scalars(select(NotificationRow).where(NotificationRow.kind == "attendance"))
        assert carried["thread"] == f"lia-tempo-{asked.id}"
        asked.resolved_at = NOW  # answered by a press
    with sessions.begin() as s:
        trip_tracking._ask_attendance(
            s, lesson, "Tu n'es pas parti. Tu vas au cours ?", NOW, TZ, trip
        )
        assert trip_tracking._carried(s, trip) is None and for_lia(s) == []


def test_an_acknowledgement_racing_a_new_version_never_marks_it_delivered(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #6 (review): Home Assistant acknowledges the version it delivered while the
    worker writes the next one. The worker locks the row it read: the acknowledgement waits,
    then finds no such version; the new one stays to deliver."""
    configure(sessions)
    due = NOW + timedelta(hours=1)
    first = TripNotice("departure", "Séance à 9h00", "Pars à 8h10", "on_time", 0, NOW)
    with sessions.begin() as s:
        notify_trip(s, "activity-1", first, NOW, due)
        delivered = s.scalars(select(NotificationRow.id)).one()
    acknowledged: list[bool] = []

    def acknowledge() -> None:
        try:
            with sessions.begin() as s:
                ctx = OpContext(s, NOW, TZ, "home_assistant")
                answer = run_operation(ctx, "acknowledge_notification", {"id": str(delivered)})
                acknowledged.append(bool(answer["ok"]))
        except StaleDataError:  # the version it acknowledges is gone
            acknowledged.append(False)

    with sessions() as worker, ThreadPoolExecutor(1) as pool:
        notify_trip(worker, "activity-1", replace(first, message="Pars à 8h20"), NOW, due)
        racing = pool.submit(acknowledge)
        wait([racing], timeout=1)  # done at once if nothing holds it
        worker.commit()
        racing.result(timeout=10)
    with sessions() as s:
        (row,) = s.scalars(select(NotificationRow))
        assert (row.message, row.acknowledged_at) == ("Pars à 8h20", None), acknowledged


def test_a_trip_notification_is_delivered_in_its_last_version(
    sessions: sessionmaker[Session],
) -> None:
    """``notify_trip`` (issue #6): the same text again is nothing new; each new text is a new
    delivery, under a new id, so that acknowledging a version already replaced leaves the last
    one to deliver; a version still waiting keeps its sound; nothing to say closes it, and a
    notice after that opens it anew, with a sound."""
    configure(sessions)
    due = NOW + timedelta(hours=1)
    leave = TripNotice("departure", "Séance à 9h00", "Pars à 8h10", "on_time", 0, NOW)
    later = replace(leave, message="Pars à 8h20", leave_at=NOW + timedelta(minutes=10))

    def live(s: Session) -> NotificationRow:
        (row,) = s.scalars(select(NotificationRow))
        return row

    def ack(note: uuid.UUID) -> bool:
        with sessions.begin() as s:
            ctx = OpContext(s, NOW, TZ, "home_assistant")
            return bool(run_operation(ctx, "acknowledge_notification", {"id": str(note)})["ok"])

    with sessions.begin() as s:
        notify_trip(s, "activity-1", leave, NOW, due)
        first = live(s).id
    with sessions.begin() as s:
        notify_trip(s, "activity-1", leave, NOW, due)  # the same: nothing new
        assert live(s).id == first
    with sessions.begin() as s:
        notify_trip(s, "activity-1", later, NOW, due)  # replaced before its delivery
        row = live(s)
        assert row.id != first and row.subject is not None
        assert not row.subject["silent"]  # the opening, still to deliver, keeps its sound
        last = row.id
    assert not ack(first)  # the replaced version: unknown
    with sessions() as s:
        assert live(s).acknowledged_at is None
    assert ack(last)
    with sessions.begin() as s:
        notify_trip(s, "activity-1", None, NOW, due)
        assert live(s).resolved_at == NOW
    with sessions.begin() as s:
        notify_trip(s, "activity-1", later, NOW, due)  # the same text, after it was closed
        row = live(s)
        assert (row.resolved_at, row.acknowledged_at) == (None, None)
        assert row.subject is not None and not row.subject["silent"]


def test_notify_reopens_a_resolved_question_and_keeps_an_open_one_handed(
    sessions: sessionmaker[Session],
) -> None:
    """Characterization (#36, C14): a question raised again while open keeps its text current
    and stays handed over (``acknowledged_at``, its ``created_at`` kept); once resolved, raised
    again it opens anew (new ``created_at``, no longer acknowledged): delivered again."""
    key = f"location:cours:{digest('B12')}"
    title = "Tempo a besoin d'une précision"
    first, later = NOW + timedelta(hours=4), NOW + timedelta(days=1)

    def question() -> NotificationRow:
        with sessions() as s:
            query = select(NotificationRow).where(NotificationRow.dedupe_key == key)
            return s.scalars(query).one()

    with sessions.begin() as s:
        notify(s, "question", title, "Où a lieu « Analyse » ?", key, due_at=first)
    with sessions.begin() as s:
        s.get_one(NotificationRow, question().id).acknowledged_at = NOW  # handed over
    opened = question().created_at
    with sessions.begin() as s:
        notify(s, "question", title, "Où a lieu « Algèbre » ?", key, due_at=later)
    kept = question()
    assert (kept.message, kept.due_at, kept.created_at, kept.acknowledged_at, kept.resolved_at) == (
        "Où a lieu « Algèbre » ?",
        later,
        opened,
        NOW,
        None,
    )
    resolved = NOW + timedelta(hours=1)
    with sessions.begin() as s:
        resolve_absent(s, ("question",), set(), resolved, "location:cours:")
    closed = question()
    assert (closed.resolved_at, closed.acknowledged_at) == (resolved, NOW)
    with sessions.begin() as s:
        notify(s, "question", title, "Où a lieu « Analyse » ?", key, due_at=first)
    again = question()
    assert (again.message, again.due_at, again.resolved_at, again.acknowledged_at) == (
        "Où a lieu « Analyse » ?",
        first,
        None,
        None,
    )
    assert again.created_at > opened


def test_notify_keeps_the_subject_current_without_reopening(
    sessions: sessionmaker[Session],
) -> None:
    """#36: what a question is about (``subject``) is written with it and kept current when it
    is raised again, like its text: an open question handed over stays handed over."""
    key = f"location:cours:{digest('B12')}"
    title = "Tempo a besoin d'une précision"
    first = {"type": "location", "feed": "cours", "text": "B12"}
    with sessions.begin() as s:
        notify(s, "question", title, "Où a lieu « Analyse » ?", key, subject=first)
    with sessions.begin() as s:
        row = s.scalars(select(NotificationRow).where(NotificationRow.dedupe_key == key)).one()
        assert row.subject == first
        row.acknowledged_at = NOW  # handed over
        opened = row.created_at
    later = {"type": "location", "feed": "cours", "text": "B12 bis"}
    with sessions.begin() as s:
        notify(s, "question", title, "Où a lieu « Algèbre » ?", key, subject=later)
    with sessions() as s:
        row = s.scalars(select(NotificationRow).where(NotificationRow.dedupe_key == key)).one()
        assert (row.subject, row.created_at, row.acknowledged_at, row.resolved_at) == (
            later,
            opened,
            NOW,
            None,
        )


class Refusing(FakeRouting):
    """Every journey request refused by the routing (HTTP 4xx): not an outage."""

    def plan(self, request: PlanRequest) -> PlanPage:
        return PlanPage(refused="MOTIS returned HTTP 429: too many requests")


@pytest.mark.parametrize(
    ("routing", "position", "status"),
    [
        (FakeRouting(), None, "unknown_position"),
        (Refusing(), Coordinates(50.5, 4.5), "unknown_routing"),
    ],
    ids=["no-position", "refused"],
)
def test_a_trip_planned_impossible_without_a_live_check_is_told(
    sessions: sessionmaker[Session],
    routing: FakeRouting,
    position: Coordinates | None,
    status: str,
) -> None:
    """Audit of 21/12: a published outbound trip with no journey in time (``impossible``, no
    departure) and no live answer (no position, or the request refused) is said once, never
    left silent: « Aucun trajet trouvé à temps », and no reminder (nothing planned to leave
    at)."""
    configure(sessions)
    now = datetime(2026, 12, 7, 9, 0, tzinfo=TZ)
    start = datetime(2026, 12, 7, 10, 0, tzinfo=TZ)
    with sessions.begin() as s:
        version = ScheduleVersion(state="active", solver_status="OPTIMAL", summary={})
        s.add(version)
        s.flush()
        s.add(
            PlanItemRow(
                kind="travel",
                anchor="to:event:x",
                start_at=now + timedelta(minutes=10),
                end_at=start,
                state="impossible",
                origin_id="home",
                destination_id="campus",
                version_id=version.id,
                journey={
                    **journey_payload(None, operator_key="agency"),
                    "origin_name": "Kot",
                    "destination_name": "Campus",
                    "returning": False,
                    "serves": [],
                    "event_title": "Analyse",
                    "event_start": start.isoformat(),
                },
            )
        )
        if position is not None:
            s.add(
                PhonePositionRow(
                    entity_id="device_tracker.phone",
                    latitude=position.lat,
                    longitude=position.lon,
                    accuracy_m=15,
                    observed_at=now - timedelta(minutes=1),
                    received_at=now,
                )
            )
    assert departure_job(sessions, routing, now, TZ) == status
    assert departure_job(sessions, routing, now + timedelta(minutes=2), TZ) == status
    with sessions() as s:
        notes = list(s.scalars(select(NotificationRow)))
        assert [(n.kind, n.title, n.message) for n in notes] == [
            ("departure", "Analyse à 10h00", "Aucun trajet trouvé à temps")
        ]


def test_a_refused_departure_check_keeps_the_reminder_and_plans_nothing_again(
    sessions: sessionmaker[Session],
) -> None:
    """Review of R5 (M2): a refused request is « itinéraire indisponible » with its cause: the
    reminder of the planned departure stays and nothing is planned again for that alone (the
    phone being away from the planned origin)."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    now = datetime(2026, 12, 7, 9, 0, tzinfo=TZ)  # planned departure 09:20
    with sessions() as s:
        s.add(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=50.5,
                longitude=4.5,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()
    assert departure_job(sessions, Refusing(), now, TZ) == "unknown_routing"
    with sessions() as s:
        assert replan_request(s) is None
        notes = list(s.scalars(select(NotificationRow)))
        (reminder,) = [n for n in notes if n.kind == "departure_reminder"]
        assert reminder.message.startswith("Pars à 9h20") and "horaire prévu" in reminder.message
        # No alert of its own (10/12): the cause stays in the state Home Assistant shows.
        assert not [n for n in notes if n.kind == "departure"]
        assert "HTTP 429" in get_setting(s, "departure_check")["reason"]


def test_no_trip_clears_the_departure_state(sessions: sessionmaker[Session]) -> None:
    configure(sessions)
    assert departure_job(sessions, FakeRouting(), NOW, TZ) is None
    with sessions() as s:
        assert get_setting(s, "departure_check") is None


def train(departure: datetime) -> Journey:
    """A train of 30 min, MOTIS's itinerary ``native``."""
    arrival = departure + timedelta(minutes=30)
    leg = Leg("REGIONAL_RAIL", "Départ", "Arrivée", departure, arrival, departure, arrival, False,
              trip_id="train")  # fmt: skip
    return Journey((leg,), departure, arrival, 0, "motis", "native")


def live(journey: Journey, minutes: int = 0, **changes: Any) -> Journey:
    """The ride of ``journey`` (one leg) as MOTIS refreshes it: ``minutes`` late (ahead when
    negative), with ``changes`` (``cancelled``...)."""
    (leg,) = journey.legs
    shift = timedelta(minutes=minutes)
    ride = replace(leg, start=leg.start + shift, end=leg.end + shift, realtime=True, **changes)
    return replace(journey, legs=(ride,), departure=ride.start, arrival=ride.end)


def new_plan(session: Session) -> ScheduleVersion:
    """A new plan in force, the one before superseded (one active version at most)."""
    session.execute(
        update(ScheduleVersion).where(ScheduleVersion.state == "active").values(state="superseded")
    )
    version = ScheduleVersion(state="active", solver_status="OPTIMAL", summary={})
    session.add(version)
    session.flush()
    return version


def publish(
    sessions: sessionmaker[Session], journey: Journey, *, returning: bool = False, event: str = "x"
) -> None:
    """``journey`` published (from ``depart`` to ``arrivee``), refreshable: to the event
    ``event`` ``BUFFER_MINUTES`` after its arrival, where its block ends, or a way back
    (``returning``) ending at its arrival."""
    end = journey.arrival + timedelta(minutes=0 if returning else BUFFER_MINUTES)
    with sessions.begin() as session:
        version = new_plan(session)
        session.add(
            PlanItemRow(
                kind="travel",
                anchor=f"back:event:{event}" if returning else f"to:event:{event}",
                start_at=journey.departure,
                end_at=end,
                state="routed",
                origin_id="depart",
                destination_id="arrivee",
                version_id=version.id,
                journey={
                    **journey_payload(journey, operator_key="agency"),
                    "itinerary_id": journey.itinerary_id,
                    "returning": returning,
                    "event_start": None if returning else end.isoformat(),
                    "destination_name": "Arrivée",
                },
            )
        )


@pytest.mark.parametrize("hours", [0, 3], ids=["followed", "later"])
def test_a_first_ride_ahead_is_never_compromised(
    sessions: sessionmaker[Session], hours: int
) -> None:
    """User's decision of 19/12 (issue #18): MOTIS announces the first ride 3 min before the
    published departure, for the journey the departure check follows (in 15 min) as for a
    later one (in 3 h 15). The refresh records it; the journey is not compromised: no
    notification, no new plan."""
    journey = train(NOW + timedelta(hours=hours, minutes=15))
    publish(sessions, journey)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, -3), NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "checked"
        ahead = datetime.fromisoformat(trip["observed"]["departure"])
        assert ahead == journey.departure - timedelta(minutes=3)
        assert replan_request(session) is None
        assert session.scalars(select(NotificationRow)).all() == []


def test_the_followed_journey_is_compromised_only_by_a_cancellation(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): the journey the departure check follows (the next
    outbound one, in 15 min) is refreshed, its times updated; 15 min late, past its arrival
    margin, it is not compromised: its lateness is the departure check's alone (rule of 15/12),
    no second notification and no new plan. Cancelled, it is compromised: told once, and a new
    plan is requested."""
    journey = train(NOW + timedelta(minutes=15))
    publish(sessions, journey)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, 15), NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "checked"
        late = datetime.fromisoformat(trip["observed"]["departure"])
        assert late == journey.departure + timedelta(minutes=15)
        assert replan_request(session) is None
        assert session.scalars(select(NotificationRow)).all() == []

    cancelled = live(journey, 15, cancelled=True)
    assert (
        trip_tracking.refresh_travel(sessions, lambda _: cancelled, NOW + timedelta(minutes=1)) == 1
    )
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is not None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def test_a_compromised_journey_that_runs_again_is_no_longer_told(
    sessions: sessionmaker[Session],
) -> None:
    """Essai du 24/12 (real time on the bench): a ride cancelled, then running again. The
    notice « Trajet compromis » is closed as soon as MOTIS has the journey running again."""
    journey = train(NOW + timedelta(minutes=15))
    publish(sessions, journey)
    cancelled = live(journey, 0, cancelled=True)
    trip_tracking.refresh_travel(sessions, lambda _: cancelled, NOW)
    with sessions() as session:
        (told,) = session.scalars(select(NotificationRow))
        assert told.resolved_at is None
    later = NOW + timedelta(minutes=2)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, 0), later) == 1
    with sessions() as session:
        (told,) = session.scalars(select(NotificationRow))
        assert told.resolved_at is not None


@pytest.mark.parametrize(
    ("hours", "returning", "changes"),
    [
        pytest.param(3, False, {"minutes": 15}, id="late-past-the-margin-in-3h"),
        pytest.param(3, False, {"cancelled": True}, id="cancelled-in-3h"),
        pytest.param(0, True, {"cancelled": True}, id="cancelled-way-back"),
    ],
)
def test_another_journey_is_compromised_by_lateness_or_a_cancellation(
    sessions: sessionmaker[Session], hours: int, returning: bool, changes: dict[str, Any]
) -> None:
    """Characterisation, user's decision of 19/12 (issue #18): a journey the departure check
    does not follow (leaving in more than 2 h, or a way back) is compromised by a cancellation,
    an outbound one also by a lateness past its arrival margin (a way back's lateness:
    ``test_a_late_way_back_is_not_compromised``): told once, a new plan requested."""
    journey = train(NOW + timedelta(hours=hours, minutes=15))
    publish(sessions, journey, returning=returning)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, **changes), NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is not None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def test_a_second_outbound_journey_within_two_hours_follows_the_whole_rule(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): two outbound journeys leave within
    ``DEPARTURE_LOOKAHEAD``, both 15 min late, past their arrival margin. The departure check
    follows the first only (``trip_tracking._followed``): its lateness stays the check's. The
    second, not followed yet, is compromised: told once, a new plan requested."""
    first = train(NOW + timedelta(minutes=15))
    second = replace(train(NOW + timedelta(hours=1, minutes=15)), itinerary_id="second")
    publish(sessions, first)
    publish(sessions, second, event="y")
    late = {journey.itinerary_id: live(journey, 15) for journey in (first, second)}
    assert trip_tracking.refresh_travel(sessions, lambda itinerary: late[itinerary], NOW) == 2
    with sessions() as session:
        assert [t["refresh_status"] for t in published_trips(session)] == ["checked", "disrupted"]
        assert replan_request(session) is not None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def broken(_: str) -> Journey:
    """MOTIS's view of a journey whose change is no longer possible (``MotisClient``)."""
    raise BrokenChangeError(cancelled=False)


@pytest.mark.parametrize(
    ("hours", "returning"),
    [pytest.param(3, False, id="outbound-in-3h"), pytest.param(0, True, id="way-back")],
)
def test_a_broken_change_compromises_the_journey_like_a_cancellation(
    sessions: sessionmaker[Session], hours: int, returning: bool
) -> None:
    """User's decision of 22/12 (issue #18): a change no longer possible compromises an
    outbound journey the departure check does not follow, and a way back, like a
    cancellation: told once, a new plan requested."""
    journey = train(NOW + timedelta(hours=hours, minutes=15))
    publish(sessions, journey, returning=returning)
    assert trip_tracking.refresh_travel(sessions, broken, NOW) == 1
    assert trip_tracking.refresh_travel(sessions, broken, NOW + timedelta(minutes=5)) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is not None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def test_the_followed_journey_leaves_its_broken_change_to_the_departure_check(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18), kept on 22/12: the change the journey followed by
    the departure check misses is the check's alone (said on board with the next ride,
    ``trip_tracking._follow_ride``): no notification here, no new plan. With a cancelled ride, it
    is a cancellation: compromised, told once."""
    publish(sessions, train(NOW + timedelta(minutes=15)))
    assert trip_tracking.refresh_travel(sessions, broken, NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "unavailable"
        assert replan_request(session) is None
        assert session.scalars(select(NotificationRow)).all() == []

    def cancelled(_: str) -> Journey:
        """The ride after the change is cancelled too: a cancellation, even when followed."""
        raise BrokenChangeError(cancelled=True)

    assert trip_tracking.refresh_travel(sessions, cancelled, NOW + timedelta(minutes=1)) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is not None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def test_a_late_way_back_is_not_compromised(sessions: sessionmaker[Session]) -> None:
    """User's decision of 19/12 after the review (issue #18): a way back is compromised by a
    cancellation alone. It has no arrival margin (no commitment to reach, its block ends at its
    arrival: ``planner._Legs.back``); 15 min late, it is not compromised: no notification, no
    new plan. Its cancellation is (``cancelled-way-back``)."""
    journey = train(NOW + timedelta(minutes=15))
    publish(sessions, journey, returning=True)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, 15), NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "checked"
        assert replan_request(session) is None
        assert session.scalars(select(NotificationRow)).all() == []


class Native:
    """``Network`` as MOTIS answers it: each itinerary has its id (its departure), those of
    ``cancelled`` are gone in real time; ``refresh`` answers for any id it gave."""

    def __init__(self, cancelled: frozenset[str] = frozenset()) -> None:
        self.network = Network()
        self.cancelled = cancelled
        self.given: dict[str, Journey] = {}

    def plan(self, request: PlanRequest) -> PlanPage:
        page = self.network.plan(request)
        found = tuple(
            replace(j, itinerary_id=f"it-{j.departure.isoformat()}") for j in page.itineraries
        )
        self.given |= {str(j.itinerary_id): j for j in found}
        return replace(
            page, itineraries=tuple(j for j in found if j.itinerary_id not in self.cancelled)
        )

    def refresh(self, itinerary: str) -> Journey:
        journey = self.given[itinerary]
        if itinerary not in self.cancelled:
            return journey
        return replace(journey, legs=tuple(replace(leg, cancelled=True) for leg in journey.legs))


def test_a_compromised_journey_is_told_once_while_it_stays_published(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): the journey to the class of 14h00 is read in the
    static travel profiles; MOTIS cancels its train. Compromised: told once, a new plan routes
    the pair directly in real time and publishes another journey. The memory stays on the
    journey while it stays published (same anchor, same places): a later re-plan from elsewhere
    routes the pair directly again, so the static journey cancelled is not published again,
    and nothing is told or planned again. The memory is the itinerary found compromised: the
    journey found instead, cancelled in turn, is another gap, told and planned again."""
    now = datetime(2026, 12, 9, 11, tzinfo=TZ)  # the train of 13h10 is not followed yet
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, now, TZ)  # asks for a plan
    timetable = Native()
    served = ServedTimetable("v1", date(2027, 1, 31))
    built = jobs.travel_profile_job(sessions, timetable, lambda: served, now, TZ, budget=600)
    assert built["missing"] == 0

    def outbound(session: Session) -> dict[str, Any]:
        (trip,) = [t for t in published_trips(session) if t["destination"] == "campus"]
        return trip

    replan_job(sessions, timetable, now, TZ)
    with sessions() as s:
        static = outbound(s)["itinerary_id"]
    live = Native(frozenset({static}))
    live.given = timetable.given
    assert trip_tracking.refresh_travel(sessions, live.refresh, now) >= 1
    with sessions() as s:
        assert replan_request(s) is not None
    replan_job(sessions, live, now + timedelta(minutes=1), TZ)
    with sessions() as s:
        assert replan_request(s) is None
        assert outbound(s)["itinerary_id"] != static

    # The journey found instead is checked; a re-plan from elsewhere follows.
    assert trip_tracking.refresh_travel(sessions, live.refresh, now + timedelta(minutes=6)) >= 1
    with sessions.begin() as s:
        request_replan(s, now + timedelta(minutes=7), "operation")
    replan_job(sessions, live, now + timedelta(minutes=7), TZ)
    with sessions() as s:
        assert outbound(s)["itinerary_id"] != static
    trip_tracking.refresh_travel(sessions, live.refresh, now + timedelta(minutes=13))

    def told(session: Session) -> list[str]:
        transport = select(NotificationRow).where(NotificationRow.kind == "transport")
        return [n.message for n in session.scalars(transport)]

    with sessions() as s:
        assert replan_request(s) is None
        assert told(s) == ["Trajet compromis. Tempo vérifie les alternatives."]
        instead = outbound(s)["itinerary_id"]

    # The journey found instead is cancelled in turn: another gap, told and planned again.
    live.cancelled = frozenset({static, instead})
    assert trip_tracking.refresh_travel(sessions, live.refresh, now + timedelta(minutes=19)) >= 1
    with sessions() as s:
        assert replan_request(s) is not None
        assert told(s) == ["Trajet compromis. Tempo vérifie les alternatives."] * 2
    replan_job(sessions, live, now + timedelta(minutes=20), TZ)
    with sessions() as s:
        assert outbound(s)["itinerary_id"] not in {static, instead}


def test_a_cancellation_is_told_once_across_a_failed_refresh(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): a journey cancelled is told compromised once; MOTIS
    then fails to answer a refresh, and the next one still has it cancelled: the same gap is
    neither told nor planned again."""
    journey = train(NOW + timedelta(hours=3))
    publish(sessions, journey)
    cancelled = live(journey, cancelled=True)
    assert trip_tracking.refresh_travel(sessions, lambda _: cancelled, NOW) == 1
    with sessions.begin() as session:  # the plan computed again: the request is served
        request = replan_request(session)
        assert request is not None
        acknowledge_replan(session, request)

    def down(_: str) -> Journey:
        raise RoutingUnavailableError("MOTIS est indisponible")

    assert trip_tracking.refresh_travel(sessions, down, NOW + timedelta(minutes=5)) == 1
    assert (
        trip_tracking.refresh_travel(sessions, lambda _: cancelled, NOW + timedelta(minutes=10))
        == 1
    )
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is None
        assert [n.message for n in session.scalars(select(NotificationRow))] == [
            "Trajet compromis. Tempo vérifie les alternatives."
        ]


def test_the_compromise_memory_stays_while_the_journey_joins_the_same_places(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): a journey found cancelled keeps the memory of its
    compromised itinerary while it is published again (same anchor) between the same places,
    its pair routed directly (``service.compromised_pairs``). Published again from another
    place, it is another journey: the memory is gone (``service._write_journey``)."""
    journey = train(NOW + timedelta(hours=3))
    publish(sessions, journey)
    assert trip_tracking.refresh_travel(sessions, lambda _: live(journey, cancelled=True), NOW) == 1
    arrivee = Place("arrivee", "Arrivée", Coordinates(50.2, 4.2))

    def published_again(origin: Place) -> tuple[Any, set[Any]]:
        end = journey.arrival + timedelta(minutes=BUFFER_MINUTES)
        block = TravelBlock(
            journey.departure,
            end,
            origin,
            arrivee,
            TravelStatus.ROUTED,
            journey,
            anchor="to:event:x",
        )
        with sessions.begin() as session:
            version = new_plan(session)
            service._publish_journeys(session, [service._journey_row(block)], version)
        with sessions() as session:
            (trip,) = published_trips(session)
            return trip.get("compromised"), service.compromised_pairs(session, TZ)

    day = journey.departure.astimezone(TZ).date()
    depart = Place("depart", "Départ", Coordinates(50.0, 4.0))
    assert published_again(depart) == ("native", {("depart", "arrivee", day)})
    elsewhere = Place("ailleurs", "Ailleurs", Coordinates(50.1, 4.1))
    assert published_again(elsewhere) == (None, set())


def test_refresh_platform_then_cancellation_preserves_plan_blocks(
    sessions: sessionmaker[Session],
) -> None:
    departure, arrival = NOW + timedelta(minutes=15), NOW + timedelta(minutes=45)
    leg = Leg(
        "REGIONAL_RAIL",
        "Départ",
        "Arrivée",
        departure,
        arrival,
        departure,
        arrival,
        False,
        trip_id="train",
        departure_track="1",
    )
    journey = Journey((leg,), departure, arrival, 0, "motis", "native")
    end = arrival + timedelta(minutes=10)
    with sessions.begin() as session:
        version = ScheduleVersion(state="active", solver_status="OPTIMAL", summary={})
        session.add(version)
        session.flush()
        session.add(
            PlanItemRow(
                kind="travel",
                anchor="to:event:x",
                start_at=departure,
                end_at=end,
                state="routed",
                origin_id="depart",
                destination_id="arrivee",
                version_id=version.id,
                journey={
                    **journey_payload(journey, operator_key="agency"),
                    "itinerary_id": "native",
                    "event_start": end.isoformat(),
                    "destination_name": "Arrivée",
                },
            )
        )

    # A late departure (a line delay): in the journey's description, never notified (11/12).
    late_start = departure + timedelta(minutes=4)
    late = replace(leg, realtime=True, departure_track="2", start=late_start)
    platform = replace(journey, legs=(late,), departure=late_start)
    assert trip_tracking.refresh_travel(sessions, lambda _: platform, NOW) == 1
    with sessions() as session:
        assert replan_request(session) is None
        (trip,) = published_trips(session)
        assert datetime.fromisoformat(trip["end"]) == end  # the plan's times are untouched
        assert trip["legs"][0]["departure_track"] == "1"
        assert trip["observed"]["legs"][0]["departure_track"] == "2"
        assert trip["observed"]["warnings"] == [
            "retard indiqué à la planification +4 min sur REGIONAL_RAIL"
        ]
        assert session.scalars(select(NotificationRow)).one().message == (
            "REGIONAL_RAIL : nouveau quai 2."
        )

    cancelled = replace(platform, legs=(replace(late, cancelled=True),))
    assert (
        trip_tracking.refresh_travel(sessions, lambda _: cancelled, NOW + timedelta(minutes=1)) == 1
    )
    with sessions() as session:
        assert replan_request(session) is not None
        # The news of one journey replace each other on the phone (user's request of 11/12).
        news = session.scalars(select(NotificationRow)).all()
        assert len(news) == 2 and len({notification_tag(n) for n in news}) == 1


def test_every_replan_records_its_causes_and_what_it_cost(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #9: each plan records what asked for it (the causes of the waiting request, a new
    one joining those it replaces) and what it cost (time before the solver, CP-SAT time,
    objective and bound), so the re-plans can be counted by cause and their quality compared."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    with sessions.begin() as s:
        request_replan(s, NOW, "operation")  # replaces the waiting request: both causes kept
        request_replan(s, NOW, "ics")  # a cause already waiting is not repeated
    replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as s:
        entries = list(s.scalars(select(AuditEntry).order_by(AuditEntry.at)))
    (plan,) = [e.details for e in entries if e.action == "replan"]
    assert plan["causes"] == ["ics", "operation"]
    assert plan["solver_status"] in ("OPTIMAL", "FEASIBLE", "OPTIMAL_BY_BOUND")
    assert plan["objective"] is not None and plan["bound"] is not None
    assert plan["bound"] <= plan["objective"]
    assert plan["prepared_seconds"] >= 0 and plan["solver_seconds"] >= 0


def test_refresh_keeps_the_access_legs_of_the_published_journey(
    sessions: sessionmaker[Session],
) -> None:
    """Issue #18: a journey through saved access points (driven to the station, then a walk to
    the campus) keeps its MOTIS itinerary id and is refreshed; MOTIS answers for the ride only,
    and the published access legs surround it again: the departure, the arrival and the margins
    are door to door. It leaves in 3 h: the departure check does not follow it yet, its
    lateness past the margin compromises it (user's decision of 19/12), refreshed every 5 min."""
    home, station = (
        Place("home", "Maison", Coordinates(50.5, 4.5)),
        Place("station", "Gare", Coordinates(50.6, 4.4)),
    )
    platform, campus = (
        Place("quai", "Quai", Coordinates(50.8, 4.3)),
        Place("campus", "Campus", Coordinates(50.85, 4.35)),
    )
    departure = NOW + timedelta(hours=3, minutes=15)
    arrival = departure + timedelta(minutes=30)
    leg = Leg("REGIONAL_RAIL", "Gare", "Quai", departure, arrival, departure, arrival, False,
              trip_id="train")  # fmt: skip
    ride = Journey((leg,), departure, arrival, 0, "motis", "native")
    published = AccessRouting.door_to_door(
        ride,
        Access(home, station, timedelta(minutes=10)),
        Access(campus, platform, timedelta(minutes=15)),
    )
    assert published.itinerary_id == "native"
    event = published.arrival + timedelta(minutes=BUFFER_MINUTES)
    with sessions.begin() as session:
        version = ScheduleVersion(state="active", solver_status="OPTIMAL", summary={})
        session.add(version)
        session.flush()
        session.add(
            PlanItemRow(
                kind="travel",
                anchor="to:event:x",
                start_at=published.departure,
                end_at=event,
                state="routed",
                origin_id="home",
                destination_id="campus",
                version_id=version.id,
                journey={
                    **journey_payload(published, operator_key="agency", complete=True),
                    "event_start": event.isoformat(),
                    "destination_name": "Campus",
                },
            )
        )

    assert trip_tracking.refresh_travel(sessions, lambda _: ride, NOW) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        observed = trip["observed"]
        assert [step["mode"] for step in observed["legs"]] == ["ACCESS", "REGIONAL_RAIL", "ACCESS"]
        assert datetime.fromisoformat(observed["departure"]) == published.departure
        assert datetime.fromisoformat(observed["arrival"]) == published.arrival
        assert trip["refresh_status"] == "checked" and replan_request(session) is None

    # 5 min late: on time without the final access, compromised with it.
    late = replace(leg, start=departure + timedelta(minutes=5), end=arrival + timedelta(minutes=5))
    delayed = replace(ride, legs=(late,), departure=late.start, arrival=late.end)
    assert (
        trip_tracking.refresh_travel(sessions, lambda _: delayed, NOW + timedelta(minutes=5)) == 1
    )
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "disrupted"
        assert replan_request(session) is not None
        assert session.scalars(select(NotificationRow)).one().message == (
            "Trajet compromis. Tempo vérifie les alternatives."
        )

    # A first ride ahead: the departure door to door is earlier by as much (the access before
    # it included), never compromised (user's decision of 19/12).
    early = replace(leg, start=departure - timedelta(minutes=1))
    ahead = replace(ride, legs=(early,), departure=early.start)
    with sessions.begin() as session:
        (row,) = session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        row.observed = None
    assert trip_tracking.refresh_travel(sessions, lambda _: ahead, NOW + timedelta(minutes=10)) == 1
    with sessions() as session:
        (trip,) = published_trips(session)
        assert trip["refresh_status"] == "checked"
        first = datetime.fromisoformat(trip["observed"]["departure"])
        assert first == published.departure - timedelta(minutes=1)


def test_failed_job_is_recorded_separately(sessions: sessionmaker[Session]) -> None:
    def broken() -> None:
        raise JobError("boom")

    assert run_job(sessions, "series", broken) is False
    assert run_job(sessions, "replan", lambda: None) is True
    with sessions() as s:
        runs = {r.name: r for r in s.scalars(select(JobRunRow))}
    assert runs["series"].last_status == "error" and "boom" in (runs["series"].last_error or "")
    assert runs["replan"].last_status == "ok"


def test_a_database_out_of_reach_when_asking_is_not_a_failed_job(
    sessions: sessionmaker[Session],
) -> None:
    """Else a daily job already done shows as failed until the next day (#75)."""

    def unreachable() -> bool:
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    assert run_job(sessions, "retention", lambda: None, due=unreachable) is False
    with sessions() as s:
        assert list(s.scalars(select(JobRunRow))) == []


def test_retention_purges_only_old_data(sessions: sessionmaker[Session]) -> None:
    from tempo.db.models import NotificationRow, ProposalRow
    from tempo.worker.jobs import retention_job

    now = datetime(2027, 6, 1, tzinfo=TZ)
    with sessions() as s:
        s.add(
            NotificationRow(
                kind="k",
                title="t",
                message="m",
                dedupe_key="old",
                created_at=now - timedelta(days=200),
                acknowledged_at=now - timedelta(days=100),
            )
        )
        s.add(
            NotificationRow(
                kind="k",
                title="t",
                message="m",
                dedupe_key="unread",
                created_at=now - timedelta(days=200),
            )
        )
        s.add(
            ProposalRow(
                kind="k",
                title="t",
                details={},
                dedupe_key="p",
                status="pending",
                created_at=now - timedelta(days=400),
            )
        )
        s.add(
            ScheduleVersion(
                state="superseded",
                solver_status="x",
                summary={},
                created_at=now - timedelta(days=40),
            )
        )
        s.add(
            ScheduleVersion(
                state="active", solver_status="x", summary={}, created_at=now - timedelta(days=40)
            )
        )
        s.commit()
    counts = retention_job(sessions, now)
    assert counts["notifications"] == 1 and counts["schedule_versions"] == 1
    assert counts["proposals"] == 0  # pending proposals are never purged
    with sessions() as s:
        assert [n.dedupe_key for n in s.scalars(select(NotificationRow))] == ["unread"]
        assert [v.state for v in s.scalars(select(ScheduleVersion))] == ["active"]


def test_retention_keeps_activities_as_history(sessions: sessionmaker[Session]) -> None:
    """Activities are history (ARCHITECTURE.md §5): never purged, however old."""
    from tempo.worker.jobs import retention_job

    now = datetime(2027, 6, 1, tzinfo=TZ)
    with sessions() as s:
        for title, end in (("old", now - timedelta(days=3650)), ("recent", now)):
            s.add(
                ActivityRow(
                    kind="personal",
                    title=title,
                    scheduling="fixed",
                    duration_minutes=60,
                    earliest_start_at=end - timedelta(hours=1),
                    latest_end_at=end,
                    status="done",
                )
            )
        s.commit()
    assert "activities" not in retention_job(sessions, now)
    with sessions() as s:
        assert sorted(a.title for a in s.scalars(select(ActivityRow))) == ["old", "recent"]


def test_retention_purges_study_sessions_ended_long_ago(sessions: sessionmaker[Session]) -> None:
    """A past study session lives as long as its plan version did (VERSION_RETENTION after its
    end); the work logged on it stays, without the session."""
    from tempo.const import VERSION_RETENTION
    from tempo.db.models import WorkLogRow
    from tempo.worker.jobs import retention_job

    now = datetime(2027, 6, 1, tzinfo=TZ)
    with sessions() as s:
        task = study_task("maths", 600)
        s.add(task)
        s.flush()
        ends = {
            "old": now - VERSION_RETENTION - timedelta(minutes=1),
            "recent": now - VERSION_RETENTION + timedelta(minutes=1),
        }
        rows = {
            name: PlanItemRow(
                kind="session",
                activity_id=task.id,
                start_at=end - timedelta(hours=1),
                end_at=end,
                state="done",
            )
            for name, end in ends.items()
        }
        s.add_all(rows.values())
        s.flush()
        s.add(WorkLogRow(activity_id=task.id, block_id=rows["old"].id, minutes=60, recorded_at=now))
        s.commit()
        recent = rows["recent"].id
    assert retention_job(sessions, now)["work_sessions"] == 1
    with sessions() as s:
        assert [r.id for r in s.scalars(select(PlanItemRow))] == [recent]
        (log,) = s.scalars(select(WorkLogRow))
        assert log.block_id is None and log.minutes == 60


def series(start: str, end: str, count: int = 3, uid: str = "serie@u") -> list[dict[str, Any]]:
    return [
        class_event(
            uid, start, end, "Physique", "Auditoire A.1", every=timedelta(weeks=1), count=count
        )
    ]


def test_moved_series_is_reported_as_changed_not_removed_and_added(
    sessions: sessionmaker[Session],
) -> None:
    sync_classes(sessions, series("20261207T100000", "20261207T120000"), NOW, TZ)
    with sessions() as s:
        ids = sorted(str(e.id) for e in class_rows(s))
    moved = sync_classes(
        sessions, series("20261207T110000", "20261207T130000"), NOW + timedelta(hours=1), TZ
    )
    assert moved == {"added": 0, "removed": 0, "changed": 3, "restored": 0}
    with sessions() as s:
        rows = class_rows(s)
    assert sorted(str(r.id) for r in rows) == ids  # same rows, history kept
    assert [r.earliest_start_at.astimezone(TZ).hour for r in rows] == [11, 11, 11]
    assert all(r.status == "active" for r in rows)


def test_single_event_turned_into_a_series_keeps_its_row(sessions: sessionmaker[Session]) -> None:
    single = class_events(("serie@u", "20261207T100000", "20261207T120000", "Auditoire A.1"))
    sync_classes(sessions, single, NOW, TZ)
    counts = sync_classes(
        sessions, series("20261207T100000", "20261207T120000"), NOW + timedelta(hours=1), TZ
    )
    assert counts == {"added": 2, "removed": 0, "changed": 1, "restored": 0}


def test_cancelled_single_occurrence_is_still_a_removal(sessions: sessionmaker[Session]) -> None:
    sync_classes(sessions, FEED, NOW, TZ)
    fewer = class_events(
        ("a@u", "20261207T100000", "20261207T120000", "Auditoire A.1"),
        ("b@u", "20261208T100000", "20261208T120000", "Auditoire A.1"),
    )
    counts = sync_classes(sessions, fewer, NOW + timedelta(hours=1), TZ)
    assert counts["removed"] == 1 and counts["changed"] == 0


def test_dst_ambiguous_time_is_stored_as_the_first_instant(sessions: sessionmaker[Session]) -> None:
    feed = class_events(("fall@u", "20261025T023000", "20261025T033000", "Auditoire A.1"))
    sync_classes(sessions, feed, datetime(2026, 10, 20, tzinfo=TZ), TZ)
    with sessions() as s:
        event = one_class(s, "fall@u")
        warnings = [n.message for n in s.scalars(select(NotificationRow))]
    assert event.earliest_start_at.astimezone(UTC) == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert any("ambiguous" in m for m in warnings)


def test_conversation_retention_purges_old_drafts_and_idempotency_keys(
    sessions: sessionmaker[Session],
) -> None:
    from tempo.const import CONVERSATION_DRAFT_KIND
    from tempo.db.models import ProposalRow
    from tempo.worker.jobs import conversation_retention_job

    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    with sessions() as s:
        for days in (1, 9):
            at = now - timedelta(days=days)
            s.add(
                ProposalRow(
                    kind=CONVERSATION_DRAFT_KIND,
                    title="Demande en attente",
                    expires_at=at,
                    dedupe_key=f"draft:{days}",
                    created_at=at - timedelta(days=1),
                )
            )
            set_setting(s, f"idem:{days}", {"at": at.isoformat(), "response": {"ok": True}})
        s.commit()
    assert conversation_retention_job(sessions, now) == 2
    with sessions() as s:
        assert list(s.scalars(select(ProposalRow.dedupe_key))) == ["draft:1"]
        assert get_setting(s, "idem:1") is not None
        assert get_setting(s, "idem:9") is None


def test_retention_runs_once_per_local_day(sessions: sessionmaker[Session]) -> None:
    from tempo.worker.jobs import retention_due

    early = datetime(2026, 12, 8, 3, 0, tzinfo=TZ)
    assert not retention_due(sessions, early, TZ)
    assert retention_due(sessions, early.replace(hour=4, minute=7), TZ)
    assert retention_due(sessions, early.replace(hour=9), TZ)
    jobs.retention_job(sessions, early.replace(hour=9))
    assert not retention_due(sessions, early.replace(hour=9), TZ)
    assert retention_due(sessions, early + timedelta(days=1, hours=2), TZ)


def test_retention_failure_rolls_back_and_retries_only_the_failed_purge(
    sessions: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with sessions.begin() as session:
        session.add(ScheduleVersion(state="rejected", solver_status="UNKNOWN", summary={}))
        session.flush()
        row = session.scalars(select(ScheduleVersion)).one()
        row.created_at = NOW - timedelta(days=365)

    deleted = jobs._deleted

    def fail_after_version_delete(session: Session, statement: object) -> int:
        count = deleted(session, statement)
        if count:
            raise JobError("purge interrupted after deletion")
        return count

    monkeypatch.setattr(jobs, "_deleted", fail_after_version_delete)
    assert not run_job(sessions, "retention", lambda: jobs.retention_job(sessions, NOW))
    assert run_job(
        sessions, "conversation_retention", lambda: jobs.conversation_retention_job(sessions, NOW)
    )
    with sessions() as session:
        assert session.scalars(select(ScheduleVersion)).one() is not None
        run = session.get(JobRunRow, "retention")
        assert run is not None and run.last_status == "error"
        assert get_setting(session, "retention_success_at") is None
        assert get_setting(session, "conversation_retention_success_at") == NOW.isoformat()

    later = NOW + timedelta(minutes=1)
    assert jobs.retention_due(sessions, later, TZ)
    assert not jobs.retention_due(sessions, later, TZ, "conversation_retention")
    monkeypatch.setattr(jobs, "_deleted", deleted)
    assert jobs.retention_job(sessions, later)["schedule_versions"] == 1
    assert not jobs.retention_due(sessions, later, TZ)


def test_run_job_survives_failure_to_record_status(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object) -> None:
        raise JobError("database unavailable")

    monkeypatch.setattr(jobs, "record_run", fail)
    assert not run_job(sessionmaker(), "retention", fail)


def test_skipped_ics_items_are_notified(sessions: sessionmaker[Session]) -> None:
    # An all-day event is kept by the calendars of Home Assistant (shown, never skipped): the
    # skipped item is a marker of no duration, which they report the same way.
    marker = class_event("allday@u", "20261209T000000", "20261209T000000", "Session d'examens")
    feed = [marker]
    sync_classes(sessions, feed, NOW, TZ)
    with sessions() as s:
        warnings = [
            n.message for n in s.scalars(select(NotificationRow)) if n.kind == "ics_warning"
        ]
    assert any("allday@u" in w for w in warnings)


def test_relative_reminder_ends_after_its_target(sessions: sessionmaker[Session]) -> None:
    from tempo.db.models import ReminderRow
    from tempo.worker.jobs import reminders_job

    configure(sessions)
    with sessions() as s:
        ctx = OpContext(session=s, now=NOW, tz=TZ, actor="test")
        event = run_operation(
            ctx,
            "create_event",
            {
                "title": "Médecin",
                "scheduling": "fixed",
                "start": "2026-12-08T09:00",
                "duration_minutes": 30,
                "travel_to": False,
                "travel_back": False,
            },
        )["result"]["activity"]
        run_operation(
            ctx,
            "create_reminder",
            {
                "message": "Carte vitale",
                "target_id": f"activity:{event['id']}",
                "offset_minutes": 30,
            },
        )
        s.commit()
    assert reminders_job(sessions, datetime(2026, 12, 8, 8, 31, tzinfo=TZ), TZ) == 1
    reminders_job(sessions, datetime(2026, 12, 8, 16, 0, tzinfo=TZ), TZ)
    with sessions() as s:
        assert s.scalars(select(ReminderRow)).one().status == "done"


def _phone_at(sessions: sessionmaker[Session], now: datetime, lat: float, lon: float) -> None:
    with sessions() as s:
        s.merge(
            PhonePositionRow(
                entity_id="device_tracker.phone",
                latitude=lat,
                longitude=lon,
                accuracy_m=15,
                observed_at=now - timedelta(minutes=1),
                received_at=now,
            )
        )
        s.commit()


def _questions(sessions: sessionmaker[Session]) -> list[NotificationRow]:
    with sessions() as s:
        return list(s.scalars(select(NotificationRow).where(NotificationRow.kind == "attendance")))


def test_still_at_home_after_the_departure_for_a_class_asks_whether_the_user_goes(
    sessions: sessionmaker[Session],
) -> None:
    """User's request of 11/12: the departure for a class is past and the phone is still where
    the journey leaves from: Tempo asks once whether the user goes (answered on the phone)."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    on_time = datetime(2026, 12, 7, 9, 21, tzinfo=TZ)
    _phone_at(sessions, on_time, 50.668, 4.612)
    assert departure_job(sessions, FakeRouting(), on_time, TZ) == "at_risk"
    assert not _questions(sessions)  # still in time: no question
    late = datetime(2026, 12, 7, 9, 45, tzinfo=TZ)
    _phone_at(sessions, late, 50.668, 4.612)
    assert departure_job(sessions, FakeRouting(), late, TZ) in ("late", "impossible")
    departure_job(sessions, FakeRouting(), late + timedelta(minutes=2), TZ)
    (question,) = _questions(sessions)
    assert question.title == "Analyse à 10h00"
    assert question.message == "Tu n'es pas parti. Tu vas au cours ?"
    with sessions() as s:
        lesson = s.scalar(select(ActivityRow).where(ActivityRow.kind == "class"))
        assert lesson is not None
        assert question.dedupe_key == f"attendance:{lesson.id}"


def test_a_trip_says_nothing_more_once_left_then_over(sessions: sessionmaker[Session]) -> None:
    """Issues #59 and #61: « Tu n'es pas parti » is closed once the phone has left the origin,
    and the notification of a trip is closed once that trip is no longer followed."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    late = datetime(2026, 12, 7, 9, 45, tzinfo=TZ)
    _phone_at(sessions, late, 50.668, 4.612)
    departure_job(sessions, FakeRouting(), late, TZ)

    def live() -> NotificationRow:
        with sessions() as s:
            return s.scalars(
                select(NotificationRow).where(NotificationRow.dedupe_key.startswith("departure:"))
            ).one()

    (question,) = _questions(sessions)
    assert question.resolved_at is None and "Tu n'es pas parti" in live().message
    on_the_way = late + timedelta(minutes=3)
    _phone_at(sessions, on_the_way, 50.676, 4.612)  # about 900 m from the origin
    departure_job(sessions, FakeRouting(), on_the_way, TZ)
    (question,) = _questions(sessions)
    assert question.resolved_at is not None
    assert live().resolved_at is None and "Tu n'es pas parti" not in live().message
    departure_job(sessions, FakeRouting(), datetime(2026, 12, 7, 10, 5, tzinfo=TZ), TZ)
    assert live().resolved_at is not None


def test_a_journey_found_again_for_a_trip_planned_without_one_asks_for_a_new_plan(
    sessions: sessionmaker[Session],
) -> None:
    """Essai du 24/12 (real time on the bench): the plan has no journey to the class (its line
    was cancelled when it was computed); the departure check finds one from the phone: a new
    plan is asked for, once, or the published plan keeps saying « aucun trajet possible »."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, Timetable([]), NOW, TZ)  # no train at all: no journey planned
    before = datetime(2026, 12, 7, 9, 5, tzinfo=TZ)
    _phone_at(sessions, before, 50.668, 4.612)
    with sessions() as s:
        assert replan_request(s) is None
    departure_job(sessions, FakeRouting(), before, TZ)
    with sessions() as s:
        asked = replan_request(s)
        assert asked is not None
    with sessions.begin() as s:
        acknowledge_replan(s, asked)  # as a plan published meanwhile does
    departure_job(sessions, FakeRouting(), before + timedelta(minutes=1), TZ)
    with sessions() as s:
        assert replan_request(s) is None  # said once for this state of the trip


def test_late_before_the_planned_departure_asks_nothing(sessions: sessionmaker[Session]) -> None:
    """Essai du 24/12 (real time on the bench): the line is cancelled, so the class will be
    reached late, but the planned departure (09:20) has not come yet: « tu n'es pas parti »
    would be false, nothing is asked."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    early = datetime(2026, 12, 7, 9, 10, tzinfo=TZ)
    _phone_at(sessions, early, 50.668, 4.612)
    slow = FakeRouting({frozenset({"home", "campus"}): 70})  # nothing gets there in time now
    assert departure_job(sessions, slow, early, TZ) in ("late", "impossible")
    assert not _questions(sessions)


def test_late_away_from_the_origin_asks_nothing(sessions: sessionmaker[Session]) -> None:
    """Late but already gone from the journey's origin: on the way, nothing is asked."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    late = datetime(2026, 12, 7, 9, 45, tzinfo=TZ)
    _phone_at(sessions, late, 50.70, 4.50)
    departure_job(sessions, FakeRouting(), late, TZ)
    assert not _questions(sessions)


@pytest.mark.parametrize(
    ("where", "attendance", "asked"),
    [
        ((50.70, 4.40), None, True),  # about 12 km from the campus
        ((50.86, 4.36), None, False),  # about 1.3 km: still around
        ((50.70, 4.40), "absent", False),  # already said not to go
    ],
)
def test_leaving_the_place_of_a_class_still_to_come_asks_whether_the_user_goes(
    sessions: sessionmaker[Session],
    where: tuple[float, float],
    attendance: str | None,
    asked: bool,
) -> None:
    """User's request of 11/12: the phone was at the campus and goes away from it while a class
    of the day is still to come: Tempo asks once whether the user still goes."""
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    if attendance:
        with sessions() as s:
            lesson = s.scalar(
                select(ActivityRow)
                .where(ActivityRow.kind == "class")
                .order_by(ActivityRow.earliest_start_at)
            )
            assert lesson is not None
            ctx = OpContext(session=s, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
            done = run_operation(
                ctx,
                "set_class_attendance",
                {"activity_id": str(lesson.id), "attendance": attendance},
            )
            assert done["ok"], done
            s.commit()
    with sessions() as s:
        set_setting(s, "phone_place", {"id": "campus", "at": NOW.isoformat()})
        s.commit()
    now = datetime(2026, 12, 7, 8, 0, tzinfo=TZ)  # the 10:00 class still to come
    _phone_at(sessions, now, *where)
    departure_job(sessions, FakeRouting(), now, TZ)
    departure_job(sessions, FakeRouting(), now + timedelta(minutes=2), TZ)
    questions = _questions(sessions)
    assert len(questions) == int(asked)
    if asked:
        assert questions[0].title == "Analyse à 10h00"
        assert questions[0].message == "Tu as quitté Campus. Tu vas encore au cours ?"


def test_the_attendance_question_names_its_class(sessions: sessionmaker[Session]) -> None:
    """#36: « tu vas au cours ? » names the class it is about and is due at its start (the
    order in which Lia reviews the questions, user's decision); its key and text unchanged."""
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as s:
        set_setting(s, "phone_place", {"id": "campus", "at": NOW.isoformat()})
        s.commit()
    now = datetime(2026, 12, 7, 8, 0, tzinfo=TZ)  # the 10:00 class still to come
    _phone_at(sessions, now, 50.70, 4.40)
    departure_job(sessions, FakeRouting(), now, TZ)
    (question,) = _questions(sessions)
    with sessions() as s:
        lesson = s.scalar(
            select(ActivityRow)
            .where(ActivityRow.kind == "class")
            .order_by(ActivityRow.earliest_start_at)
        )
        assert lesson is not None
    assert (question.dedupe_key, question.title) == (f"attendance:{lesson.id}", "Analyse à 10h00")
    assert question.subject == {"type": "attendance", "activity": str(lesson.id)}
    assert question.due_at == lesson.earliest_start_at == datetime(2026, 12, 7, 10, tzinfo=TZ)


def test_leaving_after_the_last_class_of_the_day_asks_nothing(
    sessions: sessionmaker[Session],
) -> None:
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as s:
        set_setting(s, "phone_place", {"id": "campus", "at": NOW.isoformat()})
        s.commit()
    now = datetime(2026, 12, 7, 12, 30, tzinfo=TZ)  # the day's class is over
    _phone_at(sessions, now, 50.70, 4.40)
    departure_job(sessions, FakeRouting(), now, TZ)
    assert not _questions(sessions)


def test_still_at_home_for_a_class_joined_later_asks_too(sessions: sessionmaker[Session]) -> None:
    """A class the user said they join at 11:00: the question follows that start."""
    configure(sessions)
    exact_class_times(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    with sessions() as s:
        lesson = s.scalar(
            select(ActivityRow)
            .where(ActivityRow.kind == "class")
            .order_by(ActivityRow.earliest_start_at)
        )
        assert lesson is not None
        ctx = OpContext(session=s, now=NOW, tz=TZ, actor="test", routing=FakeRouting())
        done = run_operation(
            ctx,
            "set_class_attendance",
            {
                "activity_id": str(lesson.id),
                "attendance": "partial",
                "arrive_at": "2026-12-07T11:00:00+01:00",
            },
        )
        assert done["ok"], done
        s.commit()
    replan_job(sessions, FakeRouting(), NOW, TZ)
    late = datetime(2026, 12, 7, 10, 45, tzinfo=TZ)
    _phone_at(sessions, late, 50.668, 4.612)
    departure_job(sessions, FakeRouting(), late, TZ)
    assert [q.message for q in _questions(sessions)] == ["Tu n'es pas parti. Tu vas au cours ?"]


def test_a_place_reached_another_day_asks_nothing(sessions: sessionmaker[Session]) -> None:
    """The campus reached the day before (the phone never reached a known place since): the
    user has not left it today."""
    configure(sessions)
    sync_classes(sessions, FEED, NOW, TZ)
    replan_job(sessions, FakeRouting(), NOW, TZ)
    with sessions() as s:
        set_setting(s, "phone_place", {"id": "campus", "at": (NOW - timedelta(days=1)).isoformat()})
        s.commit()
    now = datetime(2026, 12, 7, 8, 0, tzinfo=TZ)
    _phone_at(sessions, now, 50.70, 4.40)
    departure_job(sessions, FakeRouting(), now, TZ)
    assert not _questions(sessions)
