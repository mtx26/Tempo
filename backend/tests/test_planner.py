"""The planner with the journeys inside the model (``planning.planner``, refonte E step 6),
without a database: its travel tables choose as the routing does, profiles spare every request,
an outage stops the calculation, the journeys published are those the model
reserved on time (the tolerance chosen by the 6:1 rule at publication only), placing dominates
every preference, and a plan the validator refuses is invalid (one resolution)."""

import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import httpx2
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
from tempo.planning.planner import _best, _Day, _key, plan
from tempo.scheduler.model import PlanningProblem, PlanResult, StudyDemand
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import (
    Objective,
    TravelProfile,
    TripQuery,
    answer_from_payload,
    answer_payload,
    search,
)
from tempo.transport.location import DeclaredStay
from tempo.transport.motis import MotisClient
from tempo.transport.places import Place
from tempo.transport.routing import (
    Journey,
    PlanPage,
    PlanRequest,
    RoutingProvider,
    RoutingUnavailableError,
)
from tempo.transport.travel import TravelStatus
from tests.test_engine import (
    CAMPUS,
    CLUB,
    FRIEND,
    HOME,
    TZ,
    FakeRouting,
    Timetable,
    at,
    data,
    lecture,
)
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
    ``trips``): same acceptance, same ranking, access regimes and walks included, also from a
    stored profile (its payload decoded)."""
    accesses = (
        [Access(PROFILE_HOME, STOP, timedelta(minutes=10), profile_at(9), profile_at(15))]
        if access
        else []
    )
    profile = day_profile(AccessRouting(Network(), accesses, timedelta(minutes=180)))
    if kept:
        payload = json.loads(json.dumps([answer_payload(a) for a in profile.answers]))
        profile = TravelProfile(
            profile.origin,
            profile.destination,
            tuple(answer_from_payload(raw) for raw in payload),
            profile.max_journey,
        )
    table = _Day(profile, preference)  # type: ignore[arg-type]
    for minutes in range(0, 24 * 60, 5):
        instant = profile_at(0) + timedelta(minutes=minutes)
        reserve = profile.reserve(instant, preference)  # type: ignore[arg-type]
        expected = None if reserve is None else (utc(reserve.departure), utc(reserve.arrival))
        assert times(_best([table.latest(instant)])) == expected, instant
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
        assert times(_best([table.earliest(instant, until)])) == expected, instant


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


class Failing:
    """MOTIS answering its probe, then failing from its first request towards ``place``."""

    def __init__(self, place: Place) -> None:
        self.inner = FakeRouting()
        self.place = place

    def plan(self, request: PlanRequest) -> PlanPage:
        if request.destination == self.place.coordinates:
            raise RoutingUnavailableError("MOTIS down")
        return self.inner.plan(request)


def test_an_outage_stops_the_calculation() -> None:
    """Refonte U, R4: MOTIS unavailable, by its probe (the stored timetable aside: no search)
    or by a search failing during the calculation: no plan at all."""
    down = Counting(FakeRouting(fail=True), up=False)
    with pytest.raises(RoutingUnavailableError):
        plan(replace(week(), profiles=stored(FakeRouting())), down)
    assert down.calls == []
    with pytest.raises(RoutingUnavailableError):
        plan(week(), Failing(CLUB))


def motis(status: int) -> MotisClient:
    """The real MOTIS client: its probe answers, every journey request gets ``status``."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/health":
            return httpx2.Response(200)
        return httpx2.Response(status, json={"error": "outside of loaded timetable window"})

    return MotisClient(
        "http://routing", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))
    )


def test_a_request_motis_refuses_is_an_impossible_journey_not_an_outage() -> None:
    """Review of R4: HTTP 4xx (or a malformed answer) refuses that request only: the journey is
    impossible with its cause, the plan is published (partial), never invalid."""
    outcome = plan(data(commitments=[lecture(8, 10, 12)]), motis(400))
    (trip,) = outcome.travel
    assert trip.status is TravelStatus.IMPOSSIBLE
    (issue,) = outcome.issues
    assert issue.code == "impossible_connection"
    assert issue.text.endswith("(MOTIS returned HTTP 400: outside of loaded timetable window)")
    assert outcome.status is OutcomeStatus.PARTIAL and outcome.violations == []


def test_a_server_error_of_motis_is_an_outage() -> None:
    """Review of R4: HTTP 5xx is an outage, as a failed probe or connection: no plan at all."""
    with pytest.raises(RoutingUnavailableError, match="HTTP 503"):
        plan(data(commitments=[lecture(8, 10, 12)]), motis(503))


def test_a_long_journey_keeps_the_departure_the_model_reserved() -> None:
    """Review of R3: 175 minutes door to door (at most 180) to a class tolerating lateness
    (10 min). The published search starts from the arrival on time less the longest journey,
    never from the tolerated one: the journey the model reserved (06:55, arriving 09:50) stays
    a candidate and is published, not the 07:00 arriving 5 minutes late."""
    outcome = plan(
        data(commitments=[lecture(8, 10, 12)], class_tolerance=timedelta(minutes=10)),
        FakeRouting({frozenset({"home", "campus"}): 175}),
    )
    (trip,) = outcome.travel
    assert trip.journey is not None
    assert (trip.journey.departure, trip.journey.arrival, trip.end) == (
        at(8, 6, 55),
        at(8, 9, 50),
        at(8, 10),
    )


def test_the_class_tolerance_avoids_a_long_wait_in_the_time_the_plan_leaves_free() -> None:
    """Trains at 7:05 and 9:28 (30 min): alone, the 9:28 is published, 8 minutes late, rather
    than 2 h 25 of waiting (the 6:1 rule of ``travel.class_trip``). The model always plans on
    time (refonte U, R3): with two hours of study due in the morning, it reserves the 7:05 and
    the study is not placed then; the published journey is still the 9:28."""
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
    assert there.end == at(9, 10, 8) and morning.unplanned_minutes == {"a": 120}


@pytest.mark.parametrize("order", [1, -1], ids=["due-first", "due-last"])
def test_with_journeys_the_work_due_takes_the_only_slot_first(order: int) -> None:
    """The tie-break of the work due (decision of the user, 03/12) in the planner, whose
    placement weight is scaled: one slot for two tasks, the one due that day takes it."""
    demands = [StudyDemand("due", "Maths", 90, at(9, 23)), StudyDemand("free", "Lecture", 90, None)]
    outcome = plan(
        data(
            now=at(9, 5),
            horizon_end=at(9, 23, 59),
            demands=demands[::order],
            availability=[Interval(at(9, 9), at(9, 10, 30))],
        ),
        FakeRouting(),
    )
    assert outcome.result is not None
    assert {b.task_id for b in outcome.result.blocks} == {"due"}
    assert outcome.unplanned_minutes == {"free": 90} and outcome.deadline_misses == []


def test_no_preference_outweighs_placing_something() -> None:
    """Decision T4 (regression P4): a 30-minute writing session without deadline, possible
    only at 9:00, competes with a music session preferring 9:00 (and planned then); the scale
    of the placement weight dominates all the preferences together: both are placed."""
    writing = ActivityRequest(
        "a", "Redaction", timedelta(minutes=30), at(9, 9), at(9, 9, 30), task_id="t1"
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
    )
    outcome = plan(
        data(now=at(9, 5), horizon_end=at(9, 23, 59), activities=[writing, music]), FakeRouting()
    )
    assert outcome.unplaced_activities == []
    assert {p.activity_id: p.start for p in outcome.activities}["a"] == at(9, 9)


@pytest.mark.parametrize("reading", [False, True], ids=["alone", "with-reading"])
def test_class_tolerance_is_never_bought_for_a_preference(reading: bool) -> None:
    """Decision T4 (regression P5): an evening class ends 20:40; an outing at the club prefers
    21:15. Leaving 7 minutes early (the 20:33) would meet the preference; the model never uses
    the tolerance and the publication keeps its journey, whatever else is in the plan: the
    20:45, the outing at 21:30."""
    lesson = Commitment(
        "eve", "Analyse", at(9, 18), at(9, 20, 40), CommitmentKind.CLASS, CAMPUS, late_allowed=True
    )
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


def test_a_violation_makes_the_plan_invalid_after_one_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The independent validator decides last: a plan it refuses is ``invalid`` (the published
    plan stays, ``planning.service.replan``), without another resolution."""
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
    assert len(solves) == 1 and refused
    assert outcome.status is OutcomeStatus.INVALID
    assert outcome.violations == [f"activity overlaps something: Footing {refused[0].isoformat()}"]


def test_every_routed_journey_published_is_one_the_model_reserved() -> None:
    """Review m2 (decision T1): each routed journey serving an event is the one the model
    reserved for that arc (``PlanResult.passages``), the tolerance aside (same arc, another
    journey); only the changes of base serve nothing."""
    problem = week(
        stays=[DeclaredStay(HOME, at(8, 13), at(8, 15))], class_tolerance=timedelta(minutes=10)
    )
    outcome = plan(problem, FakeRouting())
    assert outcome.result is not None
    reserved = {_key(b) for _, _, passage in outcome.result.passages for b in passage.blocks}
    routed = [b for b in outcome.travel if b.serves and b.status is TravelStatus.ROUTED]
    assert routed
    assert all(_key(b) in reserved for b in routed), [_key(b) for b in routed]


def test_an_activity_is_reached_from_an_activity_placed_before_it() -> None:
    """Review m5: a training whose planned slot (16:30) no longer reaches the 18:00 class (80
    minutes away) is placed earlier at the club, reached from the visit at the friend's
    (11:00-12:00, 30 minutes away) and leaving in time for the class."""
    routing = FakeRouting({frozenset({"campus", "club"}): 80})
    training = ActivityRequest(
        "t",
        "Entrainement",
        timedelta(minutes=60),
        at(8, 10),
        at(8, 18),
        place=CLUB,
        previous_start=at(8, 16, 30),
    )
    visit = ActivityRequest(
        "u", "Visite", timedelta(minutes=60), at(8, 11), at(8, 14), place=FRIEND
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 18, 20)],
            activities=[training, visit],
            demands=[StudyDemand("a", "maths", 90, at(8, 23, 59))],
            availability=[Interval(at(8, 13), at(8, 16, 30))],
        ),
        routing,
    )
    assert outcome.violations == [] and outcome.result is not None
    taken = [Interval(b.start, b.end) for b in outcome.travel]
    assert not [b for b in outcome.result.blocks if any(b.interval.overlaps(t) for t in taken)]
    placed = {p.activity_id: Interval(p.start, p.end) for p in outcome.activities}
    assert placed["u"].start == at(8, 11)
    slot = placed["t"]
    assert at(8, 12, 30) <= slot.start and slot.end + timedelta(minutes=80) <= at(8, 18)
