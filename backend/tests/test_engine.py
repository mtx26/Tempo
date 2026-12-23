"""End-to-end planning pipeline with a fake MOTIS (journey durations per pair of places).

Each test names the validated decision it checks (ARCHITECTURE.md §7-8), on the planner
(``planner.plan``, journeys in the model)."""

import itertools
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from tempo.const import MIN_SESSION_MINUTES, PREFERRED_WEIGHT, SESSION_MINUTES
from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
    PlanningOutcome,
    leaving,
)
from tempo.planning.planner import Tables, _Legs, plan
from tempo.scheduler.model import Session, SoftCondition
from tempo.timeutil import Interval, utc
from tempo.transport.location import Alternation, DeclaredStay, LocatedEvent, rotation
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


# Monday 7 December 2026; residences change every Friday (11, 18...) after the last class, at
# 12:00 without one (``switches`` empty here).
ALTERNATION = Alternation(rotation((HOME, DAD), date(2026, 12, 4), 7), TZ, switches={})


def stated_for_each(alternation: Alternation, clock: time) -> Alternation:
    """``alternation`` with ``clock`` stated for each of its change days from October 2026 to
    February 2027 (``set_residence_switch``); the moments already known stay."""
    days = (date(2026, 10, 1) + timedelta(days=i) for i in range(151))
    stated = {
        day: datetime.combine(day, clock, tzinfo=alternation.timezone)
        for day in days
        if alternation.is_change(day)
    }
    return replace(alternation, switches=stated | alternation.switches)


def prefers(start: datetime, minutes: int) -> tuple[SoftCondition, ...]:
    """The wanted soft condition of an activity starting at ``start`` (a time given for it)."""
    span = Interval(start, start + timedelta(minutes=minutes))
    return (SoftCondition(PREFERRED_WEIGHT, True, (span,)),)


def lecture(day: int, start: int, end: int, title: str = "Analyse", **kw: Any) -> Commitment:
    """A class known not to be an exam: lateness tolerated (``late_allowed``)."""
    return Commitment(
        f"class-{day}-{start}",
        title,
        at(day, start),
        at(day, end),
        CommitmentKind.CLASS,
        CAMPUS,
        **{"late_allowed": True, **kw},
    )


def study(
    activity_id: str,
    title: str,
    minutes: int,
    target: datetime | None = None,
    **kw: Any,
) -> ActivityRequest:
    """Study work: split in sessions of 30 to 90 minutes, until ``target`` (its deadline), in
    the study windows of ``data`` unless ``allowed`` is given."""
    start = kw.pop("not_before", None) or at(7, 0)
    return ActivityRequest(
        activity_id,
        title,
        timedelta(minutes=minutes),
        start,
        target,
        sessions=(30, 90),
        work=True,
        **{"allowed": STUDY_WINDOWS, **kw},
    )


STUDY_WINDOWS = (Interval(at(7, 0), at(10, 23, 59)),)
"""Marks a study request whose allowed time is the study windows of ``data``."""


def data(**overrides: Any) -> PlanningInput:
    """The input of a week: the study (``demands``) in ``availability`` (8:00-20:00 by
    default), the other activities, the sessions kept (``fixed_blocks``). The solver has the
    product's own budget (``PlanningInput.solver_seconds``), here and in ``test_planner`` and
    ``test_planner_characterization``, which use this helper: it counts real time from the
    start of ``plan``, the building of the model included, so a short one can run out on a
    loaded machine with no plan found (NO_SOLUTION, issue #40). A wide one costs nothing as
    long as the solver proves its optimum, which every test here does in under a second."""
    availability = tuple(
        overrides.pop("availability", [Interval(at(d, 8), at(d, 20)) for d in range(7, 11)])
    )
    studies = [
        replace(r, allowed=availability) if r.allowed is STUDY_WINDOWS else r
        for r in overrides.pop("demands", [])
    ]
    values: dict[str, Any] = {
        "now": at(7, 6),
        "horizon_end": at(10, 23, 59),
        "timezone": TZ,
        "alternation": ALTERNATION,
        "commitments": [],
        "class_tolerance": timedelta(0),
        "kept": overrides.pop("fixed_blocks", []),
    }
    values["activities"] = [*overrides.pop("activities", []), *studies]
    values.update(overrides)
    return PlanningInput(**values)


def placed(outcome: PlanningOutcome) -> list[Session]:
    """The sessions placed at enumerated starts (the activities of one block)."""
    result = outcome.result
    return [] if result is None else [s for s in result.sessions if s.ref and not s.held]


def blocks(outcome: PlanningOutcome) -> list[Session]:
    """The sessions of the families (study) and those kept."""
    result = outcome.result
    return [] if result is None else [s for s in result.sessions if s.ref is None or s.held]


def trips(outcome: PlanningOutcome, day: int) -> list[tuple[str, str]]:
    return [
        (b.origin.id, b.destination.id)
        for b in sorted(outcome.travel, key=lambda b: utc(b.start))
        if b.start.astimezone(TZ).day == day
    ]


def check(outcome: PlanningOutcome) -> None:
    assert outcome.status not in (OutcomeStatus.INVALID, OutcomeStatus.NO_SOLUTION), (
        outcome.status,
        outcome.issues,
        outcome.violations,
    )


def test_between_two_places_the_user_goes_back_when_they_can_stay_an_hour_and_a_half() -> None:
    """Rule of the user (07/12, ``const.HOME_STAY``, replacing C19 « never back home only
    because there is time »): once a place is over, the user goes back to where they must be
    (the base) when they can stay there at least an hour and a half, from their arrival to the
    departure towards the next place, margins included; directly otherwise. Two classes on
    campus, 30 minutes from the residence with 10 minutes of margin: back at 10:30; the next
    one at 12:40 means leaving at 12:00 (1 h 30: back home in between, anchored to the class
    left), at 12:39 leaving at 11:59 (directly: already there)."""
    for start, home in ((at(8, 12, 40), True), (at(8, 12, 39), False)):
        second = Commitment(
            "c2", "Algèbre", start, at(8, 13), CommitmentKind.CLASS, CAMPUS, late_allowed=True
        )
        outcome = plan(data(commitments=[lecture(8, 8, 10), second]), FakeRouting())
        check(outcome)
        middle = [("campus", "home"), ("home", "campus")] if home else []
        assert trips(outcome, 8) == [("home", "campus"), *middle, ("campus", "home")]
        assert ("home:class-8-8" in [b.anchor for b in outcome.travel]) is home
        assert outcome.status is OutcomeStatus.COMPLETE


def test_the_way_back_between_two_places_counts_both_journeys() -> None:
    """A class on campus until 10:00, a meeting at the club at 13:00 (30 minutes from the
    residence): back at 10:30, leaving at 12:20, 1 h 50 at home: back home. The residence an
    hour from the campus: back at 11:00, 1 h 20 at home: directly to the club."""
    meeting = replace(MEETING, start=at(8, 13), end=at(8, 14))
    cases = (
        (30, [("home", "campus"), ("campus", "home"), ("home", "club"), ("club", "home")]),
        (60, [("home", "campus"), ("campus", "club"), ("club", "home")]),
    )
    for minutes, expected in cases:
        routing = FakeRouting({frozenset({"home", "campus"}): minutes})
        outcome = plan(data(commitments=[lecture(8, 8, 10), meeting]), routing)
        check(outcome)
        assert trips(outcome, 8) == expected
        assert outcome.status is OutcomeStatus.COMPLETE


def _exactly(activity_id: str, place: Place, start: datetime) -> ActivityRequest:
    """An activity of an hour that can only start at ``start``."""
    end = start + timedelta(hours=1)
    return ActivityRequest(
        activity_id,
        activity_id.title(),
        timedelta(hours=1),
        start,
        end,
        place=place,
        allowed=(Interval(start, end),),
    )


def test_the_activities_the_model_places_follow_the_rule_of_the_way_back() -> None:
    """The model applies the same rule. After a class until 10:00, a training at the club at
    13:00: back home in between. Two activities, at the club until 11:00 (back home at 11:30)
    and at the friend's at 13:30, 20 minutes from the residence (leaving at 13:00): back home;
    21 minutes (leaving at 12:59): directly from the club."""
    outcome = plan(
        data(commitments=[lecture(8, 8, 10)], activities=[_exactly("run", CLUB, at(8, 13))]),
        FakeRouting(),
    )
    check(outcome)
    assert [a.demand for a in placed(outcome)] == ["run"]
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "club"),
        ("club", "home"),
    ]
    pair = [_exactly("run", CLUB, at(8, 10)), _exactly("visit", FRIEND, at(8, 13, 30))]
    for minutes, home in ((20, True), (21, False)):
        routing = FakeRouting({frozenset({"home", "friend"}): minutes})
        outcome = plan(data(activities=pair), routing)
        check(outcome)
        assert sorted(a.demand for a in placed(outcome)) == ["run", "visit"]
        middle = [("club", "home"), ("home", "friend")] if home else [("club", "friend")]
        assert trips(outcome, 8) == [("home", "club"), *middle, ("friend", "home")]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_the_user_goes_back_to_the_base_every_evening() -> None:
    """B1 (06/12), decision of the user: back to the base every evening (sleeping elsewhere is
    a planned location). The last class at the campus on Tuesday, the first one there on
    Wednesday: back to the residence on Tuesday evening, then there again, never « already
    there »."""
    outcome = plan(data(commitments=[lecture(8, 14, 16), lecture(9, 8, 10)]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "home")]
    assert trips(outcome, 9) == [("home", "campus"), ("campus", "home")]
    evening = next(b for b in outcome.travel if b.anchor == "home:2026-12-08")
    assert (evening.origin, evening.destination, evening.start) == (CAMPUS, HOME, at(8, 16))
    assert outcome.status is OutcomeStatus.COMPLETE


def test_a_night_out_ending_at_midnight_goes_back_to_the_base() -> None:
    """B1 (06/12): an outing ending at 00:00 belongs to that evening: back to the residence
    after it, the morning class reached from there (never directly from the outing)."""
    party = Commitment(
        "party", "Soirée", at(8, 20), at(9, 0), CommitmentKind.OTHER, FRIEND, late_allowed=True
    )
    outcome = plan(data(commitments=[party, lecture(9, 8, 10)]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "friend")]
    assert trips(outcome, 9) == [("friend", "home"), ("home", "campus"), ("campus", "home")]
    assert next(b for b in outcome.travel if b.anchor == "home:2026-12-08").origin == FRIEND


def test_a_planned_location_for_the_night_is_joined_from_the_base_when_there_is_time() -> None:
    """Sleeping elsewhere is a planned location beginning later that day, the next place: the
    same rule. From 22:00: back home at 16:30, leaving at 21:30, home first (``home:`` of the
    class left), the friend's joined from there (``stay-in:``). From 17:00 (leaving at 16:30):
    directly from the campus. On Wednesday, its end at 7:00 (back home at 7:30) is left
    directly for the class of 8:00 (leaving home at 7:20)."""
    for start, home in ((at(8, 22), True), (at(8, 17), False)):
        stay = DeclaredStay(FRIEND, start, at(9, 7), ref="night")
        outcome = plan(
            data(commitments=[lecture(8, 14, 16), lecture(9, 8, 10)], stays=[stay]),
            FakeRouting(),
        )
        check(outcome)
        middle = [("campus", "home"), ("home", "friend")] if home else [("campus", "friend")]
        assert trips(outcome, 8) == [("home", "campus"), *middle]
        anchors = [b.anchor for b in outcome.travel]
        assert "stay-in:night" in anchors
        assert ("home:class-8-14" in anchors) is home
        assert trips(outcome, 9) == [("friend", "campus"), ("campus", "home")]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_after_a_planned_location_the_same_rule_applies() -> None:
    """A planned location at the friend's until 12:00 (its return home arrives at 12:30), a
    class on campus at 16:00 (leaving home at 15:20): back home first (``stay-out:``); at 13:00
    (leaving home at 12:20): directly from the friend's after its end."""
    stay = DeclaredStay(FRIEND, at(8, 8), at(8, 12), ref="s")
    for hour, home in ((16, True), (13, False)):
        outcome = plan(data(commitments=[lecture(8, hour, hour + 2)], stays=[stay]), FakeRouting())
        check(outcome)
        middle = [("friend", "home"), ("home", "campus")] if home else [("friend", "campus")]
        assert trips(outcome, 8) == [("home", "friend"), *middle, ("campus", "home")]
        assert ("stay-out:s" in [b.anchor for b in outcome.travel]) is home
        assert outcome.status is OutcomeStatus.COMPLETE


def test_a_change_with_no_journey_takes_the_user_back_to_the_base_only() -> None:
    """At the friend's from 9:00 to 12:00, « je rentre avec ma mère » (no way back), then at
    the club from 12:10: the user is taken home at 12:00 (``_taken``), never further; the
    journey to the club (30 minutes) leaves home once they are there and arrives late:
    reported, the plan partial (decision of the counter review of 07/12, M4; before, both
    changes were made together with no journey to the club, the plan complete). The same from
    12:00, the club beginning as the friend's ends (review of the point 4, M-A: no journey to
    the club, the plan complete). From 12:40 it is on time."""
    for start, issues in (
        (at(8, 12), ["impossible_connection"]),
        (at(8, 12, 10), ["impossible_connection"]),
        (at(8, 12, 40), []),
    ):
        outcome = plan(
            data(
                stays=[
                    DeclaredStay(FRIEND, at(8, 9), at(8, 12), ref="f", travel_back=False),
                    DeclaredStay(CLUB, start, at(8, 18), ref="c"),
                ],
                horizon_end=at(8, 23),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert trips(outcome, 8) == [("home", "friend"), ("home", "club"), ("club", "home")]
        to_club = next(b for b in outcome.travel if b.destination == CLUB)
        assert utc(to_club.start) >= utc(at(8, 12))
        assert [i.code for i in outcome.issues] == issues
        assert (outcome.status is OutcomeStatus.COMPLETE) is (not issues)


def test_a_planned_location_left_with_no_way_back_takes_the_user_only_from_there() -> None:
    """At the friend's from 9:00 to 12:00 with no way back (« je rentre avec ma mère »), at
    the club from 12:00, a class on campus from 11:00 to 11:30 in between, 90 minutes from
    the friend's: back there after it is over, the user is not at the friend's at 12:00 and
    nobody takes them to the club; they go there from campus, arriving by 12:00
    (``_back_to``; variants 449 of the long fuzz, regression of the counter review of 07/12:
    no journey after the class, the user left on campus)."""
    outcome = plan(
        data(
            commitments=[replace(lecture(8, 11, 12), end=at(8, 11, 30))],
            stays=[
                DeclaredStay(FRIEND, at(8, 9), at(8, 12), ref="f", travel_back=False),
                DeclaredStay(CLUB, at(8, 12), at(8, 18), ref="c"),
            ],
            horizon_end=at(8, 23),
        ),
        FakeRouting({frozenset({"friend", "campus"}): 90}),
    )
    check(outcome)
    assert trips(outcome, 8) == [
        ("home", "friend"),
        ("friend", "campus"),
        ("campus", "club"),
        ("club", "home"),
    ]
    to_club = next(b for b in outcome.travel if b.destination == CLUB)
    assert (to_club.anchor, utc(to_club.end) <= utc(at(8, 12))) == ("stay-in:c", True)


def test_after_an_event_at_a_planned_location_its_end_follows_the_rule_of_the_way_back() -> None:
    """A meeting at the friend's at 12:00 during the planned location there (9:00 to 15:00),
    a class on campus later that day: at 17:00 the user leaves from the friend's at its end
    (no hour and a half at home); at 20:00 they go home at 15:00 first. Before, directly from
    the friend's in both cases (limit noted with G5, review of 07/12)."""
    meeting = replace(lecture(8, 12, 13), ref="m", place=FRIEND)
    for hour, between in (
        (17, [("friend", "campus")]),
        (20, [("friend", "home"), ("home", "campus")]),
    ):
        outcome = plan(
            data(
                commitments=[meeting, lecture(8, hour, hour + 1)],
                stays=[DeclaredStay(FRIEND, at(8, 9), at(8, 15), ref="s")],
                horizon_end=at(8, 23),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert trips(outcome, 8) == [("home", "friend"), *between, ("campus", "home")]


def test_a_planned_location_beginning_before_the_user_is_home_is_reached_directly() -> None:
    """Fuzz variants 10238 (review of 07/12): at the club until 16:15 while at a meeting at the
    friend's until 21:00, the residence changing at 20:45, then at the club again from 21:05
    and a meeting there at 22:30. Home (21:10) comes after the club begins: from the friend's
    straight to the club, never home first (the club then never reached: refused). That
    journey (30 minutes) arrives after the club begins: reported, the plan partial (counter
    review of 07/12, M1: before, an arrival at 21:30 said complete)."""
    meeting = replace(MEETING, start=at(11, 16), end=at(11, 21), place=FRIEND)
    late = replace(MEETING, ref="late", start=at(11, 22, 30), end=at(11, 23, 30))
    outcome = plan(
        data(
            commitments=[meeting, late],
            stays=[
                DeclaredStay(CLUB, at(11, 6, 15), at(11, 16, 15), ref="s1"),
                DeclaredStay(CLUB, at(11, 21, 5), at(12, 7, 5), ref="s2", travel_back=False),
            ],
            alternation=replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 20, 45)}),
            now=at(10, 21),
            horizon_end=at(12, 23),
        ),
        FakeRouting({frozenset({"friend", "home"}): 10}),
    )
    check(outcome)
    assert trips(outcome, 11) == [("home", "club"), ("club", "friend"), ("friend", "club")]
    assert outcome.status is OutcomeStatus.PARTIAL
    assert [i.code for i in outcome.issues] == ["no_return"]


def test_a_planned_location_beginning_after_the_evening_is_reached_by_its_start() -> None:
    """Counter review of 07/12, M2: at the club until 23:30, then at the friend's (an hour
    away) from 00:10: no hour and a half at home before leaving for the friend's, so straight
    there (``stay-in:``), arriving at 00:30, after it begins: reported, the plan partial
    (before, said complete). From 00:50 it is reached on time."""
    club = Commitment(
        "c", "Club", at(8, 22), at(8, 23, 30), CommitmentKind.OTHER, CLUB, late_allowed=False
    )
    for minute, issues in ((10, ["no_return"]), (50, [])):
        stay = DeclaredStay(FRIEND, at(9, 0, minute), at(9, 10), ref="s")
        routing = FakeRouting({frozenset({"club", "friend"}): 60})
        outcome = plan(data(commitments=[club], stays=[stay]), routing)
        check(outcome)
        assert trips(outcome, 8) == [("home", "club"), ("club", "friend")]
        assert "stay-in:s" in [b.anchor for b in outcome.travel]
        assert [i.code for i in outcome.issues] == issues
        assert (outcome.status is OutcomeStatus.COMPLETE) is (not issues)


def test_the_departure_from_a_departure_place_is_its_journey() -> None:
    """Counter review of 07/12, M3: at the club until 9:00, then an appointment on campus at
    11:45 leaving from the friend's, 2 h 30 away: the user leaves the friend's at 9:05, so no
    hour and a half at home (back at 9:30) before: no way home, the user goes to the friend's
    by their own means (no journey there) and the plan is complete. Before, the departure
    counted was the start of the appointment: home first, then an impossible connection."""
    meeting = Commitment(
        "a", "A", at(8, 8), at(8, 9), CommitmentKind.OTHER, CLUB, late_allowed=False
    )
    appointment = Commitment(
        "b",
        "B",
        at(8, 11, 45),
        at(8, 12, 15),
        CommitmentKind.OTHER,
        CAMPUS,
        late_allowed=False,
        depart_from=FRIEND,
    )
    routing = FakeRouting({frozenset({"friend", "campus"}): 150})
    outcome = plan(data(commitments=[meeting, appointment]), routing)
    check(outcome)
    assert trips(outcome, 8) == [("home", "club"), ("friend", "campus"), ("campus", "home")]
    assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues


def test_an_activity_is_placed_so_that_the_planned_location_after_it_is_reached() -> None:
    """Counter review of 07/12, M2 in the model: an hour at the club between 21:00 and 23:30,
    wanted from 22:30, then at the friend's (an hour away) from 00:10. Ending at 23:30 the user
    would arrive there at 00:30, late: the model reaches it by its start as the chain does
    (``engine.joins``) and places the activity at 22:00 at the latest (before, at 22:30, the
    late arrival said complete)."""
    request = ActivityRequest(
        "a",
        "Club",
        timedelta(hours=1),
        at(8, 21),
        at(8, 23, 30),
        place=CLUB,
        allowed=(Interval(at(8, 21), at(8, 23, 30)),),
        conditions=prefers(at(8, 22, 30), 60),
    )
    stay = DeclaredStay(FRIEND, at(9, 0, 10), at(9, 10), ref="s")
    routing = FakeRouting({frozenset({"club", "friend"}): 60})
    outcome = plan(data(activities=[request], stays=[stay]), routing)
    check(outcome)
    (activity,) = placed(outcome)
    assert utc(activity.end) <= utc(at(8, 23, 10))
    back = next(b for b in outcome.travel if b.destination == FRIEND)
    assert utc(back.end) <= utc(stay.start)
    assert outcome.status is OutcomeStatus.COMPLETE


def test_the_change_day_before_now_keeps_its_own_anchor() -> None:
    """Long fuzz of the counter review of 07/12 (variants 40223, also before the point 4): a
    residence changing every day, Thursday's at 23:45 (then at an unknown time, its change
    made at the end of the day until issue #8), Friday's at 17:30; now Friday 00:30, during a
    night out at the club until 01:30. The way back after it joins Thursday's change
    (``switch:2026-12-10``), never Friday's anchor, which the way back after the meeting across
    17:30 takes: one anchor each (before, both ``switch:2026-12-11``, the change day before now
    being missing from ``_switches``)."""
    alternation = Alternation(
        rotation((HOME, DAD), date(2026, 12, 4), 1),
        TZ,
        switches={date(2026, 12, 10): at(10, 23, 45), date(2026, 12, 11): at(11, 17, 30)},
    )
    night = Commitment(
        "night",
        "Sortie",
        at(10, 23, 30),
        at(11, 1, 30),
        CommitmentKind.OTHER,
        CLUB,
        late_allowed=False,
    )
    meeting = Commitment(
        "meeting",
        "Réunion",
        at(11, 16, 45),
        at(11, 18, 45),
        CommitmentKind.OTHER,
        FRIEND,
        late_allowed=False,
    )
    outcome = plan(
        data(
            now=at(11, 0, 30),
            alternation=alternation,
            commitments=[night, meeting],
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    anchors = [b.anchor for b in sorted(outcome.travel, key=lambda b: utc(b.start))]
    assert anchors == ["switch:2026-12-10", "to:meeting", "switch:2026-12-11"]


def test_a_planned_location_left_by_other_means_has_no_journey_back() -> None:
    """« Je rentre avec ma mère » (``travel_back`` false, decision of 07/12): no journey back
    from the planned location (``stay-out:``); the user is at the base from its end, where
    the next journey leaves from. At the friend's until 16:00, a class at 18:00: by default,
    from the friend's (no hour and a half at home), also after a meeting there; with nothing
    after it, its return."""
    meeting = replace(lecture(8, 14, 15), ref="meeting", place=FRIEND)
    for back in (True, False):
        stay = DeclaredStay(FRIEND, at(8, 10, 15), at(8, 16), ref="s", travel_back=back)
        origin = "friend" if back else "home"
        for before in ([], [meeting]):
            commitments = [*before, lecture(8, 18, 19)]
            outcome = plan(data(commitments=commitments, stays=[stay]), FakeRouting())
            check(outcome)
            assert trips(outcome, 8) == [
                ("home", "friend"),
                (origin, "campus"),
                ("campus", "home"),
            ]
            assert outcome.status is OutcomeStatus.COMPLETE and outcome.questions == []
        outcome = plan(data(stays=[stay]), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == [("home", "friend"), *([("friend", "home")] if back else [])]
        assert ("stay-out:s" in [b.anchor for b in outcome.travel]) is back


def test_a_planned_location_one_is_taken_to_has_no_journey_there() -> None:
    """« On m'y conduit » (``travel_to`` false, decision of 07/12): no journey to the planned
    location, the user there from its start wherever they were, as if teleported; its return
    stays. At the friend's from 18:00 to 22:00 after a class on campus until 16:00 (home at
    16:30): by default directly from the campus (its journey leaves at 17:30, no hour and a
    half at home); taken there at 18:00, home first (review of 07/12, M1 B: the next departure
    is the start of the planned location), no journey to the friend's. The same through the
    chain (a class), through the model (an activity on campus, then one at the club from the
    friend's) and with nothing before it."""
    run, pool = _exactly("run", CAMPUS, at(8, 15)), _exactly("pool", CLUB, at(8, 19))
    for to in (True, False):
        stay = DeclaredStay(FRIEND, at(8, 18), at(8, 22), ref="s", travel_to=to)
        between = [("campus", "friend")] if to else [("campus", "home")]
        outcome = plan(data(commitments=[lecture(8, 14, 16)], stays=[stay]), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == [("home", "campus"), *between, ("friend", "home")]
        assert outcome.status is OutcomeStatus.COMPLETE and outcome.questions == []
        outcome = plan(data(activities=[run, pool], stays=[stay]), FakeRouting())
        check(outcome)
        assert sorted(a.demand for a in placed(outcome)) == ["pool", "run"]
        assert trips(outcome, 8) == [
            ("home", "campus"),
            *between,
            ("friend", "club"),
            ("club", "friend"),
            ("friend", "home"),
        ]
        outcome = plan(data(stays=[stay]), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == [*([("home", "friend")] if to else []), ("friend", "home")]
        assert ("stay-in:s" in [b.anchor for b in outcome.travel]) is to


def test_a_change_with_no_journey_follows_where_the_user_is() -> None:
    """Long fuzz of 07/12 (variants 172 to 636): « je rentre avec ma mère » only takes the user
    back from the planned location they are at; taken to a planned location during a class
    that ends before it, nothing moves; the base changing with no journey during a meeting
    there, the user is at the base once it ends; a change with no journey is made at its
    moment, never later (counter review of 07/12, M4), and only takes the user back to the
    base, a planned location beginning then reached from there (review of the point 4, M-A)."""
    meeting = replace(lecture(8, 15, 17), ref="meeting", place=FRIEND)
    friend_then_club = [
        DeclaredStay(FRIEND, at(8, 9), at(8, 12), ref="f", travel_back=False),
        DeclaredStay(CLUB, at(8, 12), at(8, 20), ref="c"),
    ]
    cases = [
        # At the campus when the friend's ends: a journey to the club that begins then.
        (
            [lecture(8, 10, 13), lecture(8, 18, 19)],
            friend_then_club,
            [
                ("home", "friend"),
                ("friend", "campus"),
                ("campus", "club"),
                ("club", "campus"),
                ("campus", "club"),
                ("club", "home"),
            ],
            [],
        ),
        # The class until 11:00: back at the friend's, a planned location in force never
        # passed, taken home at 12:00 with no journey; the club is reached from home, late
        # (review of the point 4, M-A: before, no journey to the club, the plan complete).
        (
            [lecture(8, 10, 11), lecture(8, 18, 19)],
            friend_then_club,
            [
                ("home", "friend"),
                ("friend", "campus"),
                ("campus", "friend"),
                ("home", "club"),
                ("club", "campus"),
                ("campus", "club"),
                ("club", "home"),
            ],
            ["impossible_connection"],
        ),
        # A meeting at the friend's until 12:00 (or 13:00), taken home as the friend's ends:
        # the same, the club reached from home once the meeting is over (before, the change
        # was one of the chain's stops, with no journey: the plan complete).
        *(
            (
                [replace(lecture(8, 10, end), ref="meeting", place=FRIEND)],
                friend_then_club,
                [("home", "friend"), ("home", "club"), ("club", "home")],
                ["impossible_connection"],
            )
            for end in (12, 13)
        ),
        # Taken to the friend's from 15:00 to 16:00 during a class until 17:00: back home after
        # (the user never there: reported, ``stay_unreachable``).
        (
            [lecture(8, 14, 17)],
            [DeclaredStay(FRIEND, at(8, 15), at(8, 16), ref="f", travel_to=False)],
            [("home", "campus"), ("campus", "home")],
            ["stay_unreachable"],
        ),
        # At the friend's until 16:00 with no journey back, a meeting there until 17:00: the
        # class at 19:00 is reached from home.
        (
            [meeting, lecture(8, 19, 20)],
            [DeclaredStay(FRIEND, at(8, 13), at(8, 16), ref="f", travel_back=False)],
            [("home", "friend"), ("home", "campus"), ("campus", "home")],
            [],
        ),
        # Taken to the campus at 17:30 for 10 minutes, at the club from 17:40, a meeting at
        # the friend's at 18:00: the user is on campus at 17:30 whatever (never made later,
        # M4), the meeting reached from there too late (reported), the club joined after it;
        # the friend's until 17:10 ends when the user is taken away (``_made_later``).
        (
            [replace(lecture(8, 18, 19), ref="meeting", place=FRIEND)],
            [
                DeclaredStay(FRIEND, at(8, 17), at(8, 17, 10), ref="f"),
                DeclaredStay(CAMPUS, at(8, 17, 30), at(8, 17, 40), ref="c", travel_to=False),
                DeclaredStay(CLUB, at(8, 17, 40), at(8, 19, 40), ref="k"),
            ],
            [("home", "friend"), ("campus", "friend"), ("friend", "club"), ("club", "home")],
            ["impossible_connection"],
        ),
    ]
    for commitments, stays, expected, issues in cases:
        outcome = plan(data(commitments=commitments, stays=stays), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == expected
        assert [i.code for i in outcome.issues] == issues
        assert (outcome.status is OutcomeStatus.COMPLETE) is (not issues)


def test_taken_back_from_a_planned_location_ending_with_an_event_there() -> None:
    """Long fuzz of the counter review of 07/12 (variants 41351, from the point 4): a class on
    campus from 16:00 to 18:00, at the campus from 17:00 to 18:00 « je rentre avec ma mère »
    (taken or not there). The base is the same at the start and at the end of the class, yet
    its last change, at its end, takes the user home with no journey: no way back (before, a
    way back from the campus while the user was home: plan refused)."""
    for to in (True, False):
        stay = DeclaredStay(CAMPUS, at(8, 17), at(8, 18), ref="s", travel_to=to, travel_back=False)
        outcome = plan(data(commitments=[lecture(8, 16, 18)], stays=[stay]), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == [("home", "campus")]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_a_journey_arriving_after_a_change_with_no_journey_is_made_with_it() -> None:
    """Long fuzz of 07/12 (variants 737 and 838): at the father's until 16:30, 90 minutes from
    home, taken to the club at 16:40; the way home would arrive at 18:00, after the user is
    taken away. The change of 16:30 is made with the one of 16:40 (``_made_later``), as before
    a change with a journey: the user stays at the father's until taken to the club, then goes
    home from there."""
    stays = [
        DeclaredStay(DAD, at(8, 15, 30), at(8, 16, 30), ref="d"),
        DeclaredStay(CLUB, at(8, 16, 40), at(8, 17, 10), ref="c", travel_to=False),
    ]
    routing = FakeRouting({frozenset({"home", "dad"}): 90})
    outcome = plan(data(stays=stays), routing)
    check(outcome)
    assert trips(outcome, 8) == [("home", "dad"), ("club", "home")]


EVENING_CLUB = Commitment(
    "ev", "Soirée", at(8, 19), at(8, 20), CommitmentKind.OTHER, CLUB, late_allowed=True
)


def test_the_way_back_counts_the_departure_to_a_place_reached_by_other_means() -> None:
    """Review of 07/12 (M1, A, B, D): the next departure is the start of a place the user goes
    to by their own means (« aller » false), is taken to (``travel_to`` false) or reaches from
    its departure place. After a class until 10:00 (back home at 10:30), that place at 19:00:
    back home first; at 11:00 (30 minutes at home): no return."""
    own = replace(EVENING_CLUB, travel_to=False)
    elsewhere = replace(EVENING_CLUB, depart_from=FRIEND)
    for hour, home in ((19, True), (11, False)):
        middle = [("campus", "home")] if home else []
        for event, before in ((own, []), (elsewhere, [("friend", "club")])):
            moved = replace(event, start=at(8, hour), end=at(8, hour + 1))
            outcome = plan(data(commitments=[lecture(8, 8, 10), moved]), FakeRouting())
            check(outcome)
            assert trips(outcome, 8) == [("home", "campus"), *middle, *before, ("club", "home")]
            assert ("home:class-8-8" in [b.anchor for b in outcome.travel]) is home
        stay = DeclaredStay(FRIEND, at(8, hour), at(8, 22), ref="s", travel_to=False)
        outcome = plan(data(commitments=[lecture(8, 8, 10)], stays=[stay]), FakeRouting())
        check(outcome)
        assert trips(outcome, 8) == [("home", "campus"), *middle, ("friend", "home")]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_the_way_back_counts_the_journey_of_a_residence_change() -> None:
    """Review of 07/12 (M1, C): the next departure may be the journey of a residence change.
    On Friday, a class until 10:00, the change to the father's at 14:00, the club at 19:00:
    back home first (3 h 30 there), the change at its time, the club from the father's. The
    change at 11:00 (30 minutes at home): directly to the father's."""
    for hour, expected in (
        (14, [("campus", "home"), ("home", "dad")]),
        (11, [("campus", "dad")]),
    ):
        alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, hour)})
        club = replace(EVENING_CLUB, start=at(11, 19), end=at(11, 20))
        outcome = plan(
            data(
                commitments=[lecture(11, 8, 10), club],
                alternation=alternation,
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert trips(outcome, 11) == [
            ("home", "campus"),
            *expected,
            ("dad", "club"),
            ("club", "dad"),
        ]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_two_planned_locations_in_a_row_follow_the_rule_of_the_way_back() -> None:
    """Review of 07/12 (M1, E): at the friend's until 12:00 (home at 12:30), at the club from
    13:00 or 14:00 (leaving home at 12:30 or 13:30): directly from the friend's, never home
    for less than an hour and a half; from 14:30 (leaving at 14:00): home first."""
    for hour, minute, home in ((13, 0, False), (14, 0, False), (14, 30, True)):
        stays = [
            DeclaredStay(FRIEND, at(8, 8), at(8, 12), ref="p1"),
            DeclaredStay(CLUB, at(8, hour, minute), at(8, 20), ref="p2"),
        ]
        outcome = plan(data(stays=stays), FakeRouting())
        check(outcome)
        middle = [("friend", "home"), ("home", "club")] if home else [("friend", "club")]
        assert trips(outcome, 8) == [("home", "friend"), *middle, ("club", "home")]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_the_model_counts_every_next_departure_in_the_rule_of_the_way_back() -> None:
    """Review of 07/12 (M1): the activities the model places follow the same rule. A session
    on campus from 8:00 to 9:00 (home at 9:30), then a visit at the friend's at 19:00 the user
    goes to by their own means: back home first. On Friday, the residence change at 14:00
    before a swim at the club at 19:00: back home, then the change; at 10:00 (30 minutes at
    home): directly to the father's."""
    run = _exactly("run", CAMPUS, at(8, 8))
    visit = replace(_exactly("visit", FRIEND, at(8, 19)), travel_to=False)
    outcome = plan(data(activities=[run, visit]), FakeRouting())
    check(outcome)
    assert sorted(a.demand for a in placed(outcome)) == ["run", "visit"]
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "home"), ("friend", "home")]
    for hour, expected in (
        (14, [("campus", "home"), ("home", "dad")]),
        (10, [("campus", "dad")]),
    ):
        alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, hour)})
        pair = [_exactly("run", CAMPUS, at(11, 8)), _exactly("swim", CLUB, at(11, 19))]
        outcome = plan(
            data(activities=pair, alternation=alternation, horizon_end=at(11, 23, 59)),
            FakeRouting(),
        )
        check(outcome)
        assert sorted(a.demand for a in placed(outcome)) == ["run", "swim"]
        assert trips(outcome, 11) == [
            ("home", "campus"),
            *expected,
            ("dad", "club"),
            ("club", "dad"),
        ]
        assert outcome.status is OutcomeStatus.COMPLETE


def test_an_activity_goes_where_its_evening_return_is_possible() -> None:
    """Decision of the user (07/12, review M2, « change l'emplacement alors »): a flexible
    activity whose evening return is impossible is placed at another time where it is
    possible; with none, it stays unplaced (partial plan). A run at the club wanted at 18:00,
    also possible at 10:00; no train after 17:20: placed at 10:00, back home at 11:30."""
    run = ActivityRequest(
        "run",
        "Course",
        timedelta(hours=1),
        at(8, 10),
        at(8, 19),
        place=CLUB,
        allowed=(Interval(at(8, 10), at(8, 11)), Interval(at(8, 18), at(8, 19))),
        conditions=prefers(at(8, 18), 60),
    )
    trains = Timetable([at(8, 9, 20), at(8, 11), at(8, 17, 20)])
    outcome = plan(data(activities=[run], horizon_end=at(8, 23, 59)), trains)
    check(outcome)
    assert [(a.demand, a.start) for a in placed(outcome)] == [("run", at(8, 10))]
    assert trips(outcome, 8) == [("home", "club"), ("club", "home")]
    late = replace(run, allowed=(Interval(at(8, 18), at(8, 19)),))
    outcome = plan(data(activities=[late], horizon_end=at(8, 23, 59)), trains)
    check(outcome)
    assert outcome.unplaced_activities == ["run"]
    assert outcome.status is OutcomeStatus.PARTIAL


def test_an_evening_return_without_transport_is_reported() -> None:
    """No train back on Tuesday evening: the return is impossible, reported (``no_return``),
    the plan partial (never complete)."""
    outcome = plan(
        data(commitments=[lecture(8, 10, 12)], horizon_end=at(8, 23, 59)), Timetable([at(8, 9)])
    )
    check(outcome)
    assert [i.code for i in outcome.issues] == ["no_return"]
    assert outcome.status is OutcomeStatus.PARTIAL


def test_louvain_to_mons_across_midnight_back_to_the_base() -> None:
    """Formerly no return between two days (rule of 29/11): the user now goes back to the
    residence after the proclamation (decision of 06/12)."""
    proclamation = Commitment(
        "proclamation",
        "Proclamation ? Louvain-la-Neuve",
        at(8, 22),
        at(9, 0),
        CommitmentKind.OTHER,
        FRIEND,
        late_allowed=True,
    )
    lesson = lecture(9, 8, 10, "Cours ? Mons")
    outcome = plan(data(commitments=[proclamation, lesson]), FakeRouting())
    check(outcome)
    assert trips(outcome, 8) == [("home", "friend")]
    assert trips(outcome, 9) == [("friend", "home"), ("home", "campus"), ("campus", "home")]


def test_a_journey_after_midnight_is_read_in_the_next_day_timetable() -> None:
    """A party ending at 23:30, the next train at 00:10: the journey back is that train, not
    an impossible connection (the timetable of the next day is read too)."""
    party = Commitment(
        "party", "Soiree", at(8, 21), at(8, 23, 30), CommitmentKind.OTHER, CAMPUS, late_allowed=True
    )
    stay = DeclaredStay(FRIEND, at(8, 18), at(9, 20), ref="weekend")
    outcome = plan(data(commitments=[party], stays=[stay]), Timetable([at(8, 19), at(9, 0, 10)]))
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
    outcome = plan(
        data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)], stays=[stay]), FakeRouting()
    )
    check(outcome)
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
        ("campus", "home"),  # the evening return
    ]


def test_leaving_a_class_early_for_a_planned_location_before_an_activity_is_not_free() -> None:
    """With a class tolerance, the way back to a planned location then to an activity leaves
    when the class ends: leaving early is not taken when nothing needs it."""
    stay = DeclaredStay(HOME, at(8, 11), at(8, 15))
    swim = ActivityRequest(
        "x",
        "Natation",
        timedelta(minutes=60),
        at(8, 15),
        at(8, 17),
        place=CLUB,
        allowed=(Interval(at(8, 15), at(8, 17)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 8, 10), lecture(8, 18, 20)],
            stays=[stay],
            activities=[swim],
            class_tolerance=timedelta(minutes=10),
        ),
        FakeRouting(),
    )
    check(outcome)
    back, evening = [b for b in outcome.travel if b.origin == CAMPUS and b.start.day == 8]
    assert (back.destination, back.start) == (HOME, at(8, 10))
    assert (evening.destination, evening.anchor) == (HOME, "home:2026-12-08")
    assert [(p.demand, p.start) for p in placed(outcome)] == [("x", at(8, 15))]


def test_study_between_classes_happens_where_the_user_is() -> None:
    """C2: study availability has no place: between two classes the user studies on campus."""
    demand = study("a", "Chimie", 180, at(8, 23, 59))
    outcome = plan(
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
    assert sum(int(b.duration.total_seconds() // 60) for b in blocks(outcome)) == 180


def test_a_training_at_the_residence_between_classes_goes_home_and_back() -> None:
    """The only slot is between the classes: the journeys home and back are planned for it (an
    explicit reason to go home), never an impossible plan."""
    request = ActivityRequest(
        "t",
        "Renforcement",
        timedelta(minutes=60),
        at(8, 11),
        at(8, 15),
        training=True,
        allowed=(Interval(at(8, 11), at(8, 15)),),
    )
    outcome = plan(
        data(commitments=[lecture(8, 8, 10), lecture(8, 16, 18)], activities=[request]),
        FakeRouting(),
    )
    check(outcome)
    (session,) = placed(outcome)
    assert at(8, 11) <= session.start and session.end <= at(8, 15)
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
        ("campus", "home"),  # the evening return
    ]


def test_a_training_at_the_residence_happens_at_the_planned_location() -> None:
    """Study follows the user; a training at the residence happens at the base in force, a
    planned location included: at the friend's, without a journey for it."""
    stay = DeclaredStay(FRIEND, at(8, 0), at(9, 0))
    request = ActivityRequest(
        "t",
        "Gainage",
        timedelta(minutes=60),
        at(8, 6),
        at(8, 22),
        training=True,
        allowed=(Interval(at(8, 6), at(8, 22)),),
    )
    outcome = plan(
        data(
            stays=[stay],
            activities=[request],
            demands=[study("a", "a", 90, at(8, 23, 59))],
            horizon_end=at(8, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert [a.demand for a in placed(outcome)] == ["t"]
    assert not any("activity:t" in b.serves for b in outcome.travel)
    assert outcome.result is not None and len(blocks(outcome)) == 1


def test_an_activity_at_the_start_of_a_planned_location_is_reached_from_before() -> None:
    """One presence at a time: the user is at the residence until the planned location begins,
    so an activity there at its very start is reached from the residence (not « déjà sur
    place »), by the journey of the activity."""
    stays = [DeclaredStay(FRIEND, at(8, 20), at(9, 12), ref="s")]
    visit = ActivityRequest(
        "run",
        "Sortie",
        timedelta(minutes=60),
        at(8, 20),
        at(8, 21),
        place=FRIEND,
        allowed=(Interval(at(8, 20), at(8, 21)),),
    )
    outcome = plan(
        data(activities=[visit], stays=stays, horizon_end=at(9, 23)),
        FakeRouting({frozenset({"friend", "home"}): 10}),
    )
    check(outcome)
    assert [(a.demand, a.start) for a in placed(outcome)] == [("run", at(8, 20))]
    assert outcome.no_journey == {}
    there = next(b for b in outcome.travel if b.anchor == "to:activity:run")
    assert (there.origin, there.destination, there.end) == (HOME, FRIEND, at(8, 20))


def test_a_commitment_at_the_start_of_a_planned_location_is_reached_from_the_residence() -> None:
    """One presence at a time (``engine._origin``): a dinner at the friend's at 20:00, when the
    planned location there begins, is reached from the residence, where the user is before."""
    stays = [DeclaredStay(FRIEND, at(8, 20), at(9, 12), ref="s")]
    dinner = Commitment(
        "dinner", "Dîner", at(8, 20), at(8, 22), CommitmentKind.OTHER, FRIEND, late_allowed=True
    )
    outcome = plan(
        data(commitments=[dinner], stays=stays, horizon_end=at(9, 23)),
        FakeRouting({frozenset({"friend", "home"}): 10}),
    )
    check(outcome)
    assert outcome.no_journey == {}
    there = next(b for b in outcome.travel if b.anchor == "to:dinner")
    assert (there.origin, there.destination, there.end) == (HOME, FRIEND, at(8, 20))


def test_a_residence_change_at_the_start_of_a_class_leaves_from_the_former_residence() -> None:
    """One presence at a time (``engine._origin``): the change to the father's is stated at
    16:00, when the Friday class begins; the class is reached from the mother's, where the
    user is just before."""
    stated = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    outcome = plan(
        data(alternation=stated, commitments=[lecture(11, 16, 18)], horizon_end=at(11, 23, 59)),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:class-11-16")
    assert (there.origin, there.destination) == (HOME, CAMPUS)


def test_an_activity_after_a_planned_location_leaves_from_there_after_its_end() -> None:
    """The user is at the planned location until its end, and the journey to an activity that
    evening leaves from there after it, instead of its return (the club 30 minutes from there,
    an hour from the residence: no time at home, ``HOME_STAY``). Before it, directly from the
    class (back at 16:30, leaving for the friend's at 17:50: 1 h 20)."""
    stays = [DeclaredStay(FRIEND, at(8, 18), at(8, 20), ref="s")]
    run = ActivityRequest(
        "run",
        "Footing",
        timedelta(minutes=60),
        at(8, 20),
        at(8, 22),
        place=CLUB,
        allowed=(Interval(at(8, 20), at(8, 22)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 14, 16)], activities=[run], stays=stays, horizon_end=at(9, 23)
        ),
        FakeRouting({frozenset({"friend", "home"}): 10, frozenset({"home", "club"}): 60}),
    )
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE
    assert [a.demand for a in placed(outcome)] == ["run"]
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "friend"),
        ("friend", "club"),
        ("club", "home"),  # the evening return
    ]
    there = next(b for b in outcome.travel if b.anchor == "to:activity:run")
    assert utc(there.start) >= utc(at(8, 20))


def test_an_activity_the_morning_after_a_planned_location_follows_its_return() -> None:
    """The planned location of the evening ends with its return to the residence; an activity
    the next morning leaves from there (C2: only a journey that same day replaces the return),
    and the user goes back home before the class (back at 7:30, leaving at 9:20)."""
    stays = [DeclaredStay(FRIEND, at(8, 19), at(8, 22), ref="s")]
    run = ActivityRequest(
        "run",
        "Piste",
        timedelta(minutes=60),
        at(9, 6),
        at(9, 8, 30),
        place=CLUB,
        allowed=(Interval(at(9, 6), at(9, 8, 30)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 14, 16), lecture(9, 10, 12)],
            activities=[run],
            stays=stays,
            horizon_end=at(9, 23),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert [(a.demand, a.start) for a in placed(outcome)] == [("run", at(9, 6))]
    assert trips(outcome, 8)[-1] == ("friend", "home")
    assert trips(outcome, 9) == [
        ("home", "club"),
        ("club", "home"),
        ("home", "campus"),
        ("campus", "home"),
    ]


def test_a_planned_location_is_left_after_its_end_only_when_the_user_is_there() -> None:
    """C2 only applies when the user is at the planned location when it ends: a class until
    its end (whatever the class tolerance: the chain is judged at its official end), or beyond
    it, returns to the residence (1 h 50 there before the dinner of 21:00) and the dinner is
    reached from there; an activity at the club before the dinner leaves no hour and a half at
    home: directly from the campus, never from the planned location."""
    dinner = Commitment(
        "d", "Dîner", at(8, 21), at(8, 22), CommitmentKind.OTHER, CLUB, late_allowed=True
    )
    swim = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=45),
        at(8, 18),
        at(8, 20),
        place=CLUB,
        allowed=(Interval(at(8, 18), at(8, 20)),),
    )
    for end, tolerance, activities in (
        (at(8, 18), 0, []),
        (at(8, 18), 10, []),
        (at(8, 17, 50), 0, [swim]),
    ):
        outcome = plan(
            data(
                commitments=[lecture(8, 16, 18), dinner],
                activities=activities,
                stays=[DeclaredStay(FRIEND, at(8, 8), end, ref="s")],
                class_tolerance=timedelta(minutes=tolerance),
                horizon_end=at(9, 23),
            ),
            FakeRouting(),
        )
        check(outcome)
        middle = [("campus", "club")] if activities else [("campus", "home"), ("home", "club")]
        assert trips(outcome, 8) == [
            ("home", "friend"),
            ("friend", "campus"),
            *middle,
            ("club", "home"),  # the evening return
        ]
        assert [a.demand for a in placed(outcome)] == [r.activity_id for r in activities]


def test_no_way_back_to_a_planned_location_that_has_ended_on_arrival() -> None:
    """The way back to the planned location after a commitment elsewhere would arrive when it
    ends or after it: the user goes back to the base in force then, the residence, directly
    from the commitment. That change of base is one of the chain's stops: no journey leaves
    the planned location after it, even when the residence is reached before its end (10
    minutes away). The class the next day leaves from the residence. An activity (16:45-17:45)
    whose way back would reach the planned location after it ends is not placed: with nothing
    inserted, the user is there at its end, a fixed node of the circuit whose return stays
    taken, so the model cannot send that activity back to the residence instead (open defect,
    step G with P1)."""
    stays = [DeclaredStay(FRIEND, at(8, 8), at(8, 18), ref="s")]
    for end, routing in (
        (at(8, 17, 30), FakeRouting()),
        (at(8, 17, 45), FakeRouting()),
        (at(8, 17, 40), FakeRouting({frozenset({"campus", "home"}): 10})),
    ):
        meeting = Commitment(
            "c", "Réunion", at(8, 16), end, CommitmentKind.OTHER, CAMPUS, late_allowed=True
        )
        outcome = plan(
            data(commitments=[meeting, lecture(9, 10, 12)], stays=stays, horizon_end=at(9, 23)),
            routing,
        )
        check(outcome)
        assert trips(outcome, 8) == [("home", "friend"), ("friend", "campus"), ("campus", "home")]
        assert trips(outcome, 9) == [("home", "campus"), ("campus", "home")]
    run = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=60),
        at(8, 16, 45),
        at(8, 17, 45),
        place=CLUB,
        allowed=(Interval(at(8, 16, 45), at(8, 17, 45)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(9, 10, 12)], activities=[run], stays=stays, horizon_end=at(9, 23)
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.unplaced_activities == ["a"]


def test_the_way_back_after_a_class_is_judged_from_its_official_end() -> None:
    """The model plans on time: leaving at the end of the class (18:00), the way back would
    reach the planned location after it ends (18:10), so it goes to the residence. The class
    tolerance (30 min) only chooses the published journey: it never makes the user leave
    early to be back there in time, and the journey home leaves at 18:00 (nothing to save)."""
    outcome = plan(
        data(
            commitments=[lecture(8, 16, 18), lecture(9, 10, 12)],
            stays=[DeclaredStay(FRIEND, at(8, 8), at(8, 18, 10), ref="s")],
            class_tolerance=timedelta(minutes=30),
            horizon_end=at(9, 23),
        ),
        FakeRouting({frozenset({"friend", "campus"}): 20}),
    )
    check(outcome)
    assert trips(outcome, 8) == [("home", "friend"), ("friend", "campus"), ("campus", "home")]
    (back,) = [b for b in outcome.travel if b.origin == CAMPUS and b.start.day == 8]
    assert back.start == at(8, 18)


def test_a_way_back_left_early_goes_where_the_model_sent_it() -> None:
    """Review of R3 (``engine._late``): a planned location at the friend's until 18:25, trains
    at 17:52 and 19:00, a tolerance of 10 min. The model leaves the class at its end (18:00):
    the 19:00 train arrives once that location has ended, so the user goes home. The
    publication takes the 17:52 with the tolerance and, judged from the class's end, still
    goes home, as the model did: never campus → friend, then friend → home at 19:00."""
    outcome = plan(
        data(
            commitments=[lecture(8, 16, 18), lecture(9, 10, 12)],
            stays=[DeclaredStay(FRIEND, at(8, 8), at(8, 18, 25), ref="s")],
            class_tolerance=timedelta(minutes=10),
            horizon_end=at(9, 23),
        ),
        Timetable([at(8, 15), at(8, 17, 52), at(8, 19), at(9, 9)]),
    )
    evening = [
        (b.origin.id, b.destination.id, b.start)
        for b in sorted(outcome.travel, key=lambda b: utc(b.start))
        if at(8, 17) <= b.start < at(9, 0)
    ]
    assert evening == [("campus", "home", at(8, 17, 52))]


def test_a_planned_location_reached_in_time_only_with_the_class_tolerance() -> None:
    """A planned location at the friend's from 18:10, 20 minutes from the class ending at
    18:00: on time the way there is impossible (the model keeps that time); with a tolerance
    of 15 or 30 minutes the published journey leaves the class at 17:50, the 6:1 rule
    leaving it as late as possible. The plan is valid (review of C2: the model used to leave
    from the end with the tolerance and the validator refused it)."""
    for tolerance in (15, 30):
        outcome = plan(
            data(
                commitments=[lecture(8, 16, 18), lecture(9, 10, 12)],
                stays=[DeclaredStay(FRIEND, at(8, 18, 10), at(9, 7), ref="s")],
                class_tolerance=timedelta(minutes=tolerance),
                horizon_end=at(9, 23),
            ),
            FakeRouting({frozenset({"friend", "campus"}): 20}),
        )
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.violations
        (back,) = [b for b in outcome.travel if b.origin == CAMPUS and b.start.day == 8]
        assert (back.destination, back.status) == (FRIEND, TravelStatus.ROUTED)
        assert (back.start, back.end) == (at(8, 17, 50), at(8, 18, 10))


def test_a_fixed_arc_feasible_only_with_the_tolerance_is_published_with_it() -> None:
    """A class ending 12:00, an appointment at the club at 12:40, 35 minutes away: on time
    (arriving 12:30) the journey is impossible. Both tolerating lateness, the published
    journey uses the tolerance, the 6:1 rule choosing between leaving early and arriving late
    (here: leaving at 12:00, 5 minutes late); only the class: leaving 5 minutes early; neither
    (an exam, an appointment not tolerating lateness): impossible connection."""
    exam = replace(lecture(8, 10, 12), kind=CommitmentKind.EXAM, late_allowed=False)
    found: dict[str, object] = {}
    for name, first, late_allowed in (
        ("both", lecture(8, 10, 12), True),
        ("class", lecture(8, 10, 12), False),
        ("neither", exam, False),
    ):
        meeting = Commitment(
            "m",
            "Rendez-vous",
            at(8, 12, 40),
            at(8, 14),
            CommitmentKind.OTHER,
            CLUB,
            late_allowed=late_allowed,
        )
        outcome = plan(
            data(commitments=[first, meeting], class_tolerance=timedelta(minutes=10)),
            FakeRouting({frozenset({"campus", "club"}): 35}),
        )
        check(outcome)
        (way,) = [b for b in outcome.travel if (b.origin, b.destination) == (CAMPUS, CLUB)]
        found[name] = (way.status, way.start, way.end, [i.code for i in outcome.issues])
    assert found == {
        "both": (TravelStatus.ROUTED, at(8, 12), at(8, 12, 45), []),
        "class": (TravelStatus.ROUTED, at(8, 11, 55), at(8, 12, 40), []),
        "neither": (TravelStatus.IMPOSSIBLE, at(8, 12), at(8, 12, 40), ["impossible_connection"]),
    }


def test_an_activity_after_the_end_of_a_planned_location_is_reached_from_the_class() -> None:
    """The class ends at 18:00, the planned location at 18:20, too soon to be back there: the
    activity of the evening is placed and reached directly from the campus, no journey leaves
    the planned location the user is not at."""
    run = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=45),
        at(8, 18, 20),
        at(8, 19, 35),
        place=CLUB,
        allowed=(Interval(at(8, 18, 20), at(8, 19, 35)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 16, 18), lecture(9, 10, 12)],
            activities=[run],
            stays=[DeclaredStay(FRIEND, at(8, 8), at(8, 18, 20), ref="s")],
            horizon_end=at(9, 23),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert [a.demand for a in placed(outcome)] == ["a"]
    assert trips(outcome, 8) == [
        ("home", "friend"),
        ("friend", "campus"),
        ("campus", "club"),
        ("club", "home"),  # the evening return
    ]


def test_an_impossible_way_back_from_a_commitment_under_way_is_reported() -> None:
    """A planned location at the friend's begins ten minutes after the meeting under way ends,
    a dinner later that day: being there by then is impossible, reported as such. That way
    back is kept: the user's place is unknown from then and the plan partial (before, it was
    dropped and the way to the dinner left the residence while the user was on campus: plan
    refused, a defect left open since R3). At the residence it would be none (counter review
    of 07/12: a planned location where the base already is changes nothing, ``_changes``)."""
    meeting = Commitment(
        "m", "Réunion", at(8, 15), at(8, 17), CommitmentKind.OTHER, CAMPUS, late_allowed=True
    )
    dinner = Commitment(
        "d", "Dîner", at(8, 20), at(8, 21), CommitmentKind.OTHER, CLUB, late_allowed=True
    )
    outcome = plan(
        data(
            now=at(8, 15, 30),
            commitments=[meeting, dinner],
            stays=[DeclaredStay(FRIEND, at(8, 17, 10), at(8, 19), ref="s")],
            horizon_end=at(9, 23),
        ),
        FakeRouting(),
    )
    assert [i.code for i in outcome.issues] == ["no_return"]
    check(outcome)
    assert outcome.status is OutcomeStatus.PARTIAL
    back = next(b for b in outcome.travel if b.returning)
    assert (back.status, back.start, back.end) == (
        TravelStatus.IMPOSSIBLE,
        at(8, 17),
        at(8, 17, 10),
    )
    assert back.anchor == "stay-in:s"


def test_a_planned_location_without_a_way_back_does_not_block_the_next_days() -> None:
    """Its return is impossible (400 minutes): the chain does not start again from its end, the
    return stays a change of base and an activity the next day leaves from the residence."""
    stays = [DeclaredStay(FRIEND, at(8, 19), at(8, 23), ref="s")]
    run = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=60),
        at(9, 14),
        at(9, 18),
        place=CLUB,
        allowed=(Interval(at(9, 14), at(9, 18)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 10, 12), lecture(10, 10, 12)],
            activities=[run],
            stays=stays,
            horizon_end=at(10, 23),
        ),
        FakeRouting({frozenset({"friend", "home"}): 400}),
    )
    check(outcome)
    assert [(a.demand, a.start) for a in placed(outcome)] == [("a", at(9, 14))]
    assert trips(outcome, 9) == [("home", "club"), ("club", "home")]


def test_temporary_stay_has_its_journeys_there_and_back() -> None:
    """Going to a planned location and coming back are mandatory journeys too."""
    stay = DeclaredStay(FRIEND, at(8, 10), at(9, 18))
    outcome = plan(data(stays=[stay]), FakeRouting())
    check(outcome)
    assert [(b.origin.id, b.destination.id) for b in outcome.travel] == [
        ("home", "friend"),
        ("friend", "home"),
    ]
    there, back = outcome.travel
    assert there.end == at(8, 10) and back.start == at(9, 18)
    stated = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 17)})
    moving = plan(data(alternation=stated, horizon_end=at(11, 23, 59)), FakeRouting())
    assert [(b.origin.id, b.destination.id) for b in moving.travel] == [("home", "dad")]


def test_exam_keeps_the_full_arrival_margin_classes_get_the_tolerance() -> None:
    """C4: lateness tolerated for a class, never for an exam (``late_allowed``); C18: official
    start shown."""
    exam = Commitment(
        "exam",
        "Examen d'analyse",
        at(8, 9),
        at(8, 12),
        CommitmentKind.EXAM,
        CAMPUS,
        late_allowed=False,
    )
    lesson = lecture(9, 9, 12)
    outcome = plan(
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
        "x",
        "Natation",
        timedelta(minutes=30),
        at(11, 10),
        at(11, 12),
        place=CLUB,
        allowed=(Interval(at(11, 10), at(11, 12)),),
    )
    route = PairTimetable(
        {
            frozenset({"home", "campus"}): [at(11, 7)],
            frozenset({"campus", "dad"}): [at(11, 12), at(11, 18)],
            frozenset({"dad", "club"}): [at(11, 10, 5), at(11, 13), at(11, 16)],
        }
    )
    outcome = plan(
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


MEETING = Commitment(
    "rdv", "RDV", at(10, 10, 15), at(10, 11, 30), CommitmentKind.OTHER, CLUB, late_allowed=False
)


def test_a_journey_from_a_new_planned_location_leaves_once_the_user_is_there() -> None:
    """The planned location at the friend's begins Thursday at 10:00, the club 30 minutes away.
    A meeting there at 10:45 is reached from the friend's, leaving no earlier than 10:00, once
    the journey of that change of base (``stay-in:``) has taken the user there. At 10:15 its
    journey would have to leave the friend's before the user is there: the change is made after
    the meeting (§7, decision 1 of the review of 3f649b6), the meeting reached from where the
    user was and the friend's right after it. Whatever came before: a class the day before
    (the user went back home that evening), a class that morning left by the user's own means,
    or nothing (the first journey of the plan)."""
    stay = DeclaredStay(FRIEND, at(10, 10), at(10, 22), ref="s")
    morning = Commitment(
        "c",
        "Cours",
        at(10, 8),
        at(10, 9),
        CommitmentKind.CLASS,
        CAMPUS,
        late_allowed=False,
        travel_back=False,
    )
    befores = (([lecture(9, 16, 18)], at(9, 6), HOME), ([morning], at(9, 6), HOME))
    for (before, now, origin), minute in itertools.product(
        (*befores, ([], at(10, 7), HOME)), (15, 45)
    ):
        meeting = replace(MEETING, start=at(10, 10, minute))
        outcome = plan(
            data(commitments=[*before, meeting], stays=[stay], now=now, horizon_end=at(10, 23)),
            FakeRouting({frozenset({"friend", "club"}): 30}),
        )
        check(outcome)
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
        there = next(b for b in outcome.travel if b.anchor == "to:rdv")
        move = next(b for b in outcome.travel if b.anchor == "stay-in:s")
        if minute == 45:  # the change from the declared base, no return invented
            assert (there.origin, move.origin, move.end) == (FRIEND, HOME, at(10, 10))
            assert utc(there.start) >= utc(at(10, 10)), there
        else:
            assert there.origin == origin, there
            assert (move.origin, move.start) == (CLUB, at(10, 11, 30)), move


def test_the_way_back_from_a_planned_location_and_the_next_journey_never_share_a_train() -> None:
    """A night at the friend's until 7:00, a class at 10:00 and one morning train (9:00, 30
    minutes): never a plan where the way back home and the journey to the class both take it
    (review of R3, probe ``stayin.py``). The journey to the class would have to leave home
    with that train, before the user is back: the change is made after the class (decision 1
    of the review of 3f649b6), the class reached from the friend's by the 9:00 train and the
    way home after it (no train left: impossible, reported)."""
    stay = DeclaredStay(FRIEND, at(8, 18, 30), at(9, 7), ref="s")
    for tolerance in (0, 10):
        outcome = plan(
            data(
                commitments=[lecture(8, 16, 18), lecture(9, 10, 12)],
                stays=[stay],
                class_tolerance=timedelta(minutes=tolerance),
                horizon_end=at(9, 23),
            ),
            Timetable([at(8, 15), at(8, 17, 52), at(8, 18, 10), at(9, 9)]),
        )
        check(outcome)
        back = next(b for b in outcome.travel if b.anchor == "stay-out:s")
        there = next(b for b in outcome.travel if b.anchor == "to:class-9-10")
        assert (there.origin, there.status, there.start) == (FRIEND, TravelStatus.ROUTED, at(9, 9))
        assert back.status is TravelStatus.IMPOSSIBLE and utc(back.start) >= utc(at(9, 12))


def test_a_journey_from_a_new_residence_leaves_once_the_user_is_there() -> None:
    """The residence changes Friday at 10:00 (the stated time: the journey to the father's
    leaves then and arrives at 10:30). A meeting at the club (30 minutes from there) at 11:15
    is reached from the father's, leaving once the user is there; never two journeys at once.
    At 10:45 or 10:59 its journey would have to leave the father's before 10:30: the change is
    made after the meeting (decision 1 of the review of 3f649b6), the meeting reached from where
    the user was. The same after a class that morning left by the user's own means, and after a
    class during which the residence changes (its way to the father's would arrive after the
    journey to the meeting has to leave)."""
    switch = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    morning = Commitment(
        "c",
        "Cours",
        at(11, 8),
        at(11, 9),
        CommitmentKind.CLASS,
        CAMPUS,
        late_allowed=False,
        travel_back=False,
    )
    # A class the day before: back home that evening (decision of 06/12).
    cases = [(switch, [lecture(10, 16, 18)], minute, HOME) for minute in (45, 59, 75)]
    cases += [
        (switch, [morning], 45, HOME),
        (
            replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 9)}),
            [lecture(11, 8, 10)],
            45,
            CAMPUS,
        ),
    ]
    for alternation, before, minute, origin in cases:
        meeting = replace(MEETING, start=at(11, 10) + timedelta(minutes=minute), end=at(11, 12))
        outcome = plan(
            data(
                alternation=alternation,
                commitments=[*before, meeting],
                now=at(10, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting({frozenset({"dad", "club"}): 30}),
        )
        check(outcome)
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
        (move,) = [b for b in outcome.travel if b.anchor == "switch:2026-12-11"]
        there = next(b for b in outcome.travel if b.anchor == "to:rdv")
        if minute == 75:
            assert move.destination == DAD and utc(move.end) == utc(at(11, 10, 30)), move
            assert there.origin == DAD and utc(there.start) >= utc(move.end), there
        else:
            assert there.origin == origin, there
            assert (move.origin, move.destination, move.start) == (CLUB, DAD, at(11, 12)), move


def test_an_activity_from_a_new_base_leaves_once_the_user_is_there() -> None:
    """The same rule inside the model: an activity at the club right after the planned location
    at the friend's begins (10:00, activity at 10:15) or right after the residence changes
    (10:00, journey to the father's until 10:30, activity at 10:45) is not placed there (its
    journey would leave the new base before the user is there); never an invalid plan."""
    stay = DeclaredStay(FRIEND, at(10, 10), at(10, 22), ref="s")
    switch = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    for start, overrides in (
        (at(10, 10, 15), {"stays": [stay], "commitments": [lecture(9, 16, 18)], "now": at(9, 6)}),
        (at(11, 10, 45), {"alternation": switch, "commitments": [lecture(10, 16, 18)]}),
    ):
        swim = ActivityRequest(
            "a",
            "Natation",
            timedelta(minutes=60),
            start,
            start + timedelta(minutes=60),
            place=CLUB,
            allowed=(Interval(start, start + timedelta(minutes=60)),),
        )
        outcome = plan(
            data(
                **{"now": at(10, 6), "horizon_end": at(11, 23, 59), **overrides}, activities=[swim]
            ),
            FakeRouting({frozenset({"friend", "club"}): 30, frozenset({"dad", "club"}): 30}),
        )
        check(outcome)
        assert outcome.unplaced_activities == ["a"]
        assert outcome.status is OutcomeStatus.PARTIAL


SWITCH = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
"""The residence changes Friday at 10:00 (stated): the journey to the father's arrives at
10:30."""


def test_a_change_of_base_in_the_same_place_is_not_waited_for() -> None:
    """A change of base that leaves the user where they are (a planned location at the
    residence, two planned locations in a row at the friend's, one at the father's that ends
    during his week) has no journey: the next one leaves on time, from there. Each case was a
    plan reported partial, the journey to the meeting waiting for the change."""
    meeting = replace(MEETING, start=at(11, 20, 15), end=at(11, 21))
    late = replace(MEETING, start=at(10, 22, 15), end=at(10, 23))
    cases = [
        ([DeclaredStay(HOME, at(10, 10), at(10, 22), ref="s")], [MEETING], HOME),
        (
            [
                DeclaredStay(FRIEND, at(10, 8), at(10, 10), ref="s1"),
                DeclaredStay(FRIEND, at(10, 10), at(10, 20), ref="s2"),
            ],
            [MEETING],
            FRIEND,
        ),
        ([DeclaredStay(HOME, at(10, 12), at(10, 22), ref="s")], [lecture(10, 8, 10), late], HOME),
        ([DeclaredStay(DAD, at(11, 12), at(11, 20), ref="s")], [meeting], DAD),
    ]
    for stays, commitments, origin in cases:
        outcome = plan(
            data(
                alternation=SWITCH,
                commitments=commitments,
                stays=stays,
                now=at(9, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        there = next(b for b in outcome.travel if b.anchor == "to:rdv")
        assert (there.origin, there.status) == (origin, TravelStatus.ROUTED), there
        assert outcome.status is OutcomeStatus.COMPLETE


def test_planned_locations_in_a_row_have_one_journey_between_them() -> None:
    """The friend's until 10:00, then the campus: one journey from one to the other, arriving
    at 10:00 (``stay-in:``), not a second one leaving the friend's at 10:00 (``stay-out:``)."""
    stays = [
        DeclaredStay(FRIEND, at(10, 8), at(10, 10), ref="s1"),
        DeclaredStay(CAMPUS, at(10, 10), at(10, 20), ref="s2"),
    ]
    outcome = plan(
        data(commitments=[lecture(9, 16, 18)], stays=stays, now=at(9, 6), horizon_end=at(10, 23)),
        FakeRouting(),
    )
    check(outcome)
    moves = [(b.origin, b.destination, b.end) for b in outcome.travel if b.origin == FRIEND]
    assert moves == [(FRIEND, CAMPUS, at(10, 10))]


def test_an_event_during_the_journey_of_a_change_of_base_is_reached_from_before() -> None:
    """A meeting at 10:15 while the journey to the father's (10:00-10:30) is under way: the
    change of base is joined right after it, as one during it (§7). The meeting is reached
    from where the user is before the change, the father's right after it; never two places at
    once. The same whatever comes before (a class the day before: from the mother's, back there
    that evening; nothing: the first journey of the plan, from the mother's), for a meeting at
    the father's (already there afterwards), and for one the user goes to by their own means."""
    meeting = replace(MEETING, start=at(11, 10, 15), end=at(11, 11, 15))
    own = replace(meeting, travel_to=False)
    cases = [
        ([lecture(10, 16, 18), meeting], at(10, 6), HOME, DAD),
        ([meeting], at(11, 7), HOME, DAD),
        ([lecture(10, 16, 18), replace(meeting, place=DAD)], at(10, 6), HOME, None),
        ([lecture(10, 16, 18), own], at(10, 6), None, DAD),
    ]
    for commitments, now, origin, then in cases:
        outcome = plan(
            data(
                alternation=SWITCH,
                commitments=commitments,
                now=now,
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
        there = [(b.origin, b.status) for b in outcome.travel if b.anchor == "to:rdv"]
        assert there == ([] if origin is None else [(origin, TravelStatus.ROUTED)])
        after = [
            (b.origin, b.destination, b.start)
            for b in outcome.travel
            if b.anchor == "switch:2026-12-11"
        ]
        expected = commitments[-1].place, then, at(11, 11, 15)
        assert after == ([] if then is None else [expected]), after


def test_a_journey_from_a_departure_place_waits_for_a_change_of_base() -> None:
    """« Départ depuis le campus » to a meeting, the residence changing at 10:00 (the father's
    at 10:30). At 11:15 the journey from the campus leaves once the journey to the father's has
    arrived (10:35); never two journeys at once. At 10:45, or at 10:15 during that journey, it
    would have to leave before: the change is made after the meeting (decision 1 of the review
    of 3f649b6), reached from the campus, the father's right after it."""
    for minute in (75, 45, 15):
        start = at(11, 10) + timedelta(minutes=minute)
        meeting = replace(MEETING, start=start, end=start + timedelta(hours=1), depart_from=CAMPUS)
        outcome = plan(
            data(
                alternation=SWITCH,
                commitments=[lecture(10, 16, 18), meeting],
                now=at(10, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
        there = next(b for b in outcome.travel if b.anchor == "to:rdv")
        assert (there.origin, there.status) == (CAMPUS, TravelStatus.ROUTED)
        moves = [(b.origin, b.destination) for b in outcome.travel if b.anchor.startswith("sw")]
        if minute == 75:
            assert utc(there.start) >= utc(at(11, 10, 30)), there
            assert moves == [(HOME, DAD)]
        else:
            assert moves == [(CLUB, DAD)]


def test_two_changes_of_base_closer_than_a_journey_are_made_together() -> None:
    """The residence changes Friday at 10:00 (the father's at 10:30) and the planned location
    at the friend's begins at 10:30; on Thursday, the campus until 13:00, then the father's from
    13:45 (its journey would leave at 13:15, before the user is back home at 13:30). The user
    goes directly from one base to the next: one journey, never two at once."""
    friend = [DeclaredStay(FRIEND, at(11, 10, 30), at(11, 20), ref="s")]
    campus = [
        DeclaredStay(CAMPUS, at(10, 11), at(10, 13), ref="c"),
        DeclaredStay(DAD, at(10, 13, 45), at(10, 14, 15), ref="d"),
    ]
    for stays, origin, skipped in (
        (friend, HOME, "switch:2026-12-11"),
        (campus, CAMPUS, "stay-out:c"),
    ):
        outcome = plan(
            data(
                alternation=SWITCH,
                commitments=[lecture(9, 16, 18)],
                stays=stays,
                now=at(9, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        target = stays[-1]
        moves = [b for b in outcome.travel if b.anchor in (f"stay-in:{target.ref}", skipped)]
        assert [(b.origin, b.destination, utc(b.end)) for b in moves] == [
            (origin, target.place, utc(target.start))
        ], moves


def test_a_journey_with_no_time_left_is_impossible_never_invalid() -> None:
    """A meeting at the club until 11:00 and a class on campus from 11:00: no time to go from
    one to the other. The journey is impossible (reported, the plan partial) and the user's place
    unknown from then; before, that empty journey escaped the validator: plan refused."""
    outcome = plan(
        data(
            commitments=[replace(MEETING, start=at(10, 10), end=at(10, 11)), lecture(10, 11, 12)],
            now=at(9, 6),
        ),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:class-10-11")
    assert there.status is TravelStatus.IMPOSSIBLE
    assert outcome.status is OutcomeStatus.PARTIAL


def test_a_departure_from_the_place_itself_has_no_journey() -> None:
    """« Départ depuis le campus » for a class on campus: no journey, the user is there by
    their own means (after a dinner at the father's the evening before, back to the residence
    after it: decision of 06/12)."""
    dinner = replace(MEETING, start=at(9, 20), end=at(9, 22), place=DAD)
    outcome = plan(
        data(commitments=[dinner, lecture(10, 10, 12, depart_from=CAMPUS)], now=at(9, 6)),
        FakeRouting(),
    )
    check(outcome)
    assert [b.anchor for b in outcome.travel] == ["to:rdv", "home:2026-12-09", "home:2026-12-10"]


def test_a_change_day_without_class_keeps_a_planned_location_at_the_next_residence() -> None:
    """Friday is a change day of the residence without class nor stated time: the residence
    changes at 12:00, nothing asked (decision of the user on issue #8, 19/12; before, asked and the
    base unknown that day). A planned location at the father's from 11:45, his residence from
    12:00: the meeting at the friend's is reached from it."""
    meeting = replace(MEETING, start=at(11, 13, 45), end=at(11, 14, 30), place=FRIEND)
    outcome = plan(
        data(
            commitments=[lecture(10, 16, 18), meeting],
            stays=[DeclaredStay(DAD, at(11, 11, 45), at(11, 15, 45), ref="s")],
            now=at(10, 9, 40),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:rdv")
    assert (there.origin, there.status) == (DAD, TravelStatus.ROUTED)
    assert outcome.questions == []


def test_an_unknown_base_overnight_is_never_passed_for_a_planned_location() -> None:
    """At the club on Thursday until 21:00, two hours from home; the base unknown from
    midnight (two planned locations at once; then a change day without time, before issue #8 of
    19/12) and the user is at the friend's from 15:00: they go home on Thursday evening (back at
    23:00), never to the friend's the day before (variants 355 of the long fuzz, regression of
    the counter review of 07/12: home passed, no hour and a half there before midnight, then the
    unknown base passed since a planned location began next, whenever it did)."""
    club = Commitment(
        "c", "Club", at(10, 20), at(10, 21), CommitmentKind.OTHER, CLUB, late_allowed=False
    )
    at_once = [DeclaredStay(p, at(11, 0), at(11, 15), ref=p.id) for p in (DAD, CAMPUS)]
    outcome = plan(
        data(
            commitments=[club],
            stays=[*at_once, DeclaredStay(FRIEND, at(11, 15), at(11, 16), ref="s")],
            now=at(10, 9, 40),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting({frozenset({"club", "home"}): 120}),
    )
    check(outcome)
    back = next(b for b in outcome.travel if b.origin == CLUB)
    assert (back.destination, back.anchor) != (FRIEND, "stay-in:s")
    assert utc(back.end) < utc(at(11, 0))


def test_a_change_day_without_class_changes_at_noon() -> None:
    """Decision of the user on issue #8 (19/12): a change day of the residence without class
    (Friday 11/12) changes at 12:00 (``const.SWITCH_WITHOUT_CLASS``), asked of no one (before:
    « à quelle heure changez-vous de résidence ? », the base unknown all that day): its
    meetings at the club that day are reached from the first before 12:00, from the second
    after."""
    morning = replace(MEETING, ref="m1", start=at(11, 9), end=at(11, 10))
    afternoon = replace(MEETING, ref="m2", start=at(11, 15), end=at(11, 16))
    outcome = plan(
        data(commitments=[morning, afternoon], now=at(10, 20), horizon_end=at(12, 23, 59)),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.questions == []
    assert outcome.status is OutcomeStatus.COMPLETE, [i.text for i in outcome.issues]
    there = [(b.anchor, b.origin.id) for b in outcome.travel if b.anchor.startswith("to:")]
    assert there == [("to:m1", "home"), ("to:m2", "dad")]


def test_the_end_of_a_planned_location_is_left_once() -> None:
    """The planned location at the club ends at 11:00; an activity on campus at 11:45, left by
    the user's own means (home afterwards), then a dinner at the friend's at 20:15: the dinner
    is reached from home. Before, the publication left the club a second time for it."""
    lunch = ActivityRequest(
        "a",
        "Cours particulier",
        timedelta(minutes=60),
        at(10, 11, 45),
        at(10, 12, 45),
        place=CAMPUS,
        allowed=(Interval(at(10, 11, 45), at(10, 12, 45)),),
        travel_back=False,
    )
    dinner = replace(MEETING, start=at(10, 20, 15), end=at(10, 22, 15), place=FRIEND)
    outcome = plan(
        data(
            commitments=[dinner],
            activities=[lunch],
            stays=[DeclaredStay(CLUB, at(10, 10, 30), at(10, 11), ref="s")],
            now=at(10, 9, 40),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert [a.demand for a in placed(outcome)] == ["a"]
    there = next(b for b in outcome.travel if b.anchor == "to:rdv")
    assert there.origin == HOME


def test_an_activity_at_the_arrival_of_a_change_of_base_keeps_its_journey() -> None:
    """The residence changes Friday at 10:00, the journey to the father's arriving at 10:30: a
    training at the residence, or an activity at the father's, from 10:30 is held there, after
    that journey. Before, the publication made the change after the activity (one beginning at
    the arrival counted as during the journey) and dropped the journey: plan refused."""
    for place in (None, DAD):
        window = Interval(at(11, 10, 30), at(11, 11, 15))
        sport = ActivityRequest(
            "t",
            "Sport",
            timedelta(minutes=45),
            window.start,
            window.end,
            place=place,
            training=place is None,
            allowed=(window,),
        )
        outcome = plan(
            data(
                alternation=SWITCH,
                commitments=[lecture(10, 16, 18)],
                activities=[sport],
                now=at(10, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert outcome.status is OutcomeStatus.COMPLETE, outcome.issues
        moves = [(b.origin, b.destination) for b in outcome.travel if b.anchor.startswith("sw")]
        assert moves == [(HOME, DAD)]


def test_the_model_holds_the_user_at_a_base_reached_before_it_is_in_force() -> None:
    """The residence changes Friday at 13:00 (the mother's until then, the father's after): an
    activity at the father's ending at 11:20 leaves the user there, already at their next
    base, until 13:00 (``engine._back_to``, ``_late``, §7), whatever the time before the next
    activity, an hour away at the friend's: it is reached from 13:00, or not placed when it
    can only begin at 13:45. Before, the model allowed the direct journey at 12:35, the chain
    published it from 13:00 (impossible) and the plan was refused as invalid, with 8 search
    workers too (fuzz ``variants`` seed 79 at 1 worker)."""
    visit = ActivityRequest(
        "b",
        "Visite",
        timedelta(minutes=20),
        at(11, 11),
        at(11, 11, 20),
        place=DAD,
        travel_to=False,
        allowed=(Interval(at(11, 11), at(11, 11, 20)),),
    )
    for end in (at(11, 18), at(11, 14, 30)):  # later starts, a single one
        friend = ActivityRequest(
            "a",
            "Ami",
            timedelta(minutes=45),
            at(11, 13, 45),
            end,
            place=FRIEND,
            travel_back=False,
            allowed=(Interval(at(11, 13, 45), end),),
            conditions=prefers(at(11, 13, 45), 45),
        )
        outcome = plan(
            data(
                alternation=replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 13)}),
                commitments=[],
                activities=[visit, friend],
                now=at(11, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(
                {
                    frozenset({DAD.id, FRIEND.id}): 60,
                    frozenset({DAD.id, HOME.id}): 45,
                    frozenset({HOME.id, FRIEND.id}): 60,
                }
            ),
        )
        check(outcome)
        there = [b for b in outcome.travel if b.anchor == "to:activity:a"]
        assert [(b.origin, b.start >= at(11, 13)) for b in there] == (
            [(DAD, True)] if end == at(11, 18) else []
        )


def test_a_commitment_inside_another_at_the_same_place_keeps_the_chain() -> None:
    """A meeting at the club from 9:00 to 14:00 and, inside it, a short one there the user goes
    to and comes back from by their own means: the user stays at the club until 14:00 and goes
    from there to the dinner at the friend's at 15:00 (no time at home in between).
    Before, the short one cut the chain and the dinner was reached from home: plan refused."""
    long = replace(MEETING, ref="long", title="Long", start=at(10, 9), end=at(10, 14))
    short = replace(
        MEETING,
        ref="short",
        title="Court",
        start=at(10, 11),
        end=at(10, 11, 30),
        travel_to=False,
        travel_back=False,
    )
    dinner = replace(
        MEETING, ref="eve", title="Dîner", start=at(10, 15), end=at(10, 16), place=FRIEND
    )
    outcome = plan(
        data(commitments=[long, short, dinner], now=at(9, 6)),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:eve")
    assert (there.origin, there.status) == (CLUB, TravelStatus.ROUTED)


def test_planned_locations_at_once_are_asked() -> None:
    """The friend's from 10:00 to 18:00 and the club from 12:00 to 14:00 the same day: where the
    user is then is unknown. Tempo asks and the plan is partial. Before, nothing depended on it
    in the chain: the plan was complete, the club silently left out."""
    stays = [
        DeclaredStay(FRIEND, at(10, 10), at(10, 18), ref="s1"),
        DeclaredStay(CLUB, at(10, 12), at(10, 14), ref="s2"),
    ]
    outcome = plan(
        data(commitments=[lecture(10, 8, 9)], stays=stays, now=at(9, 6)),
        FakeRouting(),
    )
    check(outcome)
    assert any("se chevauchent" in q for q in outcome.questions), outcome.questions
    assert outcome.status is OutcomeStatus.PARTIAL


def test_the_day_after_a_change_day_without_class_starts_at_the_new_residence() -> None:
    """Friday is a change day without class nor stated time (at 12:00, issue #8), with a
    meeting at home that morning. On Saturday, at the father's (a planned location there, in his
    week), a class on campus is reached from the father's. Before, the user's place was unknown
    only from the start of Friday and still at home on Saturday: plan refused."""
    outcome = plan(
        data(
            commitments=[
                replace(MEETING, start=at(11, 9, 30), end=at(11, 11, 30), place=HOME),
                lecture(12, 9, 11),
            ],
            stays=[DeclaredStay(DAD, at(12, 7), at(12, 20), ref="s")],
            now=at(10, 6),
            horizon_end=at(12, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:class-12-9")
    assert (there.origin, there.status) == (DAD, TravelStatus.ROUTED)
    assert outcome.questions == []


def test_a_planned_location_at_the_residence_does_not_break_the_chain() -> None:
    """A class on campus Wednesday evening, then a planned location at home (the residence) on
    Thursday morning and a meeting at the club: the base does not move; the user went back
    home on Wednesday evening (decision of 06/12) and goes from there to the club, one place at
    a time (before the 29/11 rule was replaced, the user stayed on campus overnight)."""
    outcome = plan(
        data(
            commitments=[lecture(9, 16, 18), replace(MEETING, start=at(10, 9, 30))],
            stays=[DeclaredStay(HOME, at(10, 8, 30), at(10, 12), ref="s")],
            now=at(9, 6),
        ),
        FakeRouting(),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:rdv")
    assert (there.origin, there.status) == (HOME, TravelStatus.ROUTED)
    assert outcome.status is OutcomeStatus.COMPLETE


def test_the_journey_of_a_change_of_base_leaves_once_the_user_is_free() -> None:
    """A meeting at the club until 10:30 the user comes back from by their own means, then the
    planned location at the friend's from 10:40 (30 minutes from home): its journey cannot leave
    home before the user is back. Too late: impossible, reported. Before, it left at 10:10,
    during the meeting: plan refused."""
    meeting = replace(MEETING, start=at(10, 9), end=at(10, 10, 30), travel_back=False)
    outcome = plan(
        data(
            commitments=[meeting],
            stays=[DeclaredStay(FRIEND, at(10, 10, 40), at(10, 18), ref="s")],
            now=at(9, 6),
        ),
        FakeRouting(),
    )
    check(outcome)
    move = next(b for b in outcome.travel if b.anchor == "stay-in:s")
    assert move.status is TravelStatus.IMPOSSIBLE
    assert outcome.status is OutcomeStatus.PARTIAL


def test_a_planned_location_that_cannot_be_reached_is_reported() -> None:
    """A planned location that cannot be reached is reported, never left out silently: at the
    friend's from 10:00 to 10:10 then at the club from 10:20 (an hour away), or at the friend's
    from 10:00 to 11:00 during a class on campus until 10:30 followed by a meeting at the club
    until 12:00. The plan is partial and says which one."""
    short = [
        DeclaredStay(FRIEND, at(10, 10), at(10, 10, 10), ref="s"),
        DeclaredStay(CLUB, at(10, 10, 20), at(10, 18), ref="c"),
    ]
    busy = [
        replace(MEETING, ref="c", start=at(10, 9), end=at(10, 10, 30), place=CAMPUS),
        replace(MEETING, start=at(10, 10, 45), end=at(10, 12)),
    ]
    hour = {frozenset({"friend", "club"}): 60, frozenset({"home", "club"}): 60}
    for commitments, stays, routing in (
        ([lecture(9, 16, 18)], short, FakeRouting(hour)),
        (busy, [DeclaredStay(FRIEND, at(10, 10), at(10, 11), ref="s")], FakeRouting()),
    ):
        outcome = plan(
            data(commitments=commitments, stays=stays, now=at(9, 6), horizon_end=at(10, 23)),
            routing,
        )
        check(outcome)
        assert [i.subject for i in outcome.issues if i.code == "stay_unreachable"] == ["stay:s"]
        assert outcome.status is OutcomeStatus.PARTIAL


def test_an_activity_at_the_moment_a_change_is_made_is_reached_from_the_new_base() -> None:
    """The residence changes Friday at 17:00, while the journey to a meeting at the father's
    (17:15 to 19:15) is under way: the change is made at its end (§7), the user staying at the
    father's. A visit at home from 19:15 cannot be reached then. Before, it was reached from
    home, the base just before it, with no journey: plan refused."""
    switch = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 17)})
    meeting = replace(MEETING, start=at(11, 17, 15), end=at(11, 19, 15), place=DAD)
    window = Interval(at(11, 19, 15), at(11, 20, 45))
    visit = ActivityRequest(
        "a",
        "Visite",
        timedelta(minutes=90),
        window.start,
        window.end,
        place=HOME,
        allowed=(window,),
    )
    outcome = plan(
        data(
            alternation=switch,
            commitments=[lecture(10, 16, 18), meeting],
            activities=[visit],
            now=at(10, 6),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.unplaced_activities == ["a"]


def test_an_activity_never_leaves_the_user_away_from_planned_locations_in_a_row() -> None:
    """At the father's from 19:15 to 19:30 and from 19:30 to 20:00 (two planned locations in a
    row), a meeting at the club before and after. A training at home from 18:30 by the user's
    own means would leave them at home: the father's (45 minutes away) is reached only at
    20:00, when it ends, and the meeting at 20:30 is reached from there. The start of the second
    planned location is no change of base: the user is not taken there. Before, the training
    was placed and the meeting reached from the father's: plan refused."""
    stays = [
        DeclaredStay(DAD, at(10, 19, 15), at(10, 19, 30), ref="s0"),
        DeclaredStay(DAD, at(10, 19, 30), at(10, 20), ref="s1"),
    ]
    window = Interval(at(10, 18, 30), at(10, 19, 15))
    training = ActivityRequest(
        "a",
        "Sport",
        timedelta(minutes=45),
        window.start,
        window.end,
        training=True,
        travel_to=False,
        allowed=(window,),
    )
    outcome = plan(
        data(
            commitments=[
                replace(MEETING, ref="c4", start=at(10, 16, 45), end=at(10, 17, 30)),
                replace(MEETING, ref="c1", start=at(10, 20, 30), end=at(10, 20, 45)),
            ],
            activities=[training],
            stays=stays,
            now=at(9, 6),
        ),
        FakeRouting({frozenset({"dad", "home"}): 45, frozenset({"club", "dad"}): 20}),
    )
    check(outcome)
    assert outcome.unplaced_activities == ["a"]


def test_an_activity_reached_by_own_means_after_a_change_between_commitments() -> None:
    """Two commitments the same day (campus until 10:30, club 13:00), the residence changing
    at 12:00 between them: no hour and a half at home (11:00 to 12:00) nor at the father's
    (11:00 to 12:20), so the chain goes from one to the other, the change joined after the day
    (rule of the way back). A session at the father's from 12:00 the user goes to by their own
    means cuts that chain: it must not bring back the journey of the change (12:00 to 12:30),
    which would overlap it. Before: plan refused (review of 3f649b6, B-1)."""
    switch = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 12)})
    first = replace(MEETING, ref="a", start=at(11, 9), end=at(11, 10, 30), place=CAMPUS)
    second = replace(MEETING, ref="b", start=at(11, 13), end=at(11, 14))
    window = Interval(at(11, 12), at(11, 12, 20))
    for place in (DAD, None):
        visit = ActivityRequest(
            "t",
            "Sport",
            timedelta(minutes=20),
            window.start,
            window.end,
            place=place,
            training=place is None,
            travel_to=False,
            allowed=(window,),
        )
        outcome = plan(
            data(
                alternation=switch,
                commitments=[first, second],
                activities=[visit],
                now=at(10, 6),
                horizon_end=at(11, 23, 59),
            ),
            FakeRouting(),
        )
        check(outcome)
        assert [a.demand for a in placed(outcome)] == ["t"]
        assert "switch:2026-12-11" not in [b.anchor for b in outcome.travel]


def test_the_anchors_of_residence_changes_are_their_change_days() -> None:
    """A residence changing every day: Friday without time (asked), Saturday at 10:00. A night
    meeting from Friday 22:00 to Saturday 1:00 is left for the next residence, the change of
    Friday made after it: its journey is anchored to Friday's change, Saturday's to Saturday's.
    Before, both to Saturday (the day of the instant): the publication would fail on the unique
    anchor (review of 3f649b6, M-a)."""
    stated = {date(2026, 12, 9): at(9, 9), date(2026, 12, 10): at(10, 9)}
    daily = Alternation(
        rotation((HOME, DAD), date(2026, 12, 9), 1),
        TZ,
        switches={**stated, date(2026, 12, 12): at(12, 10)},
    )
    night = replace(MEETING, start=at(11, 22), end=at(12, 1))
    outcome = plan(
        data(
            alternation=daily,
            commitments=[night],
            now=at(10, 6),
            horizon_end=at(12, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    anchors = [b.anchor for b in outcome.travel]
    assert len(anchors) == len(set(anchors)), anchors
    assert {"switch:2026-12-11", "switch:2026-12-12"} <= set(anchors), anchors


def test_a_way_back_to_a_planned_location_before_its_end_has_its_own_anchor() -> None:
    """At the club from 14:00 to 18:00 then home from 19:30 (planned locations), a session at
    the father's from 15:00 inside the first and a dinner at the friend's in the evening: the way
    back to the club after the session and the evening return home are two journeys, two
    anchors. Before, both ``home:`` of the day (review of 3f649b6, M-a, seed 5399)."""
    window = Interval(at(10, 15), at(10, 16, 30))
    visit = ActivityRequest(
        "v",
        "Visite",
        timedelta(minutes=90),
        window.start,
        window.end,
        place=DAD,
        allowed=(window,),
    )
    dinner = replace(MEETING, start=at(10, 18, 15), end=at(10, 23, 15), place=FRIEND)
    outcome = plan(
        data(
            commitments=[dinner],
            activities=[visit],
            stays=[
                DeclaredStay(CLUB, at(10, 14), at(10, 18), ref="s1"),
                DeclaredStay(HOME, at(10, 19, 30), at(10, 23, 30), ref="s2"),
            ],
            now=at(10, 9, 40),
        ),
        FakeRouting({frozenset({"dad", "club"}): 10}),
    )
    check(outcome)
    assert [a.demand for a in placed(outcome)] == ["v"]
    anchors = [b.anchor for b in outcome.travel]
    assert len(anchors) == len(set(anchors)), anchors


def test_a_planned_location_the_user_never_reaches_is_reported() -> None:
    """At the friend's from 10:00 to 11:00, while at a meeting on campus from 9:00 to 13:00, or
    from 9:00 to 10:50 (the way there, 30 minutes, arrives once it is over): the user is never
    there. Reported (``stay_unreachable``, declared hours), the plan partial; before, complete
    (review of 3f649b6, M-b, decision 2)."""
    for end in (at(10, 13), at(10, 10, 50)):
        outcome = plan(
            data(
                commitments=[replace(MEETING, start=at(10, 9), end=end, place=CAMPUS)],
                stays=[DeclaredStay(FRIEND, at(10, 10), at(10, 11), ref="s")],
                now=at(9, 6),
                horizon_end=at(10, 23),
            ),
            FakeRouting(),
        )
        check(outcome)
        (issue,) = [i for i in outcome.issues if i.code == "stay_unreachable"]
        assert issue.subject == "stay:s" and "10/12 10:00 au 10/12 11:00" in issue.text, issue
        assert outcome.status is OutcomeStatus.PARTIAL


def test_a_commitment_after_a_late_way_back_leaves_from_where_it_went() -> None:
    """Fuzz variants 3036 (third review of the chain): at the friend's until 13:15, then at
    the club until 14:15 while in class on campus from 12:45 to 14:45 (never there), a meeting
    at the club from 15:15, 90 minutes away. The change at 14:15 is made after the meeting
    (``_made_later``); the way to the club then arrives once it has ended, so the user goes
    home instead (``_late``). The meeting is reached from home, its journey impossible
    (reported, the plan partial); before, from the club where the user never was: refused."""
    lesson = Commitment(
        "cours",
        "Cours",
        at(10, 12, 45),
        at(10, 14, 45),
        CommitmentKind.CLASS,
        CAMPUS,
        late_allowed=True,
    )
    meeting = Commitment(
        "rdv",
        "Rdv",
        at(10, 15, 15),
        at(10, 16, 15),
        CommitmentKind.OTHER,
        CLUB,
        late_allowed=False,
        travel_back=False,
    )
    minutes = {frozenset({"club", p}): 90 for p in ("campus", "home")}
    minutes |= {frozenset({"friend", "campus"}): 20, frozenset({"friend", "home"}): 10}
    outcome = plan(
        data(
            commitments=[lesson, meeting],
            stays=[
                DeclaredStay(FRIEND, at(10, 11, 15), at(10, 13, 15), ref="ami"),
                DeclaredStay(CLUB, at(10, 13, 15), at(10, 14, 15), ref="club"),
            ],
            now=at(9, 6),
            horizon_end=at(10, 23),
        ),
        FakeRouting(minutes),
    )
    check(outcome)
    there = next(b for b in outcome.travel if b.anchor == "to:rdv")
    assert (there.origin, there.status) == (HOME, TravelStatus.IMPOSSIBLE)
    assert outcome.status is OutcomeStatus.PARTIAL


def test_planned_locations_at_once_in_the_same_place_are_not_asked() -> None:
    """At the friend's from 10:00 to 14:00 and from 12:00 to 16:00: the same place, no
    ambiguity, no question (review of 3f649b6, m-2)."""
    stays = [
        DeclaredStay(FRIEND, at(10, 10), at(10, 14), ref="s1"),
        DeclaredStay(FRIEND, at(10, 12), at(10, 16), ref="s2"),
    ]
    outcome = plan(
        data(commitments=[lecture(10, 8, 9)], stays=stays, now=at(9, 6)),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.questions == []
    assert outcome.status is OutcomeStatus.COMPLETE


def test_a_change_after_the_horizon_has_its_journey_for_a_session_there() -> None:
    """A session whose window lies after the horizon (the next morning) may be placed there:
    the planned location at the club ends at 10:00 that day, and a training at home is never
    held there before its journey home. Before, that change was outside the horizon of the
    changes: the session at home at 10:30 while the user was at the club, plan refused (review
    of 3f649b6, m-3)."""
    window = Interval(at(10, 10, 30), at(10, 11, 30))
    training = ActivityRequest(
        "t",
        "Sport",
        timedelta(minutes=60),
        window.start,
        window.end,
        training=True,
        allowed=(window,),
    )
    outcome = plan(
        data(
            commitments=[lecture(9, 8, 9)],
            activities=[training],
            stays=[DeclaredStay(CLUB, at(9, 20), at(10, 10), ref="s")],
            now=at(8, 6),
            horizon_end=at(9, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)


def test_an_activity_never_leaves_the_user_where_a_change_no_longer_takes_them() -> None:
    """At the friend's until 19:15 (two changes too close made together), then at the father's
    from 19:15 to 19:25, a dinner at the club at 20:10 reached from there. A visit at home
    (150 minutes from the friend's) from 16:45 would leave the user there: the way back to the
    friend's arrives once it is over, so the user stays home, and the part of the chain then
    covers the change of 19:15, no journey takes the user to the father's. Before, the visit
    was placed and the dinner reached from the father's: plan refused (variant 2699)."""
    window = Interval(at(10, 16, 45), at(10, 17, 15))
    visit = ActivityRequest(
        "v",
        "Visite",
        timedelta(minutes=30),
        window.start,
        window.end,
        place=HOME,
        allowed=(window,),
    )
    outcome = plan(
        data(
            commitments=[
                replace(MEETING, ref="c1", start=at(10, 16, 10), end=at(10, 16, 25)),
                replace(MEETING, ref="c2", start=at(10, 20, 10), end=at(10, 21, 10)),
            ],
            activities=[visit],
            stays=[
                DeclaredStay(FRIEND, at(10, 15, 50), at(10, 16, 20), ref="s3"),
                DeclaredStay(DAD, at(10, 19, 15), at(10, 19, 25), ref="s2"),
            ],
            now=at(9, 21),
        ),
        FakeRouting(
            {
                frozenset({"dad", "home"}): 150,
                frozenset({"friend", "home"}): 150,
                frozenset({"club", "home"}): 10,
                frozenset({"club", "dad"}): 5,
                frozenset({"club", "friend"}): 5,
                frozenset({"dad", "friend"}): 60,
            }
        ),
    )
    check(outcome)


def test_study_and_deadline_capacity_use_the_free_time_before_return() -> None:
    demand = study("maths", "Maths", 90, target=at(8, 16, 45))
    route = Timetable([at(8, 13), at(8, 16), at(8, 17)])
    problem = data(
        commitments=[lecture(8, 14, 15)],
        stays=[DeclaredStay(HOME, at(8, 17), at(8, 19))],
        demands=[demand],
        availability=[Interval(at(8, 15), at(8, 16, 45))],
    )
    outcome = plan(problem, route)
    check(outcome)
    assert outcome.result is not None
    (block,) = blocks(outcome)
    assert (block.start, block.end) == (at(8, 15), at(8, 16))
    assert outcome.deadline_capacity["maths"]["capacity_upper_bound_minutes"] == 75
    back = next(b for b in outcome.travel if b.returning)
    assert back.start == at(8, 16) and back.end == at(8, 16, 30)

    rerun = plan(
        replace(
            problem,
            activities=[replace(r, previous=(block.interval,)) for r in problem.activities],
        ),
        route,
    )
    check(rerun)
    assert rerun.result is not None and blocks(rerun) == [block]


def test_study_can_use_time_before_return_from_a_flexible_activity() -> None:
    request = ActivityRequest(
        "outing",
        "Sortie",
        timedelta(hours=1),
        at(8, 14),
        at(8, 15),
        place=CLUB,
        allowed=(Interval(at(8, 14), at(8, 15)),),
    )
    outcome = plan(
        data(
            activities=[request],
            stays=[DeclaredStay(HOME, at(8, 17), at(8, 19))],
            demands=[study("maths", "Maths", 90, target=at(8, 16, 45))],
            availability=[Interval(at(8, 15), at(8, 16, 45))],
        ),
        Timetable([at(8, 13), at(8, 16)]),
    )
    check(outcome)
    assert outcome.result is not None
    (activity,) = placed(outcome)
    assert activity.start == at(8, 14)
    (block,) = blocks(outcome)
    assert (block.start, block.end) == (at(8, 15), at(8, 16))
    back = next(b for b in outcome.travel if b.returning)
    assert (back.start, back.end) == (at(8, 16), at(8, 16, 30))
    assert outcome.deadline_capacity["maths"]["free_minutes_before_deadline"] == 75


def test_a_planned_location_overlapping_a_class_is_a_base() -> None:
    """A short planned location overlapping a class elsewhere is a base, never asked as an
    obligation (one is declared by an activity at a fixed time): the class keeps its journeys,
    no forced return."""
    stay = DeclaredStay(DAD, at(8, 9), at(8, 12))
    outcome = plan(data(commitments=[lecture(8, 10, 12)], stays=[stay]), FakeRouting())
    check(outcome)
    assert outcome.questions == []
    assert outcome.status is OutcomeStatus.COMPLETE
    assert trips(outcome, 8) == [("home", "dad"), ("dad", "campus"), ("campus", "home")]


def test_class_tolerance_is_used_only_when_it_saves_real_time() -> None:
    """Soft tolerance, applied to the published journey only (the model reserves the 7:05):
    8 minutes late (and full margin lost) only to avoid a 2-hour wait; a smaller saving keeps
    the official arrival; times stated by the user and an exam (lateness not tolerated) never
    use it."""
    lesson = lecture(9, 10, 12)
    sparse = Timetable([at(9, 7, 5), at(9, 9, 28), at(9, 12, 30)])
    outcome = plan(data(commitments=[lesson], class_tolerance=timedelta(minutes=10)), sparse)
    check(outcome)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 9, 28)
    assert there.end == at(9, 10, 8) and there.event_start == at(9, 10)  # 8 minutes used
    dense = Timetable([at(9, 8, 50), at(9, 9, 28), at(9, 12, 30)])
    outcome = plan(data(commitments=[lesson], class_tolerance=timedelta(minutes=10)), dense)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 8, 50)
    assert there.end == at(9, 10)  # saving 38 minutes is not worth 8 tolerance minutes
    partial = replace(lesson, late_allowed=False)  # « j'arrive à 10 h » : no extra tolerance
    outcome = plan(data(commitments=[partial], class_tolerance=timedelta(minutes=10)), sparse)
    check(outcome)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 7, 5)
    exam = replace(lesson, kind=CommitmentKind.EXAM, title="Examen", late_allowed=False)
    outcome = plan(data(commitments=[exam], class_tolerance=timedelta(minutes=10)), sparse)
    there = next(b for b in outcome.travel if b.destination == CAMPUS)
    assert there.journey is not None and there.journey.departure == at(9, 7, 5)


def test_leaving_a_class_early_is_penalised_too() -> None:
    """Way back: a train 5 minutes before the end is taken only to avoid a long wait."""
    lesson = lecture(9, 10, 12)
    trains = Timetable([at(9, 9), at(9, 11, 55), at(9, 14, 0)])
    outcome = plan(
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
    outcome = plan(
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
    """4 December: a planned location covering the day is the base, where the user goes back
    between classes only when they can stay there an hour and a half (``HOME_STAY``, rule of
    07/12): 70 minutes away (back at 12:10, leaving at 12:40), one train there, stay between
    classes, one train back; 40 minutes away (back at 11:40, leaving at 13:10), back in
    between."""
    lln = Place("lln", "Louvain-la-Neuve", Coordinates(50.67, 4.61))
    mons = Place("mons", "Mons", Coordinates(50.45, 3.95))
    PLACES[lln.coordinates], PLACES[mons.coordinates] = "lln", "mons"
    classes = [
        Commitment(
            f"c{h}", "Cours", at(4, h), at(4, h + 2), CommitmentKind.CLASS, mons, late_allowed=True
        )
        for h in (9, 14)
    ]
    stay = DeclaredStay(lln, at(3, 18), at(5, 18))
    for minutes, between in ((70, []), (40, [("mons", "lln"), ("lln", "mons")])):
        outcome = plan(
            data(
                now=at(3, 20),
                horizon_end=at(4, 23, 59),
                commitments=classes,
                stays=[stay],
                class_tolerance=timedelta(minutes=10),
            ),
            FakeRouting({frozenset({"lln", "mons"}): minutes}),
        )
        check(outcome)
        assert trips(outcome, 4) == [("lln", "mons"), *between, ("mons", "lln")]
        assert outcome.status is OutcomeStatus.COMPLETE and outcome.questions == []
    # An explicit presence between the classes (planned location inside the gap) is a return.
    lunch = DeclaredStay(lln, at(4, 11, 30), at(4, 12, 30))
    outcome = plan(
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
    either side of a change of base, are both placed (refonte E step 6, regression P1). With
    time, back home between the places of Saturday (``HOME_STAY``)."""
    stay = DeclaredStay(FRIEND, at(8, 18), at(9, 20), ref="weekend")
    tennis = ActivityRequest(
        "a",
        "Tennis",
        timedelta(minutes=60),
        at(8, 13),
        at(8, 16),
        place=CLUB,
        allowed=(Interval(at(8, 13), at(8, 16)),),
    )
    pool = ActivityRequest(
        "b",
        "Piscine",
        timedelta(minutes=60),
        at(9, 10),
        at(9, 16),
        place=CLUB,
        allowed=(Interval(at(9, 10), at(9, 16)),),
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 8, 10), lecture(10, 8, 10)],
            activities=[tennis, pool],
            stays=[stay],
        ),
        FakeRouting(),
    )
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE and outcome.unplaced_activities == []
    assert trips(outcome, 8) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "club"),
        ("club", "home"),
        ("home", "friend"),
    ]
    assert trips(outcome, 9) == [("friend", "club"), ("club", "friend"), ("friend", "home")]


def test_a_planned_slot_reached_from_the_planned_activity_before_it_is_kept() -> None:
    """Review F3: a session reachable only from the planned activity before it (5 minutes
    away), not from the class (170 minutes): both stay where they are."""
    routing = FakeRouting({frozenset({"campus", "friend"}): 170, frozenset({"club", "friend"}): 5})
    club = ActivityRequest(
        "a",
        "Club",
        timedelta(minutes=60),
        at(8, 10),
        at(8, 18),
        place=CLUB,
        previous=(Interval(at(8, 11), at(8, 12)),),
        allowed=(Interval(at(8, 10), at(8, 18)),),
    )
    friend = ActivityRequest(
        "b",
        "Ami",
        timedelta(minutes=45),
        at(8, 10),
        at(8, 18),
        place=FRIEND,
        previous=(Interval(at(8, 12, 45), at(8, 13, 30)),),
        allowed=(Interval(at(8, 10), at(8, 18)),),
    )
    outcome = plan(
        data(commitments=[lecture(8, 8, 10), lecture(8, 18, 20)], activities=[club, friend]),
        routing,
    )
    check(outcome)
    assert [(p.demand, p.start) for p in placed(outcome)] == [
        ("a", at(8, 11)),
        ("b", at(8, 12, 45)),
    ]
    assert outcome.status is OutcomeStatus.COMPLETE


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
        conditions=prefers(at(7, 17, 30), 60),
        allowed=(Interval(at(7, 17), at(7, 20)),),
    )
    outcome = plan(
        data(commitments=[lecture(7, 14, 17)], activities=[request], horizon_end=at(7, 23, 59)),
        routing,
    )
    check(outcome)
    (session,) = placed(outcome)
    assert session.start == at(7, 18, 30)
    incoming = next(b for b in outcome.travel if b.destination == CLUB)
    assert incoming.journey is not None
    assert incoming.start == at(7, 17) and incoming.journey.arrival == at(7, 18, 20)
    assert all(b.status is TravelStatus.ROUTED for b in outcome.travel)
    assert outcome.status is OutcomeStatus.COMPLETE


def test_residence_changes_after_the_last_class_of_the_change_day() -> None:
    """C12: leave from the current residence, go to the next one after the last class (back to
    the current one between the classes: ``HOME_STAY``)."""
    switches = {date(2026, 12, 11): at(11, 16)}
    alternation = replace(ALTERNATION, switches=switches)
    outcome = plan(
        data(
            alternation=alternation,
            commitments=[lecture(11, 8, 10), lecture(11, 14, 16)],
            now=at(10, 20),
            horizon_end=at(11, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 11) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
        ("campus", "dad"),
    ]


def test_declared_presences_hold_when_the_chain_continues() -> None:
    """A residence change after the last class, or a planned location for the night, sends the
    user there even when another commitment follows later in the horizon; the evening return
    goes to the base of that evening, and so does a return between two classes."""
    switches = {date(2026, 12, 11): at(11, 16)}
    race = Commitment(
        "race", "10 km", at(12, 10), at(12, 11), CommitmentKind.RACE, CLUB, late_allowed=False
    )
    outcome = plan(
        data(
            alternation=replace(ALTERNATION, switches=switches),
            commitments=[lecture(11, 8, 10), lecture(11, 14, 16), race],
            now=at(10, 20),
            horizon_end=at(12, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 11) == [
        ("home", "campus"),
        ("campus", "home"),
        ("home", "campus"),
        ("campus", "dad"),
    ]
    assert trips(outcome, 12) == [("dad", "club"), ("club", "dad")]
    practical = Commitment(
        "tp", "TP", at(10, 10), at(10, 12), CommitmentKind.OTHER, CLUB, late_allowed=True
    )
    outcome = plan(
        data(
            commitments=[lecture(8, 9, 11), lecture(8, 14, 16), practical],
            stays=[DeclaredStay(FRIEND, at(7, 18), at(9, 18))],
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 8) == [
        ("friend", "campus"),
        ("campus", "friend"),
        ("friend", "campus"),
        ("campus", "friend"),
    ]
    assert trips(outcome, 9) == [("friend", "home")]
    assert trips(outcome, 10) == [("home", "club"), ("club", "home")]


def test_the_residence_of_the_evening_is_where_the_user_goes_back() -> None:
    """Formerly « between two days the last place stays the origin » (rule of 29/11): now the
    user goes back to the residence of that evening after its last event (decision of 06/12),
    and a change at a stated time leaves from the active residence."""
    switches = {date(2026, 12, 11): at(11, 16), date(2026, 12, 18): at(18, 17)}
    race = Commitment(
        "race", "10 km", at(12, 10), at(12, 11), CommitmentKind.RACE, CLUB, late_allowed=False
    )
    outcome = plan(
        data(
            alternation=replace(ALTERNATION, switches=switches),
            commitments=[race, lecture(14, 8, 10), lecture(21, 8, 10)],
            now=at(11, 20),
            horizon_end=at(21, 23, 59),
        ),
        FakeRouting(),
    )
    check(outcome)
    assert trips(outcome, 12) == [("dad", "club"), ("club", "dad")]
    assert trips(outcome, 14) == [("dad", "campus"), ("campus", "dad")]
    assert trips(outcome, 18) == [("dad", "home")]
    move = next(b for b in outcome.travel if b.start.astimezone(TZ).day == 18)
    assert utc(move.start) >= utc(at(18, 17))
    assert trips(outcome, 21) == [("home", "campus"), ("campus", "home")]


def test_change_day_without_class_asks_nothing_and_blocks_nothing() -> None:
    """C12, decision of the user on issue #8 (19/12): no class on the change day, the residence
    changes at 12:00; nothing asked, residence trainings possible that day (before, asked and
    they waited that day)."""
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
        data(activities=[request], now=at(10, 20), horizon_end=at(12, 23, 59)), FakeRouting()
    )
    check(outcome)
    assert outcome.questions == []
    (session,) = placed(outcome)
    assert session.start.astimezone(TZ).date() == date(2026, 12, 11)
    assert outcome.status is OutcomeStatus.COMPLETE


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
            allowed=(Interval(at(8, 6), at(9, 22)),),
        ),
        ActivityRequest(
            "t2",
            "Footing",
            timedelta(minutes=45),
            at(9, 6),
            at(10, 22),
            training=True,
            allowed=(Interval(at(9, 6), at(10, 22)),),
        ),
    ]
    demands = [
        study("m", "Maths", 360, at(10, 23, 59)),
        study("p", "Physique", 270, None),
    ]
    inputs = data(commitments=classes, activities=activities, demands=demands)
    outcome = plan(inputs, FakeRouting())
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE, (outcome.issues, outcome.unplanned_minutes)
    assert outcome.result is not None
    busy = [Interval(b.start, b.end) for b in outcome.travel] + [
        Interval(c.start, c.end) for c in classes
    ]
    busy += [Interval(a.start, a.end) for a in placed(outcome)]
    for block in blocks(outcome):
        assert not any(block.interval.overlaps(b) for b in busy)
    assert time(0) <= placed(outcome)[0].start.astimezone(TZ).time()


def test_work_shorter_than_an_hour_is_planned_unless_its_shortest_session_says_otherwise() -> None:
    """Issue #47: split work has no shortest session by default, so a task of 45 minutes is
    planned (it never was under the former default of 60). A shortest session asked for is
    kept: work shorter than it is not planned."""
    default = (MIN_SESSION_MINUTES, SESSION_MINUTES)
    for sessions, planned in ((default, [45]), ((60, SESSION_MINUTES), [])):
        short = replace(study("s", "Lecture", 45, at(10, 23, 59)), sessions=sessions)
        outcome = plan(data(commitments=[lecture(7, 10, 12)], demands=[short]), FakeRouting())
        check(outcome)
        assert [s.minutes for s in blocks(outcome)] == planned, sessions


def test_long_work_keeps_whole_sessions_rather_than_even_days() -> None:
    """Issue #47 (decision of the user, 22/12): without a shortest session, ten hours over four
    free days stay five sessions of the preferred length; none is cut into shorter ones to give
    each day the same share."""
    work = replace(
        study("w", "Mémoire", 600, at(10, 23, 59)), sessions=(MIN_SESSION_MINUTES, SESSION_MINUTES)
    )
    classes = [lecture(d, 10, 12) for d in (7, 8, 9, 10)]
    outcome = plan(data(commitments=classes, demands=[work]), FakeRouting())
    check(outcome)
    assert outcome.status is OutcomeStatus.COMPLETE
    assert [s.minutes for s in blocks(outcome)] == [SESSION_MINUTES] * 5


@pytest.mark.parametrize("place", [None, CAMPUS], ids=["at the base", "at a place"])
def test_a_short_rest_never_becomes_a_session_of_its_own(place: Place | None) -> None:
    """Issue #47 (decision of the user, 22/12): 4 h 10 of work, at the base or at a place it
    travels to, is not two sessions of two hours and one of a quarter of an hour (with its own
    journey): the rest is shared, no session is shorter than half the preferred one."""
    work = replace(
        study("w", "Mémoire", 250, at(10, 23, 59)),
        sessions=(MIN_SESSION_MINUTES, SESSION_MINUTES),
        place=place,
    )
    inputs = data(commitments=[lecture(7, 10, 12)], demands=[work])
    outcome = plan(inputs, FakeRouting())
    check(outcome)
    assert outcome.result is not None and not outcome.unplanned_minutes
    lengths = sorted(s.minutes for s in outcome.result.sessions if s.demand == "w")
    assert sum(lengths) == 255 and len(lengths) == 3 and lengths[0] >= SESSION_MINUTES // 2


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
    first = plan(base, FakeRouting())
    check(first)
    anchors = [b.anchor for b in first.travel]
    assert all(anchors) and len(anchors) == len(set(anchors)), anchors
    assert {a.split(":")[0] for a in anchors} == {"to", "stay-in", "stay-out", "switch", "home"}
    evening = next(b for b in first.travel if b.anchor == "home:2026-12-10")
    assert (evening.origin, evening.destination) == (CAMPUS, FRIEND)
    swim = ActivityRequest(
        "swim",
        "Piscine",
        timedelta(minutes=45),
        at(10, 16, 30),
        at(10, 18),
        place=CLUB,
        allowed=(Interval(at(10, 16, 30), at(10, 18)),),
    )
    second = plan(replace(base, activities=[swim]), FakeRouting())
    check(second)
    assert placed(second), second.issues
    again = {b.anchor: b for b in second.travel}
    assert len(again) == len(second.travel)
    assert again["home:2026-12-10"].origin == CLUB  # the same journey, from the new activity
    assert "to:activity:swim" in again and again.keys() - {"to:activity:swim"} == set(anchors)


def test_commitments_at_once_around_a_change_of_base_keep_one_journey_per_anchor() -> None:
    """Two commitments at once (a conflict, reported) during a change of base: the second is
    reached directly from the first, and only the one ending last goes on to the new residence.
    Before, each returned there (two journeys, one anchor: a plan refused by the validator,
    the anchor being unique in the published plan); now the plan is published, never invalid."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 10)})
    lesson = Commitment(
        "event:a", "Cours", at(11, 8), at(11, 11), CommitmentKind.CLASS, CAMPUS, late_allowed=True
    )
    for other in (
        Commitment(
            "event:b",
            "TP",
            at(11, 9),
            at(11, 10, 30),
            CommitmentKind.CLASS,
            CAMPUS,
            late_allowed=True,
        ),
        Commitment(
            "activity:b",
            "RDV",
            at(11, 9),
            at(11, 10, 30),
            CommitmentKind.OTHER,
            CLUB,
            late_allowed=True,
        ),
        Commitment(
            "activity:b",
            "Visio",
            at(11, 9),
            at(11, 10, 30),
            CommitmentKind.OTHER,
            HOME,
            late_allowed=True,
        ),
    ):
        outcome = plan(
            data(
                commitments=[lesson, other],
                alternation=alternation,
                horizon_end=at(11, 23, 59),
                availability=[],
            ),
            FakeRouting(),
        )
        check(outcome)
        anchors = [b.anchor for b in outcome.travel]
        assert len(anchors) == len(set(anchors)), anchors
        assert outcome.conflicts


def test_an_outing_the_evening_before_a_planned_location_goes_back_to_the_base() -> None:
    """An outing at the friend's on Wednesday evening, a planned location there from Thursday
    (with the next event at 10:00 elsewhere, or before it): the user goes back to the residence
    that evening (decision of 06/12; before, the chain went on from the friend's or stopped for
    the night)."""
    outing = LocatedEvent(at(9, 20), at(9, 22), FRIEND, "activity:a")
    for start in (at(10, 10), at(10, 9)):
        stay = DeclaredStay(FRIEND, start, at(11, 18), ref="weekend")
        drawn = data(stays=[stay])
        legs = _Legs(drawn, Tables(drawn, FakeRouting()))
        following = LocatedEvent(at(10, 10), at(10, 11), CAMPUS, "class")
        assert leaving(drawn, outing, following, legs) == (HOME, None, "home:2026-12-09")


def test_a_located_split_activity_follows_the_session_rules() -> None:
    """A task of 200 min at the club, split (30 to 90 min): sessions cut by ``split`` (the
    longest first, the rest rounded up to the grid: 90, 90 and 30), each with its journeys,
    never two of them closer than the gap of the same activity when the day leaves room, and
    a break after each one."""
    task = ActivityRequest(
        "lib",
        "Bibliothèque",
        timedelta(minutes=200),
        at(8, 6),
        at(8, 23, 59),
        place=CLUB,
        sessions=(30, 90),
        allowed=(Interval(at(8, 8), at(8, 20)),),
        work=True,
    )
    outcome = plan(data(activities=[task], horizon_end=at(8, 23, 59)), FakeRouting())
    check(outcome)
    sessions = sorted(placed(outcome), key=lambda s: utc(s.start))
    assert sorted(s.minutes for s in sessions) == [45, 75, 90]  # no brief rest (issue #47)
    assert {s.ref for s in sessions} == {"activity:lib", "activity:lib/1", "activity:lib/2"}
    gaps = [utc(b.start) - utc(a.end) for a, b in itertools.pairwise(sessions)]
    assert all(gap >= timedelta(minutes=60) for gap in gaps), gaps
    assert outcome.status is OutcomeStatus.COMPLETE


def _training(ref: str, first: datetime, last: datetime, **kw: Any) -> ActivityRequest:
    """A flexible training of an hour at the residence, anywhere in ``first`` .. ``last``."""
    return ActivityRequest(
        ref,
        ref,
        timedelta(minutes=60),
        first,
        last,
        training=True,
        allowed=(Interval(first, last),),
        **kw,
    )


def test_the_planner_never_puts_two_trainings_on_the_same_day() -> None:
    """Demande du 08/12 : deux entraînements flexibles jamais le même jour local, même quand le
    plan publié les y mettait (stabilité)."""
    only_8 = _training("a", at(8, 8), at(8, 20))
    either = _training("b", at(8, 8), at(9, 20), previous=(Interval(at(8, 15), at(8, 16)),))
    outcome = plan(data(activities=[only_8, either]), FakeRouting())
    check(outcome)
    days = {s.ref: s.start.astimezone(TZ).date() for s in placed(outcome)}
    assert days == {"activity:a": date(2026, 12, 8), "activity:b": date(2026, 12, 9)}


def test_a_flexible_training_avoids_the_day_of_a_fixed_training() -> None:
    """Un entraînement fixé (décidé par l'utilisateur : heure fixe ou commencé) garde sa
    journée : l'entraînement flexible va un autre jour."""
    fixed = Commitment(
        "fixed",
        "Côtes",
        at(8, 9),
        at(8, 10),
        CommitmentKind.TRAINING,
        late_allowed=False,
        at_home=True,
    )
    flexible = _training("b", at(8, 8), at(9, 20), previous=(Interval(at(8, 15), at(8, 16)),))
    outcome = plan(data(commitments=[fixed], activities=[flexible]), FakeRouting())
    check(outcome)
    (session,) = placed(outcome)
    assert session.start.astimezone(TZ).date() == date(2026, 12, 9)


def test_a_flexible_training_with_only_the_day_of_another_is_not_placed() -> None:
    """Le calcul ne passe jamais outre : sans autre jour possible, l'entraînement flexible
    n'est pas placé (signalé), les deux entraînements fixés du même jour restent."""
    fixed = [
        Commitment(
            ref,
            ref,
            at(8, hour),
            at(8, hour + 1),
            CommitmentKind.TRAINING,
            late_allowed=False,
            at_home=True,
        )
        for ref, hour in (("f1", 9), ("f2", 17))
    ]
    flexible = _training("b", at(8, 11), at(8, 15))
    outcome = plan(data(commitments=fixed, activities=[flexible]), FakeRouting())
    check(outcome)
    assert placed(outcome) == []
    assert outcome.unplaced_activities == ["b"]  # its id


class LastBus(FakeRouting):
    """``FakeRouting`` with journeys from the campus to the residence of the week (``HOME``),
    or to each of ``places``, leaving from 06:00 to 19:00 only (its last bus of the evening);
    every other journey as ``FakeRouting``."""

    def __init__(self, *places: str) -> None:
        super().__init__()
        self.places = places or ("home",)

    def plan(self, request: PlanRequest) -> PlanPage:
        page = super().plan(request)
        if PLACES.get(request.origin) != "campus" or PLACES.get(request.destination) not in (
            self.places
        ):
            return page
        return PlanPage(
            tuple(
                j
                for j in page.itineraries
                if time(6) <= j.departure.astimezone(TZ).time() < time(19)
            )
        )


def _evening_on_campus() -> Commitment:
    """An event on campus until 21:00 on Tuesday 8/12, after the last bus back (``LastBus``)."""
    return Commitment(
        "event", "Événement", at(8, 16), at(8, 21), CommitmentKind.OTHER, CAMPUS, late_allowed=True
    )


def _week_with_an_evening_on_campus(now: datetime, **overrides: Any) -> PlanningOutcome:
    """Issue #21: the residence of the week until the change after the last class of Friday
    11/12 (16:00); an event on campus until 21:00 on Tuesday 8/12, after the last bus back
    there (``LastBus``); a class at 9:00 on Wednesday 9/12; planned at ``now``."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    commitments = [_evening_on_campus(), lecture(9, 9, 12), lecture(11, 14, 16)]
    outcome = plan(
        data(
            now=now,
            horizon_end=at(11, 23, 59),
            commitments=commitments,
            alternation=alternation,
            **overrides,
        ),
        LastBus(),
    )
    check(outcome)
    return outcome


def test_an_evening_without_a_bus_back_keeps_the_next_morning_at_the_residence() -> None:
    """Issue #21: computed before the event of Tuesday evening, the class of Wednesday is
    reached from the residence of the week: the evening return without transport is reported
    (``no_return``, §7), never replaced by the next residence three days early, from where the
    class was « impossible » without any search."""
    outcome = _week_with_an_evening_on_campus(at(7, 23))
    there = [(b.origin.id, b.status) for b in outcome.travel if b.anchor == "to:class-9-9"]
    assert there == [("home", TravelStatus.ROUTED)], [i.text for i in outcome.issues]
    assert [i.code for i in outcome.issues] == ["no_return"]


def test_the_phone_at_another_known_place_ends_the_event_under_way() -> None:
    """Decision 1 of the user on issue #21 (19/12): the phone reaches another known place during
    the event under way (the residence at 18:16, the event on campus until 21:00): that event
    is over for the planning, which leaves from that place as from any known place reached
    (decision of 09/12, ``first_origin``): the class of Wednesday from the residence, no way
    back from the event, no ``no_return`` (before: the return reported, the phone ignored).
    A place within 300 m of the event's (a building of the campus, ``ACCESS_SNAP_RADIUS_M``)
    is that place, and a place reached before the event began leaves it as it is: the user is
    at the event by the plan, its return reported."""
    left = _week_with_an_evening_on_campus(at(8, 19), reached=HOME, reached_at=at(8, 18, 16))
    there = [(b.origin.id, b.status) for b in left.travel if b.anchor == "to:class-9-9"]
    assert there == [("home", TravelStatus.ROUTED)], [i.text for i in left.issues]
    assert [i.code for i in left.issues] == []
    assert not [b for b in left.travel if b.origin == CAMPUS and utc(b.start) < utc(at(9, 0))]
    annex = Place("annex", "Annexe", Coordinates(50.851, 4.351))
    for reached, since in ((annex, at(8, 18, 16)), (HOME, at(8, 15, 59))):
        kept = _week_with_an_evening_on_campus(at(8, 19), reached=reached, reached_at=since)
        assert [i.code for i in kept.issues] == ["no_return"], reached


def test_an_evening_without_a_bus_back_followed_by_nothing_is_reported() -> None:
    """Decision of the user on issue #21 (22/12): the event of Tuesday evening, after the last
    bus back to the residence of the week, followed by nothing in the horizon. Its way back is
    searched to the residence in force that evening only: without transport it is reported
    (``no_return``), never made to the next residence, in force from Friday (before: the
    search had no bound and went there)."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    outcome = plan(
        data(
            now=at(7, 23),
            horizon_end=at(11, 23, 59),
            commitments=[_evening_on_campus()],
            alternation=alternation,
        ),
        LastBus(),
    )
    check(outcome)
    assert [i.code for i in outcome.issues] == ["no_return"]
    assert [b.destination.id for b in outcome.travel if b.origin == CAMPUS] == ["home"]


def test_an_evening_at_a_planned_location_without_a_bus_back_is_reported() -> None:
    """Decision of the user on issue #21 (22/12): the base of that evening is the planned
    location in force (at a friend's until Wednesday 10:00), with no bus to it nor to the
    residence after the event of Tuesday evening, followed by nothing. Its way back is reported
    (``no_return``), never made to the next residence, in force from Friday (before: Tuesday
    evening at the next residence)."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    stay = DeclaredStay(FRIEND, at(8, 8), at(9, 10), ref="s")
    outcome = plan(
        data(
            now=at(7, 23),
            horizon_end=at(11, 23, 59),
            commitments=[_evening_on_campus()],
            stays=[stay],
            alternation=alternation,
        ),
        LastBus("home", "friend"),
    )
    check(outcome)
    assert [i.code for i in outcome.issues] == ["no_return"]
    assert [b.destination.id for b in outcome.travel if b.origin == CAMPUS] == ["friend"]


@pytest.mark.parametrize("hour", [22, 24])
def test_after_an_evening_without_a_bus_back_a_planned_location_is_still_joined(
    hour: int,
) -> None:
    """Issue #21, the decision of 22/12 is about the next residence only: after the event of
    Tuesday evening with no bus back, followed by nothing, a planned location at a friend's
    beginning later that evening or after midnight is still joined directly (rules of 06/12
    and 07/12), the plan complete."""
    stay = DeclaredStay(FRIEND, at(8, 0) + timedelta(hours=hour), at(9, 10), ref="s")
    outcome = plan(data(now=at(7, 23), commitments=[_evening_on_campus()], stays=[stay]), LastBus())
    check(outcome)
    assert [b.destination.id for b in outcome.travel if b.origin == CAMPUS] == ["friend"]
    assert outcome.issues == [], [i.text for i in outcome.issues]


def test_an_evening_activity_followed_by_nothing_is_placed_where_the_way_back_runs() -> None:
    """Decision of the user on issue #21 (22/12), in the model: an hour on campus on Tuesday
    evening, wanted at 19:30, after the last bus back to the residence of the week, followed by
    nothing in the horizon. The model places it so that its bus back to that residence runs
    (before: placed at 19:30 with a way back to the next residence, in force from Friday)."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    evening = ActivityRequest(
        "evening",
        "Evening",
        timedelta(hours=1),
        at(8, 17),
        at(8, 21, 30),
        place=CAMPUS,
        allowed=(Interval(at(8, 17), at(8, 21, 30)),),
        conditions=prefers(at(8, 19, 30), 60),
    )
    outcome = plan(
        data(
            now=at(7, 23),
            horizon_end=at(11, 23, 59),
            alternation=alternation,
            activities=[evening],
        ),
        LastBus(),
    )
    check(outcome)
    assert {s.ref for s in placed(outcome)} == {"activity:evening"}
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "home")]


def test_an_evening_without_a_bus_back_never_joins_a_later_planned_location_early() -> None:
    """Issue #21, the same cause without a residence change: a planned location at a friend's
    on Thursday 10/12 evening. After the event of Tuesday evening with no bus back, the user is
    not taken to the friend's two days early: the return is reported (``no_return``), the class
    of Wednesday reached from the residence, the friend's joined on Thursday."""
    stay = DeclaredStay(FRIEND, at(10, 18), at(10, 23), ref="friend")
    outcome = plan(
        data(now=at(7, 23), commitments=[_evening_on_campus(), lecture(9, 9, 12)], stays=[stay]),
        LastBus(),
    )
    check(outcome)
    there = [(b.origin.id, b.status) for b in outcome.travel if b.anchor == "to:class-9-9"]
    assert there == [("home", TravelStatus.ROUTED)], [i.text for i in outcome.issues]
    assert [i.code for i in outcome.issues] == ["no_return"]
    assert ("home", "friend") in trips(outcome, 10)


def test_an_evening_activity_is_placed_where_the_way_back_reaches_the_residence() -> None:
    """Issue #21 in the model: an hour on campus on Tuesday 8/12 evening, from 17:00 to 21:30,
    wanted at 19:30, after the last bus back to the residence of the week (``LastBus``); the
    next morning an hour at the club; the residence changes on Friday 11/12. At night the way
    back never passes the residence of the week for the next one, in force only after the next
    activity (``engine.leaving``): the model places the evening one so that its bus back runs
    (before: placed at 19:30 with a way back to the next residence, the plan published with an
    impossible journey: invalid, nothing published)."""
    alternation = replace(ALTERNATION, switches={date(2026, 12, 11): at(11, 16)})
    evening = ActivityRequest(
        "evening",
        "Evening",
        timedelta(hours=1),
        at(8, 17),
        at(8, 21, 30),
        place=CAMPUS,
        allowed=(Interval(at(8, 17), at(8, 21, 30)),),
        conditions=prefers(at(8, 19, 30), 60),
    )
    outcome = plan(
        data(
            now=at(7, 23),
            horizon_end=at(11, 23, 59),
            alternation=alternation,
            activities=[evening, _exactly("morning", CLUB, at(9, 10))],
        ),
        LastBus(),
    )
    check(outcome)
    assert {s.ref for s in placed(outcome)} == {"activity:evening", "activity:morning"}
    assert trips(outcome, 8) == [("home", "campus"), ("campus", "home")]
    assert outcome.status is OutcomeStatus.COMPLETE, [i.text for i in outcome.issues]
