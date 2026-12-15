"""Real days replayed minute by minute (issue #3): the worker's rounds, the phone's positions,
the live delays of the buses and what the phone receives, on a REAL PostgreSQL.

A scenario is a timeline of ``Phone`` positions and ``Delay`` changes, played by ``replay``
with the jobs of ``worker.__main__.tick`` (re-plan and reminders every round of
``TICK_SECONDS``, departure check every ``DEPARTURE_INTERVAL_MINUTES``) and Home Assistant
taking the notifications to deliver after each round. As in production (issue #18), the
published journeys have no MOTIS itinerary id: nothing is refreshed. Geometry and times are
synthetic: the distances, walks and delays of the real day, never its places or timetable.
"""

import math
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.assistant.catalog import OpContext, run_operation
from tempo.const import DEPARTURE_INTERVAL_MINUTES, TICK_SECONDS
from tempo.db.models import PhonePositionRow, PlanItemRow
from tempo.db.store import get_setting, replan_state, set_setting
from tempo.transport.motis import Vehicle
from tempo.transport.places import Coordinates
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest
from tempo.worker.jobs import departure_job, ics_sync, reminders_job, replan_job
from tests.integration.conftest import reset
from tests.integration.test_worker import configure, ics

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
DAY = date(2026, 12, 7)

WALK_M_PER_MINUTE = 67.0
"""About MOTIS's walking pace; its walks last whole minutes."""


def at(hour: int, minute: int, second: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute, second), TZ)


def moved(point: Coordinates, north_m: float, east_m: float = 0.0) -> Coordinates:
    """``point`` moved by so many metres north and east."""
    return Coordinates(
        point.lat + north_m / 111_320,
        point.lon + east_m / (111_320 * math.cos(math.radians(point.lat))),
    )


def walk(a: Coordinates, b: Coordinates) -> timedelta:
    return timedelta(minutes=math.ceil(a.distance_m(b) / WALK_M_PER_MINUTE))


@dataclass(frozen=True, slots=True)
class Run:
    """One bus of the line, from one end to the other."""

    trip_id: str
    board: Coordinates
    alight: Coordinates
    departure: datetime
    """Timetable departure from ``board``."""


@dataclass
class BusLine:
    """MOTIS for one bus line between two stops: timetable departures from both ends, a live
    delay shared by every bus (``Delay``), walks to and from the stops at ``WALK_M_PER_MINUTE``.
    It plans (``plan``) and tells the vehicles near a point (``vehicles``) as ``MotisClient``
    does, in whole minutes."""

    ends: tuple[Coordinates, Coordinates]
    departures: Sequence[time]
    ride: timedelta
    delay: timedelta = timedelta(0)

    def runs(self) -> Iterator[Run]:
        for board, alight in (self.ends, self.ends[::-1]):
            for start in self.departures:
                yield Run(
                    f"bus-{start:%H%M}-{'out' if board == self.ends[0] else 'back'}",
                    board,
                    alight,
                    datetime.combine(DAY, start, TZ),
                )

    def journey(self, origin: Coordinates, destination: Coordinates, run: Run) -> Journey:
        to_stop, from_stop = walk(origin, run.board), walk(run.alight, destination)
        planned_end = run.departure + self.ride
        start, end = run.departure + self.delay, planned_end + self.delay
        legs = (
            Leg("WALK", "here", "stop", start - to_stop, start, start - to_stop, start, False),
            Leg("BUS", "stop", "stop", start, end, run.departure, planned_end, True, line="7",
                trip_id=run.trip_id, origin_point=run.board),
            Leg("WALK", "stop", "there", end, end + from_stop, end, end + from_stop, False),
        )  # fmt: skip
        return Journey(legs, legs[0].start, legs[-1].end, 0, "fake")

    def plan(self, request: PlanRequest) -> PlanPage:
        origin, destination = request.origin, request.destination
        when = request.time.astimezone(UTC)
        board = min(self.ends, key=origin.distance_m)
        if board == min(self.ends, key=destination.distance_m):  # on foot all the way
            span = walk(origin, destination)
            start = when - span if request.arrive_by else when
            leg = Leg("WALK", "here", "there", start, start + span, start, start + span, False)
            return PlanPage((Journey((leg,), leg.start, leg.end, 0, "fake"),))
        found = [
            self.journey(origin, destination, run) for run in self.runs() if run.board == board
        ]
        if request.arrive_by:
            found = sorted((j for j in found if j.arrival <= when), key=lambda j: j.arrival)[::-1]
            inside = [
                j for j in found if request.window is None or when - j.arrival <= request.window
            ]
        else:
            found = sorted((j for j in found if j.departure >= when), key=lambda j: j.departure)
            inside = [
                j for j in found if request.window is None or j.departure - when <= request.window
            ]
        return PlanPage(tuple(found[: max(len(inside), request.first or 0)]))

    def position(self, run: Run, moment: datetime) -> Coordinates:
        """Where the bus of ``run`` is at ``moment`` (straight between its stops)."""
        start = run.departure + self.delay
        share = min(max((moment - start) / self.ride, 0.0), 1.0)
        a, b = run.board, run.alight
        return Coordinates(a.lat + share * (b.lat - a.lat), a.lon + share * (b.lon - a.lon))

    def vehicles(
        self, near: Coordinates, moment: datetime, radius_m: float, slack: timedelta
    ) -> tuple[Vehicle, ...]:
        found = []
        for run in self.runs():
            start = run.departure + self.delay
            if not (start < moment + slack and moment - slack < start + self.ride):
                continue
            path = (self.position(run, moment - slack), self.position(run, moment + slack))
            if near.distance_to_path_m(path) <= radius_m:
                found.append(Vehicle(run.trip_id, "BUS", "7", path, run.alight, start + self.ride))
        return tuple(found)

    def run_of(self, trip_id: str) -> Run:
        return next(run for run in self.runs() if run.trip_id == trip_id)


@dataclass(frozen=True, slots=True)
class Phone:
    """A position the phone reports, taken at ``at``."""

    at: datetime
    where: Coordinates


@dataclass(frozen=True, slots=True)
class Delay:
    """From ``at``, every bus runs this late (GTFS-RT through MOTIS)."""

    at: datetime
    minutes: int


@dataclass
class Day:
    """What a replayed day produced."""

    received: list[tuple[datetime, str, str]] = field(default_factory=list)
    """The notifications Home Assistant delivered to the phone: (when, kind, message)."""
    statuses: list[tuple[datetime, str | None]] = field(default_factory=list)
    """What each departure check concluded."""
    replans: list[datetime] = field(default_factory=list)
    """When a new plan was requested."""

    def said(self) -> list[str]:
        return [m for _, _, m in self.received]

    def kinds(self) -> list[str]:
        return [k for _, k, _ in self.received]

    @property
    def timeline(self) -> str:
        """The day as a timeline, for the assertion messages."""
        lines = [(w, f"check: {s}") for w, s in self.statuses if s is not None]
        lines += [(w, f"{k}: {m}") for w, k, m in self.received]
        lines += [(w, "re-plan requested") for w in self.replans]
        return "\n" + "\n".join(f"{w.astimezone(TZ):%H:%M:%S} {t}" for w, t in sorted(lines))


def replay(
    sessions: sessionmaker[Session],
    line: BusLine,
    start: datetime,
    end: datetime,
    events: Sequence[Phone | Delay],
) -> Day:
    """The worker from ``start`` to ``end``: a round every ``TICK_SECONDS`` as
    ``worker.__main__.tick`` (re-plan when due, reminders, departure check every
    ``DEPARTURE_INTERVAL_MINUTES`` from ``start``), the ``events`` applied as their time comes,
    then Home Assistant delivering what is to be delivered."""
    day, pending = Day(), sorted(events, key=lambda e: e.at)
    now = next_check = start
    requested = None
    while now <= end:
        while pending and pending[0].at <= now:
            event = pending.pop(0)
            if isinstance(event, Delay):
                line.delay = timedelta(minutes=event.minutes)
                continue
            with sessions() as s:
                s.merge(
                    PhonePositionRow(
                        entity_id="device_tracker.phone",
                        latitude=event.where.lat,
                        longitude=event.where.lon,
                        accuracy_m=15,
                        observed_at=event.at,
                        received_at=event.at,
                    )
                )
                s.commit()
        replan_job(sessions, line, now, TZ)
        reminders_job(sessions, now, TZ)
        if now >= next_check:
            day.statuses.append((now, departure_job(sessions, line, now, TZ, line.vehicles)))
            next_check += timedelta(minutes=DEPARTURE_INTERVAL_MINUTES)
        with sessions() as s:
            asked = replan_state(s).requested_at
            if asked is not None and asked != requested:
                day.replans.append(asked)
            requested = asked
            ctx = OpContext(s, now, TZ, "home_assistant")
            listed = run_operation(ctx, "list_notifications", {})["result"]["notifications"]
            for note in listed:
                day.received.append((now, note["kind"], note["message"]))
                assert run_operation(ctx, "acknowledge_notification", {"id": note["id"]})["ok"]
            s.commit()
        now += timedelta(seconds=TICK_SECONDS)
    return day


# The geometry of the morning of 15/12 (issue #4), synthetic: the stop 400 m (6 min) from home,
# the bus 32 min to a stop 10 min on foot from the campus, the next bus 1 h 29 later.
HOME = Coordinates(50.668, 4.612)  # ``configure``: the place « home »
CAMPUS = Coordinates(50.85, 4.35)  # ``configure``: the place « campus »
STOP = moved(HOME, 400)
CAMPUS_STOP = moved(CAMPUS, -650)
LINE_TIMES = [time(h, m) for h, m in ((6, 16), (7, 46), (9, 15), (10, 45), (12, 15), (13, 45),
              (15, 15), (16, 45), (18, 15))]  # fmt: skip
CLASS = ("class@u", "20261207T090000", "20261207T110000", "Auditoire A.1")
PLANNED_BUS = "bus-0746-out"


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


@pytest.fixture
def line(sessions: sessionmaker[Session]) -> BusLine:
    """The day planned at 06:00 with the class at 09:00: leave home at 7h40 for the bus of
    7h46 (the next one, 9h15, arrives 57 min late); no margin before a class, as in production
    (``buffer_minutes`` 0)."""
    configure(sessions)
    with sessions() as s:
        set_setting(s, "buffer_minutes", 0)
        s.commit()
    ics_sync(sessions, ics(CLASS), at(6, 0), TZ)
    bus = BusLine((STOP, CAMPUS_STOP), LINE_TIMES, timedelta(minutes=32))
    replan_job(sessions, bus, at(6, 0), TZ)
    with sessions() as s:
        outbound = s.scalars(
            select(PlanItemRow).where(PlanItemRow.kind == "travel").order_by(PlanItemRow.start_at)
        ).first()
        assert outbound is not None and outbound.trip["departure"] == at(7, 40).isoformat()
    return bus


def on_board(line: BusLine, moment: datetime, late: int) -> Phone:
    """The phone in the planned bus at ``moment``, the bus ``late`` minutes late."""
    bus = replace(line, delay=timedelta(minutes=late))
    return Phone(moment, bus.position(bus.run_of(PLANNED_BUS), moment))


def test_the_bus_caught_a_few_minutes_after_the_planned_departure(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """The morning of 15/12 (issue #4): the user leaves home 3 min after the planned departure
    and takes the planned bus, 2 or 3 min late. Before it leaves the stop, Tempo never says
    « Retard », never asks « Tu vas au cours ? » and plans nothing again; once on board it
    says so."""
    day = replay(
        sessions,
        line,
        at(6, 30, 7),
        at(8, 0),
        [
            Phone(at(7, 39, 56), HOME),
            Phone(at(7, 43, 18), moved(STOP, -266)),
            Delay(at(7, 43, 30), 3),
            Phone(at(7, 44, 40), moved(STOP, -129)),
            Delay(at(7, 45, 30), 2),
            on_board(line, at(7, 49, 57), late=2),
            on_board(line, at(7, 55), late=2),
        ],
    )
    assert not [m for m in day.said() if m.startswith("Retard")], day.timeline
    assert "attendance" not in day.kinds(), day.timeline
    assert not day.replans, day.timeline
    assert day.said()[-3:] == [
        "Pars maintenant · Bus 7 de 7h46",  # 07:40, still home: the bus is still to come
        "Pars à 7h45 · Bus 7 de 7h49",  # 07:44, on the way: 4 min to walk, the bus late
        "Dans le Bus 7",
    ], day.timeline


def test_the_bus_really_missed(sessions: sessionmaker[Session], line: BusLine) -> None:
    """The phone stays home: once the planned bus has left the stop, the delay and the next
    bus that gets there are said, and Tempo asks whether the user goes; never before."""
    leaves = at(7, 46)
    day = replay(
        sessions,
        line,
        at(7, 30, 7),
        at(7, 52),
        [
            Phone(at(7, 30), HOME),
            Phone(at(7, 36), HOME),
            Phone(at(7, 40), HOME),
            Phone(at(7, 47), HOME),
        ],
    )
    late = [(when, m) for when, _, m in day.received if m.startswith("Retard")]
    assert late and all(when >= leaves for when, _ in late), day.timeline
    assert late[-1][1] == "Retard de 57 min : pars à 9h09 · Bus 7 de 9h15, arrivée 9h57"
    asked = [when for when, kind, _ in day.received if kind == "attendance"]
    assert asked and all(when >= leaves for when in asked), day.timeline
    with sessions() as s:
        assert get_setting(s, "departure_check")["status"] == "late"


def test_replay_keeps_its_geometry() -> None:
    """The walks of the real morning: 6 min from home, 4 min from 266 m, 2 min from 129 m."""
    assert [walk(p, STOP) for p in (HOME, moved(STOP, -266), moved(STOP, -129))] == [
        timedelta(minutes=m) for m in (6, 4, 2)
    ]


def test_the_planned_bus_itself_too_late(sessions: sessionmaker[Session], line: BusLine) -> None:
    """The planned bus runs 60 min late: it no longer gets there in time, the delay is said at
    once with the bus that gets there first, as before issue #4; but « Tu vas au cours ? » and
    a new plan wait until that bus has left without the user (user's decision of 15/12, issue
    #5)."""
    leaves = at(8, 46)
    home = [Phone(at(7, 30) + timedelta(minutes=m), HOME) for m in range(0, 81, 8)]
    day = replay(sessions, line, at(7, 30, 7), at(8, 52), [Delay(at(7, 0), 60), *home])
    assert day.said()[0] == "Retard de 28 min : pars à 8h40 · Bus 7 de 8h46, arrivée 9h28", (
        day.timeline
    )
    asked = [when for when, kind, _ in day.received if kind == "attendance"]
    assert asked and all(when > leaves for when in asked), day.timeline
    assert all(when > leaves for when in day.replans), day.timeline
