"""Transport access points, realistic journeys and the residence alternation (generic data)."""

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tempo.const import ACCESS_SNAP_RADIUS_M
from tempo.transport.access import ACCESS_MODE, Access, AccessRouting
from tempo.transport.itinerary import (
    Objective,
    TripQuery,
    describe_travel,
    find_trips,
    journey_payload,
)
from tempo.transport.location import (
    Alternation,
    BaseLocation,
    DeclaredStay,
    base_at,
    last_change,
    rotation,
    tiling_problem,
)
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest, RoutingUnavailableError

TZ = ZoneInfo("Europe/Brussels")
HOUSE = Place("house_a", "Maison A", Coordinates(50.20, 4.30))
STOP = Place("stop_a", "Arrêt A", Coordinates(50.24, 4.24))
OTHER = Place("house_b", "Maison B", Coordinates(50.37, 4.10))
CAMPUS = Place("campus", "Campus", Coordinates(50.46, 3.95))
NINE = datetime(2026, 12, 7, 8, 0, tzinfo=UTC)


def bus(start: datetime, minutes: int) -> Journey:
    end = start + timedelta(minutes=minutes)
    return Journey(
        (Leg("BUS", "x", "y", start, end, start, end, realtime=False),), start, end, 0, "t"
    )


class Recorder:
    """Inner provider: records queries, answers one bus of ``minutes`` around the query time.
    No transport near ``remote`` (the house by default): a query from or to it is answered
    with nothing, so only its access point reaches transport."""

    def __init__(self, minutes: int = 60, remote: tuple[Place, ...] = (HOUSE,)) -> None:
        self.minutes = minutes
        self.remote = remote
        self.calls: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        if any(
            place.coordinates.distance_m(point) <= ACCESS_SNAP_RADIUS_M
            for place in self.remote
            for point in (request.origin, request.destination)
        ):
            return PlanPage()
        duration = timedelta(minutes=self.minutes)
        if request.max_travel is not None and duration > request.max_travel:
            return PlanPage()
        start = request.time - duration if request.arrive_by else request.time
        return PlanPage((bus(start, self.minutes),))


def search(
    adapter: AccessRouting,
    origin: Coordinates,
    target: Coordinates,
    time: datetime,
    *,
    arrive_by: bool,
) -> list[Journey]:
    return find_trips(
        adapter,
        TripQuery(
            origin,
            target,
            arrive_before=time if arrive_by else None,
            depart_after=None if arrive_by else time,
            objective=Objective.LATEST_DEPARTURE if arrive_by else Objective.EARLIEST_ARRIVAL,
        ),
    ).journeys


def routing(inner: Recorder, **kw: Any) -> AccessRouting:
    return AccessRouting(inner, [Access(HOUSE, STOP, timedelta(minutes=12))], **kw)


def test_leaving_a_place_with_access_starts_from_the_access_point() -> None:
    inner = Recorder()
    (journey,) = search(
        routing(inner), HOUSE.coordinates, CAMPUS.coordinates, NINE, arrive_by=False
    )
    assert inner.calls[0].origin == STOP.coordinates
    assert inner.calls[0].time == NINE + timedelta(minutes=12)  # transit after the access
    assert journey.legs[0].mode == ACCESS_MODE
    assert (journey.departure, journey.legs[0].end) == (NINE, NINE + timedelta(minutes=12))
    assert journey.duration == timedelta(minutes=72)
    assert not journey.legs[0].is_transit


def test_arriving_at_a_place_with_access_ends_after_the_access() -> None:
    inner = Recorder()
    (journey,) = search(routing(inner), CAMPUS.coordinates, HOUSE.coordinates, NINE, arrive_by=True)
    assert inner.calls[0].destination == STOP.coordinates
    assert inner.calls[0].time == NINE - timedelta(minutes=12)
    assert journey.legs[-1].mode == ACCESS_MODE and journey.arrival == NINE


def test_access_starts_duration_before_the_first_public_transport_and_is_described() -> None:
    (out,) = search(
        routing(Recorder()), HOUSE.coordinates, CAMPUS.coordinates, NINE, arrive_by=False
    )
    first = next(leg for leg in out.legs if leg.is_transit)
    assert first.start - out.departure == timedelta(minutes=12)
    assert (out.legs[0].origin_name, out.legs[0].destination_name) == ("Maison A", "Arrêt A")
    lines = describe_travel(
        {**journey_payload(out, operator_key="agency"), "status": "routed"}, TZ
    ).splitlines()
    assert lines[2].endswith(", 12 min") and "  Bus" in lines[3]  # the access, then the bus
    (back,) = search(
        routing(Recorder()), CAMPUS.coordinates, HOUSE.coordinates, NINE, arrive_by=True
    )
    text = describe_travel({**journey_payload(back, operator_key="agency"), "status": "routed"}, TZ)
    assert text.splitlines()[-1].endswith(", 12 min")
    assert (back.legs[-1].origin_name, back.legs[-1].destination_name) == ("Arrêt A", "Maison A")


def test_access_point_with_a_stop_id_asks_transit_at_that_stop() -> None:
    """The request marks the access side so that MOTIS starts or ends transit at the stop
    (``fromOffsets``/``toOffsets``); the access leg keeps the declared duration."""
    station = Place("station", "Gare A", Coordinates(50.24, 4.24, "sncb:S1"))
    inner = Recorder()
    adapter = AccessRouting(inner, [Access(HOUSE, station, timedelta(minutes=12))])
    (out,) = search(adapter, HOUSE.coordinates, CAMPUS.coordinates, NINE, arrive_by=False)
    (back,) = search(adapter, CAMPUS.coordinates, HOUSE.coordinates, NINE, arrive_by=True)
    search(adapter, OTHER.coordinates, CAMPUS.coordinates, NINE, arrive_by=False)
    leaving, _, arriving, _, plain = inner.calls  # each way through the stop, then directly
    assert (leaving.origin, leaving.origin_access, leaving.destination_access) == (
        station.coordinates,
        True,
        False,
    )
    assert leaving.time == NINE + timedelta(minutes=12)
    assert (arriving.destination, arriving.destination_access, arriving.origin_access) == (
        station.coordinates,
        True,
        False,
    )
    assert not plain.origin_access and not plain.destination_access
    for journey, leg in ((out, out.legs[0]), (back, back.legs[-1])):
        assert leg.mode == ACCESS_MODE and leg.end - leg.start == timedelta(minutes=12)
        assert journey.duration == timedelta(minutes=72)


def test_same_place_at_both_ends_adds_no_access_legs() -> None:
    inner = Recorder(remote=())
    result = find_trips(
        routing(inner),
        TripQuery(HOUSE.coordinates, HOUSE.coordinates, depart_after=NINE),
    )
    assert result.best is not None
    assert all(leg.mode != ACCESS_MODE for j in result.journeys for leg in j.legs)


def test_gps_next_to_the_place_uses_its_access_but_not_further_away() -> None:
    inner = Recorder()
    near = Coordinates(50.2005, 4.3005)  # ~65 m from the house
    search(routing(inner), near, CAMPUS.coordinates, NINE, arrive_by=False)
    search(routing(inner), OTHER.coordinates, CAMPUS.coordinates, NINE, arrive_by=False)
    assert inner.calls[0].origin == STOP.coordinates
    assert inner.calls[-1].origin == OTHER.coordinates


def test_places_without_access_are_routed_unchanged() -> None:
    inner = Recorder()
    (journey,) = search(
        routing(inner), OTHER.coordinates, CAMPUS.coordinates, NINE, arrive_by=False
    )
    assert inner.calls[0].time == NINE and len(journey.legs) == 1


def test_access_longer_than_the_trip_window_needs_no_search_through_it() -> None:
    inner = Recorder()
    result = find_trips(
        routing(inner),
        TripQuery(
            HOUSE.coordinates,
            CAMPUS.coordinates,
            depart_after=NINE,
            arrive_before=NINE + timedelta(minutes=10),
        ),
    )
    assert result.best is None
    assert [c.origin for c in inner.calls] == [HOUSE.coordinates]  # the direct way only


def test_unrealistic_journeys_are_rejected_and_motis_limit_is_used() -> None:
    too_long = Recorder(minutes=14 * 60)
    assert (
        search(
            routing(too_long, max_journey=timedelta(hours=3)),
            OTHER.coordinates,
            CAMPUS.coordinates,
            NINE,
            arrive_by=False,
        )
        == []
    )
    assert too_long.calls[0].max_travel == timedelta(hours=3)  # MOTIS maxTravelTime
    from_house = Recorder()
    search(
        routing(from_house, max_journey=timedelta(hours=3)),
        HOUSE.coordinates,
        CAMPUS.coordinates,
        NINE,
        arrive_by=False,
    )
    assert from_house.calls[0].max_travel == timedelta(hours=3) - timedelta(minutes=12)


# --- residence alternation ------------------------------------------------------------------


def friday_alternation(**kw: object) -> Alternation:
    """'Friday 27/11 I go to B after class', then weekly."""
    return Alternation(rotation((OTHER, HOUSE), date(2026, 11, 27), 7), TZ, **kw)  # type: ignore[arg-type]


def local(day: int, hour: int, month: int = 11) -> datetime:
    return datetime(2026, month, day, hour, 0, tzinfo=TZ)


def test_residence_changes_after_the_last_class_of_the_change_day() -> None:
    """C12: the change moment comes from the timetable (resolved by the caller)."""
    alt = friday_alternation(
        switches={date(2026, 11, 27): local(27, 16), date(2026, 12, 4): local(4, 12, 12)}
    )
    assert alt.residence_at(local(27, 9)) == HOUSE  # Friday before the last class
    assert alt.residence_at(local(27, 17)) == OTHER  # after it: the next residence
    assert alt.residence_at(local(30, 8)) == OTHER
    assert alt.residence_at(local(4, 11, 12)) == OTHER
    assert alt.residence_at(local(4, 13, 12)) == HOUSE
    assert alt.residence_at(local(19, 10)) == OTHER  # before the statement: same rhythm back


def test_change_day_without_known_moment_is_unknown_and_asked() -> None:
    """C12: no class and no stated time: never an arbitrary fixed time."""
    alt = friday_alternation()
    assert alt.residence_at(local(27, 9)) is None
    assert alt.residence_at(local(28, 9)) == OTHER and alt.residence_at(local(26, 9)) == HOUSE
    # From the change in force (20/11) to the last day: their moments unknown.
    assert alt.changes(local(26, 0), local(5, 0, 12)) == [
        (date(2026, 11, 20), None),
        (date(2026, 11, 27), None),
        (date(2026, 12, 4), None),
    ]
    single = Alternation(rotation((HOUSE,), date(2026, 11, 27), 7), TZ)
    assert (
        single.residence_at(local(27, 9)) == HOUSE
        and single.changes(local(26, 0), local(5, 0, 12)) == []
    )


def test_a_change_made_after_midnight_is_never_after_the_instant_asked() -> None:
    """A residence changing every day: Saturday's change made at 1:50 on Sunday (after a night
    event, ``engine.joined``), Sunday's at 9:10. At 1:49 on Sunday Saturday's change is not
    made yet: the residence is Friday's, the last change Friday's. Before, the last change
    returned was Saturday's, after the instant asked: the chain looped forever (review of
    3f649b6, variant 629)."""
    daily = Alternation(
        rotation((HOUSE, OTHER), date(2026, 12, 10), 1),
        TZ,
        switches={
            date(2026, 12, 11): local(11, 18, 12),
            date(2026, 12, 12): datetime(2026, 12, 13, 1, 50, tzinfo=TZ),
            date(2026, 12, 13): datetime(2026, 12, 13, 9, 10, tzinfo=TZ),
        },
    )
    at = datetime(2026, 12, 13, 1, 49, tzinfo=TZ)
    assert last_change(at, [], daily) == local(11, 18, 12)
    assert daily.residence_at(at) == daily.residence_at(local(12, 12, 12))
    assert daily.residence_at(at + timedelta(minutes=1)) != daily.residence_at(at)


def test_a_stated_time_for_every_change_keeps_local_time_across_daylight_saving() -> None:
    alt = Alternation(rotation((OTHER, HOUSE), date(2026, 3, 20), 7), TZ, switch_at=time(18, 0))
    moment = alt.switch_moment(date(2026, 3, 27))
    assert moment is not None and moment.astimezone(TZ).hour == 18
    assert alt.residence_at(datetime(2026, 3, 27, 17, 59, tzinfo=TZ)) == OTHER
    assert alt.residence_at(datetime(2026, 3, 27, 18, 0, tzinfo=TZ)) == HOUSE


def test_exceptions_win_without_shifting_the_recurrence() -> None:
    alt = friday_alternation(switch_at=time(18, 0))
    stay = DeclaredStay(CAMPUS, local(1, 0, 12), local(2, 0, 12))  # one-off night elsewhere
    assert base_at(local(1, 20, 12), [stay], alt) == CAMPUS
    assert base_at(local(2, 20, 12), [stay], alt) == OTHER  # recurrence unchanged
    assert base_at(local(5, 20, 12), [stay], alt) == HOUSE


THIRD = Place("house_c", "Maison C", Coordinates(50.10, 4.40))


@pytest.mark.parametrize(
    ("first", "order"),
    [(date(2026, 11, 27), (HOUSE, OTHER, THIRD)), (date(2026, 12, 11), (THIRD, HOUSE, OTHER))],
)
def test_a_rotation_runs_before_and_after_its_stated_day(
    first: date, order: tuple[Place, ...]
) -> None:
    """The rhythm is already running before the stated change (a phase anchor both ways): the
    same residences whether the stated Friday is past (27/11) or ahead (11/12), a change every
    Friday at 18:00."""
    alt = Alternation(rotation(order, first, 7), TZ, switch_at=time(18, 0))
    expected = {
        local(27, 17): THIRD,
        local(27, 19): HOUSE,
        local(4, 17, 12): HOUSE,
        local(4, 19, 12): OTHER,
        local(10, 12, 12): OTHER,
        local(11, 17, 12): OTHER,
        local(11, 18, 12): THIRD,
        local(18, 19, 12): HOUSE,
        local(25, 19, 12): OTHER,
    }
    assert {when: alt.residence_at(when) for when in expected} == expected
    assert alt.changes(local(10, 0, 12), local(26, 0, 12)) == [
        (date(2026, 12, day), datetime(2026, 12, day, 18, 0, tzinfo=TZ)) for day in (4, 11, 18, 25)
    ]
    assert alt.residences_on(date(2026, 12, 11)) == (OTHER, THIRD)
    assert alt.residences_on(date(2026, 12, 12)) == (THIRD,)
    assert last_change(local(12, 9, 12), [], alt) == datetime(2026, 12, 11, 18, 0, tzinfo=TZ)


def test_a_moment_found_for_a_day_wins_over_the_time_for_every_change() -> None:
    """A moment known for one change day (the last class, or a change made later by the chain)
    comes before the time stated for every change; the other days keep that time."""
    alt = friday_alternation(switch_at=time(18, 0), switches={date(2026, 12, 4): local(4, 9, 12)})
    assert alt.residence_at(local(4, 10, 12)) == HOUSE
    assert alt.residence_at(local(11, 10, 12)) == HOUSE
    assert alt.residence_at(local(11, 19, 12)) == OTHER


def test_unequal_rhythms_change_only_where_the_place_changes() -> None:
    """The father's one weekend in two (Friday 11/12, 2 days every 14), home the 12 other
    days as two rows in a row (no change between them): changes only on Friday 11 and Sunday
    13, then a fortnight later; before 11/12 the rhythm already runs."""
    weekend = BaseLocation(OTHER, date(2026, 12, 11), 2, 14)
    week = BaseLocation(HOUSE, date(2026, 12, 13), 5, 14)
    rest = BaseLocation(HOUSE, date(2026, 12, 18), 7, 14)
    alt = Alternation((weekend, week, rest), TZ, switch_at=time(18, 0))
    assert alt.residences == (OTHER, HOUSE)
    assert [d for d, _ in alt.changes(local(9, 0, 12), local(31, 0, 12))] == [
        date(2026, 11, 29),  # the change in force on 9/12
        date(2026, 12, 11),
        date(2026, 12, 13),
        date(2026, 12, 25),
        date(2026, 12, 27),
    ]
    assert alt.residence_at(local(28, 19)) == OTHER  # 27/11: two weeks before
    assert alt.residence_at(local(18, 19, 12)) == HOUSE  # start of the second row: no change
    assert alt.residence_at(local(13, 17, 12)) == OTHER
    assert alt.residence_at(local(13, 19, 12)) == HOUSE
    assert alt.residences_on(date(2026, 12, 18)) == (HOUSE,)
    assert last_change(local(20, 9, 12), [], alt) == datetime(2026, 12, 13, 18, 0, tzinfo=TZ)


def test_base_locations_give_exactly_one_place_to_every_day() -> None:
    """Checked over a whole cycle, whatever the cycles: an overlap, a gap or a period longer
    than its cycle is refused with its reason; one place for every day is never a change."""
    weekend = BaseLocation(OTHER, date(2026, 12, 11), 2, 14)
    assert tiling_problem([weekend, BaseLocation(HOUSE, date(2026, 12, 13), 12, 14)]) is None
    assert "chevauchent" in str(
        tiling_problem([weekend, BaseLocation(HOUSE, date(2026, 12, 12), 12, 14)])
    )
    assert "sans lieu de base" in str(
        tiling_problem([weekend, BaseLocation(HOUSE, date(2026, 12, 13), 11, 14)])
    )
    # Cycles of 2 and 3 days always meet (gcd 1), whatever their starts.
    odd = [
        BaseLocation(OTHER, date(2026, 12, 1), 1, 2),
        BaseLocation(HOUSE, date(2026, 12, 2), 1, 3),
    ]
    assert "chevauchent" in str(tiling_problem(odd))
    assert "au plus le cycle" in str(tiling_problem([BaseLocation(HOUSE, date(2026, 12, 1), 8, 7)]))
    with pytest.raises(ValueError, match="sans lieu de base"):
        Alternation((weekend,), TZ)
    alone = Alternation(
        (
            BaseLocation(HOUSE, date(2026, 12, 1), 3, 7),
            BaseLocation(HOUSE, date(2026, 12, 4), 4, 7),
        ),
        TZ,
    )
    assert alone.changes(local(1, 0, 12), local(31, 0, 12)) == []
    assert alone.residence_at(local(4, 9, 12)) == HOUSE


def test_alternation_needs_residences() -> None:
    with pytest.raises(ValueError, match="aucun lieu de base"):
        Alternation((), TZ)


def test_temporary_access_applies_in_its_period_and_wins_over_the_default() -> None:
    station = Place("station", "Gare", Coordinates(50.25, 4.27))
    week = Access(HOUSE, station, timedelta(minutes=15), NINE, NINE + timedelta(days=7))
    inner = Recorder()
    adapter = AccessRouting(inner, [Access(HOUSE, STOP, timedelta(minutes=12)), week])
    search(
        adapter, HOUSE.coordinates, CAMPUS.coordinates, NINE + timedelta(days=1), arrive_by=False
    )
    search(
        adapter, HOUSE.coordinates, CAMPUS.coordinates, NINE + timedelta(days=8), arrive_by=False
    )
    # inside the period, then after it: the default again (each time the direct way as well)
    assert [c.origin for c in inner.calls if c.origin_access] == [
        station.coordinates,
        STOP.coordinates,
    ]


def test_a_failed_request_is_an_outage_even_when_another_access_regime_answered() -> None:
    class SecondFails(Recorder):
        """The search of the second regime (after the temporary access) fails."""

        def plan(self, request: PlanRequest) -> PlanPage:
            if request.time >= NINE + timedelta(minutes=15):
                raise RoutingUnavailableError("down")
            return super().plan(request)

    temporary = Access(HOUSE, STOP, timedelta(minutes=12), NINE, NINE + timedelta(minutes=15))
    inner = SecondFails()
    query = TripQuery(
        HOUSE.coordinates,
        CAMPUS.coordinates,
        depart_after=NINE,
        arrive_before=NINE + timedelta(hours=2),
    )
    with pytest.raises(RoutingUnavailableError):
        find_trips(AccessRouting(inner, [temporary]), query)
    # the first regime answered (through the access point and directly), the second failed
    assert [c.origin_access for c in inner.calls] == [True, False]


def test_two_temporal_accesses_use_departure_and_arrival_separately() -> None:
    origin = Access(HOUSE, STOP, timedelta(minutes=12), NINE, NINE + timedelta(minutes=15))
    destination = Access(
        CAMPUS,
        OTHER,
        timedelta(minutes=10),
        NINE + timedelta(hours=1),
        NINE + timedelta(hours=2),
    )
    inner = Recorder(minutes=50, remote=())
    adapter = AccessRouting(inner, [origin, destination])
    results = find_trips(
        adapter,
        TripQuery(
            HOUSE.coordinates,
            CAMPUS.coordinates,
            depart_after=NINE,
            arrive_before=NINE + timedelta(minutes=80),
        ),
    )
    assert any(
        j.legs[0].mode == ACCESS_MODE
        and j.legs[-1].mode == ACCESS_MODE
        and j.departure == NINE
        and j.arrival == NINE + timedelta(minutes=72)
        for j in results.journeys
    )
    # an access leg only where its access applies; the direct way is searched too
    assert all(
        origin.applies(j.departure) or j.legs[0].mode != ACCESS_MODE for j in results.journeys
    )
    assert all(
        destination.applies(j.arrival) or j.legs[-1].mode != ACCESS_MODE for j in results.journeys
    )
    assert any(ACCESS_MODE not in {leg.mode for leg in j.legs} for j in results.journeys)


def test_a_saved_access_is_one_way_and_a_better_direct_journey_wins() -> None:
    """10/12: the campus is reached from the station in 15 min, but the bus stops closer before
    the station: the direct journey arrives earlier and is kept; the access way stays an
    alternative. One access stated for a single search stays the only way."""
    station = Place("station", "Gare", Coordinates(50.45, 3.94))
    inner = Recorder(remote=())
    adapter = AccessRouting(inner, [Access(CAMPUS, station, timedelta(minutes=15))])
    journeys = search(adapter, OTHER.coordinates, CAMPUS.coordinates, NINE, arrive_by=False)
    assert [r.destination for r in inner.calls] == [station.coordinates, CAMPUS.coordinates]
    best, other = journeys
    assert best.arrival == NINE + timedelta(minutes=60) and len(best.legs) == 1
    assert other.legs[-1].mode == ACCESS_MODE and other.arrival == NINE + timedelta(minutes=75)
    once = AccessRouting(
        Recorder(remote=()), [Access(CAMPUS, station, timedelta(minutes=15), one_off=True)]
    )
    (only,) = search(once, OTHER.coordinates, CAMPUS.coordinates, NINE, arrive_by=False)
    assert only.legs[-1].mode == ACCESS_MODE
