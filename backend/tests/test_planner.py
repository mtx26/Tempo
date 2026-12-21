"""The planner with the journeys inside the model (``planning.planner``, refonte E step 6),
without a database: its travel tables choose as the routing does, profiles spare every request,
an outage stops the calculation, the journeys published are those the model
reserved on time (the tolerance chosen by the 6:1 rule at publication only), placing dominates
every preference, and a plan the validator refuses is invalid (one resolution)."""

import json
from collections.abc import Callable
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
from tempo.scheduler.model import Piece, PlanningProblem, PlanResult
from tempo.scheduler.solver import solve
from tempo.timeutil import Interval, utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.itinerary import (
    Objective,
    TravelProfile,
    TripConditions,
    TripQuery,
    answer_from_payload,
    answer_payload,
    search,
)
from tempo.transport.location import DeclaredStay
from tempo.transport.motis import MotisClient
from tempo.transport.places import Coordinates, Place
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
    blocks,
    data,
    lecture,
    placed,
    prefers,
    study,
)
from tests.test_itinerary import condition, conditions
from tests.test_travel_profile import HOME as PROFILE_HOME
from tests.test_travel_profile import (
    PREFERENCES,
    STOP,
    STRICT,
    Network,
    day_profile,
    latest,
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
    """Every 5 minutes of the day, the latest departure arriving by then (also not before a
    given departure) and the earliest arrival leaving from then (within 3 h) are those
    ``TravelProfile`` reads (``trips``): same acceptance, same ranking, access
    regimes and walks included, also from a stored profile (its payload decoded)."""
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
        first = latest(profile, instant, preference)  # type: ignore[arg-type]
        expected = None if first is None else (utc(first.departure), utc(first.arrival))
        assert times(_best([table.latest(instant)])) == expected, instant
        # Not before a departure: from the later of it and the journey limit.
        not_before = instant - timedelta(minutes=50)
        bounded = profile.trips(
            TripQuery(
                profile.origin,
                profile.destination,
                depart_after=max(not_before, instant - profile.max_journey),
                arrive_before=instant,
                objective=Objective.LATEST_DEPARTURE,
                preference=preference,  # type: ignore[arg-type]
            )
        ).best
        expected = None if bounded is None else (utc(bounded.departure), utc(bounded.arrival))
        assert times(_best([table.latest(instant, not_before)])) == expected, instant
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
        "t",
        "Footing",
        timedelta(minutes=60),
        at(8, 12, 20),
        at(8, 16),
        place=CLUB,
        training=True,
        allowed=(Interval(at(8, 12, 20), at(8, 16)),),
    )
    values: dict[str, object] = {
        "commitments": [lecture(8, 10, 12), lecture(9, 10, 12)],
        "activities": [request],
        "demands": [study("a", "Analyse", 120, at(9, 23, 59))],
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


def motis(answer: int | Callable[[httpx2.Request], httpx2.Response]) -> MotisClient:
    """The real MOTIS client: its probe answers, every journey request gets ``answer`` (a
    status with an error message, or a handler)."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/v1/health":
            return httpx2.Response(200)
        if callable(answer):
            return answer(request)
        return httpx2.Response(answer, json={"error": "outside of loaded timetable window"})

    return MotisClient(
        "http://routing", http_client=httpx2.Client(transport=httpx2.MockTransport(handler))
    )


def refused_lecture(routing: MotisClient, lesson: Commitment | None = None) -> str:
    """A refused request: the journey is impossible with its cause, the plan is published
    (partial), never invalid. The text of its issue."""
    outcome = plan(data(commitments=[lesson or lecture(8, 10, 12)]), routing)
    assert all(t.status is TravelStatus.IMPOSSIBLE for t in outcome.travel) and outcome.travel
    assert outcome.status is OutcomeStatus.PARTIAL and outcome.violations == []
    issue = next(i for i in outcome.issues if i.code == "impossible_connection")
    return issue.text


def test_a_request_motis_refuses_is_an_impossible_journey_not_an_outage() -> None:
    """Review of R4: HTTP 4xx (or a malformed answer) refuses that request only: the journey is
    impossible with its cause, the plan is published (partial), never invalid."""
    outcome = plan(data(commitments=[lecture(8, 10, 12)]), motis(400))
    (trip,) = [b for b in outcome.travel if not b.anchor.startswith("home:")]
    assert trip.status is TravelStatus.IMPOSSIBLE
    (issue,) = [i for i in outcome.issues if i.code != "no_return"]
    assert issue.code == "impossible_connection"
    assert issue.text.endswith("(MOTIS returned HTTP 400: outside of loaded timetable window)")
    assert outcome.status is OutcomeStatus.PARTIAL and outcome.violations == []


def test_an_unknown_stop_or_a_malformed_answer_refuses_only_that_request() -> None:
    """Review of R5 (M6): at the entry point, a 404 on a MOTIS stop and a malformed answer give
    an impossible journey with their cause, like a 400."""
    at_stop = replace(
        lecture(8, 10, 12),
        place=Place("campus", "Campus", Coordinates(50.85, 4.35, "stib_1234")),
    )
    assert refused_lecture(motis(404), at_stop).endswith(
        "(arrêt MOTIS introuvable, sélectionnez à nouveau l'arrêt)"
    )
    garbled = motis(lambda request: httpx2.Response(200, content=b"not json"))
    assert "(malformed MOTIS response: " in refused_lecture(garbled)


def test_an_issue_names_only_a_refusal_of_the_days_it_read() -> None:
    """Review of R5 (M3): the same pair (home -> campus) refused on Tuesday (HTTP 400) and
    without journey on Wednesday: only Tuesday's impossible journeys name the refusal."""

    def by_day(request: httpx2.Request) -> httpx2.Response:
        when = datetime.fromisoformat(request.url.params["time"]).astimezone(TZ)
        if when.date() == date(2026, 12, 8):
            return httpx2.Response(400, json={"error": "refused on Tuesday"})
        return httpx2.Response(200, json={"itineraries": [], "direct": []})

    at_home = replace(lecture(8, 15, 16, "Rendez-vous"), place=HOME)
    commitments = [lecture(8, 10, 12), at_home, lecture(9, 10, 12)]
    outcome = plan(data(commitments=commitments), motis(by_day))
    texts = [i.text for i in outcome.issues if i.code == "impossible_connection"]
    cause = " (MOTIS returned HTTP 400: refused on Tuesday)"
    assert texts == [
        f"Correspondance impossible : Maman → Campus, le 08/12 à 09:50{cause}",
        f"Correspondance impossible : Campus → Maman, le 08/12 à 14:50{cause}",
        "Correspondance impossible : Maman → Campus, le 09/12 à 09:50",
    ]


def test_no_journey_sought_while_the_user_is_held_elsewhere_says_so() -> None:
    """Decision 2 of the user on issue #21 (19/12): no journey is sought when the user is held
    elsewhere until after the time they must leave by (at the friend's until 9:55, the class
    at 10:00): its point says until when and from where (« Pas libre avant »), never
    « Correspondance impossible », said of journeys sought and not found. The same between two
    commitments in two places, the first ending at the time to leave for the second or later
    (a class on campus until 10:00, a meeting at the club at 10:00)."""
    stay = DeclaredStay(FRIEND, at(8, 18), at(9, 9, 55), ref="friend")
    outcome = plan(
        data(commitments=[lecture(9, 10, 12)], stays=[stay], now=at(8, 6)), FakeRouting()
    )
    texts = [i.text for i in outcome.issues if i.code == "impossible_connection"]
    assert texts == ["Pas libre avant le 09/12 à 09:55 : Ami → Campus, le 09/12 à 09:50"]
    meeting = Commitment(
        "rdv", "RDV", at(9, 10), at(9, 11), CommitmentKind.OTHER, CLUB, late_allowed=False
    )
    outcome = plan(data(commitments=[lecture(9, 8, 10), meeting], now=at(8, 6)), FakeRouting())
    texts = [i.text for i in outcome.issues if i.code == "impossible_connection"]
    assert texts == ["Pas libre avant le 09/12 à 10:00 : Campus → Club, le 09/12 à 09:50"]


def test_a_user_free_now_but_too_late_is_not_said_held_elsewhere() -> None:
    """Review of decision 2 of the user on issue #21: « Pas libre avant » is for a user held
    elsewhere until a later time. The phone reached home at 08:50; at 08:55, the class at
    09:00 (to leave by 08:50) leaves from home no earlier than now: the user is only late,
    and the point stays « Correspondance impossible ». No journey is sought, as before the
    decision: none leaving from 08:55 arrives by 08:50 (review of the 0.23.0)."""
    routing = Counting(FakeRouting())
    outcome = plan(
        data(
            commitments=[lecture(9, 9, 12)],
            reached=HOME,
            reached_at=at(9, 8, 50),
            now=at(9, 8, 55),
        ),
        routing,
    )
    texts = [i.text for i in outcome.issues if i.code == "impossible_connection"]
    assert texts == ["Correspondance impossible : Maman → Campus, le 09/12 à 08:50"]
    assert [r for r in routing.calls if r.destination == CAMPUS.coordinates] == []


def test_a_server_error_or_a_refused_connection_of_motis_is_an_outage() -> None:
    """Review of R4 and R5 (M6): HTTP 5xx is an outage, as a failed probe or a refused
    connection: no plan at all."""
    with pytest.raises(RoutingUnavailableError, match="HTTP 503"):
        plan(data(commitments=[lecture(8, 10, 12)]), motis(503))

    def refused(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("connection refused", request=request)

    with pytest.raises(RoutingUnavailableError, match="ConnectError"):
        plan(data(commitments=[lecture(8, 10, 12)]), motis(refused))


def test_a_long_journey_keeps_the_departure_the_model_reserved() -> None:
    """Review of R3: 175 minutes door to door (at most 180) to a class tolerating lateness
    (10 min). The published search starts from the arrival on time less the longest journey,
    never from the tolerated one: the journey the model reserved (06:55, arriving 09:50) stays
    a candidate and is published, not the 07:00 arriving 5 minutes late."""
    outcome = plan(
        data(commitments=[lecture(8, 10, 12)], class_tolerance=timedelta(minutes=10)),
        FakeRouting({frozenset({"home", "campus"}): 175}),
    )
    (trip,) = [b for b in outcome.travel if not b.anchor.startswith("home:")]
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
            demands=[study("a", "Analyse", 120, at(9, 23, 59))],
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
    demands = [study("due", "Maths", 90, at(9, 23)), study("free", "Lecture", 90, None)]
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
    assert {b.demand for b in blocks(outcome)} == {"due"}
    assert outcome.unplanned_minutes == {"free": 90} and outcome.deadline_misses == []


def test_no_preference_outweighs_placing_something() -> None:
    """Decision T4 (regression P4): a 30-minute writing session without deadline, possible
    only at 9:00, competes with a music session preferring 9:00 (and planned then); the scale
    of the placement weight dominates all the preferences together: both are placed."""
    writing = ActivityRequest(
        "a",
        "Redaction",
        timedelta(minutes=30),
        at(9, 9),
        at(9, 9, 30),
        work=True,
        allowed=(Interval(at(9, 9), at(9, 9, 30)),),
    )
    music = ActivityRequest(
        "b",
        "Musique",
        timedelta(minutes=120),
        at(9, 9),
        at(9, 23, 30),
        allowed=(Interval(at(9, 9), at(9, 11)), Interval(at(9, 21), at(9, 23, 30))),
        conditions=prefers(at(9, 9), 120),
        previous=(Interval(at(9, 9), at(9, 11)),),
    )
    outcome = plan(
        data(now=at(9, 5), horizon_end=at(9, 23, 59), activities=[writing, music]), FakeRouting()
    )
    assert outcome.unplaced_activities == []
    assert {p.demand: p.start for p in placed(outcome)}["a"] == at(9, 9)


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
        conditions=prefers(at(9, 21, 15), 45),
        allowed=(Interval(at(9, 21), at(9, 23)),),
    )
    extra = ActivityRequest(
        "z",
        "Lecture",
        timedelta(minutes=30),
        at(9, 6),
        at(9, 23, 59),
        work=True,
        previous=(Interval(at(9, 6), at(9, 6, 30)),),
        allowed=(Interval(at(9, 6), at(9, 23, 59)),),
    )
    outcome = plan(
        data(
            now=at(9, 5),
            horizon_end=at(9, 23, 59),
            commitments=[lesson],
            activities=[outing, *([extra] if reading else [])],
            class_tolerance=timedelta(minutes=10),
        ),
        Timetable([at(9, 17), at(9, 20, 33), at(9, 20, 45), at(9, 22, 30)]),  # 22:30: way home
    )
    (there,) = [b for b in outcome.travel if b.destination == CLUB]
    assert there.journey is not None and there.journey.departure == at(9, 20, 45)
    assert {p.demand: p.start for p in placed(outcome)}["t"] == at(9, 21, 30)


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
        training = next((p for p in args[2].sessions if p.demand == "t"), None)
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


def test_a_training_that_no_longer_reaches_the_class_is_placed_earlier() -> None:
    """Review m5: a training whose planned slot (16:30) no longer reaches the 18:00 class (80
    minutes away) is placed earlier at the club, after the visit at the friend's (30 minutes
    away), leaving in time for the class. The visit costs the same wherever it stands in its
    window: its time is a tie between optima, not checked."""
    routing = FakeRouting({frozenset({"campus", "club"}): 80})
    training = ActivityRequest(
        "t",
        "Entrainement",
        timedelta(minutes=60),
        at(8, 10),
        at(8, 18),
        place=CLUB,
        previous=(Interval(at(8, 16, 30), at(8, 17, 30)),),
        allowed=(Interval(at(8, 10), at(8, 18)),),
    )
    visit = ActivityRequest(
        "u",
        "Visite",
        timedelta(minutes=60),
        at(8, 11),
        at(8, 14),
        place=FRIEND,
        allowed=(Interval(at(8, 11), at(8, 14)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 18, 20)],
            activities=[training, visit],
            demands=[study("a", "maths", 90, at(8, 23, 59))],
            availability=[Interval(at(8, 13), at(8, 16, 30))],
        ),
        routing,
    )
    assert outcome.violations == [] and outcome.result is not None
    taken = [Interval(b.start, b.end) for b in outcome.travel]
    assert not [b for b in blocks(outcome) if any(b.interval.overlaps(t) for t in taken)]
    found = {p.demand: p.interval for p in placed(outcome)}
    slot = found["t"]
    assert at(8, 12, 30) <= slot.start and slot.end + timedelta(minutes=80) <= at(8, 18)
    assert found["u"].end <= slot.start


def test_one_score_of_the_trip_conditions_per_route_for_the_model_and_the_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model's tables and the publication (``travel.class_trip``) read the same score of
    each route: built once per route, never again to publish."""
    built: list[tuple[Any, ...]] = []
    scorer = TripConditions.scorer

    def counted(
        self: TripConditions, origin: Any, destination: Any, serves: Any = (), **kw: Any
    ) -> Any:
        built.append((origin, destination, tuple(serves), kw.get("strict", True)))
        return scorer(self, origin, destination, serves, **kw)

    monkeypatch.setattr(TripConditions, "scorer", counted)
    outcome = plan(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 16, 18)],
            class_tolerance=timedelta(minutes=10),
            trips=conditions(condition({"line": "NOPE"})),
        ),
        FakeRouting(),
    )
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.travel
    assert built and len(built) == len(set(built))


def test_a_direct_way_follows_the_trip_conditions_of_the_activity_it_leaves() -> None:
    """From the club to the friend's: « jamais en bus » for the journeys of « Visite » leaves
    no way from it (every journey is a bus), while « Natation », at the same place, without
    conditions of its own, takes the way shared by the activities without any, as its own."""
    visit = ActivityRequest(
        "v",
        "Visite",
        timedelta(minutes=60),
        at(8, 9),
        at(8, 18),
        place=CLUB,
        allowed=(Interval(at(8, 9), at(8, 18)),),
    )
    swim = ActivityRequest(
        "s",
        "Natation",
        timedelta(minutes=60),
        at(8, 9),
        at(8, 18),
        place=CLUB,
        allowed=(Interval(at(8, 9), at(8, 18)),),
    )
    dinner = ActivityRequest(
        "d",
        "Dîner",
        timedelta(minutes=60),
        at(8, 9),
        at(8, 20),
        place=FRIEND,
        allowed=(Interval(at(8, 9), at(8, 20)),),
    )
    never = condition({"mode": "BUS"}, wanted=False, weight=None, activity="v")
    inputs = data(activities=[visit, swim, dinner], trips=conditions(never))
    legs = planner._Legs(inputs, planner.Tables(inputs, FakeRouting()))
    items = [
        (r, Piece(engine._demand(inputs, r, engine.Outings()), 60, 0)) for r in inputs.activities
    ]
    network = planner._circuit(inputs, legs, []).network(inputs, legs, items)
    shared = network.link(1, 2, at(8, 15))
    assert shared is not None and shared.blocks
    assert {b.serves for b in shared.blocks} == {("activity:s", "activity:d")}
    assert network.link(0, 2, at(8, 15)) is None
