"""Real days replayed minute by minute (issue #3): the worker's rounds, the phone's positions,
the live delays of the buses and what the phone receives, on a REAL PostgreSQL.

A scenario is a timeline of ``Phone`` positions and ``Delay`` changes, played by ``replay``
with the jobs of ``worker.__main__.tick`` (re-plan and reminders every round of
``TICK_SECONDS``, departure check every ``DEPARTURE_INTERVAL_MINUTES``) and Home Assistant
taking the notifications to deliver after each round. By default, as in production before
issue #18, the published journeys have no MOTIS itinerary id: nothing is refreshed; a line
given ``itineraries`` names its journeys as MOTIS does and each round refreshes them first, as
the worker does (``refresh_travel``). Geometry and times are synthetic, never the places or
timetable of a real day.
"""

import math
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from tempo.assistant.catalog import OpContext, run_operation
from tempo.const import DEPARTURE_INTERVAL_MINUTES, TICK_SECONDS
from tempo.db.models import PhonePositionRow, PlanItemRow
from tempo.db.store import get_setting, replan_state, set_setting
from tempo.planning.views import summary
from tempo.transport.motis import Vehicle
from tempo.transport.places import Coordinates
from tempo.transport.routing import (
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingRefusedError,
    RoutingUnavailableError,
)
from tempo.worker.jobs import reminders_job, replan_job
from tempo.worker.trip_tracking import Vehicles, departure_job, refresh_travel
from tests.integration.conftest import reset, sync_classes
from tests.integration.test_worker import class_events, configure

pytestmark = pytest.mark.integration
TZ = ZoneInfo("Europe/Brussels")
DAY = date(2026, 12, 7)

WALK_M_PER_MINUTE = 67.0
"""About MOTIS's walking pace; its walks last whole minutes."""
TRANSFER = timedelta(minutes=2)
"""The least time MOTIS leaves between two rides of a journey (``Network``)."""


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


def select_journeys(found: list[Journey], request: PlanRequest) -> PlanPage:
    """The journeys MOTIS answers a request with: those on the right side of its time, the
    nearest first, as many as its window holds (at least ``first``)."""
    when = request.time.astimezone(UTC)
    if request.arrive_by:
        found = sorted((j for j in found if j.arrival <= when), key=lambda j: j.arrival)[::-1]
        inside = [j for j in found if request.window is None or when - j.arrival <= request.window]
    else:
        found = sorted((j for j in found if j.departure >= when), key=lambda j: j.departure)
        inside = [
            j for j in found if request.window is None or j.departure - when <= request.window
        ]
    return PlanPage(tuple(found[: max(len(inside), request.first or 0)]))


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
    name: str = "7"
    itineraries: dict[str, tuple[Coordinates, Coordinates, Run]] | None = None
    """The journeys it gave, by MOTIS itinerary id (``refresh_itinerary``); None: no id."""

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
            Leg("BUS", "stop", "stop", start, end, run.departure, planned_end, True, line=self.name,
                trip_id=run.trip_id, origin_point=run.board),
            Leg("WALK", "stop", "there", end, end + from_stop, end, end + from_stop, False),
        )  # fmt: skip
        itinerary = None
        if self.itineraries is not None:
            itinerary = f"{run.trip_id} {origin.as_motis()} {destination.as_motis()}"
            self.itineraries[itinerary] = (origin, destination, run)
        return Journey(legs, legs[0].start, legs[-1].end, 0, "fake", itinerary)

    def refresh_itinerary(self, itinerary_id: str) -> Journey:
        """MOTIS's current view of a journey it gave (``MotisClient.refresh_itinerary``)."""
        assert self.itineraries is not None
        return self.journey(*self.itineraries[itinerary_id])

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
        return select_journeys(found, request)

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
                found.append(
                    Vehicle(
                        run.trip_id, "BUS", self.name, path, start, run.alight, start + self.ride
                    )
                )
        return tuple(found)

    def run_of(self, trip_id: str) -> Run:
        return next(run for run in self.runs() if run.trip_id == trip_id)


@dataclass(frozen=True, slots=True)
class Phone:
    """A position the phone reports, taken at ``at``."""

    at: datetime
    where: Coordinates


@dataclass
class Network:
    """MOTIS for two bus lines with a change: ``first`` (line 7) from the home stop to the
    change stop, ``second`` (line 8) from there to the campus stop, ``TRANSFER`` at least
    between them. As ``BusLine``, it plans and tells the vehicles; a ``Delay`` runs the first
    line late only."""

    first: BusLine
    second: BusLine

    @property
    def delay(self) -> timedelta:
        return self.first.delay

    @delay.setter
    def delay(self, value: timedelta) -> None:
        self.first.delay = value

    def plan(self, request: PlanRequest) -> PlanPage:
        origin, destination = request.origin, request.destination
        change = self.first.ends[1]
        if origin.distance_m(self.first.ends[0]) >= origin.distance_m(change):
            return self.second.plan(request)  # from the change stop on
        if destination.distance_m(self.second.ends[1]) >= destination.distance_m(change):
            return self.first.plan(request)  # to the change stop only
        found = []
        for run in (r for r in self.first.runs() if r.board == self.first.ends[0]):
            before = self.first.journey(origin, change, run)
            leaves = before.legs[1].end + TRANSFER
            after = min(
                (
                    r
                    for r in self.second.runs()
                    if r.board == self.second.ends[0] and r.departure + self.second.delay >= leaves
                ),
                key=lambda r: r.departure,
                default=None,
            )
            if after is not None:
                legs = (*before.legs[:2], *self.second.journey(change, destination, after).legs[1:])
                found.append(Journey(legs, legs[0].start, legs[-1].end, 1, "fake"))
        return select_journeys(found, request)

    def vehicles(
        self, near: Coordinates, moment: datetime, radius_m: float, slack: timedelta
    ) -> tuple[Vehicle, ...]:
        return (
            *self.first.vehicles(near, moment, radius_m, slack),
            *self.second.vehicles(near, moment, radius_m, slack),
        )

    def phone_in(self, trip_id: str, moment: datetime, late: int = 0) -> Phone:
        """The phone in the bus ``trip_id`` of either line at ``moment``, the first line
        ``late`` minutes late."""
        for bus in (replace(self.first, delay=timedelta(minutes=late)), self.second):
            for run in bus.runs():
                if run.trip_id == trip_id:
                    return Phone(moment, bus.position(run, moment))
        raise LookupError(trip_id)


@dataclass(frozen=True, slots=True)
class Delay:
    """From ``at``, every bus runs this late (GTFS-RT through MOTIS)."""

    at: datetime
    minutes: int


@dataclass(frozen=True, slots=True)
class Delivered:
    """A notification as Home Assistant receives it (``list_notifications``)."""

    at: datetime
    kind: str
    title: str
    message: str
    tag: str
    """What it replaces on the phone (``notification_tag``)."""
    silent: bool = False
    """Delivered without sound: an update no more urgent (issue #6)."""


@dataclass
class Day:
    """What a replayed day produced."""

    received: list[tuple[datetime, str, str]] = field(default_factory=list)
    """The notifications Home Assistant delivered to the phone: (when, kind, message)."""
    delivered: list[Delivered] = field(default_factory=list)
    """The same, with their title and tag."""
    statuses: list[tuple[datetime, str | None]] = field(default_factory=list)
    """What each departure check concluded."""
    checks: list[tuple[datetime, dict[str, Any] | None]] = field(default_factory=list)
    """The ``departure_check`` of the summary (``planning.views.summary``, what Home Assistant
    shows) after each departure check."""
    replans: list[datetime] = field(default_factory=list)
    """When a new plan was requested."""

    def said(self) -> list[str]:
        return [m for _, _, m in self.received]

    def sounds(self) -> list[str]:
        """The messages delivered with a sound."""
        return [d.message for d in self.delivered if not d.silent]

    def kinds(self) -> list[str]:
        return [k for _, k, _ in self.received]

    def shown(self) -> list[str | None]:
        """The status of the check the summary showed, after each departure check, without
        its repeats."""
        out: list[str | None] = []
        for _, check in self.checks:
            status = None if check is None else check["status"]
            if not out or out[-1] != status:
                out.append(status)
        return out

    @property
    def timeline(self) -> str:
        """The day as a timeline, for the assertion messages."""
        lines = [(w, f"check: {s}") for w, s in self.statuses if s is not None]
        lines += [
            (d.at, f"{d.kind} [{d.tag}]{' (muet)' if d.silent else ''} {d.title}: {d.message}")
            for d in self.delivered
        ]
        lines += [(w, "re-plan requested") for w in self.replans]
        return "\n" + "\n".join(f"{w.astimezone(TZ):%H:%M:%S} {t}" for w, t in sorted(lines))


def replay(
    sessions: sessionmaker[Session],
    line: BusLine | Network,
    start: datetime,
    end: datetime,
    events: Sequence[Phone | Delay],
    vehicles: Vehicles | None = None,
) -> Day:
    """The worker from ``start`` to ``end``: a round every ``TICK_SECONDS`` as
    ``worker.__main__.tick`` (re-plan when due, reminders, departure check every
    ``DEPARTURE_INTERVAL_MINUTES`` from ``start``), the ``events`` applied as their time comes,
    then Home Assistant delivering what is to be delivered. ``vehicles`` stands for the vehicles
    MOTIS has near a point (the line's by default)."""
    day, pending = Day(), sorted(events, key=lambda e: e.at)
    now = next_check = start
    requested = None
    refresh = (
        line.refresh_itinerary
        if isinstance(line, BusLine) and line.itineraries is not None
        else None
    )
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
        if refresh is not None:
            refresh_travel(sessions, refresh, now)
        replan_job(sessions, line, now, TZ)
        reminders_job(sessions, now, TZ)
        if now >= next_check:
            status = departure_job(sessions, line, now, TZ, vehicles or line.vehicles)
            day.statuses.append((now, status))
            with sessions() as s:
                day.checks.append((now, summary(s, now, TZ)["departure_check"]))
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
                day.delivered.append(
                    Delivered(
                        now,
                        note["kind"],
                        note["title"],
                        note["message"],
                        note["tag"],
                        note["silent"],
                    )
                )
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
CHANGE = Coordinates(50.76, 4.48)  # half-way, for the journey with a change (``Network``)


@pytest.fixture
def sessions(engine: Engine) -> Iterator[sessionmaker[Session]]:
    yield sessionmaker(engine, expire_on_commit=False)
    reset(engine)


def planned(sessions: sessionmaker[Session], bus: BusLine, buffer: int = 0) -> BusLine:
    """The day planned at 06:00 with ``bus`` and the class at 09:00: leave home at 7h40 for
    the bus of 7h46 (the next one, 9h15, arrives 57 min late); no margin before a class, as in
    production (``buffer_minutes`` 0), unless ``buffer``."""
    configure(sessions)
    with sessions() as s:
        set_setting(s, "buffer_minutes", buffer)
        s.commit()
    sync_classes(sessions, class_events(CLASS), at(6, 0), TZ)
    replan_job(sessions, bus, at(6, 0), TZ)
    with sessions() as s:
        outbound = s.scalars(
            select(PlanItemRow).where(PlanItemRow.kind == "travel").order_by(PlanItemRow.start_at)
        ).first()
        assert outbound is not None and outbound.trip["departure"] == at(7, 40).isoformat()
    return bus


@pytest.fixture
def line(sessions: sessionmaker[Session]) -> BusLine:
    """The day planned at 06:00 (``planned``) with the bus line from the stop near home."""
    return planned(sessions, BusLine((STOP, CAMPUS_STOP), LINE_TIMES, timedelta(minutes=32)))


@pytest.fixture
def network(sessions: sessionmaker[Session]) -> Network:
    """The same day planned over two lines: bus 7 (07:46, 15 min) to a change stop, bus 8
    (08:07, 17 min) from there to the campus stop; leave home at 7h40, as with ``line``."""
    configure(sessions)
    with sessions() as s:
        set_setting(s, "buffer_minutes", 0)
        s.commit()
    sync_classes(sessions, class_events(CLASS), at(6, 0), TZ)
    first = BusLine((STOP, CHANGE), LINE_TIMES, timedelta(minutes=15))
    second_times = [time(8, 7), time(9, 37), time(11, 7)]
    second = BusLine((CHANGE, CAMPUS_STOP), second_times, timedelta(minutes=17), name="8")
    both = Network(first, second)
    replan_job(sessions, both, at(6, 0), TZ)
    return both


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
    # One consigne at a time, never a reminder less urgent than the alert (issue #6, a): the
    # bus late, « Pars maintenant » follows it without sounding again.
    assert day.said()[-4:] == [
        "Pars maintenant · Bus 7 de 7h46",  # 07:40, still home: the bus is still to come
        "Pars maintenant · Bus 7 de 7h49",  # 07:44, on the way: the bus 3 min late
        "Pars maintenant · Bus 7 de 7h48",  # 07:46, 2 min late
        "Dans le Bus 7",
    ], day.timeline
    assert day.sounds()[-2:] == [
        "Pars à 7h40 · Bus 7 de 7h46 (horaire prévu, sans suivi en direct)",  # 06:40, opens
        "Pars maintenant · Bus 7 de 7h46",
    ], day.timeline


@pytest.mark.parametrize(
    "home",
    [
        HOME,
        # Behind the point of the place, farther from the stop than it by more than the
        # accuracy (issue #5): still where the journey leaves from, and checked from the place
        # (19/12, issue #6).
        moved(HOME, -30),
    ],
    ids=["at-the-point", "behind-the-point"],
)
def test_the_bus_really_missed(
    sessions: sessionmaker[Session], line: BusLine, home: Coordinates
) -> None:
    """The phone stays home: until the planned bus has left the stop, Tempo tells to leave now
    for it; once it has, the delay and the next bus that gets there are said, and Tempo asks
    whether the user goes, in the same notification (issue #6); never before, and nothing is
    planned again (the phone at home).
    Behind the point of the place, the walk to the stop is the place's: no « Pars plus tôt »
    for the same bus, the same leave time for the next one."""
    leaves = at(7, 46)
    day = replay(
        sessions,
        line,
        at(7, 30, 7),
        at(7, 52),
        [
            Phone(at(7, 30), home),
            Phone(at(7, 36), home),
            Phone(at(7, 40), home),
            Phone(at(7, 47), home),
        ],
    )
    assert [s for when, s in day.statuses if when < leaves][-1] == "leave_now", day.timeline
    assert not [m for m in day.said() if m.startswith("Pars plus tôt")], day.timeline
    late = [(when, m) for when, _, m in day.received if m.startswith("Retard")]
    assert late and all(when >= leaves for when, _ in late), day.timeline
    assert late[-1][1] == ("Retard de 57 min : pars à 9h09 · Bus 7 de 9h15, arrivée 9h57\n" + ASKED)
    asked = [when for when, _, m in day.received if m.endswith(ASKED)]
    assert asked and all(when >= leaves for when in asked), day.timeline
    assert "attendance" not in day.kinds(), day.timeline  # asked by the trip's notification
    assert not day.replans, day.timeline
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
    assert log(day, "departure")[0][2] == (
        "Retard de 28 min : pars à 8h40 · Bus 7 de 8h46, arrivée 9h28"
    ), day.timeline
    asked = [d for d in day.delivered if d.message.endswith(ASKED)]
    assert asked and all(d.at > leaves and not d.silent for d in asked), day.timeline
    assert all(when > leaves for when in day.replans), day.timeline


@pytest.mark.parametrize(("late", "status"), [(20, "on_time"), (25, "at_risk")])
def test_with_a_margin_the_planned_bus_is_held_only_if_it_keeps_it(
    sessions: sessionmaker[Session], late: int, status: str
) -> None:
    """Issue #4 with a margin of 10 min (audit of 21/12): the planned bus, late, arriving
    8h48 keeps the margin (on time); arriving 8h53 it loses it: said as such, never « Pars
    maintenant » for it, and still no question nor new plan before it has left."""
    bus = planned(sessions, BusLine((STOP, CAMPUS_STOP), LINE_TIMES, timedelta(minutes=32)), 10)
    leaves = at(7, 46) + timedelta(minutes=late)
    home = [Phone(at(7, 30) + timedelta(minutes=m), HOME) for m in range(0, 15, 2)]
    day = replay(sessions, bus, at(7, 30, 7), at(7, 45), [Delay(at(7, 0), late), *home])
    assert {s for when, s in day.statuses if when < leaves} == {status}, day.timeline
    assert "attendance" not in day.kinds(), day.timeline
    assert not day.replans, day.timeline


TRIP_TAG = "departure:2026-12-07T09:00:00+01:00"
"""What the notification of the trip to the class of 9h00 replaces on the phone."""
TRIP_TITLE = "Analyse à 9h00"
ASKED = "Tu n'es pas parti. Tu vas au cours ?"
"""The question the trip's notification asks once the planned bus left without the user."""


def phones(start: datetime, points: Sequence[Coordinates], every: int) -> list[Phone]:
    """The phone at each of ``points``, one every ``every`` minutes from ``start``."""
    return [Phone(start + timedelta(minutes=every * i), p) for i, p in enumerate(points)]


def home_until(end: datetime) -> list[Phone]:
    """The phone at home, a fresh position every 4 min from 06:30 until before ``end``."""
    return [p for p in phones(at(6, 30), [HOME] * 40, 4) if p.at < end]


def leaving_home() -> list[Phone]:
    """The user leaves home on time (07:40) and walks to the stop (6 min): at 07:43, 266 m
    from it, then 129 m."""
    return [
        Phone(at(7, 40), HOME),
        Phone(at(7, 43, 18), moved(STOP, -266)),
        Phone(at(7, 44, 40), moved(STOP, -129)),
    ]


def log(day: Day, *kinds: str) -> list[tuple[str, str, str]]:
    """What the phone received, (time of the round, kind, message), of these kinds or all."""
    return [
        (f"{d.at:%H:%M:%S}", d.kind, d.message)
        for d in day.delivered
        if not kinds or d.kind in kinds
    ]


def check_at(day: Day, moment: datetime) -> dict[str, Any] | None:
    """The ``departure_check`` of the summary after the departure check at ``moment``."""
    checks = [check for when, check in day.checks if when == moment]
    assert checks, f"no departure check at {moment}"
    return checks[0]


def test_departure_on_time_from_the_reminders_to_the_end_of_the_ride(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Characterisation (issue #10, Tempo 0.21.1; issue #6, 22/12): the day of the user who
    leaves on time and takes the planned bus, whole. The phone receives, under ONE tag and ONE
    title for the trip (``departure:<commitment start>``, « Analyse à 9h00 »), the notification
    opening 60 min before the departure (06:40), « Pars maintenant » (07:36, from 5 min before
    the leave time), both with a sound, and, once seen in two places with the bus,
    ``departure_end`` (07:50, without sound); nothing is delivered after it.
    The summary shows on_time, leave_now, on_board, then nothing: the check is cleared from the
    round after ``departure_end`` while the job goes on returning on_board until the plan is
    computed again. That re-plan is requested once, when the phone reaches the campus (the
    first place seen, home at 06:30, only recorded)."""
    bus = [on_board(line, at(7, 49) + timedelta(minutes=3 * i), late=0) for i in range(7)]
    walk_to_campus = [
        CAMPUS_STOP, moved(CAMPUS_STOP, 200), moved(CAMPUS_STOP, 400),
        moved(CAMPUS_STOP, 600), CAMPUS,
    ]  # fmt: skip
    events = [
        *home_until(at(7, 40)),
        *leaving_home(),
        Phone(at(7, 46, 30), STOP),
        *bus,
        *phones(at(8, 20), walk_to_campus, 3),
    ]
    day = replay(sessions, line, at(6, 30, 7), at(9, 10), events)
    trip = "Pars à 7h40 · Bus 7 de 7h46"
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", trip),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
        ("07:50:07", "departure_end", "Dans le Bus 7"),
    ], day.timeline
    assert [m for m in day.sounds() if "Bus 7" in m] == [
        trip,
        "Pars maintenant · Bus 7 de 7h46",
    ], day.timeline
    assert {(d.tag, d.title) for d in day.delivered if d.kind != "ics_changed"} == {
        (TRIP_TAG, TRIP_TITLE)
    }
    assert day.delivered[-1].at == at(7, 50, 7), day.timeline  # nothing after the end
    assert "attendance" not in day.kinds(), day.timeline
    assert day.shown() == ["on_time", "leave_now", "on_board", None]
    on_time, held, ride = (check_at(day, at(7, m, 7)) for m in (38, 40, 50))
    assert on_time is not None and held is not None and ride is not None
    assert datetime.fromisoformat(on_time["leave_at"]) == at(7, 40)
    # « Pars maintenant » by the held planned ride: the check no longer has a leave time.
    assert held["leave_at"] is None
    assert ride["status"] == "on_board"
    assert check_at(day, at(7, 52, 7)) is None
    statuses = {when: status for when, status in day.statuses}
    assert {statuses[at(7, 50, 7) + timedelta(minutes=m)] for m in range(0, 41, 2)} == {"on_board"}
    assert statuses[at(8, 32, 7)] is None
    assert day.replans == [at(8, 30, 7)], day.timeline


def test_on_board_without_a_new_position_after_the_first_sighting(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Characterisation: the phone is seen ONCE in the bus (07:49:57) and sends nothing more.
    On board needs a second place: it is never said. From the sighting the check no longer
    changes (the summary keeps leave_now, its ``checked_at`` stays at 07:48:07) and the job
    returns that status; once the position is too old (from 10 min, 08:00) the status becomes
    unknown_position. No question, no re-plan, no reminder. The walk is last seen at its second
    position (``leaving_home()[:2]``), within ``ARRIVED_RADIUS_M`` of ``HOME``: still at the
    origin, no vehicle is looked for before the bus (issue #10; nearer the stop,
    ``test_seen_near_the_stop_then_once_in_the_bus_is_not_on_board``)."""
    events = [
        *home_until(at(7, 40)),
        *leaving_home()[:2],
        on_board(line, at(7, 49, 57), late=0),
    ]
    day = replay(sessions, line, at(6, 30, 7), at(9, 10), events)
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
    ], day.timeline
    assert day.kinds().count("attendance") == 0 and not day.replans, day.timeline
    assert day.shown() == ["on_time", "leave_now", "unknown_position", None]
    statuses = dict(day.statuses)
    assert [statuses[at(7, 50, 7) + timedelta(minutes=m)] for m in (0, 2, 8)] == ["leave_now"] * 3
    frozen = check_at(day, at(7, 48, 7))
    assert frozen is not None and frozen["checked_at"] == at(7, 48, 7).isoformat()
    assert all(check_at(day, at(7, 50, 7) + timedelta(minutes=m)) == frozen for m in range(0, 9, 2))
    stale = check_at(day, at(8, 0, 7))
    assert stale is not None
    assert (stale["status"], stale["reason"]) == (
        "unknown_position",
        "position du téléphone trop ancienne",
    )
    assert check_at(day, at(9, 0, 7)) is None


@pytest.mark.parametrize(
    ("events", "reason"),
    [
        pytest.param([], "indisponible", id="no-position"),
        pytest.param([Phone(at(6, 0), HOME)], "trop ancienne", id="stale-position"),
    ],
)
def test_unknown_position_reminders_give_the_planned_time(
    sessions: sessionmaker[Session],
    line: BusLine,
    events: list[Phone],
    reason: str,
) -> None:
    """Characterisation: without a usable phone position (none ever, or one older than 10 min)
    the status stays unknown_position, with its reason, and the trip's notification opens 60 min
    before (06:40) with the PLANNED departure and says so; no « Pars maintenant », no question,
    no re-plan; all the while under the trip's tag."""
    day = replay(sessions, line, at(6, 30, 7), at(8, 0), events)
    planned = "Pars à 7h40 · Bus 7 de 7h46 (horaire prévu, sans suivi en direct)"
    assert log(day, "departure", "departure_reminder") == [
        ("06:40:07", "departure_reminder", planned),
    ], day.timeline
    assert {(d.tag, d.title) for d in day.delivered if d.kind == "departure_reminder"} == {
        (TRIP_TAG, TRIP_TITLE)
    }
    assert day.shown() == ["unknown_position"]
    check = check_at(day, at(7, 50, 7))
    assert check is not None and check["reason"] == f"position du téléphone {reason}"
    assert "attendance" not in day.kinds() and not day.replans, day.timeline


def test_leave_earlier_when_the_planned_bus_leaves_earlier(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Characterisation: from 06:50 the buses run 5 min early (the planned one leaves at
    07:41): « Pars plus tôt, à 7h35 » (leave_earlier, title and tag of the trip) updates the
    opened notification, with a sound; « Pars maintenant » follows; the bus gone, the lateness
    is said at once with the question « Tu n'es pas parti », in the same notification (07:42,
    issue #6). The phone stays at the
    origin of the journey: no re-plan is requested."""
    home = list(home_until(at(7, 46)))
    day = replay(sessions, line, at(6, 30, 7), at(7, 50), [Delay(at(6, 50), -5), *home])
    assert log(day, "departure", "departure_reminder", "attendance") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("06:50:07", "departure", "Pars plus tôt, à 7h35 · Bus 7 de 7h41"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h41"),
        (
            "07:42:07",
            "departure",
            f"Retard de 52 min : pars à 9h04 · Bus 7 de 9h10, arrivée 9h52\n{ASKED}",
        ),
    ], day.timeline
    trip = [d for d in day.delivered if d.kind.startswith("departure")]
    assert {(d.tag, d.title) for d in trip} == {(TRIP_TAG, TRIP_TITLE)}
    assert all(not d.silent for d in trip), day.timeline
    assert day.shown() == ["on_time", "leave_earlier", "leave_now", "late"]
    earlier = check_at(day, at(6, 50, 7))
    assert earlier is not None and datetime.fromisoformat(earlier["leave_at"]) == at(7, 35)
    assert not day.replans, day.timeline


def test_home_behind_the_point_of_the_place_is_checked_from_the_place(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Issue #6: the phone is behind the point of the place, on the side away from the stop
    (``behind``), where MOTIS walks a minute more to the same bus. Still at the origin of the
    journey and no nearer its stop, the live check leaves from the place, as the plan does
    (user's decision of 19/12): never « Pars plus tôt » for the same bus, never lateness before
    it leaves, and « Pars maintenant » when it is time. On the way, nearer the stop, the phone
    position is used again (07:44: the same bus, still to come)."""
    behind = moved(HOME, -40)
    events = [*phones(at(6, 30), [behind] * 18, 4), *leaving_home()[1:]]
    day = replay(sessions, line, at(6, 30, 7), at(7, 46), events)
    assert not [m for m in day.said() if m.startswith(("Pars plus tôt", "Retard"))], day.timeline
    assert log(day, "departure", "departure_reminder") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
    ], day.timeline
    assert day.shown() == ["on_time", "leave_now"]
    assert "attendance" not in day.kinds() and not day.replans, day.timeline


def test_the_vehicle_is_looked_for_once_the_phone_has_left_the_origin(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Issue #10 (user's decision of 19/12): one radius « left the origin of the journey »,
    ``location.is_at``'s (150 m): the vehicles MOTIS has near the phone are asked for from
    there, as for the question and the re-plan, no longer from 300 m; never at the origin."""
    asked: list[Coordinates] = []

    def vehicles(
        near: Coordinates, moment: datetime, radius_m: float, slack: timedelta
    ) -> tuple[Vehicle, ...]:
        asked.append(near)
        return line.vehicles(near, moment, radius_m, slack)

    events = [Phone(at(7, 38), moved(HOME, 140)), Phone(at(7, 41), moved(HOME, 200))]
    replay(sessions, line, at(7, 38, 7), at(7, 43), events, vehicles)
    assert [round(HOME.distance_m(near)) for near in asked] == [200]


def test_seen_near_the_stop_then_once_in_the_bus_is_not_on_board(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """User's decision of 20/12 (issue #10, option b): a position taken before the bus leaves
    its stop never counts for « Dans le bus », which takes two positions in the vehicle itself
    (decision of 19/12). The walk is last seen at ``moved(STOP, -129)`` (``leaving_home``,
    07:44:40), beyond ``ARRIVED_RADIUS_M`` from ``HOME`` (left the origin), as the planned bus
    comes (it leaves at 07:46): not a place seen with it. One position in the bus is then the
    first one: nothing more is said, as in
    ``test_on_board_without_a_new_position_after_the_first_sighting``."""
    events = [*home_until(at(7, 40)), *leaving_home(), on_board(line, at(7, 49, 57), late=0)]
    day = replay(sessions, line, at(6, 30, 7), at(7, 52), events)
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
    ], day.timeline
    assert "attendance" not in day.kinds() and not day.replans, day.timeline


def test_in_the_bus_just_after_it_leaves_its_stop_counts(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Issue #10, option b (user's decision of 20/12): only positions taken before the bus
    leaves its stop are left out, not those near the stop. The phone is in the planned bus 10 s
    after it left (07:46:10), still within ``ARRIVED_RADIUS_M`` of the stop: the first place
    seen with it; the second one, farther on, says « Dans le Bus 7 », with no « Retard » and no
    new plan before."""
    events = [
        *home_until(at(7, 40)),
        Phone(at(7, 40), HOME),
        on_board(line, at(7, 46, 10), late=0),
        on_board(line, at(7, 49, 57), late=0),
    ]
    day = replay(sessions, line, at(6, 30, 7), at(7, 52), events)
    assert on_board(line, at(7, 46, 10), late=0).where.distance_m(STOP) < 150
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
        ("07:50:07", "departure_end", "Dans le Bus 7"),
    ], day.timeline
    assert "attendance" not in day.kinds() and not day.replans, day.timeline


def test_without_a_position_the_reminder_follows_the_refreshed_departure(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18): the published journeys are MOTIS's, refreshed as
    the worker does; from 06:50 the buses run 5 min early (the planned one leaves at 7h41).
    Without a phone position, the opened notification follows the departure of the refreshed
    journey at once (7h35, from 06:50, with a sound: it is earlier), no longer the published
    one (7h40); the advance compromises nothing: no « Trajet compromis », no new plan."""
    bus = BusLine((STOP, CAMPUS_STOP), LINE_TIMES, timedelta(minutes=32), itineraries={})
    day = replay(sessions, planned(sessions, bus), at(6, 30, 7), at(7, 40), [Delay(at(6, 50), -5)])
    unchecked = "(horaire prévu, sans suivi en direct)"
    assert log(day, "departure", "departure_reminder", "transport", "attendance") == [
        ("06:40:07", "departure_reminder", f"Pars à 7h40 · Bus 7 de 7h46 {unchecked}"),
        ("06:50:07", "departure_reminder", f"Pars à 7h35 · Bus 7 de 7h41 {unchecked}"),
    ], day.timeline
    assert [d.silent for d in day.delivered if d.kind == "departure_reminder"] == [False, False]
    assert not day.replans, day.timeline


def test_without_a_position_a_late_bus_leaves_the_published_departure(
    sessions: sessionmaker[Session],
) -> None:
    """User's decision of 19/12 (issue #18), the other side (audit of 21/12): from 06:50 the
    buses run 15 min late. Without a phone position, a delay leaves the published departure:
    the notification still says 7h40, naming the bus as MOTIS last saw it (user's decision of
    21/12), updated without a sound; nothing compromised, no new plan."""
    bus = BusLine((STOP, CAMPUS_STOP), LINE_TIMES, timedelta(minutes=32), itineraries={})
    day = replay(sessions, planned(sessions, bus), at(6, 30, 7), at(7, 40), [Delay(at(6, 50), 15)])
    unchecked = "(horaire prévu, sans suivi en direct)"
    assert log(day, "departure", "departure_reminder", "transport", "attendance") == [
        ("06:40:07", "departure_reminder", f"Pars à 7h40 · Bus 7 de 7h46 {unchecked}"),
        ("06:50:07", "departure_reminder", f"Pars à 7h40 · Bus 7 de 8h01 {unchecked}"),
    ], day.timeline
    assert [d.silent for d in day.delivered if d.kind == "departure_reminder"] == [False, True]
    assert not day.replans, day.timeline


def test_leaving_the_place_of_a_class_asks_once(
    sessions: sessionmaker[Session], line: BusLine
) -> None:
    """Characterisation (``_ask_if_leaving``): the phone reached the campus today (the last place
    known, recorded without a re-plan), the class there is still to come (09:00), and the phone
    is now more than 2 km from it (08:40): ONE question « Tu as quitté Campus. Tu vas encore au
    cours ? », titled like the class, its tag its own id (not the trip's), never asked again
    while the phone stays away (08:44, 08:50, 09:10, class under way). The same round tells the
    lateness of the journey and requests a re-plan; the trip's notification then follows the
    walk in place, without a sound (issue #6)."""
    events = [
        Phone(at(8, 30), CAMPUS),
        Phone(at(8, 34), CAMPUS),
        Phone(at(8, 40), moved(CAMPUS, 3000)),
        Phone(at(8, 44), moved(CAMPUS, 3500)),
        Phone(at(8, 50), moved(CAMPUS, 5000)),
        Phone(at(9, 10), moved(CAMPUS, 6000)),
    ]
    day = replay(sessions, line, at(8, 20, 7), at(9, 20), events)
    asked = [d for d in day.delivered if d.kind == "attendance"]
    assert [(d.at, d.title, d.message) for d in asked] == [
        (at(8, 40, 7), TRIP_TITLE, "Tu as quitté Campus. Tu vas encore au cours ?")
    ], day.timeline
    assert not asked[0].tag.startswith("departure:")
    assert str(uuid.UUID(asked[0].tag)) == asked[0].tag
    trip = [d for d in day.delivered if d.kind == "departure"]
    assert (trip[0].at, trip[0].message) == (
        at(8, 40, 7),
        "Retard de 26 min : pars à 8h41 · À pied, arrivée 9h26",
    ), day.timeline
    assert [d.silent for d in trip] == [False] + [True] * (len(trip) - 1), day.timeline
    assert day.replans == [at(8, 40, 7)], day.timeline


@pytest.mark.parametrize(
    "failure",
    [RoutingUnavailableError("MOTIS est indisponible"), RoutingRefusedError("refusé", 400)],
    ids=["unavailable", "refused"],
)
def test_vehicles_unavailable_the_user_is_never_found_on_board(
    sessions: sessionmaker[Session], line: BusLine, failure: Exception
) -> None:
    """Characterisation: ``vehicles`` fails (MOTIS down or refusing) while the user takes the
    planned bus as in the first scenario. The failure is swallowed (``_vehicle``): no error, but
    the user is never on board, so no « Dans le Bus 7 » and no ``departure_end``. The phone,
    seen away from the stop, is checked like a user who walks: from 07:50 (bus gone, 3 min) the
    delay « Retard de 57 min » of the next bus is said and a re-plan requested; the checks
    stay late. Seen farther away at 07:52 (in the bus), the walk back leaves earlier: the
    notification is updated with a sound (issue #6)."""

    def down(*_: Any) -> tuple[Vehicle, ...]:
        raise failure

    bus = [on_board(line, at(7, 49) + timedelta(minutes=3 * i), late=0) for i in range(7)]
    events = [*home_until(at(7, 40)), *leaving_home(), Phone(at(7, 46, 30), STOP), *bus]
    day = replay(sessions, line, at(6, 30, 7), at(7, 56), events, down)
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
        ("07:50:07", "departure", "Retard de 57 min : pars à 8h37 · Bus 7 de 9h15, arrivée 9h57"),
        ("07:52:07", "departure", "Retard de 57 min : pars à 8h00 · Bus 7 de 9h15, arrivée 9h57"),
    ], day.timeline
    assert not [d for d in day.delivered if d.silent], day.timeline
    assert day.shown() == ["on_time", "leave_now", "late"]
    assert {s for w, s in day.statuses if w >= at(7, 50, 7)} == {"late"}
    assert day.replans == [at(7, 50, 7)], day.timeline


def test_a_change_followed_from_the_first_bus_to_the_second(
    sessions: sessionmaker[Session], network: Network
) -> None:
    """Characterisation: the journey has a change (bus 7 to a stop half-way, bus 8 from there)
    and the user makes it. Seen in two places in bus 7 (07:50), the notification tells the next
    ride (« Dans le Bus 7 · puis Bus 8 de 8h07 », same tag as the others). Waiting at the change
    stop the user is NOT on board: the check is the ordinary one and says « Pars maintenant »
    for bus 8 (08:04). Once in bus 8, seen twice, ``departure_end`` closes the trip (08:12) and
    the summary shows nothing from the round after."""
    first, second = "bus-0746-out", "bus-0807-out"
    events = [
        *home_until(at(7, 40)),
        *leaving_home(),
        Phone(at(7, 46, 30), STOP),
        *(network.phone_in(first, at(7, 49) + timedelta(minutes=3 * i)) for i in range(5)),
        *phones(at(8, 2), [CHANGE, CHANGE], 2),
        Phone(at(8, 6, 30), CHANGE),
        *(network.phone_in(second, at(8, 7, 40) + timedelta(minutes=3 * i)) for i in range(6)),
    ]
    day = replay(sessions, network, at(6, 30, 7), at(8, 30), events)
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
        ("07:50:07", "departure", "Dans le Bus 7 · puis Bus 8 de 8h07"),
        ("08:04:07", "departure", "Pars maintenant · Bus 8 de 8h07"),
        ("08:12:07", "departure_end", "Dans le Bus 8"),
    ], day.timeline
    assert {(d.tag, d.title) for d in day.delivered if d.kind.startswith("departure")} == {
        (TRIP_TAG, TRIP_TITLE)
    }
    assert day.shown() == ["on_time", "leave_now", "on_board", "leave_now", "on_board", None]
    waiting = check_at(day, at(8, 4, 7))
    assert waiting is not None and datetime.fromisoformat(waiting["leave_at"]) == at(8, 7)
    ended = check_at(day, at(8, 12, 7))
    assert ended is not None and ended["status"] == "on_board"
    assert check_at(day, at(8, 14, 7)) is None
    assert not day.replans and "attendance" not in day.kinds(), day.timeline


def test_a_change_missed_because_the_first_bus_is_late(
    sessions: sessionmaker[Session], network: Network
) -> None:
    """Characterisation: bus 7 runs 10 min late from 07:44, so it reaches the change stop
    (08:11) after bus 8 has left (08:07). At the stop the lateness of the whole journey is said
    (07:44, the next bus 8 being 09:37), as in the on-board notification of the ride
    (« Retard de 64 min : Dans le Bus 7 · puis Bus 8 de 9h37 (correspondance ratée), arrivée
    10h04 »), once seen twice in it (07:58, 08:01): the position at the stop just before it
    leaves (07:55:30) does not count (issue #10, option b). At the change stop, off the bus,
    the ordinary check tells the next ride again and the re-plan is requested (08:16), once, by
    the status late away from the origin. No question: the phone is not where the journey
    leaves from. After the first « Retard », the notification is updated in place without a
    sound: no more urgent (issue #6)."""
    first = "bus-0746-out"
    events: list[Phone | Delay] = [
        *home_until(at(7, 40)),
        *leaving_home(),
        Delay(at(7, 44), 10),
        *phones(at(7, 46, 30), [STOP] * 4, 3),
        *(network.phone_in(first, at(7, 58) + timedelta(minutes=3 * i), late=10) for i in range(5)),
        Phone(at(8, 12), CHANGE),
        Phone(at(8, 15), CHANGE),
    ]
    day = replay(sessions, network, at(6, 30, 7), at(8, 20), events)
    assert log(day, "departure", "departure_reminder", "departure_end") == [
        ("06:40:07", "departure_reminder", "Pars à 7h40 · Bus 7 de 7h46"),
        ("07:36:07", "departure", "Pars maintenant · Bus 7 de 7h46"),
        ("07:44:07", "departure", "Retard de 64 min : pars à 7h52 · Bus 7 de 7h56, arrivée 10h04"),
        ("07:46:07", "departure", "Retard de 64 min : pars à 7h54 · Bus 7 de 7h56, arrivée 10h04"),
        ("07:48:07", "departure", "Retard de 64 min : pars à 7h56 · Bus 7 de 7h56, arrivée 10h04"),
        (
            "08:02:07",
            "departure",
            "Retard de 64 min : Dans le Bus 7 · puis Bus 8 de 9h37 (correspondance ratée), "
            "arrivée 10h04",
        ),
        ("08:16:07", "departure", "Retard de 64 min : pars à 9h37 · Bus 8 de 9h37, arrivée 10h04"),
    ], day.timeline
    assert [m for m in day.sounds() if m.startswith("Retard")] == [
        "Retard de 64 min : pars à 7h52 · Bus 7 de 7h56, arrivée 10h04"
    ], day.timeline
    assert day.shown() == ["on_time", "leave_now", "late", "on_board", "late"]
    assert day.replans == [at(8, 16, 7)], day.timeline
    assert "attendance" not in day.kinds(), day.timeline
