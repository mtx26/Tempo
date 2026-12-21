"""Random chains of journeys (ARCHITECTURE.md §7-8, §12 « Correctif de chaîne »): whatever the
commitments (overlapping included), planned locations (overlapping, in a row, nested),
residence change (equal turns or unequal rhythms; stated for one day or for every change, or
asked), « aller », « retour »,
« départ depuis », phone position and journey lengths, the plan is never invalid (an impossible
journey, a conflict or an unreachable planned location is reported), no anchor, the identity of
a published journey, is repeated, and a plan said complete is valid with no place unknown (the
validator excuses an unknown place only for a reason the plan reports: ``problems``) and every
plan has a solution.

The draws are those of the reviewers' fuzzes: 400 seeds of fixed chain and 150 with activities
(``instance``), the extended draws (``extended``) on 400 seeds and the variants (``variants``)
on 150 here; ``benchmarks/chain_fuzz.py`` runs them on thousands of seeds."""

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from tempo.planning import engine, planner
from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
    PlanningOutcome,
)
from tempo.planning.planner import plan
from tempo.scheduler.validate import Leg, Stop, validate_journeys
from tempo.timeutil import Interval, utc
from tempo.transport.location import (
    Alternation,
    BaseLocation,
    DeclaredStay,
    PhonePosition,
    rotation,
)
from tempo.transport.places import Coordinates
from tests.test_engine import (
    ALTERNATION,
    CAMPUS,
    CLUB,
    DAD,
    FRIEND,
    HOME,
    TZ,
    FakeRouting,
    at,
    data,
    stated_for_each,
)

PLACES = [HOME, DAD, CAMPUS, CLUB, FRIEND]
KINDS = (CommitmentKind.OTHER, CommitmentKind.CLASS)

type Draw = tuple[PlanningInput, FakeRouting]


def instance(seed: int, activities: bool) -> Draw:
    """Thursday 10 and Friday 11 December: up to two planned locations, a stated residence
    change on Friday or none (asked), one to four commitments, one or two activities."""
    r = random.Random(seed)  # noqa: S311 - reproducible cases, not security

    def moment(day: int) -> datetime:
        return at(day, r.randint(7, 20), r.choice((0, 15, 30, 45)))

    stays = []
    for i in range(r.randint(0, 2)):
        start = moment(r.choice((10, 11)))
        end = start + timedelta(minutes=r.choice((30, 60, 120, 240, 600)))
        stays.append(DeclaredStay(r.choice([DAD, CAMPUS, FRIEND, CLUB]), start, end, ref=f"s{i}"))
    switch = r.choice((None, at(11, r.randint(8, 18), r.choice((0, 15, 30, 45)))))
    alternation = replace(
        ALTERNATION, switches={} if switch is None else {date(2026, 12, 11): switch}
    )
    commitments = []
    for i in range(r.randint(1, 4)):
        start = moment(r.choice((10, 11, 11)))
        end = start + timedelta(minutes=r.choice((45, 60, 120)))
        travel: dict[str, Any] = {}
        draw = r.random()
        if draw < 0.15:
            travel["travel_back"] = False
        elif draw < 0.25:
            travel["travel_to"] = False
        elif draw < 0.32:
            travel["depart_from"] = r.choice(PLACES)
        kind = r.choice(KINDS)
        place = r.choice(PLACES)
        late = r.random() < 0.5
        commitments.append(
            Commitment(f"c{i}", f"C{i}", start, end, kind, place, late_allowed=late, **travel)
        )
    requests = []
    for i in range(r.randint(1, 2) if activities else 0):
        day = r.choice((10, 11))
        low, high = at(day, 8), at(day, 20)
        travel = {}
        if r.random() < 0.2:
            travel["travel_back"] = False
        if r.random() < 0.15:
            travel["depart_from"] = r.choice(PLACES)
        requests.append(
            ActivityRequest(
                f"a{i}",
                f"A{i}",
                timedelta(minutes=60),
                low,
                high,
                place=r.choice([CLUB, FRIEND, CAMPUS]),
                allowed=(Interval(low, high),),
                **travel,
            )
        )
    drawn = data(
        alternation=alternation,
        stays=stays,
        commitments=commitments,
        activities=requests,
        now=r.choice((at(9, 6), at(10, 9, 40), at(11, 9, 50))),
        horizon_end=at(11, 23, 59),
        solver_seconds=2.0,
    )
    return drawn, FakeRouting()


def extended(seed: int) -> Draw:
    """Thursday 10 to Saturday 12 December: up to three planned locations (nested, in a row or
    apart), a residence change stated on Friday, at one time stated for each change day or by
    the rule, one to seven commitments (some through the night), up to three activities (a
    training at the residence among them), a phone position or a last stop, the tolerance,
    journeys of 10 to 90 minutes by pair of places."""
    r = random.Random(seed)  # noqa: S311 - reproducible cases, not security

    def moment(day: int, low: int = 7, high: int = 21) -> datetime:
        return at(day, r.randint(low, high), r.choice((0, 15, 30, 45)))

    stays: list[DeclaredStay] = []
    for i in range(r.randint(0, 3)):
        mode = r.random()
        span = 0 if not stays else (stays[-1].end - stays[-1].start) // timedelta(minutes=1)
        if mode < 0.25 and span >= 60:  # inside the one before
            start = stays[-1].start + timedelta(minutes=r.choice(range(0, span - 30, 15)))
            end = min(stays[-1].end, start + timedelta(minutes=r.choice((30, 60, 120))))
            stays.append(DeclaredStay(r.choice(PLACES), start, end, ref=f"s{i}"))
            continue
        start = stays[-1].end if stays and mode < 0.45 else moment(r.choice((10, 11, 12)))
        end = start + timedelta(minutes=r.choice((15, 30, 60, 120, 240, 600, 900)))
        stays.append(DeclaredStay(r.choice(PLACES), start, end, ref=f"s{i}"))
    alternation = ALTERNATION
    stated = r.random()
    if stated < 0.4:
        alternation = replace(ALTERNATION, switches={date(2026, 12, 11): moment(11, 6, 23)})
    elif stated < 0.6:
        alternation = stated_for_each(ALTERNATION, time(r.randint(8, 22), r.choice((0, 30))))
    commitments = []
    for i in range(r.randint(1, 7)):
        if r.random() < 0.1:  # through the night
            start = at(r.choice((10, 11)), r.choice((22, 23)), r.choice((0, 30)))
            end = start + timedelta(minutes=r.choice((90, 120, 180)))
        else:
            start = moment(r.choice((10, 11, 11, 12)))
            end = start + timedelta(minutes=r.choice((15, 45, 60, 120, 300)))
        travel: dict[str, Any] = {}
        draw = r.random()
        if draw < 0.12:
            travel["travel_back"] = False
        elif draw < 0.22:
            travel["travel_to"] = False
        elif draw < 0.27:
            travel.update(travel_to=False, travel_back=False)
        elif draw < 0.37:
            travel["depart_from"] = r.choice(PLACES)
        elif draw < 0.42:
            travel.update(depart_from=r.choice(PLACES), travel_back=False)
        place = r.choice(PLACES)
        if "depart_from" in travel and r.random() < 0.3:
            travel["depart_from"] = place  # from the place itself
        kind = r.choice(KINDS)
        late = r.random() < 0.5
        commitments.append(
            Commitment(f"c{i}", f"C{i}", start, end, kind, place, late_allowed=late, **travel)
        )
    requests = []
    for i in range(r.choice((0, 0, 1, 2, 3))):
        day = r.choice((10, 11, 12))
        low, high = at(day, 8), at(day, 21)
        travel = {}
        if r.random() < 0.2:
            travel["travel_back"] = False
        if r.random() < 0.15:
            travel["depart_from"] = r.choice(PLACES)
        if r.random() < 0.1:
            travel["travel_to"] = False
        window = {"allowed": (Interval(low, high),), **travel}
        if r.random() < 0.25:
            minutes = timedelta(minutes=r.choice((45, 60)))
            request = ActivityRequest(f"a{i}", f"A{i}", minutes, low, high, training=True, **window)
        else:
            minutes = timedelta(minutes=r.choice((30, 60, 90)))
            place = r.choice([CLUB, FRIEND, CAMPUS, HOME, DAD])
            request = ActivityRequest(f"a{i}", f"A{i}", minutes, low, high, place=place, **window)
        requests.append(request)
    now = r.choice((at(9, 6), at(10, 9, 40), at(11, 7, 50), at(10, 21, 10), at(11, 12, 5)))
    lengths = {
        frozenset({a.id, b.id}): r.choice((10, 20, 30, 45, 60, 90))
        for a in PLACES
        for b in PLACES
        if a.id < b.id
    }
    extra: dict[str, Any] = {}
    if r.random() < 0.3:
        near = r.choice(PLACES).coordinates
        coordinates = Coordinates(near.lat + r.choice((0, 0.0005, 0.05)), near.lon)
        extra["position"] = PhonePosition(coordinates, 30.0, now, "device_tracker.x")
    if r.random() < 0.3:
        extra["initial_place"] = r.choice(PLACES)
    drawn = data(
        alternation=alternation,
        stays=stays,
        commitments=commitments,
        activities=requests,
        now=now,
        horizon_end=at(12, 23, 59),
        solver_seconds=1.0,
        class_tolerance=timedelta(minutes=r.choice((0, 10))),
        **extra,
    )
    return drawn, FakeRouting(lengths)


def uneven(first: date, r: random.Random) -> tuple[BaseLocation, ...]:
    """Unequal rhythms (base locations, step 3 of the places): the father's 1 to 3 days every 7
    or 14 from a day after ``first``, sometimes a day at the friend's right after, home the
    rest, sometimes as two rows in a row (no change between them)."""
    cycle = r.choice((7, 14))
    start = first + timedelta(days=r.randint(0, cycle - 1))
    rows = [BaseLocation(DAD, start, r.randint(1, 3), cycle)]
    if r.random() < 0.3:
        rows.append(BaseLocation(FRIEND, start + timedelta(days=rows[0].length_days), 1, cycle))
    begin = rows[-1].start_day + timedelta(days=rows[-1].length_days)
    rest = cycle - sum(row.length_days for row in rows)
    split = r.randint(1, rest - 1) if rest >= 2 and r.random() < 0.5 else rest
    rows.append(BaseLocation(HOME, begin, split, cycle))
    if split < rest:
        rows.append(BaseLocation(HOME, begin + timedelta(days=split), rest - split, cycle))
    return tuple(rows)


def variants(seed: int) -> Draw:
    """Thursday 10 to Sunday 13 December (review of 3f649b6): a residence changing every 1, 2
    or 7 days among 2 or 3 residences, or in unequal rhythms (``uneven``, drawn apart so that
    the other draws stay those of the reviewers), at a time stated for most days, the same time
    stated for each change day or by the rule; up to four planned locations (nested, in a row,
    around the changes); one to eight commitments, some around a change or through the night;
    up to four activities, some with a window across a change; « aller », « retour » and
    « départ depuis » combined, also « aller » and « retour » of the planned locations (decision
    of 07/12, drawn apart); a fresh phone position; journeys of 5 to 150 minutes by pair of
    places."""
    r = random.Random(seed)  # noqa: S311 - reproducible cases, not security
    days = (10, 11, 12, 13)

    def moment(day: int, low: int = 6, high: int = 22) -> datetime:
        return at(day, r.randint(low, high), r.choice((0, 10, 15, 30, 45, 50)))

    period = r.choice((1, 2, 7))
    residences = (HOME, DAD) if r.random() < 0.6 else (HOME, DAD, FRIEND)
    first = date(2026, 12, r.choice((4, 9, 10)))
    switches = {}
    for day in days:
        if r.random() < 0.8:
            switches[date(2026, 12, day)] = moment(day, 7, 22)
    switch_at = time(r.randint(8, 21), r.choice((0, 30))) if r.random() < 0.3 else None
    alternation = Alternation(rotation(residences, first, period), TZ, switches=switches)
    shape = random.Random(f"bases-{seed}")  # noqa: S311 - reproducible cases, not security
    if shape.random() < 0.3:
        alternation = replace(alternation, bases=uneven(first, shape))
    if switch_at is not None:  # the days without a moment drawn
        alternation = stated_for_each(alternation, switch_at)
    stays: list[DeclaredStay] = []
    switched = list(switches.values())
    for i in range(r.randint(0, 4)):
        mode = r.random()
        span = 0 if not stays else (stays[-1].end - stays[-1].start) // timedelta(minutes=1)
        if mode < 0.2 and span >= 45:  # inside the one before
            start = stays[-1].start + timedelta(minutes=r.choice(range(0, span - 15, 15)))
            end = min(stays[-1].end, start + timedelta(minutes=r.choice((15, 30, 60, 120))))
            stays.append(DeclaredStay(r.choice(PLACES), start, end, ref=f"s{i}"))
            continue
        if stays and mode < 0.4:  # in a row
            start = stays[-1].end + timedelta(minutes=r.choice((0, 0, 10, 20)))
        elif switched and mode < 0.6:  # around a residence change
            start = r.choice(switched) + timedelta(minutes=r.choice((-30, -10, 0, 10, 20, 40)))
        else:
            start = moment(r.choice(days))
        end = start + timedelta(minutes=r.choice((10, 20, 30, 60, 120, 240, 600, 1500)))
        stays.append(DeclaredStay(r.choice(PLACES), start, end, ref=f"s{i}"))
    ways = random.Random(f"ways-{seed}")  # noqa: S311 - reproducible cases, not security
    stays = [
        replace(s, travel_to=ways.random() >= 0.15, travel_back=ways.random() >= 0.15)
        for s in stays
    ]
    changes = switched + [s.start for s in stays] + [s.end for s in stays]
    commitments = []
    for i in range(r.randint(1, 8)):
        draw = r.random()
        if changes and draw < 0.35:  # around a change
            change = r.choice(changes)
            start = change + timedelta(minutes=r.choice((-90, -45, -30, -15, 0, 10, 20, 30)))
        elif draw < 0.45:  # through the night
            start = at(r.choice(days), r.choice((22, 23)), r.choice((0, 30)))
        else:
            start = moment(r.choice(days), 7, 21)
        end = start + timedelta(minutes=r.choice((15, 30, 45, 60, 120, 300)))
        travel: dict[str, Any] = {}
        draw = r.random()
        if draw < 0.12:
            travel["travel_back"] = False
        elif draw < 0.22:
            travel["travel_to"] = False
        elif draw < 0.28:
            travel.update(travel_to=False, travel_back=False)
        elif draw < 0.38:
            travel["depart_from"] = r.choice(PLACES)
        elif draw < 0.45:
            travel.update(depart_from=r.choice(PLACES), travel_back=False)
        place = r.choice(PLACES)
        if "depart_from" in travel and r.random() < 0.3:
            travel["depart_from"] = place
        kind = r.choice(KINDS)
        late = r.random() < 0.5
        commitments.append(
            Commitment(f"c{i}", f"C{i}", start, end, kind, place, late_allowed=late, **travel)
        )
    requests = []
    for i in range(r.choice((0, 1, 2, 3, 4))):
        if changes and r.random() < 0.5:  # a window across a change
            change = r.choice(changes)
            low = change - timedelta(minutes=r.choice((30, 60, 90)))
            high = change + timedelta(minutes=r.choice((30, 60, 120)))
        else:
            day = r.choice(days)
            low, high = at(day, 8), at(day, 21)
        travel = {}
        if r.random() < 0.2:
            travel["travel_back"] = False
        if r.random() < 0.15:
            travel["depart_from"] = r.choice(PLACES)
        if r.random() < 0.1:
            travel["travel_to"] = False
        duration = timedelta(minutes=r.choice((20, 30, 45, 60)))
        window = {"allowed": (Interval(low, high),), **travel}
        if r.random() < 0.35:
            request = ActivityRequest(
                f"a{i}", f"A{i}", duration, low, high, training=True, **window
            )
        else:
            place = r.choice(PLACES)
            request = ActivityRequest(f"a{i}", f"A{i}", duration, low, high, place=place, **window)
        requests.append(request)
    now = r.choice((at(9, 6), at(10, 7, 50), at(10, 21, 10), at(11, 12, 5), at(11, 0, 30)))
    lengths = {
        frozenset({a.id, b.id}): r.choice((5, 10, 20, 30, 45, 60, 90, 150))
        for a in PLACES
        for b in PLACES
        if a.id < b.id
    }
    extra: dict[str, Any] = {}
    if r.random() < 0.4:
        near = r.choice(PLACES).coordinates
        coordinates = Coordinates(near.lat + r.choice((0, 0.0005, 0.05)), near.lon)
        seen = now - timedelta(minutes=r.choice((0, 2)))
        extra["position"] = PhonePosition(coordinates, 30.0, seen, "device_tracker.x")
    if r.random() < 0.3:
        extra["initial_place"] = r.choice(PLACES)
    drawn = data(
        alternation=alternation,
        stays=stays,
        commitments=commitments,
        activities=requests,
        now=now,
        horizon_end=at(13, 23, 59),
        solver_seconds=3.0,
        class_tolerance=timedelta(minutes=r.choice((0, 10))),
        **extra,
    )
    return drawn, FakeRouting(lengths)


def late(
    data: PlanningInput,
    legs: list[Leg],
    stops: list[Stop],
    moved: list[tuple[datetime, str | None, str]],
) -> list[str]:
    """The planned locations of ``data`` (the data the chain was made with, the changes of
    base made later included: ``planner._circuit``; reached with a journey: ``travel_to``, the
    base changing to their place as they begin, one of the changes the calculation plans:
    ``_changes``, within the horizon: ``_base_changes``) the user is not at as they begin:
    each an instant stop at its start for the validator of the final plan's journeys
    (``validate_journeys``, with its stops and changes with no journey), what it finds of them
    kept: the user elsewhere then (no journey there, or one leaving after) or a journey under
    way. One beginning during an event elsewhere, at its start or at its end is joined after
    it (two stops at once: never judged), its journey leaving as the event ends. Only
    reported, the plan partial (decision of 07/12): never in a plan said complete."""
    begins = [
        Stop(
            f"planned location {s.ref} from {s.start:%d %H:%M}",
            s.place.id,
            # Judged just before it begins, before what leaves then; a journey overlaps it
            # only under way at its start (all of it is tolerance), an event only at it.
            Interval(s.start - timedelta(seconds=1), s.start + timedelta(seconds=1)),
            timedelta(seconds=1),
        )
        for s in data.stays
        if s.travel_to
        and s.start in engine._changes(data)
        and utc(s.start) < utc(data.horizon_end)
        and engine._base(data, s.start - timedelta(minutes=1)) != s.place
    ]
    found = validate_journeys(legs, [*stops, *begins], moved=moved)
    return [f for f in found if any(b.label in f for b in begins)]


def problems(drawn: Draw) -> tuple[OutcomeStatus, list[str]]:
    """The status of the plan and what is wrong with it: its violations, a repeated anchor and,
    said complete, what the validator finds of its journeys with no place unknown and a planned
    location reached once begun (``late``)."""
    strict: list[str] = []
    reached: list[str] = []
    made: list[PlanningInput] = []

    def conclude(data: PlanningInput, *args: Any, **kwargs: Any) -> PlanningOutcome:
        made.append(data)
        return engine._conclude(data, *args, **kwargs)

    def spy(
        legs: list[Leg],
        stops: list[Stop],
        unknown: list[datetime],
        moved: list[tuple[datetime, str | None, str]],
    ) -> list[str]:
        strict[:] = validate_journeys(legs, stops, moved=moved)
        reached[:] = late(made[-1], legs, stops, moved)
        return validate_journeys(legs, stops, unknown, moved)

    with (
        patch.object(engine, "validate_journeys", spy),
        patch.object(planner, "_conclude", conclude),
    ):
        outcome = plan(*drawn)
    anchors = [b.anchor for b in outcome.travel]
    found = list(outcome.violations)
    if len(anchors) != len(set(anchors)):
        found.append(f"anchor repeated: {anchors}")
    if outcome.status is OutcomeStatus.COMPLETE:
        found += strict + reached
    return outcome.status, found


REPLAY_SECONDS = 30.0
"""The solver's budget for a seed played again after it ran out of its own (enough for the
CI runner, where the seeds without solution take 1 to 2 s)."""

LONG_FUZZ = (355, 449, 737, 838, 10238, 40223, 40448, 40503, 40759, 40846, 41351, 42074)
"""The ``variants`` seeds the long fuzz (``benchmarks/chain_fuzz.py``) found wrong, each
fixed at its source (ARCHITECTURE.md §12): 737 and 838 (07/12), 10238 (review of the point
4), the others (its counter review; 42074: ``late`` read the declared data)."""


@pytest.mark.parametrize(
    ("draw", "seeds"),
    [
        (lambda seed: instance(seed, False), range(400)),
        (lambda seed: instance(seed, True), range(1000, 1150)),
        (extended, range(400)),
        (variants, range(150)),
        (variants, LONG_FUZZ),
    ],
    ids=["fixed", "activities", "extended", "variants", "long-fuzz"],
)
def test_random_chains_are_never_invalid(draw: Any, seeds: Sequence[int]) -> None:
    found = {}
    again = []
    for seed in seeds:
        status, wrong = problems(draw(seed))
        if status is OutcomeStatus.NO_SOLUTION:
            again.append(seed)
        if wrong:
            found[seed] = wrong
    # A seed without solution is inconclusive: the solver's budget of 1 to 3 s ran out, under
    # the load of the other tests, on a slower machine (2 cores and coverage on the CI runner:
    # building the model and solving 20 or 205 of ``extended`` take 1.1 s of its 1 s) or in the
    # first seeds of a process. It is played again once the others are done, with a budget
    # enough for such a machine; still without solution, it fails.
    for seed in again:
        data, routing = draw(seed)
        status, wrong = problems((replace(data, solver_seconds=REPLAY_SECONDS), routing))
        if status is OutcomeStatus.NO_SOLUTION:
            wrong = [*wrong, "no solution"]
        if wrong:
            found[seed] = wrong
        else:
            found.pop(seed, None)
    assert found == {}
