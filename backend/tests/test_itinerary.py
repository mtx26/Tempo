"""The single itinerary service: bounds, context objective, criteria, paging, alternatives."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.const import ROUTING_MAX_PAGES
from tempo.transport.itinerary import (
    CachedRouting,
    Objective,
    TripQuery,
    connection_margins,
    find_trips,
)
from tempo.transport.places import Coordinates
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
    """A departure every 15 min from 06:00, at most 3 per answer (like MOTIS). 09:45 is fast
    (20 min, 2 transfers, 15 min walk); others take 50 min direct."""

    def __init__(self, fail_after: int | None = None, page_size: int = 100) -> None:
        self.calls: list[PlanRequest] = []
        self.page_size = page_size
        self.fail_after = fail_after
        self.slots = [
            journey(s, 20, 2, 15) if s == at(9, 45) else journey(s, 50)
            for s in (at(6) + timedelta(minutes=15 * i) for i in range(60))
        ]

    def plan(self, request: PlanRequest) -> PlanPage:
        if self.fail_after is not None and len(self.calls) >= self.fail_after:
            raise RoutingUnavailableError("down")
        self.calls.append(request)
        anchor = (
            datetime.fromtimestamp(int(request.cursor.split("|")[1]), UTC)
            if request.cursor
            else request.time
        )
        window = request.window or timedelta(hours=2)
        slots = [
            j
            for j in self.slots
            if request.max_transfers is None or j.transfers <= request.max_transfers
        ]
        if request.arrive_by:
            candidates = [j for j in slots if anchor - window <= j.arrival <= anchor]
            page = candidates[-self.page_size :]
            cutoff = min(j.arrival for j in page) if candidates != page else anchor - window
            return PlanPage(tuple(page), cursor=f"EARLIER|{int(cutoff.timestamp())}")
        candidates = [j for j in slots if anchor <= j.departure < anchor + window]
        page = candidates[: self.page_size]
        cutoff = (
            max(j.departure for j in page) + timedelta(minutes=1)
            if candidates != page
            else anchor + window
        )
        return PlanPage(tuple(page), cursor=f"LATER|{int(cutoff.timestamp())}")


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


def test_shortest_explores_the_whole_window_and_keeps_alternatives() -> None:
    provider = Timetable(page_size=2)
    result = find_trips(provider, TripQuery(A, B, depart_after=at(9), arrive_before=at(11)))
    assert result.best is not None and result.best.departure == at(9, 45)
    assert 1 < result.pages <= ROUTING_MAX_PAGES and len(result.alternatives) == 4  # all kept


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


def test_outage_first_page_raises_later_page_is_incomplete() -> None:
    with pytest.raises(RoutingUnavailableError):
        find_trips(Timetable(fail_after=0), TripQuery(A, B, depart_after=at(9)))
    partial = find_trips(
        Timetable(fail_after=1, page_size=2),
        TripQuery(A, B, depart_after=at(9), arrive_before=at(12)),
    )
    assert partial.incomplete and partial.interrupted and partial.best is not None


def test_queries_are_validated() -> None:
    with pytest.raises(ValueError, match="minimum departure"):
        TripQuery(A, B)
    with pytest.raises(ValueError, match="empty"):
        TripQuery(A, B, depart_after=at(10), arrive_before=at(9))


def test_cached_routing_calls_the_provider_once_per_request() -> None:
    provider = Timetable()
    cached = CachedRouting(provider)
    for _ in range(3):
        cached.plan(PlanRequest(A, B, at(9)))
    assert len(provider.calls) == 1


def test_native_range_covers_objectives_in_the_opposite_direction() -> None:
    timetable = Timetable(page_size=3)
    forward = find_trips(
        timetable, TripQuery(A, B, depart_after=at(9), objective=Objective.LATEST_DEPARTURE)
    )
    assert forward.best is not None and forward.best.departure == at(11)
    assert all(req.time == at(9) for req in timetable.calls)
    assert all(req.cursor for req in timetable.calls[1:])
    backward = find_trips(
        Timetable(), TripQuery(A, B, arrive_before=at(11), objective=Objective.EARLIEST_ARRIVAL)
    )
    assert backward.best is not None and at(9) <= backward.best.arrival < at(10)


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
    assert not result.alternatives and result.pages == 1
