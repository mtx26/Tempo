"""Following the next outbound trip (``departure_check``): re-check it from the phone's
CURRENT position with live routing and notify the user when they must leave now / earlier, are
at risk or late; follow the ride on board, its connections and its end; ask whether the user
goes to a class they are not leaving for. ``refresh_travel`` records MOTIS's current view of the
published journeys. Moved out of ``worker.jobs`` (issue #10)."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from tempo.const import (
    DEPARTURE_LOOKAHEAD,
    LEFT_PLACE_RADIUS_M,
    LIA_THREAD,
    ON_BOARD_RADIUS_M,
    QUESTION_CHOICES,
    TRAVEL_REFRESH_FAR,
    TRAVEL_REFRESH_HORIZON,
    TRAVEL_REFRESH_NEAR,
    VEHICLE_SLACK,
)
from tempo.db.models import (
    ActivityRow,
    NotificationRow,
    PlaceRow,
    PlanItemRow,
)
from tempo.db.store import (
    TripNotice,
    access_routing,
    attended,
    close_trips,
    digest,
    get_setting,
    notify,
    notify_trip,
    phone_position,
    place_directory,
    replan_request,
    request_replan,
    set_setting,
    trip_conditions,
)
from tempo.domain.ops import given_at
from tempo.planning.engine import under_way
from tempo.planning.service import (
    lock_replan,
)
from tempo.timeutil import utc
from tempo.transport.access import around, published_access
from tempo.transport.departure import (
    DepartureAdvice,
    DepartureStatus,
    check_departure,
    checked_position,
    planned_ride,
)
from tempo.transport.itinerary import (
    Objective,
    TripQuery,
    find_trips,
    journey_notes,
    journey_payload,
    leg_payload,
    ride_name,
)
from tempo.transport.location import (
    LocatedEvent,
    PhonePosition,
    PositionStatus,
    assess_position,
    is_at,
    place_at,
    same_place,
)
from tempo.transport.motis import Vehicle
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import (
    STREET_MODES,
    BrokenChangeError,
    Journey,
    RoutingProvider,
    RoutingRefusedError,
    RoutingUnavailableError,
)
from tempo.worker.jobs import JobError, Sessions

logger = logging.getLogger(__name__)

ALERT_STATUSES = frozenset(
    {
        DepartureStatus.LEAVE_NOW,
        DepartureStatus.LEAVE_EARLIER,
        DepartureStatus.AT_RISK,
        DepartureStatus.LATE,
        DepartureStatus.IMPOSSIBLE,
    }
)
"""The statuses the user hears about as soon as they appear. An unknown position or routing is
said by the trip's notification, which then follows the published plan (user's request of
10/12: fewer notifications)."""
REPLAN_STATUSES = frozenset(
    {
        DepartureStatus.LEAVE_EARLIER,
        DepartureStatus.AT_RISK,
        DepartureStatus.LATE,
        DepartureStatus.IMPOSSIBLE,
    }
)
"""Statuses reached only from a fresh phone position: away from the planned origin, the plan
is computed again from where the user really is."""
HELD_STATUSES = REPLAN_STATUSES - {DepartureStatus.LEAVE_EARLIER}
"""No journey from the phone keeps the margin: said only once the planned ride is missed
(``planned_ride``)."""

COMPROMISED = "Trajet compromis. Tempo vérifie les alternatives."
"""What the user is told of a compromised journey, until it runs again or is planned anew."""

Vehicles = Callable[[Coordinates, datetime, float, timedelta], tuple[Vehicle, ...]]
"""The vehicles near a point at a time (``MotisClient.vehicles``)."""


def refresh_travel(sessions: Sessions, fetch: Callable[[str], Journey], now: datetime) -> int:
    """Record MOTIS's current view of the published journeys (``plan_item.observed`` only:
    their times, places and status are the plan's)."""
    with sessions() as session:
        trips = {
            (row.id, row.version_id): row.trip
            for row in session.scalars(select(PlanItemRow).where(PlanItemRow.kind == "travel"))
        }
        buffer = timedelta(minutes=int(get_setting(session, "buffer_minutes")))
        next_trip = _followed(session, now)
        followed = None if next_trip is None else next_trip.id
    # MOTIS is queried outside any transaction; a journey is updated only if not republished.
    updates = {
        key: _observe(trip, fetch, now, buffer, followed=key[0] == followed)
        for key, trip in trips.items()
        if _refresh_due(trip, now)
    }
    if not updates:
        return 0
    recorded = 0
    with sessions.begin() as session:
        lock_replan(session)
        for (identifier, version_id), (patch, messages, disrupted) in updates.items():
            row = session.get(PlanItemRow, identifier)
            if row is None or row.version_id != version_id:
                continue
            trip = row.trip
            if trip.get("refresh_attempt_at", "") >= patch["refresh_attempt_at"]:
                continue
            row.observed = {**(row.observed or {}), **patch}
            recorded += 1
            if patch["refresh_status"] == "checked":  # running again: no longer said compromised
                for told in session.scalars(
                    select(NotificationRow).where(
                        NotificationRow.kind == "transport",
                        NotificationRow.resolved_at.is_(None),
                        NotificationRow.dedupe_key.startswith(
                            f"transport:{digest(trip['itinerary_id'])}:", autoescape=True
                        ),
                        NotificationRow.message.contains(COMPROMISED, autoescape=True),
                    )
                ):
                    told.resolved_at = now
                    told.acknowledged_at = told.acknowledged_at or now
            if messages:
                message = "\n".join(dict.fromkeys(messages))
                notify(
                    session,
                    "transport",
                    f"Trajet vers {trip['destination_name']}",
                    message,
                    # One per trip on the phone (``notification_tag``): a new notice replaces
                    # the previous one (user's request of 11/12).
                    f"transport:{digest(trip['itinerary_id'])}:{digest(message)}",
                )
            if disrupted and replan_request(session) is None:
                request_replan(session, now, "transport")
    return recorded


def _refresh_due(trip: dict[str, Any], now: datetime) -> bool:
    """A native itinerary not over yet, within the refresh horizon, not checked too recently
    (every minute close to the departure, then every five minutes)."""
    if not trip.get("itinerary_id"):
        return False
    start = datetime.fromisoformat(trip["start"])
    arrival = (trip.get("observed") or {}).get("arrival") or trip["end"]
    if datetime.fromisoformat(arrival) <= now or start - now > TRAVEL_REFRESH_HORIZON:
        return False
    interval = TRAVEL_REFRESH_NEAR if start - now <= DEPARTURE_LOOKAHEAD else TRAVEL_REFRESH_FAR
    checked = trip.get("refresh_attempt_at")
    return not checked or now - datetime.fromisoformat(checked) >= interval


def _observe(
    trip: dict[str, Any],
    fetch: Callable[[str], Journey],
    now: datetime,
    buffer: timedelta,
    *,
    followed: bool,
) -> tuple[dict[str, Any], list[str], bool]:
    """MOTIS's current view of a planned itinerary: the patch of the trip, the news for the
    user, and whether the trip is newly compromised (``_compromised``). Compromised (user's
    decisions of 19/12 and 22/12, issue #18): a cancelled ride, and a lateness past the arrival
    margin or a change no longer possible, except for the journey the departure check follows
    (``followed``, ``_followed``), whose lateness and missed change are the check's alone (rule
    of 15/12), never told twice. A ride ahead of the published departure never is. Only an
    outbound journey has an arrival margin: a way back is compromised by a cancellation or a
    broken change, never by its lateness (user's decisions of 19/12 and 22/12)."""
    patch: dict[str, Any] = {"refresh_attempt_at": now.isoformat(), "refresh_status": "unavailable"}
    try:
        # MOTIS answers between transport points: the published access legs surround it again,
        # door to door as published (never the access points saved since).
        journey = around(fetch(trip["itinerary_id"]), *published_access(trip.get("legs", [])))
    except BrokenChangeError as broken:
        # A cancellation compromises even the followed journey; its missed change does not.
        if followed and not broken.cancelled:
            return patch, [], False
        return _compromised(patch, trip, [])
    except (RoutingUnavailableError, RoutingRefusedError):
        return patch, [], False
    observed = journey_payload(journey, operator_key="agency")
    outbound = not trip.get("returning")
    disrupted = any(leg.cancelled for leg in journey.legs) or (
        not followed and outbound and journey.arrival + buffer > datetime.fromisoformat(trip["end"])
    )
    previous = trip.get("observed") or trip
    # As for the departure alerts (0.16.6), the notices and line delays stay in the journey's
    # description, never in a notification: the user never asked for them (11/12); only a new
    # platform and a compromised journey are notified.
    messages: list[str] = []
    for before, after in zip(
        (leg for leg in previous.get("legs", []) if leg.get("trip_id")),
        (leg for leg in observed["legs"] if leg.get("trip_id")),
        strict=False,
    ):
        for field in ("departure_track", "arrival_track"):
            if after.get(field) and after[field] != before.get(field):
                messages.append(
                    f"{after.get('line') or after['mode']} : nouveau quai {after[field]}."
                )
    margin = (
        int((datetime.fromisoformat(trip["event_start"]) - journey.arrival).total_seconds())
        if outbound and trip.get("event_start")
        else None
    )
    patch.update(
        refresh_status="checked",
        observed={"checked_at": now.isoformat(), **observed, "arrival_margin_seconds": margin},
    )
    return _compromised(patch, trip, messages) if disrupted else (patch, messages, False)


def _compromised(
    patch: dict[str, Any], trip: dict[str, Any], messages: list[str]
) -> tuple[dict[str, Any], list[str], bool]:
    """``patch`` of a compromised trip: told and a re-plan requested once per itinerary while
    the journey stays published (``observed.compromised``, the itinerary found compromised,
    ``service._write_journey``)."""
    newly = trip.get("compromised") != trip["itinerary_id"]
    patch.update(refresh_status="disrupted", compromised=trip["itinerary_id"])
    told = [COMPROMISED] if newly else []
    return patch, messages + told, newly


@dataclass(frozen=True, slots=True)
class _Trip:
    start: datetime
    end: datetime
    departure: datetime | None
    destination: Place
    title: str
    event_start: datetime
    """Official start of the commitment (never shifted by the class tolerance)."""
    origin: str
    """Place id the journey leaves from (``gps``: the phone position at planning time)."""
    serves: tuple[str, ...]
    """The events it leaves and reaches (a direct journey between two activities: both)."""
    legs: list[dict[str, Any]]
    """The planned journey (``journey_payload``), as MOTIS last observed it when it did."""
    refreshed: datetime | None = None
    """The departure of the journey as MOTIS last observed it (``observed``), when it did."""
    under_way: bool = False
    """The journey of a planned location the user is already on the way to
    (``engine.heading_journey``): followed on board, never a departure alert."""


def _followed(session: Session, now: datetime) -> PlanItemRow | None:
    """The journey the departure check follows: the first outbound one leaving within
    ``DEPARTURE_LOOKAHEAD`` and not over (ways back to the base, whichever it is, have no
    commitment to reach in time)."""
    rows = session.scalars(
        select(PlanItemRow)
        .where(
            PlanItemRow.kind == "travel",
            PlanItemRow.end_at > now,
            PlanItemRow.start_at <= now + DEPARTURE_LOOKAHEAD,
        )
        .order_by(PlanItemRow.start_at, PlanItemRow.end_at)
    )
    return next((row for row in rows if not row.trip.get("returning")), None)


def _next_outbound(session: Session, now: datetime) -> _Trip | None:
    row = _followed(session, now)
    if row is None:
        return None
    trip = row.trip
    departure = trip.get("departure")
    refreshed = (trip.get("observed") or {}).get("departure")
    return _Trip(
        row.start_at,
        row.end_at,
        None if departure is None else datetime.fromisoformat(departure),
        Place(
            trip["destination"],
            trip["destination_name"],
            _coordinates(session, trip["destination"]),
        ),
        trip.get("event_title") or trip["destination_name"],
        datetime.fromisoformat(trip.get("event_start") or trip["end"]),
        trip["origin"],
        tuple(trip.get("serves", ())),
        list((trip.get("observed") or trip).get("legs") or ()),
        None if refreshed is None else datetime.fromisoformat(refreshed),
        under_way=under_way(trip["origin"], row.anchor),
    )


def _coordinates(session: Session, place_id: str) -> Coordinates:
    row = session.get(PlaceRow, place_id)
    if row is None:
        raise JobError(f"place {place_id} disappeared")
    return row.coordinates


def _origin(session: Session, trip: _Trip) -> Coordinates | None:
    """Where the journey leaves from; None from the phone position (``gps``) or from a place
    deleted since the plan, then checked as from ``gps`` (review of issue #6)."""
    row = None if trip.origin == "gps" else session.get(PlaceRow, trip.origin)
    return None if row is None else row.coordinates


def _follow_phone_place(session: Session, fresh: PhonePosition | None, now: datetime) -> None:
    """The plan is computed again as soon as the fresh phone position (``fresh``) reaches a
    known place away from the last one reached (decision of 09/12; the first one ever seen is
    only recorded), whatever the time of the next commitment: the planner leaves from that
    place, not before now (``PlanningInput.reached``). Places that count as one
    (``same_place``, such as the buildings of a campus) are no change."""
    if fresh is None:
        return
    directory = place_directory(session)
    place = place_at(fresh, directory.places)
    last = get_setting(session, "phone_place")
    before = None if last is None else directory.get(last["id"])
    if place is None or (before is not None and same_place(place.coordinates, before.coordinates)):
        return
    set_setting(session, "phone_place", {"id": place.id, "at": now.isoformat()})
    if last is not None:  # the first place seen is no change
        request_replan(session, now, "place")


def _ask_attendance(
    session: Session,
    lesson: ActivityRow,
    message: str,
    now: datetime,
    tz: ZoneInfo,
    trip: str | None = None,
) -> None:
    """Ask once whether the user goes to this class (user's request of 11/12): the question
    (``attendance``) is answered on the phone, to Lia, as if told to her (Home Assistant). Due
    at the start of the class: the order in which Lia reviews the questions (#36). Asked by the
    notification of ``trip`` (``_carried``, user's decision of 22/12, issue #6), it is never
    handed to Lia; answered there, it is closed and never asked again."""
    key = f"attendance:{lesson.id}"
    if session.scalar(select(NotificationRow.id).where(NotificationRow.dedupe_key == key)):
        return
    start = lesson.earliest_start_at
    subject = {"type": "attendance", "activity": str(lesson.id)}
    notify(
        session,
        "attendance",
        f"{lesson.title} à {_hm(start, tz)}",
        message,
        key,
        due_at=start,
        subject=subject if trip is None else subject | {"trip": trip},
    )
    if trip is not None:  # handed to the trip's notification
        session.execute(
            update(NotificationRow)
            .where(NotificationRow.dedupe_key == key)
            .values(acknowledged_at=now)
        )


def _carried(session: Session, trip: str, left: datetime | None = None) -> dict[str, Any] | None:
    """The question the notification of ``trip`` asks while it is open (``_ask_attendance``):
    its thread, text and choices. Locked: a press closing it meanwhile is seen. Closed once the
    phone is seen away from the origin (``left``: when): « tu n'es pas parti » no longer holds
    (#61)."""
    row = session.scalar(
        select(NotificationRow)
        .where(
            NotificationRow.kind == "attendance",
            NotificationRow.resolved_at.is_(None),
            NotificationRow.subject.contains({"trip": trip}),
        )
        .with_for_update()
    )
    if row is None:
        return None
    if left is not None:
        row.resolved_at = left
        return None
    choices = [*QUESTION_CHOICES["attendance"]]
    return {"thread": f"{LIA_THREAD}{row.id}", "text": row.message, "choices": choices}


def _classes(
    session: Session, start: datetime, end: datetime
) -> list[tuple[ActivityRow, datetime, datetime]]:
    """The classes with a place the user attends over ``[start, end)``, by attended start."""
    return sorted(
        (
            item
            for item in attended(session, start, end)
            if item[0].kind == "class" and item[0].place_id
        ),
        key=lambda item: item[1],
    )


def _ask_if_leaving(
    session: Session, fresh: PhonePosition | None, now: datetime, tz: ZoneInfo
) -> None:
    """The phone (``fresh``: its fresh position), at the place of a class of the day still to
    come since today (the last known place it reached), is now ``LEFT_PLACE_RADIUS_M`` away
    from it: « tu vas encore au cours ? ». A class under way counts: the user leaves it before
    its end."""
    last = get_setting(session, "phone_place")
    if last is None or fresh is None:
        return
    today = now.astimezone(tz).date()
    if datetime.fromisoformat(last["at"]).astimezone(tz).date() != today:
        return
    tomorrow = datetime.combine(today + timedelta(days=1), time(), tz)
    lesson = next((row for row, *_ in _classes(session, now, tomorrow)), None)
    place = None if lesson is None else session.get(PlaceRow, lesson.place_id)
    before = session.get(PlaceRow, last["id"])
    if (
        lesson is not None
        and place is not None
        and before is not None
        and same_place(place.coordinates, before.coordinates)
        and fresh.coordinates.distance_m(place.coordinates) > LEFT_PLACE_RADIUS_M
    ):
        message = f"Tu as quitté {place.name}. Tu vas encore au cours ?"
        _ask_attendance(session, lesson, message, now, tz)


def _ask_if_not_leaving(
    session: Session, trip: _Trip, identity: str, now: datetime, tz: ZoneInfo
) -> None:
    """Too late for a class and the fresh phone position still where its journey leaves from
    (``departure_job``): « tu vas au cours ? », asked by the trip's notification (issue #6)."""
    lesson = next(
        (
            row
            for row, start, _ in _classes(
                session, trip.event_start, trip.event_start + timedelta(minutes=1)
            )
            if start == trip.event_start and row.place_id == trip.destination.id
        ),
        None,
    )
    if lesson is not None:
        message = "Tu n'es pas parti. Tu vas au cours ?"
        _ask_attendance(session, lesson, message, now, tz, identity)


def _uses_position(check: dict[str, Any]) -> bool:
    """Whether a re-plan at the time of this departure check leaves from the phone position:
    the planner uses it from ``DEPARTURE_LOOKAHEAD`` before the commitment
    (``engine.first_origin``), later than the check of a longer journey begins."""
    return (
        bool(check)
        and datetime.fromisoformat(check["event_start"])
        - datetime.fromisoformat(check["checked_at"])
        <= DEPARTURE_LOOKAHEAD
    )


def departure_job(
    sessions: Sessions,
    routing: RoutingProvider,
    now: datetime,
    tz: ZoneInfo,
    vehicles: Vehicles | None = None,
) -> str | None:
    with sessions() as session:
        position = phone_position(session)
        # Places, questions and the vehicle search need a recent and precise position; the
        # departure check judges the position itself (``check_departure``).
        fresh = position if assess_position(position, now) is PositionStatus.FRESH else None
        _follow_phone_place(session, fresh, now)
        _ask_if_leaving(session, fresh, now, tz)
        session.commit()  # never holds ``replan_state`` during the routing below
        trip = _next_outbound(session, now)
        if trip is None:
            close_trips(session, now)
            return _close(session, None)
        round_ = _round(session, trip, position, fresh, now, tz)
        close_trips(session, now, round_.identity)
        session.commit()  # before the routing below: no notification stays locked meanwhile
        if _ended(session, round_.identity, trip.event_start):
            return _close(session, DepartureStatus.ON_BOARD.value)
        # On board, the phone is no longer asked for its position (user's request of 11/12):
        # the ride stays followed until a fresh position updates it.
        if round_.was_aboard and round_.same_trip and fresh is None:
            return DepartureStatus.ON_BOARD.value
        seen = get_setting(session, "vehicle_sighting")
        vehicle = _vehicle(vehicles, trip, fresh, round_.at_origin, seen)
        planned_left = (
            vehicle is not None
            and fresh is not None
            and vehicle.trip_id in _rides_left(trip, utc(fresh.observed_at))
        )
        if _follow_if_on_board(session, routing, round_, vehicle, seen, planned_left):
            session.commit()
            return DepartureStatus.ON_BOARD.value
        if trip.under_way:  # already left: nothing to tell before the ride is found
            return _close(session, None)
        # Seen once with a ride of the planned journey that has left: on board but for the
        # second place, nothing new is said meanwhile (issue #4).
        if planned_left and round_.same_trip:
            session.commit()
            return str(round_.previous["status"])
        return _check_and_tell(session, routing, round_)


@dataclass(frozen=True, slots=True)
class _Round:
    """What one round of the departure check knows of the trip it follows and of the phone."""

    trip: _Trip
    identity: str
    """One trip per commitment, whatever the end of its block (class tolerance, re-plans): an
    activity the planner may move keeps its trip when it is moved (10/12)."""
    movable: str | None
    """The activity of the flexible session the trip reaches (``_movable``)."""
    previous: dict[str, Any]
    """The state the previous round left (``departure_check``), empty without one."""
    was_aboard: bool
    same_trip: bool
    position: PhonePosition | None
    fresh: PhonePosition | None
    """The position when recent and precise enough (``assess_position``)."""
    origin: Coordinates | None
    at_origin: bool | None
    """Whether the phone is where the journey leaves from; None when either is unknown."""
    now: datetime
    tz: ZoneInfo


def _round(
    session: Session,
    trip: _Trip,
    position: PhonePosition | None,
    fresh: PhonePosition | None,
    now: datetime,
    tz: ZoneInfo,
) -> _Round:
    movable = _movable(session, trip, tz)
    previous = get_setting(session, "departure_check") or {}
    origin = _origin(session, trip)
    return _Round(
        trip=trip,
        identity=trip.event_start.astimezone(tz).isoformat() if movable is None else movable,
        movable=movable,
        previous=previous,
        was_aboard=previous.get("status") == DepartureStatus.ON_BOARD,
        same_trip=previous.get("event_start") == trip.event_start.isoformat(),
        position=position,
        fresh=fresh,
        origin=origin,
        at_origin=None if position is None or origin is None else is_at(position, origin),
        now=now,
        tz=tz,
    )


def _close(session: Session, status: str | None) -> str | None:
    """No departure check shown: no trip to follow, over, or already left."""
    set_setting(session, "departure_check", None)
    session.commit()
    return status


def _follow_if_on_board(
    session: Session,
    routing: RoutingProvider,
    round_: _Round,
    vehicle: Vehicle | None,
    seen: dict[str, Any] | None,
    planned_left: bool,
) -> bool:
    """Whether the user is on board and the ride is followed (``_follow_ride``). On board once
    seen in the same vehicle in two places (user's request of 11/12): never for one passing by,
    nor while waiting at a stop (``_inside``). The first place seen with a vehicle stays with
    the worker: never shown (``catalog._gps``)."""
    fresh = round_.fresh
    if vehicle is None or fresh is None:  # none seen: nor is the sighting kept (``_sighting``)
        set_setting(session, "vehicle_sighting", _sighting(seen, None, None))
        return False
    # Taken in the vehicle: once on board in it, every position with it; before, only one
    # taken once it has left the stop the phone is at (``_inside``).
    aboard = (
        fresh.coordinates
        if _inside(vehicle, fresh)
        or (round_.was_aboard and (seen or {}).get("trip_id") == vehicle.trip_id)
        else None
    )
    sighting = _sighting(seen, vehicle, aboard)
    set_setting(session, "vehicle_sighting", sighting)
    # Already on board, the next ride of the planned journey (left: ``_vehicle``) needs no
    # second place.
    if (
        aboard is None
        or sighting is None
        or not (
            aboard.distance_m(Coordinates(sighting["lat"], sighting["lon"]))
            > max(ON_BOARD_RADIUS_M, fresh.accuracy_m)
            or (round_.was_aboard and planned_left)
        )
    ):
        return False
    onward = _journey_on(session, routing, round_.trip, vehicle, round_.tz)
    if onward is None:
        return False
    # Where the vehicle goes next, for the journey of a planned location the user is on the way
    # to (``planning.service._heading``), with the position it was found with.
    stop = vehicle.next_stop
    ride = {
        "next_stop": {"lat": stop.lat, "lon": stop.lon, "stop_id": stop.stop_id},
        "arrival": vehicle.arrival.isoformat(),
        "seen": fresh.observed_at.isoformat(),
    }
    set_setting(session, "vehicle_sighting", {**sighting, "ride": ride})
    _follow_ride(session, round_.trip, vehicle, onward, round_.identity, round_.now, round_.tz)
    return True


def _check_and_tell(session: Session, routing: RoutingProvider, round_: _Round) -> str:
    """The departure checked again, what it asks (a new plan, « tu vas au cours ? ») and the
    notification of the trip."""
    trip, now = round_.trip, round_.now
    advice, held = _check(session, routing, round_)
    state = _check_state(trip, now, advice)
    # The plan has no journey for this trip (none ran when it was computed) and one is found
    # now: planned again, said once per state of the trip.
    found = (
        trip.departure is None
        and advice.journey is not None
        and (round_.previous.get("event_start"), round_.previous.get("status"))
        != (state["event_start"], state["status"])
    )
    if (found or _replans(round_, advice, held, state)) and replan_request(session) is None:
        request_replan(session, now, "departure")
    set_setting(session, "departure_check", state)
    # Late because the planned bus itself is: no question while it is still to come
    # (user's decision of 15/12, issue #5).
    if (
        advice.status in (DepartureStatus.LATE, DepartureStatus.IMPOSSIBLE)
        and round_.fresh is not None
        and round_.at_origin
        and held is None
        # Only once a planned departure has passed: before it, or without one (no journey
        # when the plan was computed), « tu n'es pas parti » would be false: a ride cancelled
        # or late makes the trip late while the user is still in time to leave.
        and trip.departure is not None
        and utc(now) >= utc(trip.departure)
    ):
        _ask_if_not_leaving(session, trip, round_.identity, now, round_.tz)
    notify_trip(session, round_.identity, _notice(session, round_, advice), now, trip.event_start)
    session.commit()
    return advice.status.value


def _check(
    session: Session, routing: RoutingProvider, round_: _Round
) -> tuple[DepartureAdvice, Journey | None]:
    """The departure checked from the phone with live routing, and the planned ride still
    caught when it holds the trip (``planned_ride``)."""
    trip, position, origin = round_.trip, round_.position, round_.origin
    # The outbound block ends at the commitment start (the margin is inside the block).
    buffer = timedelta(minutes=int(get_setting(session, "buffer_minutes")))
    target = LocatedEvent(trip.end, trip.end + timedelta(minutes=1), trip.destination)
    door_to_door = access_routing(session, routing)
    # At the origin of the journey and no nearer its stop (when known): from the place, as
    # the plan (user's decision of 19/12, issue #6); the phone position elsewhere.
    here = (
        position
        if position is None or origin is None
        else checked_position(position, trip.legs, origin)
    )
    advice = check_departure(
        target,
        here,
        door_to_door,
        now=round_.now,
        buffer=buffer,
        planned_departure=trip.departure,
        # The conditions the model applied to the planned journey (its planned origin, the
        # events it serves), whatever the phone position.
        preference=trip_conditions(session, round_.tz).scorer(
            trip.origin, trip.destination.id, trip.serves
        ),
    )
    # The planned ride is missed only once it has left (issue #4): while it may still be
    # caught and gets there in time, no lateness, no question and no new plan; the user is
    # told to leave now for it. Too late itself, its lateness is said at once.
    held = (
        planned_ride(door_to_door, trip.legs, here, origin, trip.destination.coordinates)
        if advice.status in HELD_STATUSES and here is not None and origin is not None
        else None
    )
    if held is not None and held.arrival <= trip.end - buffer:
        advice = DepartureAdvice(DepartureStatus.LEAVE_NOW, held, warnings=journey_notes(held).all)
    return advice, held


def _replans(
    round_: _Round, advice: DepartureAdvice, held: Journey | None, state: dict[str, Any]
) -> bool:
    """Whether the check asks for a new plan: away from the journey's known origin, once the
    planner uses the phone position, said once per status of the trip."""
    previous = round_.previous
    return (
        advice.status in REPLAN_STATUSES
        and held is None  # nothing planned again before the planned bus has left (#5)
        and round_.at_origin is False
        and _uses_position(state)
        and (
            not _uses_position(previous)
            or (previous["event_start"], previous["status"])
            != (state["event_start"], state["status"])
        )
    )


def _notice(session: Session, round_: _Round, advice: DepartureAdvice) -> TripNotice | None:
    """What the notification of the trip says after the check, with the question it asks
    (``_carried``)."""
    trip, now, tz = round_.trip, round_.now, round_.tz
    unknown = advice.status in (
        DepartureStatus.UNKNOWN_POSITION,
        DepartureStatus.UNKNOWN_ROUTING,
    )
    # No live check and nothing planned in time: said, never left silent.
    alert = (
        DepartureAdvice(DepartureStatus.IMPOSSIBLE)
        if unknown and trip.departure is None
        else advice
    )
    live = (
        []
        if advice.journey is None
        else [leg_payload(leg, operator_key="agency") for leg in advice.journey.legs]
    )
    # The planner moves a flexible session the user cannot reach in time: no alert, the
    # reminder of its new time follows (user's decision of 10/12).
    notice: TripNotice | None
    if alert.status in ALERT_STATUSES and not (
        round_.movable is not None and alert.status in REPLAN_STATUSES
    ):
        title, message = _departure_alert(alert, live, trip, tz)
        leave = now if alert.status is DepartureStatus.LEAVE_NOW else alert.leave_at
        severity = SEVERITY.get(alert.status, 0)
        notice = TripNotice("departure", title, message, alert.status, severity, leave)
    # Without a usable live answer, the notification still follows the PLANNED departure,
    # or the refreshed one when MOTIS has the journey leaving earlier (user's decision of
    # 19/12, issue #18).
    elif unknown:
        leave = min(filter(None, (trip.departure, trip.refreshed)), default=None)
        notice = _opening(session, leave, trip.legs, trip, now, tz, planned=True)
    elif advice.status in OPENING_STATUSES:
        notice = _opening(session, advice.leave_at, live, trip, now, tz)
    else:
        notice = None
    left = now if round_.fresh is not None and round_.at_origin is False else None
    if (asked := _carried(session, round_.identity, left)) is not None and notice is not None:
        message = f"{notice.message}\n{asked['text']}"
        notice = replace(notice, message=message, question=asked)
    return notice


def _vehicle(
    vehicles: Vehicles | None,
    trip: _Trip,
    fresh: PhonePosition | None,
    at_origin: bool | None,
    seen: dict[str, Any] | None,
) -> Vehicle | None:
    """The vehicle MOTIS has where and when the fresh position (``fresh``) was taken
    (user's request of 11/12): within ``ON_BOARD_RADIUS_M`` (or the position's accuracy when
    larger) of where it may be then (``VEHICLE_SLACK``): the one already seen, else a ride of
    the planned journey that has left, else the only one there (several: unknown). Asked only
    once the phone has left the trip's origin when known (``at_origin``; ``is_at``, as for the
    question and the re-plan: user's decision of 19/12, issue #10)."""
    if vehicles is None or fresh is None or at_origin:
        return None
    here = fresh.coordinates
    radius = max(ON_BOARD_RADIUS_M, fresh.accuracy_m)
    try:
        observed = utc(fresh.observed_at)
        found = vehicles(here, observed, radius, VEHICLE_SLACK)
    except (RoutingUnavailableError, RoutingRefusedError):
        return None
    # Of the rides of one vehicle the slack gives, the one running then first (the one leaving
    # when one arrives as the other leaves).
    found = tuple(
        sorted(
            (v for v in found if here.distance_to_path_m(v.path) <= radius),
            key=lambda v: not v.departure <= observed < v.arrival,
        )
    )
    for chosen in ({(seen or {}).get("trip_id")}, _rides_left(trip, observed)):
        if taken := next((v for v in found if v.trip_id in chosen), None):
            return taken
    return found[0] if len({v.trip_id for v in found}) == 1 else None


def _rides_left(trip: _Trip, at: datetime) -> set[str]:
    """The rides of the planned journey that have left their first stop at ``at``."""
    return {
        leg["trip_id"]
        for leg in trip.legs
        if leg.get("trip_id") and utc(datetime.fromisoformat(leg["start"])) <= at
    }


def _inside(vehicle: Vehicle, position: PhonePosition) -> bool:
    """Whether a position may be one taken in the vehicle before the user is on board in it:
    once it has left the stop it runs from, and not at the stop it runs to. A position taken
    before the bus leaves the stop the phone is at never counts for « Dans le bus » (user's
    decision of 20/12, issue #10, option b), which takes two positions in the vehicle itself
    (decision of 19/12)."""
    return utc(position.observed_at) >= vehicle.departure and not is_at(position, vehicle.next_stop)


def _sighting(
    previous: dict[str, Any] | None, vehicle: Vehicle | None, here: Coordinates | None
) -> dict[str, Any] | None:
    """Where the phone was first seen in this vehicle (``vehicle_sighting``, kept by the worker
    alone); ``here`` None: the position does not count (``_inside``)."""
    if vehicle is None:
        return None
    if previous is not None and previous["trip_id"] == vehicle.trip_id:
        return previous
    if here is None:
        return None
    return {"trip_id": vehicle.trip_id, "lat": here.lat, "lon": here.lon}


def _journey_on(
    session: Session, routing: RoutingProvider, trip: _Trip, vehicle: Vehicle, tz: ZoneInfo
) -> Journey | None:
    """The journey on from the next stop of the vehicle the user is on, when it gets there (real
    time), with the trip's conditions: the planned change when it is still made, else the next
    one (user's request of 11/12). None found: unknown."""
    query = TripQuery(
        vehicle.next_stop,
        trip.destination.coordinates,
        depart_after=vehicle.arrival,
        objective=Objective.EARLIEST_ARRIVAL,
        preference=trip_conditions(session, tz).scorer(
            trip.origin, trip.destination.id, trip.serves
        ),
    )
    try:
        return find_trips(access_routing(session, routing), query).best
    except RoutingUnavailableError:
        return None


def _ended(session: Session, identity: str, due_at: datetime) -> bool:
    """Whether the user was seen on board the last ride of this trip (``_follow_ride``): its
    check is over, nothing more is said about it (the walk to the commitment included)."""
    return (
        session.scalar(
            select(NotificationRow.id).where(
                NotificationRow.dedupe_key == f"departure:{identity}:live",
                NotificationRow.kind == "departure_end",
                NotificationRow.due_at == due_at,
            )
        )
        is not None
    )


def _check_state(trip: _Trip, now: datetime, advice: DepartureAdvice) -> dict[str, Any]:
    """The state of the departure check (``departure_check``) Home Assistant shows."""
    return {
        "status": advice.status.value,
        "leave_at": None if advice.leave_at is None else advice.leave_at.isoformat(),
        # Where Home Assistant's position requests start from (#4): the block's start when
        # no journey was computed.
        "departure": (trip.departure or trip.start).isoformat(),
        "minutes_late": advice.minutes_late,
        "reason": advice.reason,
        "warnings": advice.warnings,
        "checked_at": now.isoformat(),
        "event_title": trip.title,
        "event_start": trip.event_start.isoformat(),
    }


def _follow_ride(
    session: Session,
    trip: _Trip,
    vehicle: Vehicle,
    onward: Journey,
    identity: str,
    now: datetime,
    tz: ZoneInfo,
) -> None:
    """On board: no departure check. Before a change, the notification tells the next ride
    (``_journey_on``): a planned change missed and an arrival after the start are said, and
    delivered anew. On the last ride the live notification ends (``departure_end``) and so
    does the check (``_ended``)."""
    set_setting(
        session,
        "departure_check",
        _check_state(trip, now, DepartureAdvice(DepartureStatus.ON_BOARD)),
    )
    on = f"Dans le {ride_name({'mode': vehicle.mode, 'line': vehicle.line})}"
    after = next(
        (
            leg
            for leg in onward.legs
            if leg.mode not in STREET_MODES and leg.trip_id != vehicle.trip_id
        ),
        None,
    )
    if after is None:
        end = TripNotice("departure_end", _commitment(trip, tz), on, "on_board")
        notify_trip(session, identity, end, now, trip.event_start)
        return
    planned = [leg.get("trip_id") for leg in trip.legs if leg["mode"] not in STREET_MODES]
    change = (
        planned[planned.index(vehicle.trip_id) + 1 :]
        if vehicle.trip_id in planned
        else [after.trip_id]
    )
    missed = bool(change) and after.trip_id != change[0]
    late = max(0, -(-(utc(onward.arrival) - utc(trip.event_start)) // timedelta(minutes=1)))
    then = f"{ride_name(leg_payload(after, operator_key='agency'))} de {_hm(after.start, tz)}"
    message = (
        ("" if not late else f"Retard de {late} min : ")
        + f"{on} · puis {then}"
        + (" (correspondance ratée)" if missed else "")
        + (f", arrivée {_hm(onward.arrival, tz)}" if missed or late else "")
    )
    # Each next ride updates the notification; it sounds once the change is missed or late.
    severity = 2 if late else 1 if missed else 0
    ride = TripNotice("departure", _commitment(trip, tz), message, "on_board", severity)
    notify_trip(session, identity, ride, now, trip.event_start)


SEVERITY = {
    DepartureStatus.AT_RISK: 1,
    DepartureStatus.LEAVE_NOW: 1,
    DepartureStatus.LATE: 2,
    DepartureStatus.IMPOSSIBLE: 3,
}
"""How pressing a departure alert is (``TripNotice.severity``): any other gives a time to
leave."""
OPENING_STATUSES = frozenset({DepartureStatus.ON_TIME, DepartureStatus.LEAVE_EARLIER})
"""Told as a time to leave: on time, or earlier for a session the planner moves (no alert)."""


def _opening(
    session: Session,
    leave_at: datetime | None,
    legs: list[dict[str, Any]],
    trip: _Trip,
    now: datetime,
    tz: ZoneInfo,
    *,
    planned: bool = False,
) -> TripNotice | None:
    """The notification of the trip before any alert: the time to leave and the ride, from
    ``departure_notice_minutes`` before the departure (default 60; the reminders of 60 and
    15 min are gone, user's decision of 22/12, issue #6). Without a live check (unknown
    position or routing), it gives the departure of the published plan, or of its refreshed
    journey when it leaves earlier, and says so."""
    if leave_at is None:
        return None
    left = leave_at - now
    if (
        not timedelta(0)
        <= left
        <= timedelta(minutes=int(get_setting(session, "departure_notice_minutes")))
    ):
        return None
    message = _trip_line(f"Pars à {_hm(leave_at, tz)}", legs, None, tz)
    if planned:
        message += " (horaire prévu, sans suivi en direct)"
    alert = "planned" if planned else DepartureStatus.ON_TIME
    return TripNotice("departure_reminder", _commitment(trip, tz), message, alert, 0, leave_at)


def _departure_alert(
    advice: DepartureAdvice, legs: list[dict[str, Any]], trip: _Trip, tz: ZoneInfo
) -> tuple[str, str]:
    """Title and message of a departure alert, short (user's request of 10/12): the commitment
    and its official start in the title (the same for every notification of the trip, the
    fixed header of the phone's live notification), what to do and the ride to take in the
    message. Late, the ride is the next one that gets there (``check_departure``: the earliest
    arrival), the delay counted from the official start."""
    leave = "" if advice.leave_at is None else _hm(advice.leave_at, tz)
    arrival = None if advice.journey is None else advice.journey.arrival
    match advice.status:
        case DepartureStatus.LEAVE_NOW:
            action, arrival = "Pars maintenant", None
        case DepartureStatus.LEAVE_EARLIER:
            action, arrival = f"Pars plus tôt, à {leave}", None
        case DepartureStatus.AT_RISK:
            action = f"Pars à {leave}, ce sera juste"
        case DepartureStatus.LATE if arrival is not None:
            late = -(-int((arrival - trip.event_start).total_seconds()) // 60)
            action = f"Retard de {late} min : pars à {leave}"
        case _:  # IMPOSSIBLE (LATE always has a journey here: the trip ends after now)
            return _commitment(trip, tz), "Aucun trajet trouvé à temps"
    return _commitment(trip, tz), _trip_line(action, legs, arrival, tz)


def _movable(session: Session, trip: _Trip, tz: ZoneInfo) -> str | None:
    """The activity of the flexible session the trip reaches (the planner may still move it:
    not at the time the user gives it, #43), as the identity of its trip."""
    found = session.scalar(
        select(PlanItemRow.activity_id).where(
            PlanItemRow.kind == "session",
            PlanItemRow.start_at == trip.event_start,
            PlanItemRow.activity_id.is_not(None),
        )
    )
    if found is None or given_at(session, found, tz) == trip.event_start:
        return None
    return str(found)


def _commitment(trip: _Trip, tz: ZoneInfo) -> str:
    return f"{trip.title} à {_hm(trip.event_start, tz)}"


def _trip_line(
    action: str, legs: list[dict[str, Any]], arrival: datetime | None, tz: ZoneInfo
) -> str:
    """« Pars à 7h02 · Bus E110 de 7h14, arrivée 8h05 »: what to do, then the first ride of the
    journey (on foot when there is none) and its arrival when it matters."""
    parts = []
    ride = next((leg for leg in legs if leg["mode"] not in STREET_MODES), None)
    if ride is not None:
        parts.append(f"{ride_name(ride)} de {_hm(datetime.fromisoformat(ride['start']), tz)}")
    elif legs and all(leg["mode"] == "WALK" for leg in legs):
        parts.append("À pied")
    if arrival is not None:
        parts.append(f"arrivée {_hm(arrival, tz)}")
    return " · ".join([action, ", ".join(parts)]) if parts else action


def _hm(moment: datetime, tz: ZoneInfo) -> str:
    """A time as said in French: « 7h05 »."""
    local = moment.astimezone(tz)
    return f"{local.hour}h{local:%M}"
