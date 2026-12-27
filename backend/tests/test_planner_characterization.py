"""Characterisation of the planner (ARCHITECTURE.md §8, §13): what ``planner.plan`` publishes
for the rules the single CP-SAT model keeps.

No database, no MOTIS (the fake routings of ``test_engine``). Assertions are observable
(journeys, places, statuses, ``Issue`` codes and subjects), never an internal function."""

import time as clock
from collections.abc import Iterator
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from ortools.sat.python import cp_model

from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
    PlanningOutcome,
)
from tempo.planning.planner import plan
from tempo.scheduler.model import Session
from tempo.scheduler.solver import _Builder
from tempo.timeutil import Interval, utc
from tempo.transport.access import Access, AccessRouting
from tempo.transport.location import DeclaredStay, PhonePosition
from tempo.transport.places import Coordinates, Place
from tempo.transport.travel import TravelBlock, TravelStatus
from tests.test_engine import (
    ALTERNATION,
    CAMPUS,
    CLUB,
    FRIEND,
    HOME,
    TZ,
    FakeRouting,
    Timetable,
    at,
    blocks,
    check,
    data,
    lecture,
    placed,
    prefers,
    study,
    trips,
)

UNKNOWN_FRIDAY = tuple(DeclaredStay(p, at(11, 0), at(12, 0), ref=p.id) for p in (FRIEND, CLUB))
"""Two planned locations at once all Friday 11/12: the base unknown that day (before issue #8 of
19/12, a change day of the residence without known time)."""

TOLERANCE = timedelta(minutes=10)
BUFFER = timedelta(minutes=10)


def local(moment: datetime) -> str:
    return moment.astimezone(TZ).strftime("%H:%M")


def journey_of(outcome: PlanningOutcome, origin: str, destination: str) -> TravelBlock:
    (block,) = [
        b for b in outcome.travel if (b.origin.id, b.destination.id) == (origin, destination)
    ]
    return block


@pytest.fixture
def solves(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """One entry per CP-SAT resolution, whatever module asks for it."""
    calls: list[int] = []
    original = cp_model.CpSolver.solve

    def counted(self: cp_model.CpSolver, *args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(cp_model.CpSolver, "solve", counted)
    yield calls


# --- mandatory journeys ----


def test_every_commitment_elsewhere_is_reached_directly_by_a_journey_ready_before_it() -> None:
    """A journey is mandatory for each commitment held elsewhere than where the user is: from
    the previous commitment (through the residence only with an hour and a half there,
    ``HOME_STAY``: not here), leaving after it ends, arriving a buffer before the commitment
    starts; the block runs up to the official start."""
    race = Commitment(
        "race", "10 km", at(8, 11), at(8, 12), CommitmentKind.RACE, CLUB, late_allowed=False
    )
    visit = Commitment(
        "visit", "Visite", at(8, 13), at(8, 14), CommitmentKind.OTHER, FRIEND, late_allowed=True
    )
    commitments = [lecture(8, 8, 10), race, visit]
    outcome = plan(data(commitments=commitments), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "club"),
        ("club", "friend"),
        ("friend", "home"),  # the evening return
    ]
    ordered = sorted(outcome.travel, key=lambda b: utc(b.start))[:-1]
    previous_end = at(8, 0)
    for block, target in zip(ordered, commitments, strict=True):
        assert block.status is TravelStatus.ROUTED and block.journey is not None
        assert block.end == target.start and block.event_start == target.start
        assert block.journey.arrival <= target.start - BUFFER
        assert block.start >= previous_end
        previous_end = target.end
    assert outcome.status is OutcomeStatus.COMPLETE


def test_two_commitments_at_the_same_place_have_no_journey_between_them() -> None:
    outcome = plan(data(commitments=[lecture(8, 8, 10), lecture(8, 11, 12)]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "home")]
    assert outcome.no_journey == {
        "class-8-11": "déjà sur place : Campus, lieu de la présence précédente"
    }


def test_a_missing_origin_is_asked_and_the_event_has_no_journey() -> None:
    """The base unknown (``UNKNOWN_FRIDAY``): nothing is guessed, the user is asked."""
    outcome = plan(
        data(
            commitments=[lecture(11, 8, 10)],
            stays=list(UNKNOWN_FRIDAY),
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    assert outcome.travel == []
    assert outcome.no_journey == {"class-11-8": "point de départ inconnu"}
    assert outcome.status is OutcomeStatus.PARTIAL
    question = (
        "D'où partez-vous / où rentrez-vous le 11/12 vers 08:00 ? (lieu prévu inconnu ou ambigu)"
    )
    assert question in outcome.questions and outcome.question_due[question] == at(11, 8)


# --- the origin of the first journey ----


def _gps(accuracy: float, lat: float, lon: float, now: datetime) -> PhonePosition:
    return PhonePosition(
        Coordinates(lat, lon), accuracy, now - timedelta(minutes=1), "device_tracker.phone"
    )


@pytest.mark.parametrize(
    ("class_hour", "lat", "lon", "accuracy", "origin"),
    [
        (10, 50.70, 4.60, 15.0, "gps"),  # fresh, away, class within the 2 h look-ahead
        (12, 50.70, 4.60, 15.0, "home"),  # class further than the look-ahead: planned origin
        (10, 50.70, 4.60, 20_000.0, "home"),  # accuracy larger than the distance: not away
        (10, 50.668, 4.612, 15.0, "home"),  # at the planned origin: nothing changes
    ],
    ids=["away", "beyond the look-ahead", "inaccurate", "at the origin"],
)
def test_the_real_position_is_the_origin_only_when_away_and_close_to_the_class(
    class_hour: int, lat: float, lon: float, accuracy: float, origin: str
) -> None:
    now = at(8, 8, 30)
    outcome = plan(
        data(
            now=now,
            commitments=[lecture(8, class_hour, class_hour + 2)],
            position=_gps(accuracy, lat, lon, now),
        ),
        FakeRouting(),
    )
    (block,) = [
        b for b in outcome.travel if not b.anchor.startswith("home:")
    ]  # the evening return aside
    assert block.origin.id == origin and block.destination == CAMPUS
    assert block.start >= now and block.end == at(8, class_hour)


def test_the_real_position_wins_over_the_planned_stop() -> None:
    now = at(8, 8, 30)
    base = data(now=now, commitments=[lecture(8, 10, 12)], initial_place=FRIEND)
    assert journey_of(plan(base, FakeRouting()), "friend", "campus")
    nearby = replace(base, position=_gps(15.0, 50.70, 4.60, now))
    block = min(plan(nearby, FakeRouting()).travel, key=lambda b: utc(b.start))
    assert block.origin.id == "gps" and block.origin.name == "Position actuelle"


# --- temporary access ----


STOP = Place("stop", "Arrêt", Coordinates(50.669, 4.613))


@pytest.mark.parametrize(
    ("access", "legs", "departure"),
    [
        (Access(HOME, STOP, timedelta(minutes=10), at(8, 0), at(9, 0)), ["ACCESS", "BUS"], "09:10"),
        (Access(HOME, STOP, timedelta(minutes=10), at(9, 0), at(10, 0)), ["BUS"], "09:05"),
        (Access(HOME, STOP, timedelta(minutes=10)), ["ACCESS", "BUS"], "09:10"),
    ],
    ids=["temporary, in force", "temporary, another period", "permanent"],
)
def test_an_access_point_adds_its_leg_only_while_it_applies(
    access: Access, legs: list[str], departure: str
) -> None:
    """The stated duration is part of the door-to-door journey: the departure is earlier by
    that much, and a temporary access applies at the actual departure only. The bus from home
    (45 min) is slower than through the stop (10 + 30 min), so the access way is taken."""
    slow_from_home = FakeRouting({frozenset({HOME.id, CAMPUS.id}): 45})
    outcome = plan(data(commitments=[lecture(8, 10, 12)]), AccessRouting(slow_from_home, [access]))
    check(outcome)
    (block,) = [
        b for b in outcome.travel if not b.anchor.startswith("home:")
    ]  # the evening return aside
    assert block.journey is not None
    assert [leg.mode for leg in block.journey.legs] == legs
    assert local(block.start) == departure and block.end == at(8, 10)


# --- class tolerance on an arc with a flexible activity ----


def test_a_class_is_left_at_its_end_towards_a_flexible_activity() -> None:
    """Way out of a class to a training, with an 11:52 train (8 min before the official end)
    and a 13:30 one: the model plans on time, nothing prefers the earlier training, so it
    follows the 13:30 train and the class is left at its end (the 6:1 rule then keeps the
    13:30: no wait to avoid). Accepted by the user (01/12, no "as early as possible" rule)."""
    trains = Timetable([at(8, 9), at(8, 11, 52), at(8, 13, 30), at(8, 18)])  # 18:00: way home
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
    found: dict[timedelta, tuple[TravelBlock, datetime]] = {}
    for tolerance in (TOLERANCE, timedelta(0)):
        outcome = plan(
            data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=tolerance),
            trains,
        )
        check(outcome)
        (session,) = placed(outcome)
        out = journey_of(outcome, "campus", "club")
        assert out.journey is not None and session.start >= out.journey.arrival + BUFFER
        found[tolerance] = (out, session.start)
    early, late = found[TOLERANCE], found[timedelta(0)]
    assert early[0].journey is not None and late[0].journey is not None
    assert local(late[0].journey.departure) == "13:30" and late[0].start >= at(8, 12)
    assert local(early[0].journey.departure) == "13:30" and early[0].start >= at(8, 12)


def test_a_flexible_activity_is_never_placed_by_reaching_a_class_late() -> None:
    """Way into a class from a training: only the 9:28 train (arrival 9:58, 8 min late) would
    work. The model plans on time (refonte U, R3): with or without the tolerance, the training
    is not placed (the tolerance only chooses the published journey of what is placed)."""
    trains = Timetable([at(8, 7, 5), at(8, 9, 28)])
    request = ActivityRequest(
        "t",
        "Footing",
        timedelta(minutes=60),
        at(8, 7),
        at(8, 9, 20),
        place=CLUB,
        training=True,
        conditions=prefers(at(8, 8), 60),
        allowed=(Interval(at(8, 7), at(8, 9, 20)),),
    )
    for tolerance in (TOLERANCE, timedelta(0)):
        outcome = plan(
            data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=tolerance),
            trains,
        )
        check(outcome)
        assert outcome.unplaced_activities == ["t"] and placed(outcome) == []


# --- a training at the residence across a change of residence ----


SWITCH = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})


def _residence_training(window: tuple[datetime, datetime]) -> PlanningOutcome:
    request = ActivityRequest(
        "t",
        "Gainage",
        timedelta(minutes=60),
        window[0],
        window[1],
        training=True,
        allowed=(Interval(window[0], window[1]),),
    )
    return plan(
        data(
            alternation=SWITCH,
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
            commitments=[lecture(11, 8, 10)],
            activities=[request],
        ),
        FakeRouting(),
    )


def test_a_residence_training_is_placed_where_the_user_is_when_it_starts() -> None:
    """The training happens at the residence in force at its START; the change of residence
    (16:00) comes after it, or the training is held at the new residence. After the class
    (until 10:00) the user goes home either way, the change's journey leaving 5 h 30 after the
    arrival (rule of the way back, review of 07/12, M1 C: before, directly to the father's)."""
    before = _residence_training((at(11, 15), at(11, 17)))
    check(before)
    (session,) = placed(before)
    assert (session.start, session.end) == (at(11, 15), at(11, 16))  # ends when the change begins
    assert trips(before, 11) == [("home", "campus"), ("campus", "home"), ("home", "dad")]
    assert journey_of(before, "home", "dad").anchor == "switch:2026-12-11"
    after = _residence_training((at(11, 16, 30), at(11, 18)))
    check(after)
    (session,) = placed(after)
    assert session.start == at(11, 16, 30)
    assert trips(after, 11) == [("home", "campus"), ("campus", "home"), ("home", "dad")]


def test_an_impossible_journey_of_the_fixed_chain_forbids_nothing_before_it() -> None:
    """Issue #63: no journey to the class of Friday (reported, whatever is planned): a training
    at the residence the day before is placed all the same, and so is one after the class,
    whose way back is impossible too."""
    for window in ((at(10, 9), at(10, 12)), (at(11, 14), at(11, 17))):
        request = ActivityRequest(
            "t",
            "Gainage",
            timedelta(minutes=60),
            window[0],
            window[1],
            training=True,
            allowed=(Interval(*window),),
        )
        outcome = plan(
            data(
                now=at(9, 20),
                horizon_end=at(11, 23, 59),
                commitments=[lecture(11, 8, 10)],
                activities=[request],
            ),
            Timetable([]),
        )
        assert [s.demand for s in placed(outcome)] == ["t"], window
        assert outcome.unplaced_activities == []
        to_class, from_class = outcome.issues  # said as they are, nothing more
        assert to_class.text == "Correspondance impossible : Maman → Campus, le 11/12 à 07:50"
        assert "Campus → Papa, le 11/12" in from_class.text


def test_slow_journeys_take_nothing_from_the_time_of_the_solver() -> None:
    """Issue #60 (essai du 23/12): the journeys between places just declared are sought once,
    slowly; the solver keeps its own time, or the first plans after a new place all fail."""

    class Slow(FakeRouting):
        def plan(self, request: Any) -> Any:
            clock.sleep(1.5)
            return super().plan(request)

    outcome = plan(
        replace(data(commitments=[lecture(9, 10, 12)]), solver_seconds=2.5),
        Slow(),
    )
    assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues


def test_an_impossible_journey_of_its_own_still_forbids_a_session() -> None:
    """Review of #63: a session at a place of its own, after a class it cannot be reached from
    (no train at all), is not placed there: only the very journey of the fixed chain, impossible
    with or without it, forbids nothing."""
    window = (at(11, 10, 30), at(11, 12))
    request = ActivityRequest(
        "t", "Escalade", timedelta(minutes=60), *window, place=CLUB, allowed=(Interval(*window),)
    )
    outcome = plan(
        data(
            now=at(9, 20),
            horizon_end=at(11, 23, 59),
            commitments=[lecture(11, 8, 10)],
            activities=[request],
        ),
        Timetable([]),
    )
    assert placed(outcome) == [] and outcome.unplaced_activities == ["t"]


def test_a_residence_training_across_the_change_of_residence_is_not_placed() -> None:
    """Window 15:30-16:30 with the change at 16:00: no placement (neither at the old nor at the
    new residence); the change keeps its journey, the session is reported."""
    outcome = _residence_training((at(11, 15, 30), at(11, 16, 30)))
    assert placed(outcome) == [] and outcome.unplaced_activities == ["t"]
    assert [(i.code, i.subject) for i in outcome.issues] == [("unplaced", "Gainage")]
    assert trips(outcome, 11) == [("home", "campus"), ("campus", "home"), ("home", "dad")]
    assert outcome.status is OutcomeStatus.PARTIAL


def test_a_held_block_on_a_mandatory_journey_is_accepted_without_any_signal() -> None:
    """Decision kept until the user asks otherwise: the only train (9:00-9:30) crosses the
    held study block (9:10-9:40); the plan is complete, with no conflict, issue, question nor
    violation. Neither the journey nor the block moves."""
    block = Session("a", "maths", at(8, 9, 10), at(8, 9, 40), held=True, ref="block:x")
    outcome = plan(
        data(
            commitments=[lecture(8, 10, 12)],
            fixed_blocks=[block],
            demands=[study("a", "maths", 0, at(10, 23, 59))],  # all of it held
        ),
        Timetable([at(8, 9, 0), at(8, 12, 30)]),
    )
    assert outcome.status is OutcomeStatus.COMPLETE
    assert outcome.conflicts == [] and outcome.issues == [] and outcome.violations == []
    assert outcome.questions == []
    (trip,) = [b for b in outcome.travel if not b.anchor.startswith("home:")]
    assert trip.journey is not None and local(trip.journey.departure) == "09:00"
    assert trip.status is TravelStatus.ROUTED
    assert outcome.result is not None and block in blocks(outcome)
    assert Interval(trip.start, trip.end).overlaps(block.interval)


# --- diagnostics: the code and the subject (identity) of each Issue ----


def _kept_issues(outcome: PlanningOutcome) -> list[tuple[str, str]]:
    return [(i.code, i.subject) for i in outcome.issues]


def test_origin_unknown_issue() -> None:
    """The base unknown (``UNKNOWN_FRIDAY``)."""
    outcome = plan(
        data(
            commitments=[lecture(11, 8, 10)],
            stays=list(UNKNOWN_FRIDAY),
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("origin_unknown", "2026-12-11T08:00+01:00")
    assert issue.text == "Lieu de départ inconnu le 11/12 à 08:00"


def test_impossible_connection_issue_is_identified_by_the_places_and_the_arrival_deadline() -> None:
    """The subject carries the arrival deadline in UTC (current identity of the issue), the
    text the same deadline in French and local time."""
    label = "Maman -> Campus (2026-12-09T08:50:00+00:00)"
    for routing in (Timetable([]), Timetable([at(9, 10, 30)])):
        outcome = plan(data(commitments=[lecture(9, 10, 12)]), routing)
        (issue,) = [i for i in outcome.issues if i.code != "no_return"]  # nor the way back
        assert (issue.code, issue.subject) == ("impossible_connection", label)
        assert issue.text == "Correspondance impossible : Maman → Campus, le 09/12 à 09:50"
        (block,) = [b for b in outcome.travel if not b.anchor.startswith("home:")]
        assert block.status is TravelStatus.IMPOSSIBLE and block.journey is None
        assert outcome.status is OutcomeStatus.PARTIAL


def test_no_return_issue() -> None:
    """A declared presence at home 15:00-18:00 and no train after the class: the way back is
    reported (``no_return``) and the gap is blocked. At the residence, that presence changes
    no base (``engine._changes``): the way back is the one after the class (counter review of
    07/12; before, anchored to the presence, ``stay-in:``). Reached late, that presence is not
    reported either (decision of the user of 07/12, m2 of the review of the point 4: « Non,
    plan complet sans alerte », an explicit exception to « a planned location reached after
    its start makes the plan partial »)."""
    outcome = plan(
        data(commitments=[lecture(9, 10, 12)], stays=[DeclaredStay(HOME, at(9, 15), at(9, 18))]),
        Timetable([at(9, 9)]),
    )
    label = "Campus -> Maman (2026-12-09T11:00:00+00:00)"
    assert _kept_issues(outcome) == [("no_return", label)]
    assert outcome.issues[0].text == "Aucun trajet de retour : Campus → Maman, le 09/12 à 12:00"
    back = journey_of(outcome, "campus", "home")
    assert back.status is TravelStatus.IMPOSSIBLE and back.returning
    assert back.anchor == "home:class-9-10"


def test_unplaced_issue_names_the_session() -> None:
    """A training at the residence while the base is unknown (``UNKNOWN_FRIDAY``)."""
    request = ActivityRequest(
        "t",
        "Gainage",
        timedelta(minutes=60),
        at(11, 6),
        at(11, 22),
        training=True,
        allowed=(Interval(at(11, 6), at(11, 22)),),
    )
    outcome = plan(
        data(
            activities=[request],
            stays=list(UNKNOWN_FRIDAY),
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    (issue,) = [i for i in outcome.issues if i.code == "unplaced"]
    assert (issue.code, issue.subject) == ("unplaced", "Gainage")
    assert issue.text.startswith("« Gainage » : aucun créneau libre à la résidence dans sa période")


def test_a_passed_deadline_is_a_missed_deadline_with_its_work_left() -> None:
    """Work whose deadline passed with work left is a demand like any other, its window past:
    never placed, its minutes unplanned and its deadline missed (one mechanism; the service
    notifies the deadline)."""
    late = ActivityRequest(
        "task-x",
        "Dossier",
        timedelta(minutes=30),
        at(5, 8),
        at(6, 0),
        work=True,
        allowed=(Interval(at(5, 8), at(6, 0)),),
    )
    outcome = plan(data(activities=[late]), FakeRouting())
    assert outcome.unplanned_minutes == {"task-x": 30}
    assert outcome.deadline_misses == ["task-x"] and outcome.unplaced_activities == ["task-x"]


@pytest.mark.parametrize(
    ("status", "cause"),
    [
        (cp_model.UNKNOWN, "calcul arrêté par le temps imparti, sans conclusion"),
        (cp_model.INFEASIBLE, "erreur de Tempo pendant le calcul (INFEASIBLE)"),
        (cp_model.MODEL_INVALID, "erreur de Tempo pendant le calcul (MODEL_INVALID)"),
    ],
)
def test_no_answer_issue_when_the_solver_gives_none(
    monkeypatch: pytest.MonkeyPatch, status: Any, cause: str
) -> None:
    """No plan (``result`` None), the status ``no_solution``, the issue without subject and its
    real cause: the time limit only when it was reached (issue #60)."""
    monkeypatch.setattr(cp_model.CpSolver, "solve", lambda self, *a, **k: status)
    outcome = plan(
        data(commitments=[lecture(8, 10, 12)], demands=[study("a", "a", 60, at(8, 23, 59))]),
        FakeRouting(),
    )
    assert outcome.status is OutcomeStatus.NO_SOLUTION and outcome.result is None
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("no_answer", "")
    assert issue.text.startswith(cause)
    assert outcome.travel == []


# --- resolutions ----


def _brittle_problem() -> PlanningInput:
    """A training before a class: the only train after the training leaves at 9:15 (arrival
    9:45, just in time). The slot exists (8:00-9:00)."""
    request = ActivityRequest(
        "t",
        "Footing",
        timedelta(minutes=60),
        at(8, 7),
        at(8, 9, 20),
        place=CLUB,
        training=True,
        allowed=(Interval(at(8, 7), at(8, 9, 20)),),
    )
    return data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=TOLERANCE)


BRITTLE_TRAINS = Timetable([at(8, 7, 5), at(8, 9, 15), at(8, 12, 30)])  # 12:30: way home


def test_a_calculation_whose_work_all_fits_takes_two_resolutions(solves: list[int]) -> None:
    """The first goal, then the comfort (``solver.solve``): the deadlines need none."""
    demands = [study(i, i, 60, at(d, 23, 59)) for i, d in (("a", 8), ("b", 9), ("c", 10))]
    plan(data(commitments=[lecture(8, 10, 12)], demands=demands), FakeRouting())
    assert len(solves) == 2


def test_a_busy_published_plan_replanned_without_change_stays_as_it_is() -> None:
    """The published plan is where every calculation starts from (#65): the goals after the
    first one (#60) never move what stability holds."""
    hours = tuple(Interval(at(d, 8), at(d, 21)) for d in range(7, 12))
    outings = [
        ActivityRequest(
            name,
            name,
            timedelta(minutes=60),
            at(7, 8),
            at(11, 21),
            place=place,
            training=training,
            allowed=hours,
        )
        for name, place, training in (
            ("club", CLUB, True),
            ("run", None, True),
            ("friend", FRIEND, False),
        )
    ]
    given = data(
        commitments=[lecture(d, a, b) for d, a, b in ((7, 10, 12), (8, 9, 12), (10, 8, 10))],
        activities=outings,
        demands=[study("a", "a", 240, at(9, 8)), study("b", "b", 180, at(11, 8))],
        availability=[Interval(at(d, 8), at(d, 18)) for d in range(7, 12)],
        horizon_end=at(11, 23, 59),
        solver_seconds=120,  # proven long before: the model alone took 29 s on a slow runner
    )

    def sessions(outcome: PlanningOutcome) -> dict[str, list[Interval]]:
        assert outcome.result is not None and outcome.status is OutcomeStatus.COMPLETE
        found: dict[str, list[Interval]] = {}
        for s in outcome.result.sessions:
            found.setdefault(s.demand, []).append(Interval(s.start, s.end))
        return found

    published = sessions(plan(given, FakeRouting()))
    again = replace(
        given,
        activities=[replace(r, previous=tuple(published[r.activity_id])) for r in given.activities],
    )
    assert sessions(plan(again, FakeRouting())) == published


def test_a_session_with_a_feasible_slot_and_real_journeys_is_placed() -> None:
    outcome = plan(_brittle_problem(), BRITTLE_TRAINS)
    assert outcome.unplaced_activities == []
    assert [i.code for i in outcome.issues] == []


def test_the_start_keeps_every_published_training_between_two_commitments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #65: several trainings published between the same two commitments are all found
    again in the solver's start, at their published times (one only before: the others were
    said not placed, and a plan computed again without any change moved)."""
    published = {"a": at(8, 15), "b": at(9, 15), "c": at(10, 15)}
    requests = [
        ActivityRequest(
            name,
            name,
            timedelta(minutes=60),
            at(8, 8),
            at(10, 20),
            training=True,
            previous=(Interval(start, start + timedelta(minutes=60)),),
            allowed=(Interval(at(8, 8), at(10, 20)),),
        )
        for name, start in published.items()
    ]
    hinted: dict[str, datetime | None] = {}
    feasible: list[bool] = []
    warm = _Builder.warm_start

    def spied(self: _Builder) -> None:
        warm(self)
        proto = self.model.proto.solution_hint
        values = dict(zip(proto.vars, proto.values, strict=True))
        for act in self.activities:
            present = values.get(act.present.index)
            start = self.clock.to_datetime(act.starts[values[act.index.index]]) if present else None
            hinted[act.item.demand.id] = start
        checker = cp_model.CpSolver()  # the start is a plan the model accepts, ways included
        checker.parameters.fix_variables_to_their_hinted_value = True
        checker.parameters.max_time_in_seconds = 20
        feasible.append(checker.solve(self.model) in (cp_model.OPTIMAL, cp_model.FEASIBLE))

    monkeypatch.setattr(_Builder, "warm_start", spied)
    plan(
        data(
            now=at(7, 20),
            horizon_end=at(11, 23, 59),
            commitments=[lecture(11, 8, 10)],
            activities=requests,
        ),
        FakeRouting(),
    )
    assert hinted == published
    assert feasible == [True]
