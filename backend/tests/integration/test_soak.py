"""B15 endurance: the REAL worker ``tick`` driven over 7 simulated days on a real PostgreSQL.

Every 10 simulated minutes: phone position pushed, due jobs run (iCal every 30 min, series,
re-plan when requested / nightly / stale, reminders, departure check, daily retention). Events
during the week: the university feed moves a class, routing is down for 4 hours, the user
reports work every evening through the operation catalogue. No LLM, no Home Assistant.

Checks: every job ends healthy, reminders fire exactly once per due instant, one active plan
re-planned at least nightly, the moved class is honoured, no plan overlaps a class, bounded
growth and bounded tick time.
"""

import time as clock
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

import tempo.worker.__main__ as worker
from tempo.assistant.catalog import OpContext, run_operation
from tempo.const import WORKER_SOLVER_SECONDS
from tempo.db.models import (
    ActivityRow,
    JobRunRow,
    NotificationRow,
    PhonePositionRow,
    PlaceAliasRow,
    PlaceRow,
    PlanItemRow,
    ScheduleVersion,
)
from tempo.db.store import active_version, set_setting
from tempo.transport.routing import PlanPage, PlanRequest, RoutingUnavailableError
from tests.integration.conftest import (
    class_event,
    class_rows,
    one_class,
    reset,
    residences,
    study_hours,
    sync_classes,
)
from tests.integration.test_planning_service import TZ
from tests.test_engine import FakeRouting

pytestmark = pytest.mark.integration
START = datetime(2026, 12, 7, 6, tzinfo=TZ)
DAYS = 7
STEP = timedelta(minutes=10)


def feed(moved: bool) -> list[dict[str, Any]]:
    """The calendar of courses as Home Assistant reads it (Friday's class moved or not)."""
    events = []
    for offset in range(DAYS + 2):
        day = (START + timedelta(days=offset)).strftime("%Y%m%d")
        start, end = ("140000", "160000") if moved and offset == 4 else ("100000", "120000")
        events.append(class_event(f"class-{offset}@u", f"{day}T{start}", f"{day}T{end}"))
    return events


class Clock:
    now = START


class FlakyRouting(FakeRouting):
    """Routing outage on day 3 between 08:00 and 12:00 (simulated clock)."""

    failures = 0

    def plan(self, request: PlanRequest) -> PlanPage:
        local = Clock.now.astimezone(TZ)
        if local.date() == date(2026, 12, 9) and 8 <= local.hour < 12:
            self.failures += 1
            raise RoutingUnavailableError("simulated MOTIS outage")
        return super().plan(request)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def op(session: Session, name: str, **arguments: Any) -> dict[str, Any]:
    ctx = OpContext(session=session, now=Clock.now, tz=TZ, actor="soak", routing=None)
    outcome = run_operation(ctx, name, arguments)
    assert outcome["ok"], outcome
    result: dict[str, Any] = outcome["result"]
    return result


def setup(sessions: sessionmaker[Session]) -> str:
    with sessions() as s:
        s.add_all(
            [
                PlaceRow(id="home", name="Kot", latitude=50.668, longitude=4.612),
                PlaceRow(id="campus", name="Campus", latitude=50.85, longitude=4.35),
                PlaceRow(id="club", name="Club", latitude=50.70, longitude=4.60),
            ]
        )
        s.flush()
        s.add(PlaceAliasRow(alias="auditoire a", place_id="campus"))
        study_hours(s)
        residences(s, "home")
        set_setting(s, "tracker_entity_id", "device_tracker.phone")
        set_setting(s, "horizon_days", 7)
        task = op(
            s,
            "create_event",
            kind="study",
            title="maths",
            duration_minutes=900,
            splittable=True,
            deadline="2026-12-12",
        )["activity"]
        op(
            s,
            "create_event",
            kind="training",
            title="Fractionné",
            scheduling="flexible",
            duration_minutes=60,
            window_start="2026-12-08T00:00",
            window_end="2026-12-10T23:00",
            place_id="club",
        )
        race = op(
            s,
            "create_event",
            kind="race",
            title="10 km",
            scheduling="fixed",
            start="2026-12-12T10:00",
            duration_minutes=60,
            place_id="club",
        )["activity"]
        op(s, "create_reminder", message="Vitamines", at="2026-12-07T08:00", rrule="FREQ=DAILY")
        op(
            s,
            "create_reminder",
            message="Dossard",
            target_id=f"activity:{race['id']}",
            offset_minutes=90,
        )
        s.commit()
        return str(task["id"])


def push_position(sessions: sessionmaker[Session]) -> None:
    with sessions() as s:
        row = s.get(PhonePositionRow, "device_tracker.phone") or PhonePositionRow(
            entity_id="device_tracker.phone"
        )
        row.latitude, row.longitude, row.accuracy_m = 50.668, 4.612, 12.0
        row.observed_at = row.received_at = Clock.now
        s.add(row)
        s.commit()


def test_worker_week_of_autonomous_operation(
    sessions: sessionmaker[Session],
) -> None:
    task_id = setup(sessions)
    routing = FlakyRouting()
    durations: list[float] = []
    last_read = datetime.min.replace(tzinfo=UTC)
    while Clock.now < START + timedelta(days=DAYS):
        local = Clock.now.astimezone(TZ)
        push_position(sessions)
        due = Clock.now - last_read >= timedelta(minutes=30)
        if due:  # Home Assistant reads its calendars; the university moves Friday's class
            sync_classes(sessions, feed(local.date() >= date(2026, 12, 9)), Clock.now, TZ)
        began = clock.perf_counter()
        worker.tick(sessions, routing, TZ, Clock.now, due, True)
        durations.append(clock.perf_counter() - began)
        last_read = Clock.now if due else last_read
        if local.hour == 20 and local.minute == 0:
            with sessions() as s:
                op(
                    s,
                    "log_work",
                    activity_id=task_id,
                    minutes=60,
                    idempotency_key=f"{local:%F}",
                )
                s.commit()
        Clock.now += STEP

    with sessions() as s:
        jobs = {j.name: j for j in s.scalars(select(JobRunRow))}
        assert {"series", "replan", "reminders", "departure_check", "retention"} <= set(jobs)
        unhealthy = {n: j.last_error for n, j in jobs.items() if j.last_status != "ok"}
        assert unhealthy == {}

        reminders = [n.message for n in s.scalars(select(NotificationRow)) if n.kind == "reminder"]
        assert sum("Vitamines" in m for m in reminders) == DAYS  # once per day, never twice
        assert sum("Dossard" in m for m in reminders) == 1

        version = active_version(s)
        assert version is not None
        planned_at = datetime.fromisoformat(version.summary["planned_at"])
        assert Clock.now - planned_at <= timedelta(hours=24)  # re-planned at least nightly
        assert (
            s.scalar(
                select(func.count())
                .select_from(ScheduleVersion)
                .where(ScheduleVersion.state == "active")
            )
            == 1
        )

        moved = one_class(s, "class-4@u")
        assert moved.earliest_start_at.astimezone(TZ).hour == 14
        classes = [
            (e.earliest_start_at, e.latest_end_at or e.earliest_start_at) for e in class_rows(s)
        ]
        for block in s.scalars(
            select(PlanItemRow)
            .where(PlanItemRow.kind == "session")
            .where(PlanItemRow.version_id == version.id)
        ):
            assert all(block.end_at <= a or block.start_at >= b for a, b in classes)

        training = s.scalars(select(ActivityRow).where(ActivityRow.kind == "training")).one()
        ended = training.latest_end_at is not None and training.latest_end_at < Clock.now
        assert training.start_at is not None or ended

        assert (s.scalar(select(func.count()).select_from(NotificationRow)) or 0) < 150
        assert (s.scalar(select(func.count()).select_from(ScheduleVersion)) or 0) < 120

    assert routing.failures > 0  # the outage was really crossed, then recovered from
    durations.sort()
    p95 = durations[int(len(durations) * 0.95)]
    print(f"\nsoak: {len(durations)} ticks, p95 {p95:.2f}s, max {durations[-1]:.2f}s")
    # The planner has one solver budget per tick (one resolution); the margin covers the rest
    # of the tick.
    assert durations[-1] < 2 * WORKER_SOLVER_SECONDS
