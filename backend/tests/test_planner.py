"""The planner with the journeys inside the model (``planning.planner``, refonte E step 6),
without a database: its travel tables choose as the routing does, profiles spare every request,
an outage keeps the stored timetable unconfirmed, the journeys published are those the model
reserved (the class tolerance chosen by the 6:1 rule in the free time), placing dominates every
preference, and the validator's refusal gets one more resolution."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from tempo.planning import engine, planner
from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
    ProfileReader,
)
from tempo.planning.planner import _Day, plan
from tempo.scheduler.model import PlanningProblem, PlanResult, StudyDemand
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import Objective, TravelProfile, TripQuery, answer_payload, search
from tempo.transport.places import Place
from tempo.transport.routing import (
    Journey,
    PlanPage,
    PlanRequest,
    RoutingProvider,
    RoutingUnavailableError,
)
from tempo.transport.travel import TravelStatus
from tests.test_engine import CAMPUS, CLUB, DAD, TZ, FakeRouting, Timetable, at, data, lecture
from tests.test_travel_profile import HOME as PROFILE_HOME
from tests.test_travel_profile import (
    PREFERENCES,
    STOP,
    STRICT,
    Network,
    day_profile,
)
from tests.test_travel_profile import at as profile_at


def times(journey: Journey | None) -> tuple[datetime, datetime] | None:
    return None if journey is None else (utc(journey.departure), utc(journey.arrival))


@pytest.mark.parametrize("kept", [False, True], ids=["searched", "stored"])
@pytest.mark.parametrize("preference", [None, PREFERENCES, STRICT], ids=["none", "soft", "strict"])
@pytest.mark.parametrize("access", [False, True], ids=["direct", "access"])
def test_the_tables_choose_as_the_routing_does(
    preference: object, access: bool, kept: bool
) -> None:
    """Every 5 minutes of the day, the latest departure arriving by then and the earliest
    arrival leaving from then (within 3 h) are those ``TravelProfile`` reads (``reserve``,
    ``trips``): same acceptance, same ranking, access regimes and walks included. Read from a
    stored profile (``TravelProfile.stored``, each journey decoded when it is chosen), the
    table gives the very journey the whole decoded profile reserves."""
    accesses = (
        [Access(PROFILE_HOME, STOP, timedelta(minutes=10), profile_at(9), profile_at(15))]
        if access
        else []
    )
    profile = day_profile(AccessRouting(Network(), accesses, timedelta(minutes=180)))
    if kept:
        payload = json.loads(json.dumps([answer_payload(a) for a in profile.answers]))
        profile = TravelProfile.stored(
            profile.origin, profile.destination, payload, profile.max_journey
        )
        decoded = TravelProfile.stored(
            profile.origin, profile.destination, payload, profile.max_journey
        )
    table = _Day(profile, True, preference)  # type: ignore[arg-type]
    for minutes in range(0, 24 * 60, 5):
        instant = profile_at(0) + timedelta(minutes=minutes)
        reserve = profile.reserve(instant, preference)  # type: ignore[arg-type]
        expected = None if reserve is None else (utc(reserve.departure), utc(reserve.arrival))
        assert times(table.latest(instant)) == expected, instant
        if kept:  # the whole profile decoded at once
            assert table.latest(instant) == decoded.reserve(instant, preference)  # type: ignore[arg-type]
        until = instant + timedelta(hours=3)
        best = profile.trips(
            TripQuery(
                profile.origin,
                profile.destination,
                depart_after=instant,
                arrive_before=until,
                objective=Objective.EARLIEST_ARRIVAL,
                preference=preference,  # type: ignore[arg-type]
            )
        ).best
        expected = None if best is None else (utc(best.departure), utc(best.arrival))
        assert times(table.earliest(instant, until)) == expected, instant


class Counting:
    """A routing that counts its requests (``up`` False: its health probe fails)."""

    def __init__(self, inner: object, up: bool = True) -> None:
        self.inner = inner
        self.up = up
        self.calls: list[PlanRequest] = []

    def check(self) -> None:
        if not self.up:
            raise RoutingUnavailableError("MOTIS down")

    def plan(self, request: PlanRequest) -> PlanPage:
        self.calls.append(request)
        page: PlanPage = self.inner.plan(request)  # type: ignore[attr-defined]
        return page


def stored(source: RoutingProvider) -> ProfileReader:
    """Profiles of every pair and date, searched in ``source`` as the worker does."""
    found: dict[tuple[str, str, date], TravelProfile] = {}

    def read(
        routing: AccessRouting, origin: Place, destination: Place, day: date
    ) -> TravelProfile | None:
        key = (origin.id, destination.id, day)
        if key not in found:
            start = datetime.combine(day, datetime.min.time(), tzinfo=TZ)
            query = TripQuery(
                origin.coordinates,
                destination.coordinates,
                depart_after=start,
                span=timedelta(days=1),
                realtime=False,
            )
            found[key] = TravelProfile(
                origin.coordinates,
                destination.coordinates,
                tuple(search(AccessRouting(source, [], routing.max_journey), query)),
                routing.max_journey,
            )
        return found[key]

    return read


def week(**overrides: object) -> PlanningInput:
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=60), at(8, 12, 20), at(8, 16), place=CLUB, training=True
    )
    values: dict[str, object] = {
        "commitments": [lecture(8, 10, 12), lecture(9, 10, 12)],
        "activities": [request],
        "demands": [StudyDemand("a", "Analyse", 120, at(9, 23, 59))],
    }
    values.update(overrides)
    return data(**values)


def test_profiles_spare_every_request_and_a_missing_pair_is_searched_once_a_day() -> None:
    """Every pair and date read from the profiles: no request. Without them, one search of
    the day per pair and date the calculation reads, whatever the number of journeys."""
    routing = Counting(FakeRouting())
    outcome = plan(replace(week(), profiles=stored(FakeRouting())), routing)
    assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
    assert routing.calls == []
    routing = Counting(FakeRouting())
    outcome = plan(week(), routing)
    assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
    searched = [(r.origin, r.destination, r.time.astimezone(TZ).date()) for r in routing.calls]
    assert len(searched) == len(set(searched))


def test_an_outage_keeps_the_stored_timetable_unconfirmed_and_never_invents_the_rest() -> None:
    """MOTIS down (its probe): the journeys of the profiles are published ``unconfirmed`` and
    reported ``routing_unavailable`` (one outage notice), the plan is partial; without a
    profile the journey is ``unknown`` and its time blocked."""
    down = Counting(FakeRouting(fail=True), up=False)
    outcome = plan(replace(week(activities=[]), profiles=stored(FakeRouting())), down)
    assert down.calls == []
    assert {b.status for b in outcome.travel} == {TravelStatus.UNCONFIRMED}
    assert outcome.status is OutcomeStatus.PARTIAL and outcome.violations == []
    assert {i.code for i in outcome.issues} == {"routing_unavailable"}
    unanswered = Counting(FakeRouting(fail=True), up=False)
    blind = plan(week(activities=[]), unanswered)
    assert {b.status for b in blind.travel} == {TravelStatus.UNKNOWN}
    assert unanswered.calls == []  # the probe failed: no search in the calculation


class Failing:
    """MOTIS answering its probe, then failing from its first request towards ``place``."""

    def __init__(self, place: Place) -> None:
        self.inner = FakeRouting()
        self.place = place
        self.failed = False

    def plan(self, request: PlanRequest) -> PlanPage:
        if self.failed or request.destination == self.place.coordinates:
            self.failed = True
            raise RoutingUnavailableError("MOTIS down")
        return self.inner.plan(request)


def test_during_an_outage_a_journey_searched_in_the_calculation_stays_routed() -> None:
    """MOTIS fails during the calculation (towards the club): the journey of the stored
    timetable is ``unconfirmed`` (Wednesday), the one searched successfully before the failure
    stays ``routed`` (Tuesday)."""
    profiles = stored(FakeRouting())

    def campus_only(
        routing: AccessRouting, origin: Place, destination: Place, day: date
    ) -> TravelProfile | None:
        return profiles(routing, origin, destination, day) if day == date(2026, 12, 9) else None

    visit = Commitment("dad-9", "Visite", at(9, 10), at(9, 12), CommitmentKind.OTHER, DAD)
    problem = week(commitments=[lecture(8, 10, 12), visit], demands=[])
    outcome = plan(replace(problem, profiles=campus_only), Failing(CLUB))
    status = {b.start.astimezone(TZ).day: b.status for b in outcome.travel if not b.returning}
    assert status == {8: TravelStatus.ROUTED, 9: TravelStatus.UNCONFIRMED}


def test_the_class_tolerance_avoids_a_long_wait_in_the_time_the_plan_leaves_free() -> None:
    """Decision D1. Trains at 7:05 and 9:28 (30 min): alone, the 9:28, 8 minutes late, rather
    than 2 h 25 of waiting (the 6:1 rule of ``travel.class_trip``); with two hours of study due
    in the morning, the model takes the same train to free them (``late`` reserved)."""
    lesson = lecture(9, 10, 12)
    sparse = Timetable([at(9, 7, 5), at(9, 9, 28), at(9, 12, 30)])
    tolerance = timedelta(minutes=10)
    alone = plan(data(commitments=[lesson], class_tolerance=tolerance), sparse)
    (there,) = [b for b in alone.travel if b.destination == CAMPUS]
    assert there.journey is not None and there.journey.departure == at(9, 9, 28)
    assert there.end == at(9, 10, 8)
    morning = plan(
        data(
            commitments=[lesson],
            class_tolerance=tolerance,
            demands=[StudyDemand("a", "Analyse", 120, at(9, 23, 59))],
            availability=[Interval(at(9, 7, 0), at(9, 9, 30))],
        ),
        sparse,
    )
    (there,) = [b for b in morning.travel if b.destination == CAMPUS]
    assert there.journey is not None and there.journey.departure == at(9, 9, 28)
    assert there.end == at(9, 10, 8) and morning.unplanned_minutes == {}


def test_the_journey_the_model_reserved_is_the_one_published() -> None:
    """Swimming at the club 7:00-8:00, a call 8:00-9:15, a class at 10:00 (tolerance 10):
    only the 9:28 train, 8 minutes late, lets both be placed; the plan publishes that train
    (decision T1, regression P2: the current planner publishes the 8:50 and drops the call)."""
    trains = Timetable([at(9, 6), at(9, 8, 50), at(9, 9, 28)])
    swim = ActivityRequest("x", "Natation", timedelta(minutes=60), at(9, 7), at(9, 8), place=CLUB)
    call = ActivityRequest("y", "Appel", timedelta(minutes=75), at(9, 8), at(9, 9, 30))
    outcome = plan(
        data(
            now=at(9, 5),
            horizon_end=at(9, 23, 59),
            commitments=[lecture(9, 10, 12)],
            activities=[swim, call],
            class_tolerance=timedelta(minutes=10),
        ),
        trains,
    )
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.violations == []
    (there,) = [b for b in outcome.travel if b.destination == CAMPUS]
    assert there.journey is not None and there.journey.departure == at(9, 9, 28)


def test_no_preference_outweighs_placing_something() -> None:
    """Decision T4 (regression P4): a 30-minute writing session without deadline, possible
    only at 9:00, competes with a music session preferring 9:00 (and planned then); the scale
    of the placement weights dominates all the preferences together: both are placed."""
    writing = ActivityRequest(
        "a", "Redaction", timedelta(minutes=30), at(9, 9), at(9, 9, 30), task_id="t1", priority=1
    )
    music = ActivityRequest(
        "b",
        "Musique",
        timedelta(minutes=120),
        at(9, 9),
        at(9, 23, 30),
        allowed=(Interval(at(9, 9), at(9, 11)), Interval(at(9, 21), at(9, 23, 30))),
        preferred_start=at(9, 9),
        previous_start=at(9, 9),
        priority=3,
    )
    outcome = plan(
        data(now=at(9, 5), horizon_end=at(9, 23, 59), activities=[writing, music]), FakeRouting()
    )
    assert outcome.unplaced_activities == []
    assert {p.activity_id: p.start for p in outcome.activities}["a"] == at(9, 9)


@pytest.mark.parametrize("reading", [False, True], ids=["alone", "with-reading"])
def test_class_tolerance_is_never_bought_for_a_preference(reading: bool) -> None:
    """Decision T4 (regression P5): an evening class ends 20:40; an outing at the club prefers
    21:15. Leaving 7 minutes early (the 20:33) would meet the preference; the model does not
    buy tolerance for it, whatever else is in the plan: the 20:45, the outing at 21:30."""
    lesson = Commitment("eve", "Analyse", at(9, 18), at(9, 20, 40), CommitmentKind.CLASS, CAMPUS)
    outing = ActivityRequest(
        "t",
        "Sortie",
        timedelta(minutes=45),
        at(9, 21),
        at(9, 23),
        place=CLUB,
        preferred_start=at(9, 21, 15),
    )
    extra = ActivityRequest(
        "z",
        "Lecture",
        timedelta(minutes=30),
        at(9, 6),
        at(9, 23, 59),
        task_id="t2",
        priority=1,
        previous_start=at(9, 6),
    )
    outcome = plan(
        data(
            now=at(9, 5),
            horizon_end=at(9, 23, 59),
            commitments=[lesson],
            activities=[outing, *([extra] if reading else [])],
            class_tolerance=timedelta(minutes=10),
        ),
        Timetable([at(9, 17), at(9, 20, 33), at(9, 20, 45)]),
    )
    (there,) = [b for b in outcome.travel if b.destination == CLUB]
    assert there.journey is not None and there.journey.departure == at(9, 20, 45)
    assert {p.activity_id: p.start for p in outcome.activities}["t"] == at(9, 21, 30)


def test_a_violation_gets_one_more_resolution_within_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The independent validator decides last (decision T5): when it names a placed activity,
    the model is solved once more, its slot excluded, within what is left of the budget; the
    new plan is valid and nothing else is lost. Two resolutions at most."""
    solves: list[float] = []
    real_solve = solve

    def counted(problem: PlanningProblem, **options: Any) -> PlanResult:
        solves.append(options["time_limit_seconds"])
        assert options["started"] is not None  # the budget counts from the calculation start
        return real_solve(problem, **options)

    real_validate = engine._validate
    refused: list[datetime] = []

    def validate(*args: Any) -> list[str]:
        found = real_validate(*args)
        training = next((p for p in args[2].activities if p.activity_id == "t"), None)
        if not refused and training is not None:
            refused.append(training.start)
            return [*found, f"activity overlaps something: Footing {training.start.isoformat()}"]
        return found

    monkeypatch.setattr(planner, "solve", counted)
    monkeypatch.setattr(engine, "_validate", validate)
    outcome = plan(week(), FakeRouting())
    assert len(solves) == 2 and outcome.violations == []
    assert outcome.status is OutcomeStatus.COMPLETE
    (training,) = outcome.activities
    assert training.start != refused[0]
