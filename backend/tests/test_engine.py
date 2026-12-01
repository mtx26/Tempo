"""End-to-end planning pipeline with a fake MOTIS (journey durations per pair of places).

Each test names the validated decision it checks (ARCHITECTURE.md §7-8). Every test runs with
the current planner (``run_planning``) and with the step-6 one (``planner.plan``, journeys in
the model); where an approved decision of step 6 changes the outcome, the test says so."""

import sys
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
    PlanningOutcome,
    run_planning,
)
from tempo.planning.planner import plan
from tempo.scheduler.model import PlannedBlock, StudyDemand, TrainingPreferences
from tempo.timeutil import Interval, utc
from tempo.transport.location import Alternation, DeclaredStay
from tempo.transport.places import Coordinates, Place
from tempo.transport.routing import Journey, Leg, PlanPage, PlanRequest, RoutingUnavailableError
from tempo.transport.travel import TravelStatus

TZ = ZoneInfo("Europe/Brussels")
HOME = Place("home", "Maman", Coordinates(50.668, 4.612))
DAD = Place("dad", "Papa", Coordinates(50.60, 4.70))
CAMPUS = Place("campus", "Campus", Coordinates(50.85, 4.35))
CLUB = Place("club", "Club", Coordinates(50.70, 4.60))
FRIEND = Place("friend", "Ami", Coordinates(50.50, 4.50))
PLACES = {p.coordinates: p.id for p in (HOME, DAD, CAMPUS, CLUB, FRIEND)}


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=TZ)


def planners(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, module: str
) -> Iterator[str]:
    """The planner a test module calls as ``run_planning``: the current one, or ``plan``. A
    test marked ``step6`` is a target of step 6: expected to fail with the current planner."""
    if request.param == "new":
        monkeypatch.setattr(sys.modules[module], "run_planning", plan)
    elif (target := request.node.get_closest_marker("step6")) is not None:
        request.applymarker(pytest.mark.xfail(strict=True, **target.kwargs))
    yield str(request.param)


@pytest.fixture(autouse=True, params=["current", "new"])
def engine(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from planners(request, monkeypatch, __name__)


class FakeRouting:
    """Door-to-door minutes per pair of places (30 by default), any departure time."""

    def __init__(self, minutes: dict[frozenset[str], int] | None = None, fail: bool = False):
        self.minutes = minutes or {}
        self.fail = fail

    def check(self) -> None:
        """The health probe of the routing service."""
        if self.fail:
            raise RoutingUnavailableError("MOTIS down")

    def plan(self, request: PlanRequest) -> PlanPage:
        origin = request.origin
        destination = request.destination
        time = request.time
        arrive_by = request.arrive_by
        if self.fail:
            raise RoutingUnavailableError("MOTIS down")
        pair = frozenset(
            {PLACES.get(origin, str(origin)), PLACES.get(destination, str(destination))}
        )
        trip = timedelta(minutes=self.minutes.get(pair, 30))
        start = time - trip if arrive_by else time
        # A service available continuously around the anchor includes both official
        # and tolerated times in a single native window. A search of a whole day (a travel
        # table, ``first`` None as MOTIS) gets a journey every minute of it.
        width = 0 if request.window is None else int(request.window.total_seconds() // 60)
        whole = request.first is None and width >= 12 * 60
        offsets = range(0, (width if whole else min(15, width)) + 1)
        trips = []
        for offset in offsets:
            dep = start + timedelta(minutes=-offset if arrive_by else offset)
            arr = dep + trip
            leg = Leg("BUS", "a", "b", dep, arr, dep, arr, realtime=False)
            trips.append(Journey((leg,), dep, arr, 0, "fake"))
        return PlanPage(tuple(trips))


# Monday 7 December 2026; residences change every Friday (11, 18...) after the last class.
ALTERNATION = Alternation((HOME, DAD), date(2026, 12, 4), 7, TZ, switches={})


def lecture(day: int, start: int, end: int, title: str = "Analyse", **kw: Any) -> Commitment:
    return Commitment(
        f"class-{day}-{start}",
        title,
        at(day, start),
        at(day, end),
        CommitmentKind.CLASS,
        CAMPUS,
        **kw,
    )


def data(**overrides: Any) -> PlanningInput:
    values: dict[str, Any] = {
        "now": at(7, 6),
        "horizon_end": at(10, 23, 59),
        "timezone": TZ,
        "alternation": ALTERNATION,
        "commitments": [],
        "activities": [],
        "availability": [Interval(at(d, 8), at(d, 20)) for d in range(7, 11)],
        "demands": [],
        "training_preferences": TrainingPreferences(
            free_days=False, time_of_day=None, daylight=False
        ),
        "class_tolerance": timedelta(0),
        "solver_seconds": 5.0,
    }
    values.update(overrides)
    return PlanningInput(**values)


def trips(outcome: PlanningOutcome, day: int) -> list[tuple[str, str]]:
    return [
        (b.origin.id, b.destination.id)
        for b in sorted(outcome.travel, key=lambda b: utc(b.start))
        if b.start.astimezone(TZ).day == day
    ]


def check(outcome: PlanningOutcome) -> None:
    assert outcome.status not in (OutcomeStatus.INVALID, OutcomeStatus.NO_SOLUTION), (
        outcome.violations
    )


def test_classes_have_no_implicit_return_home() -> None:
    """C19: direct journeys; never back home only because there is time."""
    outcome = run_planning(data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "campus")]
    assert outcome.status is OutcomeStatus.COMPLETE


def test_louvain_to_mons_across_midnight_without_implicit_return() -> None:
    proclamation = Commitment(
        "proclamation",
        "Proclamation ? Louvain-la-Neuve",
        at(8, 22),
        at(9, 0),
        CommitmentKind.OTHER,
        FRIEND,
    )
    lesson = lecture(9, 8, 10, "Cours ? Mons")
    outcome = run_planning(data(commitments=[proclamation, lesson]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "friend")]
    assert trips(outcome, 9) == [("friend", "campus")]


def test_a_journey_after_midnight_is_read_in_the_next_day_timetable() -> None:
    """A party ending at 23:30, the next train at 00:10: the journey back is that train, not
    an impossible connection (the timetable of the next day is read too)."""
    party = Commitment("party", "Soiree", at(8, 21), at(8, 23, 30), CommitmentKind.OTHER, CAMPUS)
    stay = DeclaredStay(FRIEND, at(8, 18), at(9, 20), ref="weekend")
    outcome = run_planning(
        data(commitments=[party], stays=[stay]), Timetable([at(8, 19), at(9, 0, 10)])
    )
    check(outcome)
    (back,) = [b for b in outcome.travel if b.origin == CAMPUS]
    assert (back.destination, back.status, back.start) == (
        FRIEND,
        TravelStatus.ROUTED,
        at(9, 0, 10),
    )


def test_explicit_planned_location_between_classes_is_an_intermediate_return() -> None:
    """C19: an intermediate return only when the user asks (planned location)."""
    stay = DeclaredStay(HOME, at(8, 11), at(8, 15))
    outcome = run_planning(
        data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)], stays=[stay]), FakeRouting()
    )
    check(outcome)
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
    ]


def test_leaving_a_class_early_for_a_planned_location_before_an_activity_is_not_free() -> None:
    """With a class tolerance, the way back to a planned location then to an activity leaves
    when the class ends: leaving early is not taken when nothing needs it."""
    stay = DeclaredStay(HOME, at(8, 11), at(8, 15))
    swim = ActivityRequest("x", "Natation", timedelta(minutes=60), at(8, 15), at(8, 17), place=CLUB)
    outcome = run_planning(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 18, 20)],
            stays=[stay],
            activities=[swim],
            class_tolerance=timedelta(minutes=10),
        ),
        FakeRouting(),
    )
    check(outcome)
    (back,) = [b for b in outcome.travel if b.origin == CAMPUS and b.start.day == 8]
    assert (back.destination, back.start) == (HOME, at(8, 10))
    assert [(p.activity_id, p.start) for p in outcome.activities] == [("x", at(8, 15))]


def test_study_between_classes_happens_where_the_user_is() -> None:
    """C2: study availability has no place: between two classes the user studies on campus."""
    demand = StudyDemand("a", "Chimie", 180, at(8, 23, 59))
    outcome = run_planning(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 16, 18)],
            demands=[demand],
            availability=[Interval(at(8, 10), at(8, 16))],
            horizon_end=at(8, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.result is not None
    assert sum(int(b.duration.total_seconds() // 60) for b in outcome.result.blocks) == 180


def test_training_at_the_residence_avoids_the_time_between_classes() -> None:
    """C1: avoided between two classes when another slot exists."""
    request = ActivityRequest(
        "t", "Renforcement", timedelta(minutes=60), at(8, 6), at(8, 22), training=True
    )
    outcome = run_planning(
        data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)], activities=[request]),
        FakeRouting(),
    )
    check(outcome)
    (placed,) = outcome.activities
    assert utc(placed.start) >= utc(at(8, 18, 30)) or utc(placed.end) <= utc(at(8, 7, 20))


def test_training_between_classes_is_allowed_when_nothing_else_fits() -> None:
    """C1 is a preference: the only slot is between the classes; the journeys home and back
    are planned for it (an explicit reason to go home), never an impossible plan."""
    request = ActivityRequest(
        "t", "Renforcement", timedelta(minutes=60), at(8, 11), at(8, 15), training=True
    )
    outcome = run_planning(
        data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)], activities=[request]),
        FakeRouting(),
    )
    check(outcome)
    (placed,) = outcome.activities
    assert at(8, 11) <= placed.start and placed.end <= at(8, 15)
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
    ]


def test_stay_elsewhere_excludes_residence_trainings_not_study() -> None:
    """C2: study follows the user; trainings at the residence do not happen at a friend's."""
    stay = DeclaredStay(FRIEND, at(8, 0), at(9, 0))
    request = ActivityRequest(
        "t", "Gainage", timedelta(minutes=60), at(8, 6), at(8, 22), training=True
    )
    outcome = run_planning(
        data(
            stays=[stay],
            activities=[request],
            demands=[StudyDemand("a", "a", 90, at(8, 23, 59))],
            horizon_end=at(8, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.unplaced_activities == ["t"]
    assert outcome.result is not None and len(outcome.result.blocks) == 1


def test_temporary_stay_has_its_journeys_there_and_back() -> None:
    """Going to a planned location and coming back are mandatory journeys too."""
    stay = DeclaredStay(FRIEND, at(8, 10), at(9, 18))
    outcome = run_planning(data(stays=[stay]), FakeRouting())
    check(outcome)
    assert [(b.origin.id, b.destination.id) for b in outcome.travel] == [
        ("home", "friend"),
        ("friend", "home"),
    ]
    there, back = outcome.travel
    assert there.end == at(8, 10) and back.start == at(9, 18)
    stated = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 17)})
    moving = run_planning(data(alternation=stated, horizon_end=at(11, 23, 59)), FakeRouting())
    assert [(b.origin.id, b.destination.id) for b in moving.travel] == [("home", "dad")]


def test_exam_keeps_the_full_arrival_margin_classes_get_the_tolerance() -> None:
    """C4: tolerance for regular classes, never for exams; C18: official start shown."""
    exam = Commitment("exam", "Examen d'analyse", at(8, 9), at(8, 12), CommitmentKind.EXAM, CAMPUS)
    lesson = lecture(9, 9, 12)
    outcome = run_planning(
        data(
            commitments=[exam, lesson],
            stays=[DeclaredStay(HOME, at(8, 18), at(9, 6))],
            class_tolerance=timedelta(minutes=10),
        ),
        FakeRouting(),
    )
    check(outcome)
    to_exam = next(b for b in outcome.travel if b.destination == CAMPUS and b.start.day == 8)
    to_class = next(b for b in outcome.travel if b.destination == CAMPUS and b.start.day == 9)
    assert to_exam.end == at(8, 9) and to_exam.journey is not None
    assert to_exam.journey.arrival == at(8, 8, 50)
    # Journeys at any time: the tolerance would save nothing, so it is not used.
    assert to_class.end == at(9, 9) and to_class.event_start == at(9, 9)


class Timetable:
    """Trains leaving at fixed times only, 30 minutes door to door (any pair of places)."""

    def __init__(self, departures: list[datetime]) -> None:
        self.departures = departures

    def plan(self, request: PlanRequest) -> PlanPage:
        time = request.time
        arrive_by = request.arrive_by
        trips = []
        for start in self.departures:
            end = start + timedelta(minutes=30)
            leg = Leg("RAIL", "a", "b", start, end, start, end, realtime=False)
            trips.append(Journey((leg,), start, end, 0, "timetable"))
        if arrive_by:
            return PlanPage(
                tuple(
                    sorted((j for j in trips if j.arrival <= time), key=lambda j: j.arrival)[::-1]
                )
            )
        return PlanPage(tuple([j for j in trips if j.departure >= time]))


class PairTimetable:
    """``Timetable`` per pair of places (none: no train)."""

    def __init__(self, departures: dict[frozenset[str], list[datetime]]) -> None:
        self.departures = departures

    def plan(self, request: PlanRequest) -> PlanPage:
        pair = frozenset({PLACES[request.origin], PLACES[request.destination]})
        return Timetable(self.departures.get(pair, [])).plan(request)


def test_the_way_from_a_new_base_leaves_once_there() -> None:
    """The residence changes at 10:00, after a class: an activity reached from the new
    residence is reached only after the way back there arrives (12:30), never by a train
    leaving it at 10:05 while the user is still on campus."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    swim = ActivityRequest(
        "x", "Natation", timedelta(minutes=30), at(11, 10), at(11, 12), place=CLUB
    )
    route = PairTimetable(
        {
            frozenset({"home", "campus"}): [at(11, 7)],
            frozenset({"campus", "dad"}): [at(11, 12), at(11, 18)],
            frozenset({"dad", "club"}): [at(11, 10, 5), at(11, 13), at(11, 16)],
        }
    )
    outcome = run_planning(
        data(
            alternation=alternation,
            commitments=[lecture(11, 8, 10)],
            activities=[swim],
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        route,
    )
    check(outcome)
    assert outcome.unplaced_activities == ["x"]


def test_study_and_deadline_capacity_use_the_free_time_before_return() -> None:
    demand = StudyDemand("maths", "Maths", 90, target=at(8, 16, 45))
    route = Timetable([at(8, 13), at(8, 16), at(8, 17)])
    problem = data(
        commitments=[lecture(8, 14, 15)],
        stays=[DeclaredStay(HOME, at(8, 17), at(8, 19))],
        demands=[demand],
        availability=[Interval(at(8, 15), at(8, 16, 45))],
    )
    outcome = run_planning(problem, route)
    check(outcome)
    assert outcome.result is not None
    (block,) = outcome.result.blocks
    assert (block.start, block.end) == (at(8, 15), at(8, 16))
    assert outcome.deadline_capacity["maths"]["capacity_upper_bound_minutes"] == 75
    back = next(b for b in outcome.travel if b.returning)
    assert back.start == at(8, 16) and back.end == at(8, 16, 30)

    rerun = run_planning(replace(problem, previous_blocks=[block]), route)
    check(rerun)
    assert rerun.result is not None and rerun.result.blocks == [block]


def test_study_can_use_time_before_return_from_a_flexible_activity() -> None:
    request = ActivityRequest(
        "outing", "Sortie", timedelta(hours=1), at(8, 14), at(8, 15), place=CLUB
    )
    outcome = run_planning(
        data(
            activities=[request],
            stays=[DeclaredStay(HOME, at(8, 17), at(8, 19))],
            demands=[StudyDemand("maths", "Maths", 90, target=at(8, 16, 45))],
            availability=[Interval(at(8, 15), at(8, 16, 45))],
        ),
        Timetable([at(8, 13), at(8, 16)]),
    )
    check(outcome)
    assert outcome.result is not None
    (activity,) = outcome.activities
    assert activity.start == at(8, 14)
    (block,) = outcome.result.blocks
    assert (block.start, block.end) == (at(8, 15), at(8, 16))
    back = next(b for b in outcome.travel if b.returning)
    assert (back.start, back.end) == (at(8, 16), at(8, 16, 30))
    assert outcome.deadline_capacity["maths"]["free_minutes_before_deadline"] == 75


def test_presence_obligation_in_conflict_is_asked() -> None:
    """A short planned location overlapping a class elsewhere may be an obligation: asked;
    meanwhile a base (the class keeps its journeys, no forced return)."""
    stay = DeclaredStay(DAD, at(8, 9), at(8, 12))
    outcome = run_planning(data(commitments=[lecture(8, 10, 12)], stays=[stay]), FakeRouting())
    check(outcome)
    assert any("Papa" in q and "rester" in q for q in outcome.questions)
    assert outcome.status is OutcomeStatus.PARTIAL
    assert trips(outcome, 8) == [("home", "dad"), ("dad", "campus"), ("campus", "home")]


def test_class_tolerance_is_used_only_when_it_saves_real_time() -> None:
    """Soft tolerance: 8 minutes late (and full margin lost) only to avoid a 2-hour wait;
    a smaller saving keeps the official arrival; an exam never uses it. Step 6 (decision D1):
    the same rule chooses the published journey in the time the plan leaves free."""
    lesson = lecture(9, 10, 12)
    sparse = Timetable([at(9, 7, 5), at(9, 9, 28), at(9, 12, 30)])
    outcome = run_planning(
        data(commitments=[lesson], class_tolerance=timedelta(minutes=10)), sparse
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 9, 28)
    assert there.end == at(9, 10, 8) and there.event_start == at(9, 10)  # 8 minutes used
    dense = Timetable([at(9, 8, 50), at(9, 9, 28), at(9, 12, 30)])
    outcome = run_planning(data(commitments=[lesson], class_tolerance=timedelta(minutes=10)), dense)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 8, 50)
    assert there.end == at(9, 10)  # saving 38 minutes is not worth 8 tolerance minutes
    partial = replace(lesson, exact_times=True)  # « j'arrive à 10 h » : no extra tolerance
    outcome = run_planning(
        data(commitments=[partial], class_tolerance=timedelta(minutes=10)), sparse
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 7, 5)
    exam = replace(lesson, kind=CommitmentKind.EXAM, title="Examen")
    outcome = run_planning(data(commitments=[exam], class_tolerance=timedelta(minutes=10)), sparse)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 7, 5)


def test_leaving_a_class_early_is_penalised_too() -> None:
    """Way back: a train 5 minutes before the end is taken only to avoid a long wait."""
    lesson = lecture(9, 10, 12)
    trains = Timetable([at(9, 9), at(9, 11, 55), at(9, 14, 0)])
    outcome = run_planning(
        data(
            commitments=[lesson],
            stays=[DeclaredStay(HOME, at(9, 15), at(9, 18))],
            class_tolerance=timedelta(minutes=10),
        ),
        trains,
    )
    check(outcome)
    back = next(b for b in outcome.travel if b.returning)
    assert back.journey is not None and back.journey.departure == at(9, 11, 55)
    assert back.start == at(9, 11, 55)  # 5 minutes before the official end
    trains = Timetable([at(9, 9), at(9, 11, 55), at(9, 12, 20)])
    outcome = run_planning(
        data(
            commitments=[lesson],
            stays=[DeclaredStay(HOME, at(9, 15), at(9, 18))],
            class_tolerance=timedelta(minutes=10),
        ),
        trains,
    )
    back = next(b for b in outcome.travel if b.returning)
    assert back.journey is not None and back.journey.departure == at(9, 12, 20)
    assert back.start == at(9, 12, 20)


def test_temporary_base_never_implies_returns_between_classes() -> None:
    """4 December: a planned location covering the day is the base, not a place to go back to
    between classes: one train there, stay between classes, one train back."""
    lln = Place("lln", "Louvain-la-Neuve", Coordinates(50.67, 4.61))
    mons = Place("mons", "Mons", Coordinates(50.45, 3.95))
    PLACES[lln.coordinates], PLACES[mons.coordinates] = "lln", "mons"
    classes = [
        Commitment(f"c{h}", "Cours", at(4, h), at(4, h + 2), CommitmentKind.CLASS, mons)
        for h in (9, 14)
    ]
    stay = DeclaredStay(lln, at(3, 18), at(5, 18))
    outcome = run_planning(
        data(
            now=at(3, 20),
            horizon_end=at(4, 23, 59),
            commitments=classes,
            stays=[stay],
            class_tolerance=timedelta(minutes=10),
        ),
        FakeRouting({frozenset({"lln", "mons"}): 70}),
    )
    check(outcome)
    assert trips(outcome, 4) == [("lln", "mons"), ("mons", "lln")]
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.questions == []
    # An explicit presence between the classes (planned location inside the gap) is a return.
    lunch = DeclaredStay(lln, at(4, 11, 30), at(4, 12, 30))
    outcome = run_planning(
        data(
            now=at(3, 20),
            horizon_end=at(4, 23, 59),
            commitments=classes,
            stays=[stay, lunch],
        ),
        FakeRouting({frozenset({"lln", "mons"}): 30}),
    )
    assert trips(outcome, 4) == [
        ("lln", "mons"),
        ("mons", "lln"),
        ("lln", "mons"),
        ("mons", "lln"),
    ]


def test_two_activities_of_one_gap_follow_each_other_through_a_planned_location() -> None:
    """A weekend at a friend's between two classes: tennis on Saturday at the club, then the
    friend's; the pool on Sunday from there. Two activities between the same fixed nodes, on
    either side of a change of base, are both placed (refonte E step 6, regression P1)."""
    stay = DeclaredStay(FRIEND, at(8, 18), at(9, 20), ref="weekend")
    tennis = ActivityRequest("a", "Tennis", timedelta(minutes=60), at(8, 13), at(8, 16), place=CLUB)
    pool = ActivityRequest("b", "Piscine", timedelta(minutes=60), at(9, 10), at(9, 16), place=CLUB)
    outcome = run_planning(
        data(
            commitments=[lecture(8, 8, 10), lecture(10, 8, 10)],
            activities=[tennis, pool],
            stays=[stay],
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.unplaced_activities == []
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "club"), ("club", "friend")]
    assert trips(outcome, 9) == [("friend", "club"), ("club", "friend"), ("friend", "home")]


def test_an_activity_after_a_commitment_of_unknown_place_has_no_journey_to_it() -> None:
    """After a meeting of unknown place the next activity is placed, reached without a
    journey (« point de départ inconnu »), once the uncertain period after the meeting is
    over; the meeting is asked (refonte E step 6, regression P3)."""
    meeting = Commitment(
        "meet-9",
        "Reunion",
        at(9, 10),
        at(9, 12),
        CommitmentKind.OTHER,
        None,
        location_text="Salle X",
    )
    tennis = ActivityRequest("c", "Tennis", timedelta(minutes=60), at(9, 15), at(9, 18), place=CLUB)
    outcome = run_planning(
        data(commitments=[meeting, lecture(10, 10, 12)], activities=[tennis]), FakeRouting()
    )
    check(outcome)
    assert [(p.activity_id, p.start) for p in outcome.activities] == [("c", at(9, 15))]
    assert outcome.no_journey["activity:c"] == "point de départ inconnu"
    assert [i.code for i in outcome.issues] == ["unknown_location"]
    assert trips(outcome, 9) == [] and trips(outcome, 10) == [("club", "campus")]


def test_unknown_location_blocks_only_around_it_and_asks() -> None:
    """C5: plan what is safe, block only the uncertain period, ask the question."""
    odd = Commitment("x", "TP", at(9, 14), at(9, 16), CommitmentKind.CLASS, None, "Salle Z.99")
    outcome = run_planning(
        data(
            commitments=[odd, lecture(8, 10, 12)],
            demands=[StudyDemand("a", "a", 360, at(10, 23, 59))],
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.status is OutcomeStatus.PARTIAL
    assert any("Salle Z.99" in q for q in outcome.questions)
    assert outcome.result is not None
    blocks = [b.interval for b in outcome.result.blocks]
    assert sum(int(b.duration.total_seconds() // 60) for b in outcome.result.blocks) == 360
    assert not any(b.overlaps(Interval(at(9, 14), at(9, 16))) for b in blocks)
    assert trips(outcome, 8) == [("home", "campus")]


def test_outage_keeps_previous_itineraries_and_the_plan_is_not_complete(engine: str) -> None:
    """C6: preserved itineraries, marked not revalidated; never reported complete. Step 6:
    the cache is the stored timetable (travel profiles, ``unconfirmed``, ``test_planner``),
    no longer the published itinerary: without a profile the journey stays unknown."""
    first = run_planning(data(commitments=[lecture(8, 10, 12)]), FakeRouting())
    kept = {
        (b.origin.id, b.destination.id, utc(b.end if not b.returning else b.start)): b.journey
        for b in first.travel
    }

    def previous(origin: Place, target: Place, when: datetime, outbound: bool) -> Journey | None:
        return kept.get((origin.id, target.id, utc(when)))

    down = run_planning(
        data(commitments=[lecture(8, 10, 12)], previous_travel=previous), FakeRouting(fail=True)
    )
    check(down)
    status = TravelStatus.UNKNOWN if engine == "new" else TravelStatus.STALE
    assert {b.status for b in down.travel} == {status}
    assert down.status is OutcomeStatus.PARTIAL and down.unconfirmed_journeys == 1
    blind = run_planning(data(commitments=[lecture(8, 10, 12)]), FakeRouting(fail=True))
    assert {b.status for b in blind.travel} == {TravelStatus.UNKNOWN}
    assert blind.status is OutcomeStatus.PARTIAL


def test_real_itinerary_conflict_is_corrected_without_invalid_plan() -> None:
    """C8: the real journey (campus -> club, 80 min) moves the session to a feasible slot."""
    routing = FakeRouting({frozenset({"campus", "club"}): 80})
    request = ActivityRequest(
        "t",
        "Entraînement",
        timedelta(minutes=60),
        at(7, 17),
        at(7, 20),
        place=CLUB,
        preferred_start=at(7, 17, 30),
    )
    outcome = run_planning(
        data(commitments=[lecture(7, 14, 17)], activities=[request], horizon_end=at(7, 23, 59)),
        routing,
    )
    check(outcome)
    (placed,) = outcome.activities
    assert placed.start == at(7, 18, 30)
    incoming = next(b for b in outcome.travel if b.destination == CLUB)
    assert incoming.journey is not None
    assert incoming.start == at(7, 17) and incoming.journey.arrival == at(7, 18, 20)
    assert all(b.status is TravelStatus.ROUTED for b in outcome.travel)
    assert outcome.status is OutcomeStatus.COMPLETE


def test_planned_slot_made_infeasible_by_the_itinerary_is_proposed_not_moved() -> None:
    """C8: a planned slot that the real journey no longer allows: alternative + approval."""
    routing = FakeRouting({frozenset({"campus", "club"}): 80})
    request = ActivityRequest(
        "t",
        "Entraînement",
        timedelta(minutes=60),
        at(8, 17),
        at(8, 21),
        place=CLUB,
        previous_start=at(8, 17, 30),
    )
    outcome = run_planning(data(commitments=[lecture(8, 14, 17)], activities=[request]), routing)
    check(outcome)
    (move,) = outcome.pending
    assert move.ref == "activity:t" and move.reason == "itinerary"
    assert move.to_start == at(8, 18, 30)
    assert outcome.activities == [] and outcome.unplaced_activities == []
    assert outcome.status is OutcomeStatus.PENDING_APPROVAL


def test_a_planned_slot_reached_from_the_planned_activity_before_it_is_kept() -> None:
    """Review F3: a session reachable only from the planned activity before it (5 minutes
    away), not from the class (170 minutes): both stay where they are, nothing proposed."""
    routing = FakeRouting({frozenset({"campus", "friend"}): 170, frozenset({"club", "friend"}): 5})
    club = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=60),
        at(8, 10),
        at(8, 18),
        place=CLUB,
        previous_start=at(8, 11),
    )
    friend = ActivityRequest(
        "b",
        "Ami",
        timedelta(minutes=45),
        at(8, 10),
        at(8, 18),
        place=FRIEND,
        previous_start=at(8, 12, 45),
    )
    outcome = run_planning(
        data(commitments=[lecture(8, 8, 10), lecture(8, 18, 20)], activities=[club, friend]),
        routing,
    )
    check(outcome)
    assert outcome.pending == []
    assert [(p.activity_id, p.start) for p in outcome.activities] == [
        ("a", at(8, 11)),
        ("b", at(8, 12, 45)),
    ]
    assert outcome.status is OutcomeStatus.COMPLETE


def test_the_study_avoids_the_journeys_published_for_a_session_waiting_for_approval() -> None:
    """D2 (replay bench, ``perturbation`` s8 and s9 at 30 s): the session planned at the club at
    16:30 can no longer reach the 18:00 class (80 min); its alternative can only come before it
    (11:30), between the same classes. The published plan keeps the session at its slot and
    not the alternative: the study (14:00-16:30 only) never crosses a published journey, such
    as the new planner's way to the session (campus -> club, 15:00-16:30)."""
    routing = FakeRouting({frozenset({"campus", "club"}): 80})
    request = ActivityRequest(
        "t",
        "Entraînement",
        timedelta(minutes=60),
        at(8, 10),
        at(8, 18),
        place=CLUB,
        previous_start=at(8, 16, 30),
    )
    outcome = run_planning(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 18, 20)],
            activities=[request],
            demands=[StudyDemand("a", "maths", 120, at(8, 23, 59))],
            availability=[Interval(at(8, 14), at(8, 16, 30))],
        ),
        routing,
    )
    check(outcome)
    (move,) = outcome.pending
    assert (move.ref, move.reason, move.start) == ("activity:t", "itinerary", at(8, 16, 30))
    assert outcome.result is not None and outcome.result.blocks
    assert not any(
        Interval(trip.start, trip.end).overlaps(block.interval)
        for trip in outcome.travel
        for block in outcome.result.blocks
    )


def test_today_items_stay_pinned_and_a_conflict_becomes_a_proposal() -> None:
    """C31: a new class on today's pinned training: proposal, never an automatic move."""
    pinned = Commitment(
        "activity:t", "Footing", at(7, 14), at(7, 15), CommitmentKind.TRAINING, CLUB, pinned=True
    )
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=60), at(7, 8), at(7, 22), place=CLUB, training=True
    )
    outcome = run_planning(
        data(
            commitments=[pinned, lecture(7, 13, 16)],
            activities=[request],
            horizon_end=at(7, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    (move,) = outcome.pending
    assert move.reason == "same_day" and move.start == at(7, 14)
    assert outcome.activities == []
    free = run_planning(data(commitments=[pinned], horizon_end=at(7, 23, 59)), FakeRouting())
    assert free.pending == [] and any(b.destination == CLUB for b in free.travel)


def test_pinned_block_displaced_by_a_new_class_is_proposed() -> None:
    block = PlannedBlock("a", "maths", at(7, 14), at(7, 15, 30))
    outcome = run_planning(
        data(
            commitments=[lecture(7, 14, 16)],
            demands=[StudyDemand("a", "maths", 90, at(10, 23, 59))],
            pinned_blocks=[block],
        ),
        FakeRouting(),
    )
    check(outcome)
    (move,) = outcome.pending
    assert move.task_id == "a" and move.to_start is not None
    assert outcome.result is not None and outcome.result.blocks == []


def test_a_pinned_block_on_the_journey_on_time_is_proposed_even_with_a_class_tolerance() -> None:
    """Review F4: a block of today ending at 9:25 overlaps the 9:20 train to the 10:00 class;
    the class tolerance would allow the 9:25 train, but arriving late is not decided for a
    block: the block is proposed elsewhere and the 9:20 train kept."""
    block = PlannedBlock("a", "maths", at(7, 8, 30), at(7, 9, 25))
    outcome = run_planning(
        data(
            commitments=[lecture(7, 10, 12)],
            demands=[StudyDemand("a", "maths", 60, at(10, 23, 59))],
            pinned_blocks=[block],
            class_tolerance=timedelta(minutes=10),
        ),
        FakeRouting(),
    )
    check(outcome)
    (move,) = outcome.pending
    assert (move.reason, move.start) == ("same_day", at(7, 8, 30))
    assert outcome.kept_blocks == []
    (trip,) = [b for b in outcome.travel if b.destination == CAMPUS]
    assert (trip.start, trip.end) == (at(7, 9, 20), at(7, 10))


def test_residence_changes_after_the_last_class_of_the_change_day() -> None:
    """C12: leave from the current residence, go to the next one after the last class."""
    switches = {date(2026, 12, 11): at(11, 16)}
    alternation = replace(ALTERNATION, switches=switches)
    outcome = run_planning(
        data(
            alternation=alternation,
            commitments=[lecture(11, 8, 10), lecture(11, 14, 16)],
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 11) == [("home", "campus"), ("campus", "dad")]


def test_declared_presences_hold_when_the_chain_continues() -> None:
    """A residence change after the last class, or a planned location for the night, sends the
    user there even when another commitment follows later in the horizon."""
    switches = {date(2026, 12, 11): at(11, 16)}
    race = Commitment("race", "10 km", at(12, 10), at(12, 11), CommitmentKind.RACE, CLUB)
    outcome = run_planning(
        data(
            alternation=replace(ALTERNATION, switches=switches),
            commitments=[lecture(11, 8, 10), lecture(11, 14, 16), race],
            now=at(10, 20),
            horizon_end=at(12, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 11) == [("home", "campus"), ("campus", "dad")]
    assert trips(outcome, 12) == [("dad", "club")]
    practical = Commitment("tp", "TP", at(10, 10), at(10, 12), CommitmentKind.OTHER, CLUB)
    outcome = run_planning(
        data(
            commitments=[lecture(8, 9, 11), lecture(8, 14, 16), practical],
            stays=[DeclaredStay(FRIEND, at(7, 18), at(9, 18))],
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 8) == [("friend", "campus"), ("campus", "friend")]
    assert trips(outcome, 9) == [("friend", "home")]
    assert trips(outcome, 10) == [("home", "club")]


def test_residence_is_the_reference_between_days_only_after_a_change() -> None:
    """Between two days the last place stays the origin until the declared base changes; a
    change at a stated time leaves from the active residence and no return is invented."""
    switches = {date(2026, 12, 11): at(11, 16), date(2026, 12, 18): at(18, 17)}
    race = Commitment("race", "10 km", at(12, 10), at(12, 11), CommitmentKind.RACE, CLUB)
    outcome = run_planning(
        data(
            alternation=replace(ALTERNATION, switches=switches),
            commitments=[race, lecture(14, 8, 10), lecture(21, 8, 10)],
            now=at(11, 20),
            horizon_end=at(21, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 12) == [("dad", "club")]
    assert trips(outcome, 14) == [("club", "campus")]
    assert trips(outcome, 18) == [("dad", "home")]
    move = next(b for b in outcome.travel if b.start.astimezone(TZ).day == 18)
    assert utc(move.start) >= utc(at(18, 17))
    assert trips(outcome, 21) == [("home", "campus")]
    # A new day invents no return: the only way back is the declared change of residence.
    assert [(b.origin.id, b.destination.id) for b in outcome.travel if b.returning] == [
        ("dad", "home")
    ]


def test_change_day_without_class_asks_and_blocks_only_that_day() -> None:
    """C12: no class on the change day: ask when; residence trainings wait that day only."""
    request = ActivityRequest(
        "t", "Gainage", timedelta(minutes=60), at(11, 6), at(12, 22), training=True
    )
    outcome = run_planning(
        data(activities=[request], now=at(10, 20), horizon_end=at(12, 23, 59)), FakeRouting()
    )
    check(outcome)
    assert any("changement de résidence" in q for q in outcome.questions)
    (placed,) = outcome.activities
    assert placed.start.astimezone(TZ).date() == date(2026, 12, 12)
    assert outcome.status is OutcomeStatus.PARTIAL


def test_realistic_week_is_valid_and_consistent() -> None:
    classes = [lecture(d, 10, 12) for d in (7, 8, 9, 10)]
    activities = [
        ActivityRequest(
            "t1",
            "Fractionné",
            timedelta(minutes=60),
            at(8, 6),
            at(9, 22),
            place=CLUB,
            training=True,
        ),
        ActivityRequest(
            "t2", "Footing", timedelta(minutes=45), at(9, 6), at(10, 22), training=True
        ),
    ]
    demands = [
        StudyDemand("m", "Maths", 360, at(10, 23, 59)),
        StudyDemand("p", "Physique", 270, None),
    ]
    outcome = run_planning(
        data(commitments=classes, activities=activities, demands=demands), FakeRouting()
    )
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE, (outcome.issues, outcome.unplanned_minutes)
    assert outcome.result is not None
    busy = [Interval(b.start, b.end) for b in outcome.travel] + [
        Interval(c.start, c.end) for c in classes
    ]
    busy += [a.reserved for a in outcome.activities]
    for block in outcome.result.blocks:
        assert not any(block.interval.overlaps(b) for b in busy)
    assert time(0) <= outcome.activities[0].start.astimezone(TZ).time()


def test_every_journey_has_its_own_anchor_kept_when_an_activity_is_added() -> None:
    """Each journey is anchored to what it serves: the event reached (``to:``), a planned
    location reached or left (``stay-in:``, ``stay-out:``), the residence change of the day
    (``switch:``) or the evening return (``home:``). No anchor is repeated, and an activity
    added after the last class keeps the anchor of the way back (its origin changes)."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    stays = [
        DeclaredStay(FRIEND, at(8, 18), at(9, 6), "s1"),
        DeclaredStay(FRIEND, at(10, 7), at(10, 23), "s2"),
    ]
    commitments = [lecture(8, 8, 10), lecture(9, 10, 12), lecture(10, 14, 16), lecture(11, 8, 10)]
    base = data(
        commitments=commitments,
        stays=stays,
        alternation=alternation,
        horizon_end=at(11, 23, 59),
        availability=[],
    )
    first = run_planning(base, FakeRouting())
    check(first)
    anchors = [b.anchor for b in first.travel]
    assert all(anchors) and len(anchors) == len(set(anchors)), anchors
    assert {a.split(":")[0] for a in anchors} == {"to", "stay-in", "stay-out", "switch", "home"}
    evening = next(b for b in first.travel if b.anchor == "home:2026-12-10")
    assert (evening.origin, evening.destination) == (CAMPUS, FRIEND)
    swim = ActivityRequest(
        "swim", "Piscine", timedelta(minutes=45), at(10, 16, 30), at(10, 18), place=CLUB
    )
    second = run_planning(replace(base, activities=[swim]), FakeRouting())
    check(second)
    assert second.activities, second.issues
    again = {b.anchor: b for b in second.travel}
    assert len(again) == len(second.travel)
    assert again["home:2026-12-10"].origin == CLUB  # the same journey, from the new activity
    assert "to:activity:swim" in again and again.keys() - {"to:activity:swim"} == set(anchors)


def test_a_repeated_anchor_only_comes_with_a_plan_the_validator_refuses() -> None:
    """Two journeys share an anchor only when commitments overlap around a change of base (each
    returns to the new residence): the user cannot be at both, the plan is invalid and nothing
    is published, so a published plan never repeats an anchor."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    lesson = Commitment("event:a", "Cours", at(11, 8), at(11, 11), CommitmentKind.CLASS, CAMPUS)
    for other in (
        Commitment("event:b", "TP", at(11, 9), at(11, 10, 30), CommitmentKind.CLASS, CAMPUS),
        Commitment("activity:b", "RDV", at(11, 9), at(11, 10, 30), CommitmentKind.OTHER, CLUB),
        Commitment("activity:b", "Visio", at(11, 9), at(11, 10, 30), CommitmentKind.OTHER, HOME),
    ):
        outcome = run_planning(
            data(
                commitments=[lesson, other],
                alternation=alternation,
                horizon_end=at(11, 23, 59),
                availability=[],
            ),
            FakeRouting(),
        )
        anchors = [b.anchor for b in outcome.travel]
        assert len(anchors) > len(set(anchors)), anchors
        assert outcome.status is OutcomeStatus.INVALID and outcome.violations
