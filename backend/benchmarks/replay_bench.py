"""Replay benchmark of the planner against recorded MOTIS answers (refonte E, step 6, §13).

The planner runs as in production: the state ``build_input`` reads is written to a throw-away
PostgreSQL database, then ``planning.service.replan`` computes and publishes the plan with a
routing provider that replays recorded MOTIS answers. Run from backend/:

    TEMPO_BENCH_REPLAY_DIR=<folder> TEMPO_TEST_DATABASE_URL=<throw-away server> \\
        uv run python -m benchmarks.replay_bench --seeds 0 --families tolerance,perturbation
    uv run python -m benchmarks.replay_bench                    # full pass (long)
    uv run python -m benchmarks.replay_bench --reference        # 120 s per solve, once
    uv run python -m benchmarks.replay_bench --engine new       # the step-6 planner
    uv run python -m benchmarks.replay_bench --summarize FILE.jsonl

Data (never versioned, GTFS licences not checked): ``TEMPO_BENCH_REPLAY_DIR`` holds
``journeys-{weekday,saturday,sunday}.json``, MOTIS v2.11.4 whole-day journeys between the ten
public places below recorded on one day of each type (``{"data": {"<from>><to>": [[departure,
arrival, transfers] | ["DIRECT", walk seconds, 0], ...]}}``). Results are written there
(JSONL, one row per planning, and a text summary) unless ``--out`` says otherwise.

Instances: the ten seeds of the design benchmark (same random draws: located classes, a race,
an appointment, 3 to 8 located flexible activities per week, a training at the residence,
study without place, two residences alternating weekly), then one family per situation
(``FAMILIES``). Measures per planning: published or not (the independent validator,
``scheduler.validate``, runs on the whole final plan), activities and minutes not placed,
CP-SAT solves, routing requests by motive, and times (with the new planner: the time spent in
its travel tables, profiles read and decoded included, and in CP-SAT); the summary gives p50
and p95.

Planners (``--engine``): ``current`` (``engine.run_planning``, the budget per solve) or ``new``
(``planner.plan``, reading the replayed profiles, the budget for the whole calculation).
"""

import argparse
import json
import os
import random
import statistics
import sys
import time as clock
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from ortools.sat.python import cp_model
from sqlalchemy import Engine, create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from tempo.const import SEARCH_SPAN
from tempo.db.migrations import upgrade_to_head
from tempo.db.models import (
    ActivityRow,
    AvailabilityRow,
    FixedEventRow,
    PhonePositionRow,
    PlaceRow,
    PlanItemRow,
    PlannedLocationRow,
    StudyTaskRow,
    TemporaryAccessRow,
)
from tempo.db.store import access_routing, set_setting
from tempo.domain.models import EventStatus, TargetKind
from tempo.planning import engine, planner, service
from tempo.planning.engine import run_planning
from tempo.planning.profiles import Key, Wanted, context_hash, day_query, wanted
from tempo.scheduler.solver import solve
from tempo.sync.ics_repository import get_or_create_source
from tempo.timeutil import Interval, utc
from tempo.transport.access import AccessRouting
from tempo.transport.itinerary import TravelProfile, answer_from_payload, answer_payload, search
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import (
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingUnavailableError,
)

TZ = ZoneInfo("Europe/Brussels")
PLACES = (  # public stand-ins (stations, campuses, parks): never personal coordinates
    Place("r1", "Résidence A (gare de Schaerbeek)", Coordinates(50.8781, 4.3790)),
    Place("r2", "Résidence B (gare de Leuven)", Coordinates(50.8810, 4.7155)),
    Place("ulb", "ULB Solbosch", Coordinates(50.8129, 4.3815)),
    Place("vub", "VUB Etterbeek", Coordinates(50.8220, 4.3958)),
    Place("stade", "Stade Roi Baudouin", Coordinates(50.8953, 4.3342)),
    Place("flagey", "Place Flagey", Coordinates(50.8275, 4.3722)),
    Place("schuman", "Schuman", Coordinates(50.8427, 4.3808)),
    Place("cambre", "Bois de la Cambre", Coordinates(50.8105, 4.3735)),
    Place("cinq", "Parc du Cinquantenaire", Coordinates(50.8404, 4.3925)),
    Place("midi", "Gare du Midi", Coordinates(50.8357, 4.3363)),
)
PLACE = {p.id: p for p in PLACES}
DAY_KINDS = ("weekday", "saturday", "sunday")
SNAP_M = 300.0
"""A point this close to a place (the phone position) is answered with that place's journeys."""
MOTIVES = ("gps", "missing", "compromised", "covered")
"""Why a request reaches MOTIS: the phone position, a pair and date without travel profile,
a published journey compromised in real time, or a pair and date the profiles cover."""

MONDAY = date(2026, 12, 7)
NOW = datetime.combine(MONDAY, time(6), tzinfo=TZ)
HORIZON_DAYS = 13
"""The seeds' fortnight: Monday 7/12 06:00 to Sunday 20/12 included."""
LOCATED = (3, 4, 5, 6, 7, 8, 3, 5, 6, 8)
"""Located flexible activities per week of each seed."""
SLOTS = ((8, 30, 10, 30), (10, 45, 12, 45), (14, 0, 16, 0), (16, 15, 18, 15))
TEMPLATES = (
    # id, title, minutes, place, training, outdoor, (first weekday, span days), (hours)
    ("club", "Entraînement club", 90, "stade", True, True, (1, 3), (6, 22)),
    ("swim", "Natation", 60, "midi", True, False, (0, 5), (7, 21)),
    ("run", "Footing Bois de la Cambre", 60, "cambre", True, True, (0, 7), (6, 22)),
    ("kine", "Kiné", 45, "schuman", False, False, (2, 2), (9, 19)),
    ("friend", "Sortie avec un ami", 120, "flagey", False, False, (4, 2), (14, 23)),
    ("expo", "Exposition Cinquantenaire", 90, "cinq", False, False, (5, 2), (10, 18)),
    ("club2", "Séance piste", 75, "stade", True, True, (3, 3), (6, 22)),
    ("vubsport", "Salle de sport VUB", 60, "vub", True, False, (0, 5), (7, 22)),
)
TASKS = (  # subject, minutes, deadline day, kind, priority
    ("Analyse", 600, date(2026, 12, 13), TargetKind.SOFT, 2),
    ("Chimie organique", 540, date(2026, 12, 13), TargetKind.HARD, 2),
    ("Physique", 720, date(2026, 12, 20), TargetKind.SOFT, 2),
    ("Algèbre", 600, date(2026, 12, 20), TargetKind.SOFT, 2),
    ("Histoire", 360, None, TargetKind.SOFT, 1),
)


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=TZ)


def day_kind(day: date) -> str:
    return {5: "saturday", 6: "sunday"}.get(day.weekday(), "weekday")


# --- recorded MOTIS answers -------------------------------------------------------------------


class Timetable:
    """The recorded journeys of each pair, by day type, as wall-clock offsets from the local
    midnight of the recorded day: replayed on any date of the same type."""

    def __init__(self, folder: Path) -> None:
        self.trips: dict[tuple[str, str, str], list[tuple[int, int, int]]] = {}
        self.walks: dict[tuple[str, str, str], int] = {}
        for kind in DAY_KINDS:
            raw = json.loads((folder / f"journeys-{kind}.json").read_text(encoding="utf-8"))
            pairs: dict[str, list[list[Any]]] = raw["data"]
            recorded = min(
                datetime.fromisoformat(row[0]).astimezone(TZ).date()
                for rows in pairs.values()
                for row in rows
                if row[0] != "DIRECT"
            )
            for pair, rows in pairs.items():
                origin, _, destination = pair.partition(">")
                key = (kind, origin, destination)
                for first, second, transfers in rows:
                    if first == "DIRECT":
                        self.walks[key] = min(self.walks.get(key, second), second)
                    else:
                        departure = self._offset(first, recorded)
                        self.trips.setdefault(key, []).append(
                            (departure, self._offset(second, recorded), transfers)
                        )
        for trips in self.trips.values():
            trips.sort()

    @staticmethod
    def _offset(stamp: str, recorded: date) -> int:
        local = datetime.fromisoformat(stamp).astimezone(TZ)
        clock_time = local.hour * 3600 + local.minute * 60 + local.second
        return (local.date() - recorded).days * 86400 + clock_time

    def journeys(
        self, origin: str, destination: str, day: date
    ) -> Iterator[tuple[datetime, datetime, int]]:
        """Departure, arrival (UTC) and transfers of the journeys of service ``day``."""
        midnight = datetime.combine(day, time(0), tzinfo=TZ)
        for departure, arrival, transfers in self.trips.get(
            (day_kind(day), origin, destination), []
        ):
            yield (
                utc(midnight + timedelta(seconds=departure)),
                utc(midnight + timedelta(seconds=arrival)),
                transfers,
            )

    def walk(self, origin: str, destination: str, day: date) -> timedelta | None:
        seconds = self.walks.get((day_kind(day), origin, destination))
        return None if seconds is None else timedelta(seconds=seconds)


class ReplayRouting:
    """A ``RoutingProvider`` answering from the ``Timetable`` like one whole-window MOTIS search
    (``first`` is ignored: the whole window is answered, ``reached`` stays None), the walk as
    an undated direct route at the anchor. Requests are counted by motive (``MOTIVES``); the
    date of a pair is the local date of the request time. ``down``: MOTIS unavailable (each
    request is still counted)."""

    def __init__(self, timetable: Timetable) -> None:
        self.timetable = timetable
        self.points = {(p.coordinates.lat, p.coordinates.lon): p.id for p in PLACES}
        self.covered: set[Key] = set()
        self.compromised: set[Key] = set()
        self.access_points: dict[str, str] = {}
        """Access point -> the place it serves (requests leave from or reach the point)."""
        self.down = False
        self.requests: Counter[str] = Counter()

    def check(self) -> None:
        """The health probe of the routing service."""
        if self.down:
            raise RoutingUnavailableError("MOTIS unavailable (replay)")

    def place_of(self, point: Coordinates) -> tuple[str, bool]:
        """The place answering for ``point``, and whether it is only near it (phone)."""
        exact = self.points.get((point.lat, point.lon))
        if exact is not None:
            return exact, False
        near = min(PLACES, key=lambda p: p.coordinates.distance_m(point))
        if near.coordinates.distance_m(point) > SNAP_M:
            raise ValueError(f"no recorded journeys near {point.as_motis()}")
        return near.id, True

    def motive(self, request: PlanRequest) -> str:
        origin, moved_origin = self.place_of(request.origin)
        destination, moved_destination = self.place_of(request.destination)
        if moved_origin or moved_destination:
            return "gps"
        if request.origin_access:
            origin = self.access_points.get(origin, origin)
        if request.destination_access:
            destination = self.access_points.get(destination, destination)
        key = (origin, destination, utc(request.time).astimezone(TZ).date())
        if key in self.compromised:
            return "compromised"
        return "covered" if key in self.covered else "missing"

    def plan(self, request: PlanRequest) -> PlanPage:
        self.requests[self.motive(request)] += 1
        if self.down:
            raise RoutingUnavailableError("MOTIS unavailable (replay)")
        origin, _ = self.place_of(request.origin)
        destination, _ = self.place_of(request.destination)
        anchor = utc(request.time)
        window = request.window or SEARCH_SPAN
        low, high = (anchor - window, anchor) if request.arrive_by else (anchor, anchor + window)
        first = low.astimezone(TZ).date() - timedelta(days=1)
        found = []
        for offset in range((high.astimezone(TZ).date() - first).days + 1):
            service_day = first + timedelta(days=offset)
            for departure, arrival, transfers in self.timetable.journeys(
                origin, destination, service_day
            ):
                inside = low <= arrival <= high if request.arrive_by else low <= departure < high
                if (
                    inside
                    and (request.max_travel is None or arrival - departure <= request.max_travel)
                    and (request.max_transfers is None or transfers <= request.max_transfers)
                ):
                    found.append(
                        _journey("BUS", origin, destination, departure, arrival, transfers)
                    )
        walk = self.timetable.walk(origin, destination, anchor.astimezone(TZ).date())
        direct: tuple[Journey, ...] = ()
        if walk is not None and (request.max_travel is None or walk <= request.max_travel):
            start = anchor - walk if request.arrive_by else anchor
            direct = (_journey("WALK", origin, destination, start, start + walk, 0),)
        return PlanPage(tuple(found), direct)


def _journey(
    mode: str, origin: str, destination: str, departure: datetime, arrival: datetime, transfers: int
) -> Journey:
    leg = Leg(
        mode,
        PLACE[origin].name,
        PLACE[destination].name,
        departure,
        arrival,
        departure,
        arrival,
        realtime=False,
    )
    return Journey((leg,), departure, arrival, transfers, "replay")


class ReplayProfiles:
    """The travel profiles the worker would hold (``planning.profiles``, step 4 format): one
    whole-day search of the replay per pair and date the horizon used when they were built
    (``built``, from ``profiles.wanted``), searched through ``access`` (the access points of
    that time), kept as stored (``answer_payload``, JSON) and read like ``profiles.profile``.
    Built before the calculation is timed (``build``), as the worker builds them at night. The
    current planner does not read them: its requests are only classified (``covered``)."""

    def __init__(self, access: AccessRouting, built: Mapping[Key, Wanted]) -> None:
        self.access = access
        self.built = dict(built)
        self._stored: dict[Key, str] = {}
        self.read = 0
        """Profiles read (one database row each in production)."""

    def build(self) -> None:
        """Search and store every profile, outside the timed calculation."""
        for key, item in self.built.items():
            if key not in self._stored:
                self._stored[key] = json.dumps(
                    [answer_payload(answer) for answer in search(self.access, item.query)]
                )

    def covered(self, needed: Mapping[Key, Wanted]) -> set[Key]:
        """Needed profiles built in the same context (what ``profiles.missing`` leaves out)."""
        return {
            key
            for key, item in needed.items()
            if (old := self.built.get(key)) is not None and old.context == item.context
        }

    def profile(
        self, routing: AccessRouting, origin: Place, destination: Place, day: date
    ) -> TravelProfile | None:
        key = (origin.id, destination.id, day)
        item = self.built.get(key)
        query = day_query(origin, destination, day, TZ)
        if item is None or item.context != context_hash(routing, query):
            return None  # absent: the planner routes it directly
        if key not in self._stored:
            self._stored[key] = json.dumps(
                [answer_payload(answer) for answer in search(self.access, item.query)]
            )
        self.read += 1
        return TravelProfile(
            origin.coordinates,
            destination.coordinates,
            tuple(answer_from_payload(raw) for raw in json.loads(self._stored[key])),
            routing.max_journey,
        )


# --- instances --------------------------------------------------------------------------------


def seed(session: Session, number: int, tolerance: int) -> None:
    """Seed ``number`` of the design benchmark (same random draws) as the state ``build_input``
    reads; ``tolerance``: class tolerance in minutes."""
    rnd = random.Random(number)  # noqa: S311 - reproducible instances, not security
    session.add_all(
        PlaceRow(id=p.id, name=p.name, latitude=p.coordinates.lat, longitude=p.coordinates.lon)
        for p in PLACES
    )
    session.flush()
    set_setting(
        session,
        "residence_alternation",
        {"residences": ["r1", "r2"], "first_day": "2026-12-04", "period_days": 7},
    )
    set_setting(session, "horizon_days", HORIZON_DAYS)
    set_setting(session, "class_tolerance_minutes", tolerance)
    session.add_all(
        AvailabilityRow(weekday=d, start_minute=8 * 60, end_minute=21 * 60) for d in range(7)
    )
    for offset in range(14):
        day = MONDAY + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        count = 1 if day.weekday() == 2 else rnd.choice((2, 2, 3))
        for k in sorted(rnd.sample(range(3 if day.weekday() == 4 else 4), count)):
            h1, m1, h2, m2 = SLOTS[k]
            where = PLACE[rnd.choice(("ulb", "ulb", "vub"))]
            add_class(session, f"Cours {k}", at(day, h1, m1), at(day, h2, m2), where.name)
    race_day, appointment_day = MONDAY + timedelta(days=6), MONDAY + timedelta(days=10)
    session.add_all(
        [
            ActivityRow(
                kind="race",
                title="Course 10 km",
                duration_minutes=120,
                place_id="stade",
                earliest_start_at=at(race_day, 10),
                latest_end_at=at(race_day, 12),
            ),
            ActivityRow(
                kind="personal",
                scheduling="fixed",
                title="Rendez-vous",
                duration_minutes=60,
                place_id="schuman",
                earliest_start_at=at(appointment_day, 18),
                latest_end_at=at(appointment_day, 19),
            ),
        ]
    )
    for week in range(2):
        for tid, title, minutes, place, training, outdoor, (first, span), (h1, h2) in rnd.sample(
            TEMPLATES, LOCATED[number]
        ):
            begin = MONDAY + timedelta(days=7 * week + first)
            grouped = training and tid in ("club", "club2")
            session.add(
                ActivityRow(
                    kind="training" if training else "personal",
                    title=title,
                    duration_minutes=minutes,
                    place_id=place,
                    indoor=not outdoor,
                    earliest_start_at=at(begin, h1),
                    latest_end_at=at(begin + timedelta(days=span - 1), h2),
                    sequence_group=f"coach-w{week}" if grouped else None,
                    sequence_index=(0 if tid == "club" else 1) if grouped else None,
                )
            )
        home = MONDAY + timedelta(days=7 * week)  # a training at the residence, Monday-Thursday
        session.add(
            ActivityRow(
                kind="training",
                title="Gainage",
                duration_minutes=30,
                indoor=True,
                earliest_start_at=at(home, 6),
                latest_end_at=at(home + timedelta(days=3), 22),
            )
        )
    session.add_all(
        StudyTaskRow(
            subject=subject,
            effort_minutes=minutes,
            target_date=deadline,
            target_kind=kind,
            priority=priority,
        )
        for subject, minutes, deadline, kind, priority in TASKS
    )
    session.flush()


def add_class(session: Session, title: str, start: datetime, end: datetime, where: str) -> None:
    """A class of the university calendar (one iCal occurrence)."""
    source = get_or_create_source(session, "université")
    session.add(
        FixedEventRow(
            source_id=source.id,
            uid=f"class-{uuid.uuid4().hex}",
            start_at=start,
            end_at=end,
            location=where,
            summary=title,
            status=EventStatus.CONFIRMED,
            first_seen_at=NOW,
            updated_at=NOW,
        )
    )


def planned_locations(session: Session, now: datetime) -> datetime:
    """A weekend at a friend's (Place Flagey, the race on Sunday) and an evening near the
    Cinquantenaire on Thursday."""
    session.add_all(
        [
            PlannedLocationRow(
                place_id="flagey",
                start_at=at(date(2026, 12, 12), 10),
                end_at=at(date(2026, 12, 13), 18),
            ),
            PlannedLocationRow(
                place_id="cinq",
                start_at=at(date(2026, 12, 10), 19),
                end_at=at(date(2026, 12, 10), 22),
            ),
        ]
    )
    return now


def transfers(strict: bool) -> Callable[[Session, datetime], datetime]:
    """At most one transfer, as a strict or a soft transport preference."""

    def apply(session: Session, now: datetime) -> datetime:
        set_setting(
            session, "transport_preferences", {"transfers": {"max_transfers": 1, "strict": strict}}
        )
        return now

    return apply


def unknown_place(session: Session, now: datetime) -> datetime:
    """The first class of Tuesday 8/12 in a room no place or alias resolves."""
    first = session.scalars(
        select(FixedEventRow)
        .where(FixedEventRow.start_at >= at(date(2026, 12, 8), 0))
        .order_by(FixedEventRow.start_at)
    ).first()
    assert first is not None  # noqa: S101 - every seed has classes on Tuesday
    first.location = "Salle polyvalente B"
    return now


def phone_position(session: Session, now: datetime) -> datetime:
    """A fresh phone position 80 m from Place Flagey, 90 minutes before Monday's first class
    (within the departure look-ahead): the first journey leaves from it."""
    first = session.scalars(
        select(FixedEventRow.start_at)
        .where(FixedEventRow.start_at < at(MONDAY + timedelta(days=1), 0))
        .order_by(FixedEventRow.start_at)
    ).first()
    assert first is not None  # noqa: S101 - every seed has classes on Monday
    planned = max(now, first - timedelta(minutes=90))
    set_setting(session, "tracker_entity_id", "device_tracker.bench")
    flagey = PLACE["flagey"].coordinates
    session.add(
        PhonePositionRow(
            entity_id="device_tracker.bench",
            latitude=flagey.lat + 0.00072,
            longitude=flagey.lon,
            accuracy_m=25.0,
            observed_at=planned,
            received_at=planned,
        )
    )
    return planned


def temporary_access(session: Session, now: datetime) -> str:
    """Stated after the profiles were built: the ULB reached through the Bois de la Cambre
    (8 min) during the second week; its pairs of those days have no profile."""
    session.add(
        TemporaryAccessRow(
            place_id="ulb",
            access_place_id="cambre",
            access_minutes=8,
            start_at=at(date(2026, 12, 14), 0),
            end_at=at(date(2026, 12, 19), 0),
        )
    )
    return "ulb via cambre 14/12-19/12"


def _fixed(session: Session) -> list[Interval]:
    return [
        Interval(row.start_at, row.end_at)
        for row in session.scalars(select(FixedEventRow).where(FixedEventRow.deleted_at.is_(None)))
    ] + [
        Interval(row.earliest_start_at, row.latest_end_at)
        for row in session.scalars(select(ActivityRow).where(ActivityRow.scheduling == "fixed"))
    ]


def _hit(session: Session, starts: list[datetime]) -> datetime | None:
    """The first start (9:00-17:59) whose surroundings (30 min before, 90 min after) stay an
    hour away from every fixed commitment (``hierarchy/scenario.py``)."""
    fixed, margin = _fixed(session), timedelta(minutes=60)
    for start in sorted(starts, key=utc):
        low, high = utc(start) - timedelta(minutes=30), utc(start) + timedelta(minutes=90)
        if 9 <= start.astimezone(TZ).hour <= 17 and not any(
            low < utc(f.end) + margin and utc(f.start) - margin < high for f in fixed
        ):
            return start
    return None


def new_class_and_outing(session: Session, now: datetime) -> str:
    """The design scenario's perturbation: a 2-hour class added on the first located activity
    placed from tomorrow (else in two days at 14:00) and a new 90-min outing that day or the
    next."""
    tomorrow = now.astimezone(TZ).date() + timedelta(days=1)
    starts = [
        row.placement.start_at
        for row in session.scalars(select(ActivityRow).where(ActivityRow.place_id.is_not(None)))
        if row.placement is not None and row.placement.start_at.astimezone(TZ).date() >= tomorrow
    ]
    hit = _hit(session, starts)
    if hit is None:
        day = tomorrow + timedelta(days=1)
        low, high = at(day, 14), at(day, 16)
    else:
        low, high = hit - timedelta(minutes=30), hit + timedelta(minutes=90)
    add_class(session, "Cours ajouté", low, high, PLACE["ulb"].name)
    day = low.astimezone(TZ).date()
    session.add(
        ActivityRow(
            kind="personal",
            title="Sortie ajoutée",
            duration_minutes=90,
            place_id="flagey",
            indoor=True,
            earliest_start_at=at(day, 10),
            latest_end_at=at(day + timedelta(days=1), 22),
        )
    )
    return f"cours {low.astimezone(TZ):%d/%m %H:%M} ({'activité' if hit else 'repli'})"


def class_today(session: Session, now: datetime) -> str:
    """A class added today on the first placement of the day (study or activity), which is
    pinned: its move is proposed."""
    today = now.astimezone(TZ).date()
    starts = [
        row.start_at
        for row in session.scalars(
            select(PlanItemRow).where(
                PlanItemRow.kind.in_(("study", "activity")), PlanItemRow.start_at > now
            )
        )
        if row.start_at.astimezone(TZ).date() == today
    ]
    hit = _hit(session, starts)
    low, high = (
        (at(today, 14), at(today, 16))
        if hit is None
        else (hit - timedelta(minutes=30), hit + timedelta(minutes=90))
    )
    add_class(session, "Cours ajouté", low, high, PLACE["ulb"].name)
    return f"cours {low.astimezone(TZ):%d/%m %H:%M} ({'épinglé' if hit else 'repli'})"


@dataclass(frozen=True, slots=True)
class Family:
    name: str
    feature: bool = True
    """Run on ``--feature-seeds`` (else on ``--seeds``)."""
    tolerance: int = 10
    early: Callable[[Session, datetime], datetime] | None = None
    """State present when the profiles were built; returns the time of the planning."""
    late: Callable[[Session, datetime], str] | None = None
    """The user's change after the profiles were built, described."""
    previous: bool = False
    """The plan of ``tolerance`` is published first, then ``late`` applies."""
    outage: bool = False


def wide_windows(session: Session, now: datetime) -> datetime:
    """Every flexible activity may take place anywhere in the two weeks: the largest model
    (probe P6 of the step-6 review)."""
    end = at(MONDAY + timedelta(days=HORIZON_DAYS), 22)
    for row in session.scalars(select(ActivityRow).where(ActivityRow.scheduling != "fixed")):
        if row.kind != "race":
            row.earliest_start_at, row.latest_end_at = now, end
    session.flush()
    return now


class Preset(cp_model.CpSolver):
    """The CP-SAT parameters compared (``--preset``): ``shipped`` (``scheduler.solver``),
    ``no-presolve`` (``cp_model_presolve`` off), ``full-hint`` (the warm start completed into
    a whole solution first: a solve with every hinted variable fixed, its answer hinted)."""

    name = "shipped"
    seconds = 0.0
    """Wall time of the resolutions of one planning (reset by ``Bench.plan``)."""

    def solve(
        self, model: cp_model.CpModel, callback: cp_model.CpSolverSolutionCallback | None = None
    ) -> Any:
        began = clock.perf_counter()
        try:
            return self._solve(model, callback)
        finally:
            Preset.seconds += clock.perf_counter() - began

    def _solve(
        self, model: cp_model.CpModel, callback: cp_model.CpSolverSolutionCallback | None
    ) -> Any:
        if self.name == "no-presolve":
            self.parameters.cp_model_presolve = False
        elif self.name == "full-hint" and model.has_objective():
            began = clock.perf_counter()
            first = Preset.__mro__[1]()  # not the patched class
            first.parameters.fix_variables_to_their_hinted_value = True
            first.parameters.num_workers = self.parameters.num_workers
            first.parameters.max_time_in_seconds = self.parameters.max_time_in_seconds / 4
            if first.solve(model) in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                model.clear_hints()  # type: ignore[no-untyped-call]
                for index in range(len(model.proto.variables)):
                    var = model.get_int_var_from_proto_index(index)
                    model.add_hint(var, first.value(var))
            self.parameters.max_time_in_seconds = max(
                0.0, self.parameters.max_time_in_seconds - (clock.perf_counter() - began)
            )
        return super().solve(model, callback)


FAMILIES = {
    f.name: f
    for f in (
        Family("graines", feature=False, tolerance=0),
        Family("tolerance", feature=False),
        Family("perturbation", feature=False, previous=True, late=new_class_and_outing),
        Family("lieux", early=planned_locations),
        Family("acces", late=temporary_access),
        Family("transferts-stricts", early=transfers(strict=True)),
        Family("transferts-souples", early=transfers(strict=False)),
        Family("epingles", previous=True, late=class_today),
        Family("lieu-inconnu", early=unknown_place),
        Family("gps", early=phone_position),
        Family("panne", previous=True, outage=True),
        Family("fenetres-larges", feature=False, early=wide_windows),
    )
}


# --- measure ----------------------------------------------------------------------------------


def compromised(session: Session) -> set[Key]:
    """Pairs and dates of the published journeys the worker found compromised."""
    return {
        (row.origin_id, row.destination_id, row.start_at.astimezone(TZ).date())
        for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        if row.origin_id and row.destination_id
        if (row.observed or {}).get("refresh_status") == "disrupted"
    }


def access_points(session: Session) -> dict[str, str]:
    found = {
        row.access_place_id: row.id
        for row in session.scalars(select(PlaceRow).where(PlaceRow.access_place_id.is_not(None)))
        if row.access_place_id
    }
    found |= {
        row.access_place_id: row.place_id for row in session.scalars(select(TemporaryAccessRow))
    }
    return found


def needed(session: Session, routing: ReplayRouting, now: datetime) -> dict[Key, Wanted]:
    return wanted(session, access_routing(session, routing), now, TZ, date.max)


@dataclass(slots=True)
class Bench:
    timetable: Timetable
    budget: float
    workers: int
    reference: bool = False
    engine: str = "current"
    """``current`` (``run_planning``) or ``new`` (``planner.plan``)."""
    preset: str = "shipped"
    """The CP-SAT parameters (``Preset``)."""

    def plan(
        self, session: Session, profiles: ReplayProfiles, now: datetime, outage: bool
    ) -> dict[str, Any]:
        """One production planning (``replan``) with the replay, the budget and the workers."""
        routing = ReplayRouting(self.timetable)
        needs = needed(session, routing, now)
        routing.covered = profiles.covered(needs)
        routing.compromised = compromised(session)
        routing.access_points = access_points(session)
        routing.down = outage
        solves: list[dict[str, Any]] = []
        captured: dict[str, Any] = {}

        def counted(problem: Any, **options: Any) -> Any:
            began = clock.perf_counter()
            result = solve(problem, **{**options, "workers": self.workers})
            solves.append(
                {
                    "seconds": round(clock.perf_counter() - began, 2),
                    "limit": options.get("time_limit_seconds"),
                    "status": result.solver_status,
                    "objective": result.objective,
                }
            )
            return result

        read = profiles.read
        tables = {"seconds": 0.0, "depth": 0}
        Preset.seconds = 0.0

        def timed(method: Callable[..., Any]) -> Callable[..., Any]:
            """``method`` of ``planner.Tables``, its time added to ``tables`` (outermost)."""

            def run(*args: Any, **kwargs: Any) -> Any:
                tables["depth"] += 1
                began = clock.perf_counter()
                try:
                    return method(*args, **kwargs)
                finally:
                    tables["depth"] -= 1
                    if not tables["depth"]:
                        tables["seconds"] += clock.perf_counter() - began

            return run

        def calculate(data: engine.PlanningInput, provider: Any) -> engine.PlanningOutcome:
            began = clock.perf_counter()
            data = replace(data, solver_seconds=self.budget)
            if self.engine == "new":
                outcome = planner.plan(replace(data, profiles=profiles.profile), provider)
            else:
                outcome = run_planning(data, provider)
            captured.update(outcome=outcome, seconds=clock.perf_counter() - began)
            return outcome

        with (
            patch.object(engine, "solve", counted),
            patch.object(planner, "solve", counted),
            patch.object(service, "run_planning", calculate),
            patch.object(Preset, "name", self.preset),
            patch.object(cp_model, "CpSolver", Preset),
            patch.object(planner.Tables, "day", timed(planner.Tables.day)),
            patch.object(planner.Tables, "latest", timed(planner.Tables.latest)),
            patch.object(planner.Tables, "earliest", timed(planner.Tables.earliest)),
            patch.object(planner.Tables, "trips", timed(planner.Tables.trips)),
        ):
            began = clock.perf_counter()
            version = service.replan(session, routing, now, TZ, reason="replay benchmark")
            seconds = clock.perf_counter() - began
        outcome: engine.PlanningOutcome = captured["outcome"]
        summary = version.summary
        return {
            "engine": self.engine,
            "preset": self.preset,
            "budget": self.budget,
            "reference": self.reference,
            "workers": self.workers,
            "now": now.astimezone(TZ).isoformat(),
            "published": version.state == "active",
            "status": summary["status"],
            "violations": len(outcome.violations),
            "violation_texts": outcome.violations[:3],
            "unplaced": len(outcome.unplaced_activities),
            "unplaced_titles": sorted(outcome.unplaced_activities),
            "unplanned_minutes": sum(outcome.unplanned_minutes.values()),
            "pending": [p.reason for p in outcome.pending],
            "questions": len(summary["questions"]),
            "journeys": dict(Counter(b.status.value for b in outcome.travel)),
            "solves": len(solves),
            "solve_detail": solves,
            "requests": {m: routing.requests[m] for m in MOTIVES},
            "profiles_needed": len(needs),
            "profiles_covered": len(routing.covered),
            "profiles_read": profiles.read - read,
            "tolerance_minutes": 0
            if outcome.result is None
            else sum(
                int((p.early + p.late).total_seconds() // 60) for _, _, p in outcome.result.passages
            ),
            "seconds": round(seconds, 2),
            "planner_seconds": round(captured["seconds"], 2),
            "tables_seconds": round(tables["seconds"], 2),
            "cpsat_seconds": round(Preset.seconds, 2),
        }

    def family(
        self, session: Session, number: int, family: Family, followers: list[Family]
    ) -> Iterator[dict[str, Any]]:
        """The rows of ``family`` on seed ``number``, then of each family that follows its
        published plan (``followers``), each in a transaction rolled back."""
        try:
            seed(session, number, family.tolerance)
            now = family.early(session, NOW) if family.early else NOW
            built = needed(session, ReplayRouting(self.timetable), now)
            profiles = ReplayProfiles(access_routing(session, ReplayRouting(self.timetable)), built)
            if self.engine == "new":
                profiles.build()
            change = family.late(session, now) if family.late else None
            yield {**self.plan(session, profiles, now, family.outage), "change": change}
            for follower in followers:
                nested = session.begin_nested()
                try:
                    change = follower.late(session, now) if follower.late else None
                    row = self.plan(session, profiles, now, follower.outage)
                    yield {**row, "family": follower.name, "change": change}
                finally:
                    nested.rollback()
        finally:
            session.rollback()


def run(
    engine_: Engine,
    timetable: Timetable,
    families: list[Family],
    seeds: list[int],
    feature_seeds: list[int],
    budgets: list[float],
    runs: int,
    workers: int,
    reference: bool,
    out: Path,
    planner_name: str = "current",
    preset: str = "shipped",
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with out.open("a", encoding="utf-8") as sink, Session(engine_) as session:
        for repeat in range(runs):
            for budget in budgets:
                bench = Bench(timetable, budget, workers, reference, planner_name, preset)
                for number in sorted(set(seeds) | set(feature_seeds)):
                    here = [
                        f for f in families if number in (feature_seeds if f.feature else seeds)
                    ]
                    followers = [f for f in here if f.previous]
                    alone = [f for f in here if not f.previous and f.name != "tolerance"]
                    if followers or FAMILIES["tolerance"] in here:
                        alone.append(FAMILIES["tolerance"])
                    for family in alone:
                        after = followers if family.name == "tolerance" else []
                        for measured in bench.family(session, number, family, after):
                            row = {
                                "family": family.name,
                                "instance": f"s{number}-k{LOCATED[number]}",
                                "run": repeat,
                                **measured,
                            }
                            rows.append(row)
                            sink.write(json.dumps(row, default=str) + "\n")
                            sink.flush()
                            print(_line(row), flush=True)
    return rows


def _line(row: dict[str, Any]) -> str:
    requests = "/".join(str(row["requests"][m]) for m in MOTIVES)
    return (
        f"{row['family']:<19} {row['instance']:<6} r{row['run']} {row['budget']:>5}s "
        f"{row['status']:<16} viol={row['violations']} unplaced={row['unplaced']} "
        f"min={row['unplanned_minutes']} solves={row['solves']} req={requests} "
        f"t={row['seconds']}s"
    )


# --- summary ----------------------------------------------------------------------------------


def _percentile(values: list[float], share: float) -> float:
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    return statistics.quantiles(ordered, n=100, method="inclusive")[round(share * 100) - 1]


def summarize(rows: list[dict[str, Any]]) -> str:
    """Per budget, per family then all together: calculations published, rejected by the
    validator and without solution; published plans placing everything; activities and
    minutes not placed (mean over the calculations with a plan); solves and requests by
    motive (means); total time (p50, p95, max)."""
    groups: dict[tuple[float, bool, str], list[dict[str, Any]]] = {}
    order = list(FAMILIES)
    for row in sorted(rows, key=lambda r: order.index(r["family"])):
        for name in (row["family"], "global"):
            groups.setdefault((row["budget"], row["reference"], name), []).append(row)
    lines = [
        "budget | famille | calculs | publiés | invalides | sans solution | tout placé | "
        "activités non placées | min non planifiées | résolutions moy./max | "
        "requêtes gps/manquante/compromise/couverte | temps p50/p95/max (s)",
    ]
    for (budget, reference, name), group in sorted(
        groups.items(), key=lambda g: (g[0][1], -g[0][0], g[0][2] == "global")
    ):
        n = len(group)
        planned = [r for r in group if r["status"] != "no_solution"]
        share = max(len(planned), 1)
        times = [r["seconds"] for r in group]
        requests = "/".join(f"{sum(r['requests'][m] for r in group) / n:.1f}" for m in MOTIVES)
        everything = sum(
            r["published"] and not r["unplaced"] and not r["unplanned_minutes"] for r in group
        )
        lines.append(
            f"{budget:g}{' (réf.)' if reference else ''} | {name} | {n} | "
            f"{sum(r['published'] for r in group)} | "
            f"{sum(r['status'] == 'invalid' for r in group)} | "
            f"{sum(r['status'] == 'no_solution' for r in group)} | {everything} | "
            f"{sum(r['unplaced'] for r in planned) / share:.1f} | "
            f"{sum(r['unplanned_minutes'] for r in planned) / share:.0f} | "
            f"{sum(r['solves'] for r in group) / n:.1f}/{max(r['solves'] for r in group)} | "
            f"{requests} | {_percentile(times, 0.5):.1f}/{_percentile(times, 0.95):.1f}/"
            f"{max(times):.1f}"
        )
    return "\n".join(lines)


# --- entry point ------------------------------------------------------------------------------


@contextmanager
def database(url: str) -> Iterator[Engine]:
    """A throw-away database on the test server (``TEMPO_TEST_DATABASE_URL``), dropped after."""
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    name = f"tempo_bench_{uuid.uuid4().hex[:12]}"
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    target = make_url(url).set(database=name).render_as_string(hide_password=False)
    try:
        upgrade_to_head(target)
        bench_engine = create_engine(target)
        try:
            yield bench_engine
        finally:
            bench_engine.dispose()
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _numbers(value: str) -> list[int]:
    return [int(v) for v in value.split(",") if v]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--families", default=",".join(FAMILIES))
    parser.add_argument("--seeds", type=_numbers, default=list(range(len(LOCATED))))
    parser.add_argument("--feature-seeds", type=_numbers, default=[0, 5])
    parser.add_argument("--budgets", default="30,20", help="CP-SAT seconds per solve")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--workers", type=int, default=8, help="CP-SAT workers")
    parser.add_argument(
        "--reference",
        type=float,
        nargs="?",
        const=120.0,
        default=None,
        help="feasibility reference: one run with this budget (at least 120 s per solve)",
    )
    parser.add_argument(
        "--engine", choices=("current", "new"), default="current", help="planner measured"
    )
    parser.add_argument(
        "--preset", choices=("shipped", "no-presolve", "full-hint"), default="shipped"
    )
    parser.add_argument("--out", type=Path, help="JSONL file (default: in the data folder)")
    parser.add_argument("--summarize", type=Path, help="only summarise an existing JSONL file")
    args = parser.parse_args(argv)
    if args.summarize:
        lines = args.summarize.read_text(encoding="utf-8").splitlines()
        print(summarize([json.loads(line) for line in lines if line]))
        return 0
    folder, url = (
        os.environ.get("TEMPO_BENCH_REPLAY_DIR"),
        os.environ.get("TEMPO_TEST_DATABASE_URL"),
    )
    if not folder or not url:
        parser.error("TEMPO_BENCH_REPLAY_DIR and TEMPO_TEST_DATABASE_URL are required")
    if args.reference is not None and args.reference < 120:
        parser.error("a reference solve lasts at least 120 s")
    families = [FAMILIES[name] for name in args.families.split(",")]
    budgets = [args.reference] if args.reference else [float(b) for b in args.budgets.split(",")]
    runs = 1 if args.reference else args.runs
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = args.out or Path(folder) / f"replay-{stamp}.jsonl"
    timetable = Timetable(Path(folder))
    began = clock.perf_counter()
    with database(url) as bench_engine:
        rows = run(
            bench_engine,
            timetable,
            families,
            args.seeds,
            args.feature_seeds,
            budgets,
            runs,
            args.workers,
            args.reference is not None,
            out,
            args.engine,
            args.preset,
        )
    report = summarize(rows) + f"\n\nDurée totale : {clock.perf_counter() - began:.0f} s"
    out.with_suffix(".txt").write_text(report + "\n", encoding="utf-8")
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
