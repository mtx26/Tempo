"""Random chains of journeys (ARCHITECTURE.md §7-8, §12 « Correctif de chaîne »): whatever the
commitments (overlapping included), planned locations, residence change, « aller », « retour »
and « départ depuis », the plan is never invalid (an impossible journey or a conflict is
reported) and no anchor, the identity of a published journey, is repeated. The draws are those
of the reviewer's differential fuzz: 400 seeds of fixed chain, 150 with activities."""

import random
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Any

import pytest

from tempo.planning.engine import (
    ActivityRequest,
    Commitment,
    CommitmentKind,
    OutcomeStatus,
    PlanningInput,
)
from tempo.planning.planner import plan
from tempo.timeutil import Interval
from tempo.transport.location import DeclaredStay
from tests.test_engine import ALTERNATION, CAMPUS, CLUB, DAD, FRIEND, HOME, FakeRouting, at, data

PLACES = [HOME, DAD, CAMPUS, CLUB, FRIEND]


def instance(seed: int, activities: bool) -> PlanningInput:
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
        kind = r.choice((CommitmentKind.OTHER, CommitmentKind.CLASS))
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
    return data(
        alternation=alternation,
        stays=stays,
        commitments=commitments,
        activities=requests,
        now=r.choice((at(9, 6), at(10, 9, 40), at(11, 9, 50))),
        horizon_end=at(11, 23, 59),
        solver_seconds=2.0,
    )


@pytest.mark.parametrize(("seeds", "activities"), [(range(400), False), (range(1000, 1150), True)])
def test_random_chains_are_never_invalid(seeds: range, activities: bool) -> None:
    found: dict[int, list[str]] = {}
    for seed in seeds:
        outcome = plan(instance(seed, activities), FakeRouting())
        anchors = [b.anchor for b in outcome.travel]
        if outcome.status is OutcomeStatus.INVALID or len(anchors) != len(set(anchors)):
            found[seed] = outcome.violations or anchors
    assert found == {}
