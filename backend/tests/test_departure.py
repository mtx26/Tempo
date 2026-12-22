"""Departure re-check from the current phone position."""

import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.const import BUFFER
from tempo.transport.access import Access, AccessRouting
from tempo.transport.departure import (
    DepartureStatus,
    check_departure,
    checked_position,
    planned_ride,
)
from tempo.transport.itinerary import journey_payload
from tempo.transport.location import LocatedEvent, PhonePosition
from tempo.transport.places import EARTH_RADIUS_M, Coordinates, Place
from tempo.transport.routing import (
    Journey,
    Leg,
    PlanPage,
    PlanRequest,
    RoutingUnavailableError,
    ServiceAlert,
)
from tempo.worker.trip_tracking import _departure_alert, _Trip
from tests.test_itinerary import condition, conditions

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=UTC)
HERE = Coordinates(50.668, 4.612)
CAMPUS = Place("campus", "Campus", Coordinates(50.85, 4.35))
LECTURE = LocatedEvent(NOW.replace(hour=9, minute=0), NOW.replace(hour=11, minute=0), CAMPUS)


def fresh(coords: Coordinates = HERE, age: int = 2, accuracy: float = 20.0) -> PhonePosition:
    return PhonePosition(coords, accuracy, NOW - timedelta(minutes=age), "device_tracker.phone")


def trip(dep: datetime, minutes: int = 40, *, delay: int = 0, alerts=()) -> Journey:  # type: ignore[no-untyped-def]
    shift = timedelta(minutes=delay)
    end = dep + timedelta(minutes=minutes)
    leg = Leg(
        "REGIONAL_RAIL",
        "a",
        "b",
        dep + shift,
        end + shift,
        dep,
        end,
        realtime=True,
        line="IC",
        alerts=tuple(alerts),
    )
    return Journey((leg,), dep + shift, end + shift, 0, "test")


class Provider:
    def __init__(
        self, arrive_by: list[Journey], depart_at: list[Journey] | None = None, fail: bool = False
    ) -> None:
        self.arrive_by, self.depart_at, self.fail = arrive_by, depart_at or [], fail
        self.calls: list[tuple[datetime, bool]] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        time = request.time
        arrive_by = request.arrive_by
        self.calls.append((time, arrive_by))
        if self.fail:
            raise RoutingUnavailableError("MOTIS down")
        return PlanPage(tuple(self.arrive_by if arrive_by else self.depart_at))


def test_stale_inaccurate_or_missing_position_is_never_used() -> None:
    provider = Provider([trip(NOW.replace(hour=8))])
    for position in (None, fresh(age=30), fresh(accuracy=900.0)):
        advice = check_departure(LECTURE, position, provider, now=NOW, buffer=BUFFER)
        assert advice.status is DepartureStatus.UNKNOWN_POSITION
    assert not provider.calls


def test_already_at_the_event_place() -> None:
    near = Coordinates(50.8505, 4.3505)
    advice = check_departure(LECTURE, fresh(near), Provider([]), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.ALREADY_THERE


@pytest.mark.parametrize(
    ("metres", "accuracy", "there"),
    [(149.0, 20.0, True), (151.0, 20.0, False), (151.0, 180.0, False)],
)
def test_already_there_within_150_m_of_the_event_place(
    metres: float, accuracy: float, there: bool
) -> None:
    """Boundary values (audit of 21/12): ``ARRIVED_RADIUS_M`` from the place, whatever the
    position's accuracy (a vaguer position never widens it)."""
    lat = CAMPUS.coordinates.lat + math.degrees(metres / EARTH_RADIUS_M)
    near = Coordinates(lat, CAMPUS.coordinates.lon)
    assert round(near.distance_m(CAMPUS.coordinates), 3) == metres
    position = fresh(near, accuracy=accuracy)
    advice = check_departure(LECTURE, position, Provider([]), now=NOW, buffer=BUFFER)
    assert (advice.status is DepartureStatus.ALREADY_THERE) is there


def test_on_time_picks_the_latest_departure_keeping_the_buffer() -> None:
    early, late = trip(NOW.replace(hour=7, minute=50)), trip(NOW.replace(hour=8, minute=5))
    too_late = trip(NOW.replace(hour=8, minute=15))  # arrives 08:55 > 08:50
    advice = check_departure(
        LECTURE, fresh(), Provider([early, late, too_late]), now=NOW, buffer=BUFFER
    )
    assert advice.status is DepartureStatus.ON_TIME
    assert advice.journey is late
    assert advice.leave_at == NOW.replace(hour=8, minute=5)


def test_journeys_leaving_in_the_past_are_ignored() -> None:
    gone = trip(NOW - timedelta(minutes=5))
    soon = trip(NOW + timedelta(minutes=3))
    advice = check_departure(LECTURE, fresh(), Provider([gone, soon]), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.LEAVE_NOW
    assert advice.journey is soon


def test_leave_earlier_than_planned_because_of_a_live_delay() -> None:
    delayed = trip(NOW.replace(hour=8, minute=5), delay=10)  # now arrives 08:55
    earlier = trip(NOW.replace(hour=7, minute=45))
    advice = check_departure(
        LECTURE,
        fresh(),
        Provider([delayed, earlier]),
        now=NOW,
        planned_departure=NOW.replace(hour=8, minute=5),
        buffer=BUFFER,
    )
    assert advice.status is DepartureStatus.LEAVE_EARLIER
    assert advice.leave_at == NOW.replace(hour=7, minute=45)


def test_at_risk_when_only_the_margin_is_lost() -> None:
    late_arrival = trip(NOW.replace(hour=8, minute=15))  # arrives 08:55, start 09:00
    advice = check_departure(LECTURE, fresh(), Provider([], [late_arrival]), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.AT_RISK
    assert advice.reason == "arrivée 5 min avant le début, moins que la marge de 10 min"


def test_late_with_minutes() -> None:
    advice = check_departure(
        LECTURE,
        fresh(),
        Provider([], [trip(NOW.replace(hour=8, minute=30))]),
        now=NOW,
        buffer=BUFFER,
    )
    assert advice.status is DepartureStatus.LATE
    assert advice.minutes_late == 10


def test_impossible_when_no_journey_at_all() -> None:
    advice = check_departure(LECTURE, fresh(), Provider([], []), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.IMPOSSIBLE


def test_routing_outage_is_unknown_not_impossible() -> None:
    advice = check_departure(LECTURE, fresh(), Provider([], fail=True), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.UNKNOWN_ROUTING
    assert "MOTIS down" in advice.reason


class Refusing:
    """Every request refused by the routing (HTTP 4xx): no journey, not an outage."""

    def plan(self, request: PlanRequest) -> PlanPage:
        return PlanPage(refused="MOTIS returned HTTP 429: too many requests")


def test_a_refused_search_is_unknown_routing_with_its_cause() -> None:
    """Review of R5 (M2): a request the routing refuses is « itinéraire indisponible » (never
    « aucun trajet »), with its cause."""
    advice = check_departure(LECTURE, fresh(), Refusing(), now=NOW, buffer=BUFFER)
    assert advice.status is DepartureStatus.UNKNOWN_ROUTING
    assert advice.reason == "MOTIS returned HTTP 429: too many requests"


def test_event_already_started() -> None:
    later = NOW.replace(hour=9, minute=20)
    position = PhonePosition(HERE, 20.0, later, "device_tracker.phone")
    advice = check_departure(LECTURE, position, Provider([]), now=later, buffer=BUFFER)
    assert advice.status is DepartureStatus.LATE
    assert advice.minutes_late == 20


def test_inside_the_buffer_skips_arrive_by_and_checks_asap() -> None:
    now = NOW.replace(hour=8, minute=55)
    position = PhonePosition(HERE, 20.0, now, "device_tracker.phone")
    provider = Provider([], [])
    check_departure(LECTURE, position, provider, now=now, buffer=BUFFER)
    assert provider.calls == [(now, False)]


def test_warnings_report_delay_and_timed_disruption() -> None:
    alert = ServiceAlert(
        "Travaux IC",
        effect="DETOUR",
        impact_periods=((NOW, NOW + timedelta(hours=4)),),
    )
    journey = trip(NOW.replace(hour=7, minute=50), delay=4, alerts=[alert])
    advice = check_departure(LECTURE, fresh(), Provider([journey]), now=NOW, buffer=BUFFER)
    assert advice.warnings == [
        "retard indiqué par MOTIS +4 min sur IC",
        "Avis : Travaux IC",
    ]


def test_the_reasons_are_told_in_french() -> None:
    """Review of 04/12: a reason reaches the phone as written, after the start and the departure
    (worker message)."""
    started = NOW.replace(hour=9, minute=20)
    already = PhonePosition(HERE, 20.0, started, "device_tracker.phone")
    told = {
        "position absente": check_departure(LECTURE, None, Provider([]), now=NOW, buffer=BUFFER),
        "position ancienne": check_departure(
            LECTURE, fresh(age=30), Provider([]), now=NOW, buffer=BUFFER
        ),
        "position imprécise": check_departure(
            LECTURE, fresh(accuracy=900.0), Provider([]), now=NOW, buffer=BUFFER
        ),
        "commencé": check_departure(LECTURE, already, Provider([]), now=started, buffer=BUFFER),
        "aucun trajet": check_departure(LECTURE, fresh(), Provider([]), now=NOW, buffer=BUFFER),
        "en retard": check_departure(
            LECTURE,
            fresh(),
            Provider([], [trip(NOW.replace(hour=8, minute=30))]),
            now=NOW,
            buffer=BUFFER,
        ),
    }
    assert {case: advice.reason for case, advice in told.items()} == {
        "position absente": "position du téléphone indisponible",
        "position ancienne": "position du téléphone trop ancienne",
        "position imprécise": "position du téléphone imprécise",
        "commencé": "l'événement a déjà commencé et vous n'y êtes pas",
        "aucun trajet": "aucun trajet trouvé depuis votre position",
        "en retard": "arrivée au plus tôt après le début",
    }
    # The notification of a late trip gives the next ride that gets there (user's request of
    # 10/12): short, no reason or operator notice in it.
    late = told["en retard"]
    course = _Trip(
        LECTURE.start, LECTURE.start, None, CAMPUS, "Cours", LECTURE.start, "home", (), []
    )
    legs = journey_payload(late.journey, operator_key="agency")["legs"]
    assert _departure_alert(late, legs, course, ZoneInfo("Europe/Brussels")) == (
        "Cours à 10h00",
        "Retard de 10 min : pars à 9h30 · Train IC de 9h30, arrivée 10h10",
    )
    assert _departure_alert(told["aucun trajet"], [], course, ZoneInfo("Europe/Brussels")) == (
        "Cours à 10h00",
        "Aucun trajet trouvé à temps",
    )


def test_naive_now_is_refused() -> None:
    with pytest.raises(ValueError, match="aware"):
        check_departure(LECTURE, fresh(), Provider([]), now=NOW.replace(tzinfo=None), buffer=BUFFER)


def test_distance() -> None:
    brussels, liege = Coordinates(50.8455, 4.3570), Coordinates(50.6245, 5.5668)
    assert 88_000 < brussels.distance_m(liege) < 89_000
    assert brussels.distance_m(brussels) == 0


def test_distance_to_path() -> None:
    """Distance to a line: its nearest segment, else its nearest point."""
    a, b = Coordinates(50.0, 4.0), Coordinates(50.0, 4.1)  # ~7.2 km east-west
    assert 105 < Coordinates(50.001, 4.05).distance_to_path_m([a, b]) < 117  # ~111 m north
    beyond = Coordinates(50.0, 4.2)
    assert abs(beyond.distance_to_path_m([a, b]) - b.distance_m(beyond)) < 50
    assert a.distance_to_path_m([a]) == 0


def test_the_trip_conditions_apply_to_the_advice() -> None:
    """« Jamais l'IC » (strict) removes the latest train: the earlier one, line 4, is advised;
    when nothing is left, the check says so (never a journey the user refused)."""
    early = trip(NOW.replace(hour=7, minute=50))
    other = replace(early, legs=(replace(early.legs[0], line="4"),))
    train = trip(NOW.replace(hour=8, minute=5))
    never = conditions(condition({"line": "IC"}, wanted=False, weight=None)).scorer(None, "campus")
    advice = check_departure(
        LECTURE, fresh(), Provider([other, train]), now=NOW, preference=never, buffer=BUFFER
    )
    assert advice.status is DepartureStatus.ON_TIME and advice.journey == other
    alone = check_departure(
        LECTURE, fresh(), Provider([train], [train]), now=NOW, preference=never, buffer=BUFFER
    )
    assert alone.status is DepartureStatus.IMPOSSIBLE


STOP = Coordinates(50.6716, 4.612, "stop-1")
"""400 m north of ``HERE``, where the planned bus is boarded."""


def bus(departure: datetime, trip_id: str = "bus-1", cancelled: bool = False) -> Journey:
    end = departure + timedelta(minutes=30)
    leg = Leg("BUS", "stop", "campus", departure, end, departure, end, True,
              cancelled=cancelled, trip_id=trip_id, origin_point=STOP)  # fmt: skip
    return Journey((leg,), departure, end, 0, "test")


PLANNED = journey_payload(
    Journey(
        (
            Leg(
                "WALK",
                "home",
                "stop",
                NOW,
                NOW + timedelta(minutes=6),
                NOW,
                NOW + timedelta(minutes=6),
                False,
            ),
            *bus(NOW + timedelta(minutes=6)).legs,
        ),
        NOW,
        NOW + timedelta(minutes=36),
        0,
        "test",
    ),
    operator_key="agency",
)["legs"]


@pytest.mark.parametrize(
    ("where", "taken", "answer", "caught"),
    [
        # At home, the bus leaving after the minute of the position: still to catch.
        (HERE, 0, [bus(NOW + timedelta(minutes=6))], True),
        # Home too, 30 m behind its point: farther from the stop than it, beyond the accuracy.
        (Coordinates(50.66773, 4.612), 0, [bus(NOW + timedelta(minutes=6))], True),
        # On the way, the bus late: it leaves in the same minute as the position.
        (Coordinates(50.6705, 4.612), 0, [bus(NOW + timedelta(seconds=30))], True),
        # The position taken before the bus left: never proof of a miss.
        (HERE, 3, [bus(NOW - timedelta(minutes=2))], True),
        # Left before the position was taken, cancelled or another bus only: missed.
        (HERE, 0, [bus(NOW - timedelta(minutes=1))], False),
        (HERE, 0, [bus(NOW + timedelta(minutes=6), cancelled=True)], False),
        (HERE, 0, [bus(NOW + timedelta(minutes=6), "bus-2")], False),
        # Elsewhere, farther from the stop than home: the check from there applies.
        (Coordinates(50.66, 4.612), 0, [bus(NOW + timedelta(minutes=6))], False),
    ],
)
def test_the_planned_ride_is_missed_only_once_it_has_left(
    where: Coordinates, taken: int, answer: list[Journey], caught: bool
) -> None:
    """Issue #4: MOTIS is asked, live, for the rides leaving the boarding stop from the minute
    the position was taken."""
    provider = Provider([], answer)
    position = PhonePosition(where, 15.0, NOW - timedelta(minutes=taken), "phone")
    ride = planned_ride(provider, PLANNED, position, HERE, CAMPUS.coordinates)
    assert (ride is not None) is caught
    if caught:
        assert provider.calls == [((NOW - timedelta(minutes=taken)).replace(second=0), False)]


@pytest.mark.parametrize(
    ("where", "accuracy", "from_place"),
    [
        # Home, 30 m behind its point, on the side away from the stop: from the place.
        (Coordinates(50.66773, 4.612), 15.0, True),
        # 180 m behind, within the accuracy of the position: still at home.
        (Coordinates(50.66638, 4.612), 190.0, True),
        # Home but nearer the stop than its point: the walk from the phone is no longer.
        (Coordinates(50.6683, 4.612), 15.0, False),
        # Beyond the radius of the place: elsewhere.
        (Coordinates(50.66638, 4.612), 15.0, False),
    ],
)
def test_the_check_leaves_from_the_place_at_the_origin(
    where: Coordinates, accuracy: float, from_place: bool
) -> None:
    """Issue #6 (user's decision of 19/12): at the origin of the journey (``is_at``) and no
    nearer its boarding stop, the departure is checked from the place, as planned; the
    position keeps its time and accuracy."""
    position = PhonePosition(where, accuracy, NOW, "phone")
    checked = checked_position(position, PLANNED, HERE)
    assert checked == (replace(position, coordinates=HERE) if from_place else position)


@pytest.mark.parametrize(
    ("where", "from_place"),
    [
        # Home, 30 m behind its point: from the place.
        (Coordinates(50.66773, 4.612), True),
        # Home, 33 m ahead of its point: from the place too, no known stop to be nearer.
        (Coordinates(50.6683, 4.612), True),
        # Beyond the radius of the place: elsewhere.
        (Coordinates(50.66638, 4.612), False),
    ],
)
def test_a_journey_without_a_boarding_stop_is_checked_from_the_place_at_the_origin(
    where: Coordinates, from_place: bool
) -> None:
    """Issue #6 (user's decision of 19/12): a journey on foot all the way, or one whose
    boarding stop is not known, is checked from the place while the phone is at it (``is_at``),
    as planned; elsewhere from the phone."""
    position = PhonePosition(where, 15.0, NOW, "phone")
    expected = replace(position, coordinates=HERE) if from_place else position
    on_foot = PLANNED[:1]
    unknown = [{**leg, "origin_point": None} for leg in PLANNED]
    assert checked_position(position, on_foot, HERE) == expected
    assert checked_position(position, unknown, HERE) == expected


def test_a_planned_journey_without_a_known_boarding_stop_is_never_held() -> None:
    """Legs stored before the boarding stops were (``origin_point``), a walk only, or a routing
    outage: the check from the phone applies as before."""
    position = fresh(age=0)
    unknown = [{**leg, "origin_point": None} for leg in PLANNED]
    assert (
        planned_ride(Provider([], [bus(NOW)]), unknown, position, HERE, CAMPUS.coordinates) is None
    )
    assert (
        planned_ride(Provider([], [bus(NOW)]), PLANNED[:1], position, HERE, CAMPUS.coordinates)
        is None
    )
    down = Provider([], fail=True)
    assert planned_ride(down, PLANNED, position, HERE, CAMPUS.coordinates) is None


def test_the_planned_ride_is_judged_door_to_door_through_saved_access() -> None:
    """The planned ride is followed to the door as the check from the phone and the planning do
    (``AccessRouting``): through the campus access point (the station, then 15 min), or by
    walking from the stop when that is better; never a shorter arrival than either."""
    station = Place("station", "Gare", Coordinates(50.80, 4.35))
    access = Access(CAMPUS, station, timedelta(minutes=15))

    class Ways(Provider):
        def plan(self, request: PlanRequest) -> PlanPage:
            ride = bus(NOW + timedelta(minutes=6))
            if request.destination != station.coordinates:  # to the campus itself: a long walk
                walk = Leg("WALK", "campus stop", "campus", ride.arrival, ride.arrival
                           + timedelta(minutes=25), ride.arrival, ride.arrival
                           + timedelta(minutes=25), False)  # fmt: skip
                ride = Journey((*ride.legs, walk), ride.departure, walk.end, 0, "test")
            return PlanPage((ride,))

    routing = AccessRouting(Ways([]), [access])
    ride = planned_ride(routing, PLANNED, fresh(age=0), HERE, CAMPUS.coordinates)
    assert ride is not None
    assert ride.legs[-1].mode == "ACCESS"
    assert ride.arrival == NOW + timedelta(minutes=6 + 30 + 15)
