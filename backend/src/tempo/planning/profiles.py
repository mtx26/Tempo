"""Travel profiles (ARCHITECTURE.md §7-§8, table ``travel_profile``): the journeys the planner
reads instead of asking MOTIS for each trip.

- One whole-day search of the static timetable (``itinerary.search``, access points through
  ``AccessRouting``) per date of the planning horizon and ordered pair of places used that day
  (``useful_places``), or leaving a place used the day before (no return is invented: the first
  journey of a day leaves from where the previous one ended), stored as answered. Reading
  applies the routing's own acceptance and ranking (``itinerary.TravelProfile``): transport
  preferences are evaluated on reading, so changing one needs no request.
- A row is valid for the timetable MOTIS serves (``feed_version``) and for its
  ``context_hash``: routing identity of both places (coordinates, MOTIS stop), access regimes of
  that day (temporary access points included) and door-to-door limit. Any change of these
  makes the profile absent, never wrong; the worker builds what is missing (``wanted``,
  ``missing``) and removes what no longer matches (``prune``).
- Versions: only the timetable MOTIS serves is kept. When the worker knows it (MOTIS answers
  ``/metrics``), each round first deletes the rows of any other version (``prune``); a pair
  still absent is routed directly. When MOTIS is down, nothing is deleted and the stored
  profiles stay readable: the theoretical timetable in cache. Reading never asks MOTIS. Real
  time and the phone position are never stored.
"""

import json
from collections.abc import Callable, Container
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Text, and_, delete, false, not_, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from tempo.db.models import ActivityRow, TravelProfileRow
from tempo.db.store import (
    attended_classes,
    declared_stays,
    digest,
    get_setting,
    place_directory,
    residence_alternation,
)
from tempo.timeutil import end_of_day, local_midnight, utc
from tempo.transport.access import AccessRouting
from tempo.transport.itinerary import (
    Answer,
    TravelProfile,
    TripQuery,
    answer_from_payload,
    answer_payload,
)
from tempo.transport.places import Coordinates, Place

type Key = tuple[str, str, date]
"""Origin place id, destination place id, service date."""


@dataclass(frozen=True, slots=True)
class Wanted:
    """A profile the planning horizon needs, with the search that builds it."""

    origin: Place
    destination: Place
    day: date
    context: str
    query: TripQuery


def day_query(origin: Place, destination: Place, day: date, tz: ZoneInfo) -> TripQuery:
    """Every departure of the local ``day`` (arrivals up to the door-to-door limit after it),
    on the static timetable: one whole-window search."""
    start = local_midnight(day, tz)
    return TripQuery(
        origin.coordinates,
        destination.coordinates,
        depart_after=start,
        span=utc(end_of_day(day, tz)) - utc(start),
        realtime=False,
    )


def context_hash(routing: AccessRouting, query: TripQuery) -> str:
    """What the answers of ``query`` depend on besides the timetable: both routing identities,
    the access regimes over the query's departures and arrivals, and the door-to-door limit."""
    dep_min, dep_max, arr_min, arr_max = query.bounds(routing.max_journey)

    def identity(point: Coordinates) -> list[Any]:
        return [point.lat, point.lon, point.stop_id]

    def regimes(point: Coordinates, start: datetime, end: datetime) -> list[Any]:
        return [
            [
                None
                if access is None
                else [
                    access.place.name,
                    access.point.name,
                    identity(access.point.coordinates),
                    access.duration.total_seconds(),
                ],
                utc(lower).isoformat(),
                utc(upper).isoformat(),
            ]
            for access, lower, upper in routing.regimes(point, start, end)
        ]

    return digest(
        json.dumps(
            [
                identity(query.origin),
                identity(query.destination),
                regimes(query.origin, dep_min, dep_max),
                regimes(query.destination, arr_min, arr_max),
                routing.max_journey.total_seconds(),
            ]
        )
    )


def useful_places(session: Session, days: list[date], tz: ZoneInfo) -> dict[date, list[Place]]:
    """Places used on each day: residences of the day (both on a change day), planned
    locations, places of the attended classes and of the activities with a journey whose
    window meets the day (a flexible one may be placed on any day of its window)."""
    if not days:
        return {}
    directory = place_directory(session)
    alternation = residence_alternation(session, directory, tz)
    stays = declared_stays(session, directory, tz)
    first, last = local_midnight(days[0], tz), end_of_day(days[-1], tz)
    lessons = [
        (lesson.start, lesson.end, place)
        for lesson in attended_classes(session, first, last)
        if (place := directory.resolve(lesson.location)) is not None
    ]
    activities = [
        (row.earliest_start_at, row.latest_end_at, place)
        for row in session.scalars(
            select(ActivityRow).where(
                ActivityRow.status == "active",
                ActivityRow.duration_minutes.is_not(None),
                ActivityRow.place_id.is_not(None),
                ActivityRow.remote.is_(False),
                ActivityRow.all_day.is_(False),
                ActivityRow.latest_end_at > first,
                ActivityRow.earliest_start_at < last,
            )
        )
        if (place := directory.get(row.place_id)) is not None
    ]
    located = [(s.start, s.end, s.place) for s in stays] + lessons + activities
    found: dict[date, list[Place]] = {}
    for day in days:
        start, end = utc(local_midnight(day, tz)), utc(end_of_day(day, tz))
        places = list(alternation.residences_on(day)) if alternation else []
        places += [
            place for begin, finish, place in located if utc(begin) < end and start < utc(finish)
        ]
        found[day] = list(dict.fromkeys(places))
    return found


def wanted(
    session: Session, routing: AccessRouting, now: datetime, tz: ZoneInfo, last_day: date
) -> dict[Key, Wanted]:
    """Profiles of every ordered pair of places used on each date of the planning horizon that
    the served timetable covers, the origin possibly a place used the day before or, besides
    the residences, on the last earlier day that used one (where the chain may have left the
    user), nearest dates first."""
    today = now.astimezone(tz).date()
    horizon = int(get_setting(session, "horizon_days"))
    final = min((now + timedelta(days=horizon)).astimezone(tz).date(), last_day)
    days = [today + timedelta(days=n) for n in range(-1, (final - today).days + 1)]
    used = useful_places(session, days, tz)
    alternation = residence_alternation(session, place_directory(session), tz)
    homes = {p.id for p in alternation.residences} if alternation else set()
    found: dict[Key, Wanted] = {}
    visited = [p for p in used[days[0]] if p.id not in homes]
    for day, places in list(used.items())[1:]:
        before = used[day - timedelta(days=1)]
        for origin in dict.fromkeys(places + before + visited):
            for destination in places:
                if origin == destination:
                    continue
                query = day_query(origin, destination, day, tz)
                found[(origin.id, destination.id, day)] = Wanted(
                    origin, destination, day, context_hash(routing, query), query
                )
        visited = [p for p in places if p.id not in homes] or visited
    return found


def _key(item: Wanted) -> tuple[str, str, date, str]:
    return (item.origin.id, item.destination.id, item.day, item.context)


_COLUMNS = (
    TravelProfileRow.origin_place_id,
    TravelProfileRow.destination_place_id,
    TravelProfileRow.service_date,
    TravelProfileRow.context_hash,
)


def prune(session: Session, version: str, needed: dict[Key, Wanted]) -> int:
    """Delete every row of another timetable version, and what the served one no longer needs
    (another context, a past date, a pair no longer used)."""
    keys = [_key(item) for item in needed.values()]
    kept = (
        and_(TravelProfileRow.feed_version == version, tuple_(*_COLUMNS).in_(keys))
        if keys
        else false()
    )
    removed = session.execute(delete(TravelProfileRow).where(not_(kept)))
    return int(getattr(removed, "rowcount", 0) or 0)


def missing(session: Session, version: str, needed: dict[Key, Wanted]) -> list[Wanted]:
    """Needed profiles the served version does not hold yet, nearest dates first."""
    stored = {
        tuple(row)
        for row in session.execute(
            select(*_COLUMNS).where(TravelProfileRow.feed_version == version)
        )
    }
    return sorted(
        (item for item in needed.values() if _key(item) not in stored),
        key=lambda item: (item.day, item.origin.id, item.destination.id),
    )


def store(
    session: Session, version: str, item: Wanted, answers: list[Answer], now: datetime
) -> None:
    session.execute(
        insert(TravelProfileRow)
        .values(
            feed_version=version,
            origin_place_id=item.origin.id,
            destination_place_id=item.destination.id,
            service_date=item.day,
            context_hash=item.context,
            journeys=[answer_payload(answer) for answer in answers],
            computed_at=now,
        )
        .on_conflict_do_nothing()
    )


type Reader = Callable[[AccessRouting, Place, Place, date], TravelProfile | None]


def reader(
    session: Session, first: date, last: date, tz: ZoneInfo, skip: Container[object] = ()
) -> Reader:
    """The stored profiles of the dates ``first`` to ``last`` read in one query, each decoded
    when it is asked for: the journeys of a day from an origin to a destination, if they were
    searched in the current context; None: absent, or in ``skip`` (route it directly). Only one
    timetable version is stored (``prune``)."""
    stored = {
        (origin, destination, day, context): raw
        for origin, destination, day, context, raw in session.execute(
            select(*_COLUMNS, TravelProfileRow.journeys.cast(Text)).where(
                TravelProfileRow.service_date.between(first, last)
            )
        )
    }

    def read(
        routing: AccessRouting, origin: Place, destination: Place, day: date
    ) -> TravelProfile | None:
        if (origin.id, destination.id, day) in skip:
            return None
        query = day_query(origin, destination, day, tz)
        raw = stored.get((origin.id, destination.id, day, context_hash(routing, query)))
        if raw is None:
            return None
        return TravelProfile(
            origin.coordinates,
            destination.coordinates,
            tuple(answer_from_payload(answer) for answer in json.loads(raw)),
            routing.max_journey,
        )

    return read


def profile(
    session: Session,
    routing: AccessRouting,
    origin: Place,
    destination: Place,
    day: date,
    tz: ZoneInfo,
) -> TravelProfile | None:
    """One stored profile (``reader`` of its date)."""
    return reader(session, day, day, tz)(routing, origin, destination, day)
