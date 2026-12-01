"""Characterisation of the planner before step 6 of the refonte (ARCHITECTURE.md §13): what
``run_planning`` publishes today for the rules the single CP-SAT model must keep, and the
targets of step 6 as ``step6`` (expected to fail with the current planner).

No database, no MOTIS (the fake routings of ``test_engine``). Every test goes through
``compute``, with the current planner and with the step-6 one (``planner.plan``); where an
approved decision of step 6 changes the outcome, the test says so. Assertions are observable
(journeys, places, statuses, ``Issue`` codes and subjects), never the number of corrections
nor an internal function."""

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
    run_planning,
)
from tempo.scheduler.model import PlannedBlock, StudyDemand
from tempo.timeutil import Interval, utc
from tempo.transport.access import Access, AccessRouting, Routing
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
    check,
    data,
    lecture,
    planners,
    trips,
)

TOLERANCE = timedelta(minutes=10)
BUFFER = timedelta(minutes=10)


@pytest.fixture(autouse=True, params=["current", "new"])
def engine(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from planners(request, monkeypatch, __name__)


def compute(problem: PlanningInput, routing: Routing) -> PlanningOutcome:
    return run_planning(problem, routing)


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
    the previous commitment (never via the residence), leaving after it ends, arriving a buffer
    before the commitment starts; the block runs up to the official start."""
    race = Commitment("race", "10 km", at(8, 14), at(8, 15), CommitmentKind.RACE, CLUB)
    visit = Commitment("visit", "Visite", at(8, 18), at(8, 19), CommitmentKind.OTHER, FRIEND)
    commitments = [lecture(8, 8, 10), race, visit]
    outcome = compute(data(commitments=commitments), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "club"), ("club", "friend")]
    ordered = sorted(outcome.travel, key=lambda b: utc(b.start))
    previous_end = at(8, 0)
    for block, target in zip(ordered, commitments, strict=True):
        assert block.status is TravelStatus.ROUTED and block.journey is not None
        assert block.end == target.start and block.event_start == target.start
        assert block.journey.arrival <= target.start - BUFFER
        assert block.start >= previous_end
        previous_end = target.end
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.unconfirmed_journeys == 0


def test_two_commitments_at_the_same_place_have_no_journey_between_them() -> None:
    outcome = compute(data(commitments=[lecture(8, 8, 10), lecture(8, 11, 12)]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "campus")]
    assert outcome.no_journey == {
        "class-8-11": "déjà sur place : Campus, lieu de la présence précédente"
    }


def test_a_missing_origin_is_asked_and_the_event_has_no_journey() -> None:
    """The change day without stated time: nothing is guessed, the user is asked."""
    outcome = compute(
        data(commitments=[lecture(11, 8, 10)], now=at(10, 20), horizon_end=at(11, 23, 59)),
        FakeRouting(),
    )
    assert outcome.travel == []
    assert outcome.no_journey == {"class-11-8": "point de départ inconnu"}
    assert outcome.status is OutcomeStatus.PARTIAL
    question = (
        "D'où partez-vous / où rentrez-vous le 11/12 vers 08:00 ? (lieu prévu inconnu ou ambigu)"
    )
    assert question in outcome.questions and outcome.question_due[question] == at(11, 8)


def test_an_unknown_place_has_no_journey_and_its_question_is_due_at_its_start() -> None:
    odd = Commitment("x", "TP", at(9, 14), at(9, 16), CommitmentKind.CLASS, None, "Salle Z.99")
    outcome = compute(data(commitments=[odd]), FakeRouting())
    assert outcome.travel == []
    assert outcome.no_journey == {"x": "lieu inconnu : question posée, aucun trajet deviné"}
    (question,) = outcome.questions
    assert question == (
        "Où a lieu « TP » (lieu indiqué : « Salle Z.99 ») ? Donnez le lieu ou son adresse "
        "pour que je planifie le trajet."
    )
    assert outcome.question_due[question] == at(9, 14)


def test_without_routing_the_journey_is_never_invented_and_the_gap_is_blocked() -> None:
    """MOTIS down and nothing kept: ``unknown``, no itinerary, the time up to the longest
    acceptable journey (180 min) before the arrival deadline is blocked; the plan is partial."""
    outcome = compute(data(commitments=[lecture(9, 10, 12)]), FakeRouting(fail=True))
    (block,) = outcome.travel
    assert block.status is TravelStatus.UNKNOWN and block.journey is None
    assert (local(block.start), local(block.end)) == ("06:50", "10:00")
    assert outcome.status is OutcomeStatus.PARTIAL and outcome.unconfirmed_journeys == 1
    assert outcome.violations == []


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
    outcome = compute(
        data(
            now=now,
            commitments=[lecture(8, class_hour, class_hour + 2)],
            position=_gps(accuracy, lat, lon, now),
        ),
        FakeRouting(),
    )
    (block,) = outcome.travel
    assert block.origin.id == origin and block.destination == CAMPUS
    assert block.start >= now and block.end == at(8, class_hour)


def test_the_real_position_wins_over_the_planned_stop() -> None:
    now = at(8, 8, 30)
    base = data(now=now, commitments=[lecture(8, 10, 12)], initial_place=FRIEND)
    assert journey_of(compute(base, FakeRouting()), "friend", "campus")
    nearby = replace(base, position=_gps(15.0, 50.70, 4.60, now))
    (block,) = compute(nearby, FakeRouting()).travel
    assert block.origin.id == "gps" and block.origin.name == "Position actuelle"


# --- temporary access ----


STOP = Place("stop", "Arrêt", Coordinates(50.669, 4.613))


@pytest.mark.parametrize(
    ("access", "legs", "departure"),
    [
        (Access(HOME, STOP, timedelta(minutes=10), at(8, 0), at(9, 0)), ["ACCESS", "BUS"], "09:10"),
        (Access(HOME, STOP, timedelta(minutes=10), at(9, 0), at(10, 0)), ["BUS"], "09:20"),
        (Access(HOME, STOP, timedelta(minutes=10)), ["ACCESS", "BUS"], "09:10"),
    ],
    ids=["temporary, in force", "temporary, another period", "permanent"],
)
def test_an_access_point_adds_its_leg_only_while_it_applies(
    access: Access, legs: list[str], departure: str
) -> None:
    """The stated duration is part of the door-to-door journey: the departure is earlier by
    that much, and a temporary access applies at the actual departure only."""
    outcome = compute(
        data(commitments=[lecture(8, 10, 12)]), AccessRouting(FakeRouting(), [access])
    )
    check(outcome)
    (block,) = outcome.travel
    assert block.journey is not None
    assert [leg.mode for leg in block.journey.legs] == legs
    assert local(block.start) == departure and block.end == at(8, 10)


# --- class tolerance on an arc with a flexible activity ----


def test_a_class_may_be_left_early_towards_a_flexible_activity_only_within_the_tolerance(
    engine: str,
) -> None:
    """Way out of a class to a training: the 11:52 train (8 min before the official end) is
    taken with the tolerance and brings the training earlier than the 13:30 train without.
    Step 6 (decision D1): the model spends tolerance only to place something; nothing prefers
    the earlier training, so it follows the 13:30 train and the class is left at its end (the
    6:1 rule then keeps the 13:30: no wait to avoid). Accepted by the user (01/12, no "as early
    as possible" rule): the reference outcome; the old engine's one stays until step 6e."""
    trains = Timetable([at(8, 9), at(8, 11, 52), at(8, 13, 30)])
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=60), at(8, 12, 20), at(8, 16), place=CLUB, training=True
    )
    found: dict[timedelta, tuple[TravelBlock, datetime]] = {}
    for tolerance in (TOLERANCE, timedelta(0)):
        outcome = compute(
            data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=tolerance),
            trains,
        )
        check(outcome)
        (placed,) = outcome.activities
        out = journey_of(outcome, "campus", "club")
        assert out.journey is not None and placed.start >= out.journey.arrival + BUFFER
        found[tolerance] = (out, placed.start)
    early, late = found[TOLERANCE], found[timedelta(0)]
    assert early[0].journey is not None and late[0].journey is not None
    assert local(late[0].journey.departure) == "13:30" and late[0].start >= at(8, 12)
    if engine == "new":
        assert local(early[0].journey.departure) == "13:30" and early[0].start >= at(8, 12)
    else:
        assert local(early[0].journey.departure) == "11:52" and early[0].start < at(8, 12)
        assert early[1] < late[1]


def test_a_class_may_be_reached_late_from_a_flexible_activity_only_within_the_tolerance() -> None:
    """Way into a class from a training: only the 9:28 train (arrival 9:58, 8 min late) works;
    without the tolerance the training is not placed (the class is never reached late)."""
    trains = Timetable([at(8, 7, 5), at(8, 9, 28)])
    request = ActivityRequest(
        "t",
        "Footing",
        timedelta(minutes=60),
        at(8, 7),
        at(8, 9, 20),
        place=CLUB,
        training=True,
        preferred_start=at(8, 8),
    )
    with_tolerance = compute(
        data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=TOLERANCE),
        trains,
    )
    check(with_tolerance)
    assert with_tolerance.status is OutcomeStatus.COMPLETE
    (placed,) = with_tolerance.activities
    assert (local(placed.start), local(placed.end)) == ("08:00", "09:00")
    arrival = journey_of(with_tolerance, "club", "campus")
    assert arrival.journey is not None and local(arrival.journey.departure) == "09:28"
    assert arrival.end == at(8, 10, 8) and arrival.event_start == at(8, 10)
    strict = compute(
        data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=timedelta(0)),
        trains,
    )
    assert strict.unplaced_activities == ["t"] and strict.activities == []


# --- a training at the residence across a change of residence ----


SWITCH = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})


def _residence_training(window: tuple[datetime, datetime]) -> PlanningOutcome:
    request = ActivityRequest(
        "t", "Gainage", timedelta(minutes=60), window[0], window[1], training=True
    )
    return compute(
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
    (16:00) comes after it, or the training is held at the new residence."""
    before = _residence_training((at(11, 15), at(11, 17)))
    check(before)
    (placed,) = before.activities
    assert (placed.start, placed.end) == (at(11, 15), at(11, 16))  # ends when the change begins
    assert trips(before, 11) == [("home", "campus"), ("campus", "home"), ("home", "dad")]
    assert journey_of(before, "home", "dad").anchor == "switch:2026-12-11"
    after = _residence_training((at(11, 16, 30), at(11, 18)))
    check(after)
    (placed,) = after.activities
    assert placed.start == at(11, 16, 30)
    assert trips(after, 11) == [("home", "campus"), ("campus", "dad")]  # held at the new residence


def test_a_residence_training_across_the_change_of_residence_is_not_placed() -> None:
    """Window 15:30-16:30 with the change at 16:00: no placement (neither at the old nor at the
    new residence); the change keeps its journey, the session is reported."""
    outcome = _residence_training((at(11, 15, 30), at(11, 16, 30)))
    assert outcome.activities == [] and outcome.unplaced_activities == ["t"]
    assert [(i.code, i.subject) for i in outcome.issues] == [("unplaced", "Gainage")]
    assert trips(outcome, 11) == [("home", "campus"), ("home", "dad")]
    assert outcome.status is OutcomeStatus.PARTIAL


# --- pinned items ----


def test_a_pinned_session_whose_own_journey_no_longer_works_is_proposed_not_kept(
    engine: str,
) -> None:
    """Today's training at the club ends 15:45, a new class starts at 16:00 on the campus
    (30 min door to door): the way between them is impossible, so the session is a same-day
    proposal and leaves the plan; the class keeps its journey. Step 6 (decision D2, the new
    planner only): until the user decides, the session keeps its journeys at its slot, with
    their real status (the way to the class impossible)."""
    pinned = Commitment(
        "activity:t",
        "Footing",
        at(8, 15),
        at(8, 15, 45),
        CommitmentKind.TRAINING,
        CLUB,
        pinned=True,
    )
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=45), at(8, 8), at(8, 22), place=CLUB, training=True
    )
    outcome = compute(
        data(commitments=[pinned, lecture(8, 16, 18)], activities=[request]), FakeRouting()
    )
    check(outcome)
    (move,) = outcome.pending
    assert (move.ref, move.reason, move.start) == ("activity:t", "same_day", at(8, 15))
    assert outcome.activities == [] and outcome.unplaced_activities == []
    if engine == "new":
        journeys = sorted(outcome.travel, key=lambda b: utc(b.start))
        assert [(b.origin.id, b.destination.id, b.status) for b in journeys] == [
            ("home", "club", TravelStatus.ROUTED),
            ("club", "campus", TravelStatus.IMPOSSIBLE),
        ]
    else:
        assert trips(outcome, 8) == [("home", "campus")]
    assert outcome.status is OutcomeStatus.PENDING_APPROVAL


# --- locked blocks and mandatory journeys ----


def test_a_locked_block_on_a_mandatory_journey_is_accepted_without_any_signal() -> None:
    """Decision kept until the user asks otherwise: the only train (9:00-9:30) crosses the
    locked study block (9:10-9:40); the plan is complete, with no conflict, issue, question nor
    violation. Neither the journey nor the block moves."""
    block = PlannedBlock("a", "maths", at(8, 9, 10), at(8, 9, 40), locked=True, ref="block:x")
    outcome = compute(
        data(
            commitments=[lecture(8, 10, 12)],
            fixed_blocks=[block],
            demands=[StudyDemand("a", "maths", 30, at(10, 23, 59))],
        ),
        Timetable([at(8, 9, 0), at(8, 12, 30)]),
    )
    assert outcome.status is OutcomeStatus.COMPLETE
    assert outcome.conflicts == [] and outcome.issues == [] and outcome.violations == []
    assert outcome.questions == [] and outcome.pending == []
    (trip,) = outcome.travel
    assert trip.journey is not None and local(trip.journey.departure) == "09:00"
    assert trip.status is TravelStatus.ROUTED
    assert outcome.result is not None and block in outcome.result.blocks
    assert Interval(trip.start, trip.end).overlaps(block.interval)


# --- diagnostics: the code and the subject (identity) of each Issue ----


def _kept_issues(outcome: PlanningOutcome) -> list[tuple[str, str]]:
    return [(i.code, i.subject) for i in outcome.issues]


def test_unknown_location_issue() -> None:
    odd = Commitment("x", "TP", at(9, 14), at(9, 16), CommitmentKind.CLASS, None, "Salle Z.99")
    outcome = compute(data(commitments=[odd]), FakeRouting())
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("unknown_location", "x")
    assert issue.text == (
        "unknown location 'Salle Z.99' for 'TP': add a place alias (time blocked, travel not "
        "planned)"
    )


def test_origin_unknown_issue() -> None:
    outcome = compute(
        data(commitments=[lecture(11, 8, 10)], now=at(10, 20), horizon_end=at(11, 23, 59)),
        FakeRouting(),
    )
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("origin_unknown", "2026-12-11T08:00+01:00")
    assert issue.text == "travel origin unknown at 2026-12-11T08:00+01:00"


def test_impossible_connection_issue_is_identified_by_the_places_and_the_arrival_deadline() -> None:
    """The subject carries the arrival deadline in UTC (current identity of the issue)."""
    label = "Maman -> Campus (2026-12-09T08:50:00+00:00)"
    for routing in (Timetable([]), Timetable([at(9, 10, 30)])):
        outcome = compute(data(commitments=[lecture(9, 10, 12)]), routing)
        (issue,) = outcome.issues
        assert (issue.code, issue.subject) == ("impossible_connection", label)
        assert issue.text == f"impossible connection {label}"
        (block,) = outcome.travel
        assert block.status is TravelStatus.IMPOSSIBLE and block.journey is None
        assert outcome.status is OutcomeStatus.PARTIAL


def test_routing_unavailable_issue_is_identified_like_the_connection_it_concerns() -> None:
    label = "Maman -> Campus (2026-12-09T08:50:00+00:00)"
    outcome = compute(data(commitments=[lecture(9, 10, 12)]), FakeRouting(fail=True))
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("routing_unavailable", label)
    assert issue.text == f"routing unavailable for {label}: MOTIS down"


def test_no_return_issue() -> None:
    """A declared presence at home 15:00-18:00 and no train after the class: the way back is
    reported (``no_return``), the gap is blocked and the presence is asked."""
    outcome = compute(
        data(commitments=[lecture(9, 10, 12)], stays=[DeclaredStay(HOME, at(9, 15), at(9, 18))]),
        Timetable([at(9, 9)]),
    )
    label = "Campus -> Maman (2026-12-09T11:00:00+00:00)"
    assert _kept_issues(outcome) == [("no_return", label)]
    assert outcome.issues[0].text == f"no return journey found {label}"
    back = journey_of(outcome, "campus", "home")
    assert back.status is TravelStatus.IMPOSSIBLE and back.returning
    assert back.anchor.startswith("stay-in:")
    assert any("n'est pas faisable" in q for q in outcome.questions)


def test_unplaced_issue_names_the_session() -> None:
    stay = DeclaredStay(FRIEND, at(8, 0), at(9, 0))
    request = ActivityRequest(
        "t", "Gainage", timedelta(minutes=60), at(8, 6), at(8, 22), training=True
    )
    outcome = compute(data(stays=[stay], activities=[request]), FakeRouting())
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("unplaced", "Gainage")
    assert issue.text.startswith("« Gainage » : aucun créneau libre à la résidence dans sa période")


def test_travel_clash_issue_names_the_session_and_comes_with_unplaced() -> None:
    """MOTIS down: the journey of a located session is unknown, so the session is not placed
    (``travel_clash``: « routage indéterminé ») and reported unplaced too. No
    ``routing_unavailable`` is published then: the unplaced session has no journey left."""
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=45), at(8, 8), at(8, 22), place=CLUB, training=True
    )
    outcome = compute(data(activities=[request]), FakeRouting(fail=True))
    assert _kept_issues(outcome) == [("travel_clash", "Footing"), ("unplaced", "Footing")]
    assert outcome.issues[0].text == "« Footing » : routage indéterminé ; séance non placée"
    assert outcome.unplaced_activities == ["t"] and outcome.travel == []


def test_deadline_passed_issue_names_the_task() -> None:
    outcome = compute(data(expired_strict_tasks={"task-x": 30}), FakeRouting())
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("deadline_passed", "task-x")
    assert issue.text == "task task-x: strict deadline already passed with work left"
    assert outcome.unplanned_minutes == {"task-x": 30}
    assert outcome.hard_deadline_misses == ["task-x"] and outcome.deadline_misses == ["task-x"]


def test_no_answer_issue_when_the_solver_gives_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """No solution in the time limit is inconclusive: no plan (``result`` None), the status
    ``no_solution``, the issue without subject."""
    monkeypatch.setattr(cp_model.CpSolver, "solve", lambda self, *a, **k: cp_model.UNKNOWN)
    outcome = compute(
        data(commitments=[lecture(8, 10, 12)], demands=[StudyDemand("a", "a", 60, at(8, 23, 59))]),
        FakeRouting(),
    )
    assert outcome.status is OutcomeStatus.NO_SOLUTION and outcome.result is None
    (issue,) = outcome.issues
    assert (issue.code, issue.subject) == ("no_answer", "")
    assert issue.text.startswith("no answer within the solver time limit (UNKNOWN): inconclusive")
    assert outcome.travel == []


# --- targets of step 6 ----


def _brittle_problem() -> PlanningInput:
    """A training before a class, reached late with the tolerance: the only train after the
    training leaves at 9:28. The slot exists (8:00-9:00)."""
    request = ActivityRequest(
        "t", "Footing", timedelta(minutes=60), at(8, 7), at(8, 9, 20), place=CLUB, training=True
    )
    return data(commitments=[lecture(8, 10, 12)], activities=[request], class_tolerance=TOLERANCE)


def test_a_calculation_without_correction_takes_at_most_two_resolutions(
    solves: list[int],
) -> None:
    compute(
        data(
            commitments=[lecture(8, 10, 12)], demands=[StudyDemand("a", "a", 120, at(10, 23, 59))]
        ),
        FakeRouting(),
    )
    assert 1 <= len(solves) <= 2


@pytest.mark.step6(
    reason="étape 6 : au plus 2 résolutions CP-SAT par calcul (aujourd'hui 1 + MAX_CORRECTIONS)",
)
def test_a_calculation_needing_real_journeys_takes_at_most_two_resolutions(
    solves: list[int],
) -> None:
    compute(_brittle_problem(), Timetable([at(8, 7, 5), at(8, 9, 28)]))
    assert len(solves) <= 2


@pytest.mark.step6(
    reason="étape 6 : 0 non placé quand un placement existe (corrections bornées aujourd'hui, "
    "MAX_CORRECTIONS) ; le créneau 8:00-9:00 existe",
)
def test_a_session_with_a_feasible_slot_and_real_journeys_is_placed() -> None:
    outcome = compute(_brittle_problem(), Timetable([at(8, 7, 5), at(8, 9, 28)]))
    assert outcome.unplaced_activities == []
    assert [i.code for i in outcome.issues] == []
