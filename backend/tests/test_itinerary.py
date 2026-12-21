"""The single itinerary service: bounds, context objective, criteria, alternatives."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.const import JOURNEY_ALTERNATIVES, PREFERRED_WEIGHT
from tempo.transport.access import Access, AccessRouting, AccessStep, around, published_access
from tempo.transport.itinerary import (
    Criteria,
    Objective,
    TripCondition,
    TripConditions,
    TripQuery,
    connection_margins,
    find_trips,
    journey_payload,
)
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest, RoutingUnavailableError

TZ = ZoneInfo("Europe/Brussels")
A, B = Coordinates(50.85, 4.35), Coordinates(50.67, 4.61)


def at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 8, hour, minute, tzinfo=TZ)


def journey(start: datetime, minutes: int, transfers: int = 0, walk: int = 0) -> Journey:
    legs = []
    cursor = start
    if walk:
        legs.append(
            Leg(
                "WALK",
                "a",
                "s",
                cursor,
                cursor + timedelta(minutes=walk),
                cursor,
                cursor + timedelta(minutes=walk),
                realtime=False,
            )
        )
        cursor = legs[-1].end
    end = start + timedelta(minutes=minutes)
    legs.append(Leg("BUS", "s", "b", cursor, end, cursor, end, realtime=False))
    return Journey(tuple(legs), start, end, transfers, "fake")


class Timetable:
    """A departure every 15 min from 06:00, answering the requested window. 09:45 is fast
    (20 min, 2 transfers, 15 min walk); others take 50 min direct."""

    def __init__(self) -> None:
        self.calls: list[PlanRequest] = []
        self.slots = [
            journey(s, 20, 2, 15) if s == at(9, 45) else journey(s, 50)
            for s in (at(6) + timedelta(minutes=15 * i) for i in range(60))
        ]

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        anchor, window = request.time, request.window or timedelta(hours=2)
        slots = [
            j
            for j in self.slots
            if request.max_transfers is None or j.transfers <= request.max_transfers
        ]
        if request.arrive_by:
            return PlanPage(tuple(j for j in slots if anchor - window <= j.arrival <= anchor))
        return PlanPage(tuple(j for j in slots if anchor <= j.departure < anchor + window))


def test_connection_margin_excludes_walking_and_reflects_the_delay() -> None:
    inbound = Leg("RAIL", "A", "B", at(8), at(8, 35), at(8), at(8, 30), realtime=True)
    transfer = Leg("WALK", "B", "C", at(8, 35), at(8, 39), at(8, 30), at(8, 34), realtime=False)
    outbound = Leg("BUS", "C", "D", at(8, 40), at(9), at(8, 40), at(9), realtime=False)
    result = Journey((inbound, transfer, outbound), at(8), at(9), 1, "mock")
    assert connection_margins(result) == [
        {
            "arrival_stop": "B",
            "departure_stop": "C",
            "margin_seconds": 60,
        }
    ]


def test_latest_departure_for_an_appointment_needs_one_request() -> None:
    provider = Timetable()
    result = find_trips(
        provider, TripQuery(A, B, arrive_before=at(10), objective=Objective.LATEST_DEPARTURE)
    )
    # 09:15 and 09:45 arrive at 10:05: the latest departure that keeps the deadline is 09:00.
    assert result.best is not None and result.best.departure == at(9)
    assert result.best.arrival <= at(10)
    assert len(provider.calls) == 1 and provider.calls[0].arrive_by is True
    assert result.alternatives and all(j.arrival <= at(10) for j in result.alternatives)


def test_way_back_with_a_deadline_takes_the_earliest_arrival() -> None:
    """A return trip is not unbounded: it must arrive before the next commitment."""
    query = TripQuery(
        A, B, depart_after=at(8), arrive_before=at(9), objective=Objective.EARLIEST_ARRIVAL
    )
    result = find_trips(Timetable(), query)
    assert result.best is not None and result.best.departure == at(8)
    tight = TripQuery(
        A, B, depart_after=at(8), arrive_before=at(8, 30), objective=Objective.EARLIEST_ARRIVAL
    )
    assert find_trips(Timetable(), tight).best is None  # 50 min trips: impossible, not invented


def test_criteria_exclude_and_are_reported() -> None:
    window = TripQuery(A, B, depart_after=at(9, 40), arrive_before=at(10, 10))
    assert find_trips(Timetable(), window).best is not None
    provider = Timetable()
    strict = find_trips(provider, replace(window, max_transfers=0))
    assert strict.best is None and provider.calls[0].max_transfers == 0
    walk = find_trips(
        Timetable(), TripQuery(A, B, max_walk=timedelta(minutes=10), depart_after=at(9))
    )
    assert walk.best is not None and walk.best.transfers == 0


def test_single_bound_stays_within_its_span() -> None:
    result = find_trips(Timetable(), TripQuery(A, B, arrive_before=at(14)))
    assert result.best is not None and result.best.arrival >= at(12)
    wide = find_trips(Timetable(), TripQuery(A, B, arrive_before=at(14), span=timedelta(hours=6)))
    assert wide.best is not None and wide.best.departure == at(9, 45)


def test_queries_are_validated() -> None:
    with pytest.raises(ValueError, match="minimum departure"):
        TripQuery(A, B)
    with pytest.raises(ValueError, match="empty"):
        TripQuery(A, B, depart_after=at(10), arrive_before=at(9))


def test_objectives_opposite_to_the_search_direction_need_one_request() -> None:
    timetable = Timetable()
    forward = find_trips(
        timetable, TripQuery(A, B, depart_after=at(9), objective=Objective.LATEST_DEPARTURE)
    )
    assert forward.best is not None and forward.best.departure == at(11)
    assert [req.time for req in timetable.calls] == [at(9)]
    backward = find_trips(
        Timetable(), TripQuery(A, B, arrive_before=at(11), objective=Objective.EARLIEST_ARRIVAL)
    )
    assert backward.best is not None and at(9) <= backward.best.arrival < at(10)


@pytest.mark.parametrize(
    ("query", "first"),
    [
        (
            TripQuery(A, B, arrive_before=at(10), objective=Objective.LATEST_DEPARTURE),
            JOURNEY_ALTERNATIVES + 1,
        ),
        (
            TripQuery(A, B, depart_after=at(9), objective=Objective.EARLIEST_ARRIVAL),
            JOURNEY_ALTERNATIVES + 1,
        ),
        (
            TripQuery(
                A, B, depart_after=at(9), arrive_before=at(20), objective=Objective.EARLIEST_ARRIVAL
            ),
            JOURNEY_ALTERNATIVES + 1,
        ),
        (TripQuery(A, B, depart_after=at(9), arrive_before=at(20)), None),
        (TripQuery(A, B, depart_after=at(9), objective=Objective.LATEST_DEPARTURE), None),
        (
            TripQuery(
                A,
                B,
                depart_after=at(9),
                objective=Objective.EARLIEST_ARRIVAL,
                max_walk=timedelta(minutes=10),
            ),
            None,
        ),
    ],
    ids=[
        "latest departure",
        "earliest arrival",
        "earliest arrival in a range",
        "shortest",
        "opposite direction",
        "walking filtered by Tempo",
    ],
)
def test_only_an_objective_following_the_search_direction_asks_for_the_first_journeys(
    query: TripQuery, first: int | None
) -> None:
    provider = Timetable()
    find_trips(provider, query)
    assert [request.first for request in provider.calls] == [first]


def test_a_native_search_finds_the_best_and_every_alternative_wanted() -> None:
    provider = Timetable()
    query = TripQuery(
        A, B, depart_after=at(9), objective=Objective.EARLIEST_ARRIVAL, alternatives=8
    )
    find_trips(provider, query)
    assert provider.calls[0].first == 9


def test_a_context_ranking_needs_the_whole_window() -> None:
    provider = Timetable()
    query = TripQuery(A, B, depart_after=at(9), objective=Objective.EARLIEST_ARRIVAL)
    find_trips(provider, query, rank=lambda journey: journey.transfers)
    assert provider.calls[0].first is None


class Scripted:
    """Answers (or failures) in order, like MOTIS searching natively for the first journeys:
    ``reached`` tells how far it went from the anchor."""

    def __init__(self, *answers: PlanPage | RoutingUnavailableError) -> None:
        self.answers = list(answers)
        self.calls: list[PlanRequest] = []

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, RoutingUnavailableError):
            raise answer
        return answer


EARLIEST_BY_10 = TripQuery(
    A, B, depart_after=at(0), arrive_before=at(10), objective=Objective.EARLIEST_ARRIVAL
)
LATEST_BY_23 = TripQuery(
    A, B, depart_after=at(8), arrive_before=at(23), objective=Objective.LATEST_DEPARTURE
)


def test_first_journeys_found_natively_need_one_request() -> None:
    provider = Scripted(PlanPage((journey(at(5, 30), 50), journey(at(6), 50)), reached=at(6)))
    result = find_trips(provider, EARLIEST_BY_10)
    assert result.best is not None and result.best.departure == at(5, 30)
    (request,) = provider.calls
    assert request.first == JOURNEY_ALTERNATIVES + 1


@pytest.mark.parametrize(
    ("query", "reached", "found"),
    [(EARLIEST_BY_10, at(5), at(5, 30)), (LATEST_BY_23, at(18), at(9))],
    ids=["earliest arrival after midnight", "latest departure before the night"],
)
def test_an_empty_native_answer_before_the_edge_gets_one_whole_window_request(
    query: TripQuery, reached: datetime, found: datetime
) -> None:
    """The native extension stops when its first N + 1 hours hold no journey (measured:
    Bastogne-Liège at night)."""
    provider = Scripted(PlanPage(reached=reached), PlanPage((journey(found, 50),)))
    result = find_trips(provider, query)
    assert result.best is not None and result.best.departure == found
    native, whole = provider.calls
    assert native.first == JOURNEY_ALTERNATIVES + 1 and whole.first is None
    assert (whole.time, whole.window) == (native.time, native.window)


@pytest.mark.parametrize("reached", [at(10, 1), None], ids=["edge reached", "no transit search"])
def test_an_empty_native_answer_covering_the_range_is_final(reached: datetime | None) -> None:
    provider = Scripted(PlanPage(reached=reached))
    assert find_trips(provider, EARLIEST_BY_10).best is None
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "answers",
    [
        (RoutingUnavailableError("down"),),
        (PlanPage(reached=at(5)), RoutingUnavailableError("down")),
    ],
    ids=["native request", "whole-window request"],
)
def test_a_failure_of_either_request_is_an_outage(
    answers: tuple[PlanPage | RoutingUnavailableError, ...],
) -> None:
    with pytest.raises(RoutingUnavailableError):
        find_trips(Scripted(*answers), EARLIEST_BY_10)


def test_direct_route_uses_exact_departure_even_on_an_unaligned_minute() -> None:
    class Walk:
        def plan(self, request: PlanRequest) -> PlanPage:
            start = request.time.replace(second=0)
            end = start + timedelta(minutes=6)
            return PlanPage(
                direct=(
                    Journey(
                        (Leg("WALK", "a", "b", start, end, start, end, False),),
                        start,
                        end,
                        0,
                        "fake",
                    ),
                )
            )

    start = at(9) + timedelta(seconds=30)
    result = find_trips(
        Walk(), TripQuery(A, B, depart_after=start, objective=Objective.EARLIEST_ARRIVAL)
    )
    assert result.best is not None and result.best.departure == start
    assert result.best.arrival == start + timedelta(minutes=6)
    assert not result.alternatives


# --- Characterisation independent of how the provider pages its answers -------------------------
# A provider that answers ONE request with every journey of the day (no cursor, no window).


class FullWindow(Timetable):
    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail

    def plan(self, request: PlanRequest) -> PlanPage:
        if self.fail:
            raise RoutingUnavailableError("down")
        self.calls.append(request)
        return PlanPage(
            tuple(
                j
                for j in self.slots
                if (request.max_transfers is None or j.transfers <= request.max_transfers)
                and (request.max_travel is None or j.duration <= request.max_travel)
                and (
                    j.arrival <= request.time if request.arrive_by else j.departure >= request.time
                )
            )
        )


def departures(journeys: list[Journey]) -> list[tuple[int, int]]:
    return [(j.departure.hour, j.departure.minute) for j in journeys]


def test_shortest_in_a_range_keeps_the_best_and_every_alternative_in_bounds() -> None:
    result = find_trips(FullWindow(), TripQuery(A, B, depart_after=at(9), arrive_before=at(11)))
    assert result.best is not None and result.best.departure == at(9, 45)
    assert result.best.duration == timedelta(minutes=20)
    assert sorted(departures(result.alternatives)) == [(9, 0), (9, 15), (9, 30), (10, 0)]
    assert all(at(9) <= j.departure and j.arrival <= at(11) for j in result.journeys)
    assert result.journeys == sorted(result.journeys, key=lambda j: (j.duration, j.transfers))


def test_bounds_are_closed_and_exclude_what_leaves_early_or_arrives_late() -> None:
    # 09:00 -> 09:50 and 10:00 -> 10:50: both bounds are reached exactly, nothing beyond.
    result = find_trips(
        FullWindow(),
        TripQuery(A, B, depart_after=at(9), arrive_before=at(10, 50), max_transfers=0),
    )
    assert sorted(departures(result.journeys)) == [(9, 0), (9, 15), (9, 30), (10, 0)]
    assert all(at(9) <= j.departure and j.arrival <= at(10, 50) for j in result.journeys)
    assert any(j.arrival == at(10, 50) for j in result.journeys)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (TripQuery(A, B, arrive_before=at(10), objective=Objective.LATEST_DEPARTURE), (9, 0)),
        (
            TripQuery(
                A,
                B,
                depart_after=at(8),
                arrive_before=at(9),
                objective=Objective.EARLIEST_ARRIVAL,
            ),
            (8, 0),
        ),
        (TripQuery(A, B, depart_after=at(9, 5), objective=Objective.EARLIEST_ARRIVAL), (9, 15)),
        (TripQuery(A, B, depart_after=at(9)), (9, 45)),
        (TripQuery(A, B, arrive_before=at(14), span=timedelta(hours=6)), (9, 45)),
    ],
    ids=["latest departure", "way back", "earliest arrival", "shortest", "wide single bound"],
)
def test_objective_picks_the_expected_departure(
    query: TripQuery, expected: tuple[int, int]
) -> None:
    result = find_trips(FullWindow(), query)
    assert result.best is not None and departures([result.best]) == [expected]


def test_single_bound_arrival_stays_within_its_span() -> None:
    result = find_trips(FullWindow(), TripQuery(A, B, arrive_before=at(14)))
    assert result.best is not None and result.best.arrival >= at(12)  # the 10:05 one is too early
    assert all(at(12) <= j.arrival <= at(14) for j in result.journeys)


def test_no_journey_in_time_is_no_candidate_not_an_error() -> None:
    tight = TripQuery(A, B, depart_after=at(8), arrive_before=at(8, 30))
    result = find_trips(FullWindow(), tight)
    assert result.best is None and result.journeys == [] and result.alternatives == []


def test_provider_down_raises_routing_unavailable() -> None:
    with pytest.raises(RoutingUnavailableError):
        find_trips(FullWindow(fail=True), TripQuery(A, B, depart_after=at(9)))


def test_criteria_filter_and_reach_the_provider() -> None:
    provider = FullWindow()
    window = TripQuery(A, B, depart_after=at(9, 40), arrive_before=at(10, 10))
    assert find_trips(provider, window).best is not None  # the fast 09:45, 2 transfers
    direct = find_trips(provider, replace(window, max_transfers=0))
    assert direct.best is None and provider.calls[-1].max_transfers == 0
    walking_limit = find_trips(
        FullWindow(), TripQuery(A, B, depart_after=at(9), max_walk=timedelta(minutes=10))
    )
    assert walking_limit.best is not None and walking_limit.best.transfers == 0
    assert all(j.transfers == 0 for j in walking_limit.journeys)
    none = find_trips(
        FullWindow(), replace(window, max_walk=timedelta(minutes=10), max_transfers=None)
    )
    assert none.best is None  # only the 15 min walking journey fits the window


def condition(
    criteria: Mapping[str, object],
    *,
    wanted: bool = True,
    weight: int | None = PREFERRED_WEIGHT,
    activity: str | None = None,
) -> TripCondition:
    """A trip condition applying all the time (its ranges: ``db.store.trip_conditions``)."""
    return TripCondition(
        "c1", wanted, weight, activity, Criteria.model_validate(criteria), lambda _: True
    )


def conditions(*items: TripCondition) -> TripConditions:
    return TripConditions(items, TZ)


def _preferences(*, strict: bool) -> TripConditions:
    return conditions(condition({"max_transfers": 0}, weight=None if strict else PREFERRED_WEIGHT))


def test_soft_preference_ranks_but_never_excludes() -> None:
    query = TripQuery(
        A,
        B,
        depart_after=at(9),
        arrive_before=at(11),
        preference=_preferences(strict=False).scorer(None, None),
    )
    result = find_trips(FullWindow(), query)
    assert result.best is not None and result.best.transfers == 0  # not the fast 2-transfer one
    assert any(j.departure == at(9, 45) for j in result.alternatives)  # still offered


def test_strict_preference_filters() -> None:
    query = TripQuery(
        A,
        B,
        depart_after=at(9),
        arrive_before=at(11),
        preference=_preferences(strict=True).scorer(None, None),
    )
    result = find_trips(FullWindow(), query)
    assert result.best is not None and all(j.transfers == 0 for j in result.journeys)
    assert all(j.departure != at(9, 45) for j in result.journeys)


def test_door_to_door_limit_counts_a_personal_access_even_if_the_provider_ignores_it() -> None:
    """Access (12 min) + a 175 min bus exceeds a 3 h limit: rejected; without access it is kept."""
    long_trip = journey(at(9), 175)

    home = Place("home", "Maison", A)
    stop = Place("stop", "Arret", Coordinates(50.86, 4.36))

    class OneTrip:
        """The bus, from the stop only when ``remote`` (none near the house)."""

        def __init__(self, remote: bool = False) -> None:
            self.remote = remote

        def plan(self, request: PlanRequest) -> PlanPage:
            return PlanPage(() if self.remote and request.origin == A else (long_trip,))

    limit = timedelta(hours=3)
    query = TripQuery(A, B, depart_after=at(9))
    with_access = AccessRouting(
        OneTrip(remote=True), [Access(home, stop, timedelta(minutes=12))], limit
    )
    assert find_trips(with_access, query).best is None
    plain = find_trips(AccessRouting(OneTrip(), [], limit), query)
    assert plain.best is not None and plain.best.duration == timedelta(minutes=175)


# --- trip conditions ------------------------------------------------------------------------------


def _ride(
    day: int | date, hour: int, minute: int, *legs: tuple[str, str | None, str, str, int]
) -> Journey:
    """A journey on ``day`` (of December 2026 for a number) leaving at ``hour:minute``: legs
    (mode, line, from, to, minutes), the RAIL legs passing « Halte »."""
    when = date(2026, 12, day) if isinstance(day, int) else day
    cursor = start = datetime.combine(when, time(hour, minute), tzinfo=TZ)
    built = []
    for mode, line, origin, destination, minutes in legs:
        end = cursor + timedelta(minutes=minutes)
        stops = ("Halte",) if mode == "RAIL" else ()
        built.append(
            Leg(
                mode,
                origin,
                destination,
                cursor,
                end,
                cursor,
                end,
                False,
                line=line,
                intermediate_stops=stops,
            )
        )
        cursor = end
    transit = sum(leg.mode != "WALK" for leg in built)
    return Journey(tuple(built), start, cursor, max(transit - 1, 0), "fake")


TRAIN = (
    ("WALK", None, "START", "Gare", 10),
    ("RAIL", "S8", "Gare", "Halle", 20),
    ("BUS", "71", "Halle", "Campus", 15),
)
RIDE = _ride(8, 7, 0, *TRAIN)
"""Walk 07:00-07:10 to Gare, train S8 07:10-07:30 to Halle passing Halte, bus 71 07:30-07:45:
one transfer, at Halle."""
CRITERIA = [
    ({"line": "S8"}, {"line": "12"}),
    ({"mode": "rail"}, {"mode": "TRAM"}),
    ({"stop": "Halte"}, {"stop": "Nulle part"}),
    ({"stop": "gare"}, {"stop": "Campus Sud"}),  # boarding, any case
    ({"via": "Halle"}, {"via": "Gare"}),  # Gare: boarded after a walk, not a transfer
    ({"max_transfers": 1}, {"max_transfers": 0}),
    (
        {"boarding": [{"start": "07:05", "end": "07:10"}]},
        {"boarding": [{"start": "07:11", "end": "07:29"}]},
    ),
    ({"leave_after": "07:00"}, {"leave_after": "07:01"}),
    ({"arrive_by": "07:45"}, {"arrive_by": "07:44"}),
    (
        {"line": "71", "boarding": [{"start": "07:30", "end": "07:30"}]},
        {"line": "S8", "boarding": [{"start": "07:30", "end": "07:30"}]},
    ),
]
"""Criteria the ride meets, and criteria it misses (line, mode, stop and boarding time on one
same leg)."""


@pytest.mark.parametrize(("met", "missed"), CRITERIA, ids=[str(m) for m, _ in CRITERIA])
@pytest.mark.parametrize("wanted", [True, False], ids=["wanted", "avoided"])
@pytest.mark.parametrize("strict", [True, False], ids=["strict", "soft"])
def test_each_criterion_wanted_or_avoided_strict_or_soft(
    met: dict[str, object], missed: dict[str, object], wanted: bool, strict: bool
) -> None:
    """A wanted condition is missed by a journey that does not meet its criteria, an avoided one
    by a journey that does; a strict one missed removes the journey (first of the score), a
    soft one costs its weight."""
    for criteria, meets in ((met, True), (missed, False)):
        weight = None if strict else 7_000
        score = conditions(condition(criteria, wanted=wanted, weight=weight)).scorer(None, None)
        assert score is not None
        failed = meets != wanted
        assert score(RIDE) == ((int(failed), 0) if strict else (0, 7_000 * failed)), criteria


def test_the_weights_of_the_soft_conditions_missed_add_up() -> None:
    both = conditions(
        condition({"line": "12"}, weight=100),
        condition({"mode": "TRAM"}, weight=20),
        condition({"line": "S8"}, wanted=False, weight=None),
    )
    score = both.scorer(None, None)
    assert score is not None and score(RIDE) == (1, 120)


def test_a_condition_concerns_its_places_and_its_activity_only() -> None:
    """Every journey, those from or to a place, those to and from an activity."""
    rule = {"line": "12"}
    assert conditions(condition(rule)).scorer("kot", "campus") is not None
    placed = conditions(condition({**rule, "from_place": "kot", "to_place": "campus"}))
    assert placed.scorer("kot", "campus") is not None
    assert placed.scorer("gare", "campus") is None and placed.scorer("kot", "gare") is None
    assert placed.scorer(None, "campus") is None  # from the phone position: not a place
    own = conditions(condition(rule, activity="a1"))
    assert own.scorer(None, None, ("event:x", "activity:a1")) is not None
    assert own.scorer(None, None, ("activity:a2",)) is None and own.scorer(None, None) is None
    assert own.scope(("event:x", "activity:a1", "activity:a2")) == ("activity:a1",)


def test_criteria_need_content_and_boarding_windows_do_not_cross_midnight() -> None:
    with pytest.raises(ValueError, match="indiquez"):
        Criteria.model_validate({"from_place": "kot"})
    with pytest.raises(ValueError, match="minuit"):
        Criteria.model_validate({"boarding": [{"start": "23:50", "end": "00:20"}]})


def test_published_access_legs_surround_a_refreshed_ride_on_either_side() -> None:
    """Issue #18: the access legs of a published journey (first, last, or both) are read back
    and put around MOTIS's ride again; without any, the ride is returned as is."""
    t0 = datetime(2026, 12, 7, 8, tzinfo=UTC)
    ride = Journey(
        (
            Leg(
                "BUS",
                "a",
                "b",
                t0,
                t0 + timedelta(minutes=20),
                t0,
                t0 + timedelta(minutes=20),
                False,
            ),
        ),
        t0,
        t0 + timedelta(minutes=20),
        0,
        "motis",
        "native",
    )
    before = AccessStep("Maison", "Arrêt", timedelta(minutes=10))
    after = AccessStep("Gare", "Campus", timedelta(minutes=15))
    for start, end in ((before, None), (None, after), (before, after)):
        published = around(ride, start, end)
        legs = journey_payload(published, operator_key="agency")["legs"]
        assert published_access(legs) == (start, end)
        assert published.itinerary_id == "native"
        assert published.departure == t0 - (start.duration if start else timedelta())
        assert published.arrival == ride.arrival + (end.duration if end else timedelta())
    assert around(ride, None, None) is ride
    assert published_access([]) == (None, None)
    assert published_access(journey_payload(ride, operator_key="agency")["legs"]) == (None, None)
