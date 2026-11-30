"""The replay benchmark's routing and travel profiles (``benchmarks/replay_bench.py``), on a small
synthetic recording: the real MOTIS answers stay outside the repository."""

import json
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from benchmarks.replay_bench import (
    PLACE,
    TZ,
    ReplayProfiles,
    ReplayRouting,
    Timetable,
)
from tempo.planning.profiles import Wanted, context_hash, day_query
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import Objective, TripQuery, find_trips
from tempo.transport.places import Coordinates
from tempo.transport.routing import Journey, PlanRequest, RoutingUnavailableError

TUESDAY, SATURDAY = date(2026, 12, 8), date(2026, 12, 12)
R1, ULB = PLACE["r1"], PLACE["ulb"]


def at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=TZ)


@pytest.fixture
def timetable(tmp_path: Path) -> Timetable:
    """Recorded Wednesday 2/12: three journeys (one after midnight) and a 50-min walk;
    Saturday 5/12: one journey; Sunday 6/12: only the way back."""
    recorded = {
        "weekday": {
            "r1>ulb": [
                ["2026-12-02T06:00:00Z", "2026-12-02T06:40:00Z", 0],
                ["2026-12-02T06:30:00Z", "2026-12-02T07:15:00Z", 1],
                ["2026-12-02T23:30:00Z", "2026-12-03T00:20:00Z", 0],
                ["DIRECT", 3000, 0],
            ]
        },
        "saturday": {"r1>ulb": [["2026-12-05T09:00:00Z", "2026-12-05T09:45:00Z", 2]]},
        "sunday": {"ulb>r1": [["2026-12-06T17:00:00Z", "2026-12-06T17:40:00Z", 0]]},
    }
    for kind, pairs in recorded.items():
        (tmp_path / f"journeys-{kind}.json").write_text(json.dumps({"data": pairs}))
    return Timetable(tmp_path)


def times(journeys: tuple[Journey, ...]) -> list[tuple[str, str]]:
    """Local departure (day and time) and arrival of each journey."""
    return [
        (f"{j.departure.astimezone(TZ):%d %H:%M}", f"{j.arrival.astimezone(TZ):%H:%M}")
        for j in journeys
    ]


def test_a_recorded_day_answers_every_date_of_its_type(timetable: Timetable) -> None:
    routing = ReplayRouting(timetable)
    hours = timedelta(hours=2)
    forward = routing.plan(
        PlanRequest(R1.coordinates, ULB.coordinates, at(TUESDAY, 7), window=hours)
    )
    assert times(forward.itineraries) == [("08 07:00", "07:40"), ("08 07:30", "08:15")]
    assert times(forward.direct) == [("08 07:00", "07:50")]  # the walk, at the anchor
    backward = routing.plan(
        PlanRequest(R1.coordinates, ULB.coordinates, at(TUESDAY, 8), arrive_by=True, window=hours)
    )
    assert times(backward.itineraries) == [("08 07:00", "07:40")]
    assert times(backward.direct) == [("08 07:10", "08:00")]
    night = routing.plan(
        PlanRequest(R1.coordinates, ULB.coordinates, at(TUESDAY, 23), window=hours)
    )
    assert times(night.itineraries) == [("09 00:30", "01:20")]  # Tuesday's service, after midnight
    saturday = routing.plan(
        PlanRequest(R1.coordinates, ULB.coordinates, at(SATURDAY, 9), window=hours)
    )
    assert times(saturday.itineraries) == [("12 10:00", "10:45")]
    assert saturday.direct == ()  # no walk recorded on Saturday
    fewer = routing.plan(
        PlanRequest(R1.coordinates, ULB.coordinates, at(TUESDAY, 7), window=hours, max_transfers=0)
    )
    assert times(fewer.itineraries) == [("08 07:00", "07:40")]


def test_requests_are_counted_by_motive(timetable: Timetable) -> None:
    routing = ReplayRouting(timetable)
    routing.covered = {("r1", "ulb", TUESDAY)}
    routing.compromised = {("ulb", "r1", TUESDAY)}
    routing.access_points = {"cambre": "ulb"}
    phone = Coordinates(R1.coordinates.lat + 0.00072, R1.coordinates.lon)
    cambre = PLACE["cambre"].coordinates
    for origin, destination, day, access in (
        (R1.coordinates, ULB.coordinates, TUESDAY, False),  # covered
        (R1.coordinates, cambre, TUESDAY, True),  # the ULB through its access point: covered
        (R1.coordinates, ULB.coordinates, TUESDAY + timedelta(days=1), False),  # missing
        (R1.coordinates, cambre, TUESDAY, False),  # the park itself: missing
        (ULB.coordinates, R1.coordinates, TUESDAY, False),  # compromised
        (phone, ULB.coordinates, TUESDAY, False),  # gps
    ):
        request = PlanRequest(origin, destination, at(day, 7), destination_access=access)
        routing.plan(request)
    assert routing.requests == {"covered": 2, "missing": 2, "compromised": 1, "gps": 1}
    routing.down = True
    with pytest.raises(RoutingUnavailableError):
        routing.plan(PlanRequest(R1.coordinates, ULB.coordinates, at(TUESDAY, 7)))
    assert routing.requests["covered"] == 3  # an outage still receives the request
    with pytest.raises(ValueError, match="no recorded journeys"):
        routing.place_of(Coordinates(50.5, 4.0))


def test_profiles_are_built_and_read_in_the_step_4_format(timetable: Timetable) -> None:
    static = ReplayRouting(timetable)
    access = AccessRouting(static, [])
    query = day_query(R1, ULB, TUESDAY, TZ)
    key = ("r1", "ulb", TUESDAY)
    profiles = ReplayProfiles(
        access, {key: Wanted(R1, ULB, TUESDAY, context_hash(access, query), query)}
    )

    profile = profiles.profile(access, R1, ULB, TUESDAY)
    again = profiles.profile(access, R1, ULB, TUESDAY)
    assert profile is not None and again is not None
    assert sum(static.requests.values()) == 1  # one whole-day search, then read as stored
    assert json.loads(profiles._stored[key])[0]["itineraries"]
    for deadline in (at(TUESDAY, 7, 45), at(TUESDAY, 8, 20)):
        live = find_trips(
            AccessRouting(ReplayRouting(timetable), []),
            TripQuery(
                R1.coordinates,
                ULB.coordinates,
                depart_after=deadline - timedelta(hours=3),
                arrive_before=deadline,
                objective=Objective.LATEST_DEPARTURE,
            ),
        ).best
        reserved = again.reserve(deadline)
        assert live is not None and reserved is not None
        assert (reserved.departure, reserved.arrival) == (live.departure, live.arrival)

    assert profiles.profile(access, ULB, R1, TUESDAY) is None  # never built: routed directly
    temporary = Access(ULB, PLACE["cambre"], timedelta(minutes=8), at(TUESDAY, 0), at(TUESDAY, 12))
    later = AccessRouting(static, [temporary])  # stated after the build: another context
    assert profiles.profile(later, R1, ULB, TUESDAY) is None
    changed = Wanted(R1, ULB, TUESDAY, context_hash(later, query), query)
    assert profiles.covered({key: changed}) == set()
    assert profiles.covered({key: profiles.built[key]}) == {key}
