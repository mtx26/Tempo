"""Reproducible CP-SAT benchmark (milestone 12). Run from backend/:

    uv run python benchmarks/scheduler_bench.py            # summary table
    uv run python benchmarks/scheduler_bench.py --json     # machine-readable

Each case is solved with the production settings (8 workers) and a fixed time limit; the
script reports the solver status, objective, wall time and whether the independent validator
accepts the plan. Deterministic inputs (no randomness).
"""

import json
import sys
import time as clock
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from tempo.scheduler.model import Demand, PlanningProblem
from tempo.scheduler.solver import solve
from tempo.scheduler.validate import validate_plan
from tempo.timeutil import Interval

TZ = ZoneInfo("Europe/Brussels")
START = date(2027, 2, 1)  # a Monday


@dataclass(frozen=True)
class Case:
    name: str
    weeks: int
    subjects: int
    hours_each: int
    classes_per_day: int


CASES = [
    Case("2w-4s", 2, 4, 6, 2),
    Case("4w-6s", 4, 6, 10, 2),
    Case("8w-8s", 8, 8, 14, 2),
]


def problem(case: Case) -> PlanningProblem:
    days = case.weeks * 7
    availability, busy = [], []
    for offset in range(days):
        day = START + timedelta(days=offset)
        availability.append(
            Interval(
                datetime.combine(day, time(8), tzinfo=TZ),
                datetime.combine(day, time(21), tzinfo=TZ),
            )
        )
        if day.weekday() < 5:
            for index in range(case.classes_per_day):
                begin = datetime.combine(day, time(9 + 4 * index), tzinfo=TZ)
                busy.append(Interval(begin, begin + timedelta(hours=2)))
    demands = []
    begin = datetime.combine(START, time(0), tzinfo=TZ)
    for index in range(case.subjects):
        target_day = START + timedelta(days=days - 1 - (index % 3) * 5)
        demands.append(
            Demand(
                f"t{index}",
                f"subject{index}",
                case.hours_each * 60,
                30,
                90,
                begin,
                datetime.combine(target_day + timedelta(days=1), time(0), tzinfo=TZ),
                allowed=tuple(availability),
            )
        )
    return PlanningProblem(
        horizon=Interval(begin, datetime.combine(START + timedelta(days=days), time(0), tzinfo=TZ)),
        timezone=TZ,
        busy=busy,
        demands=demands,
    )


def run(limit: float) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for case in CASES:
        p = problem(case)
        began = clock.perf_counter()
        result = solve(p, time_limit_seconds=limit)
        elapsed = clock.perf_counter() - began
        rows.append(
            {
                "case": case.name,
                "status": result.status.value,
                "solver": result.solver_status,
                "seconds": round(elapsed, 2),
                "sessions": len(result.sessions),
                "unplanned": sum(result.unplanned_minutes.values()),
                "deadline_misses": len(result.deadline_misses),
                "objective": result.objective,
                "valid": validate_plan(p, result) == [],
            }
        )
    return rows


def compare_hints(limit: float) -> list[dict[str, object]]:
    base = problem(CASES[0])
    prior = solve(base, time_limit_seconds=max(5, limit), workers=1)
    if not prior.sessions:
        raise RuntimeError("benchmark needs a previously published plan")
    first = prior.sessions[0]
    unavailable = [*base.busy, first.interval]
    availability = list(base.demands[0].allowed or ())
    disjoint = tuple(
        part
        for span in availability
        for part in (
            Interval(span.start, span.start + timedelta(hours=3)),
            Interval(span.end - timedelta(hours=4), span.end),
        )
    )
    training = Demand(
        "training",
        "Training",
        60,
        60,
        60,
        availability[1].start,
        availability[1].end,
        previous=(
            Interval(
                availability[1].start + timedelta(hours=3),
                availability[1].start + timedelta(hours=4),
            ),
        ),
        allowed=(Interval(availability[1].start, availability[1].end),),
    )

    def published(demands: list[Demand]) -> list[Demand]:
        return [
            replace(d, previous=tuple(s.interval for s in prior.sessions if s.demand == d.id))
            for d in demands
        ]

    previous = replace(base, demands=published(base.demands))
    cases = {
        "ancien planning": previous,
        "nouvelle indisponibilite": replace(previous, busy=unavailable),
        "fenetres disjointes": replace(
            previous,
            busy=unavailable,
            demands=[replace(d, allowed=disjoint) for d in previous.demands],
        ),
        "activite flexible": replace(
            previous, busy=unavailable, demands=[*previous.demands, training]
        ),
    }
    rows: list[dict[str, object]] = []
    for name, case in cases.items():
        for hints in (True, False):
            for _ in range(3):
                began = clock.perf_counter()
                result = solve(case, time_limit_seconds=limit, warm_start=hints)
                rows.append(
                    {
                        "case": name,
                        "hints": hints,
                        "seconds": round(clock.perf_counter() - began, 3),
                        "solver": result.solver_status,
                        "objective": result.objective,
                        "valid": validate_plan(case, result) == [],
                        "unplanned": sum(result.unplanned_minutes.values()),
                        "kept": len(
                            {(b.demand, b.start, b.end) for b in prior.sessions}
                            & {(b.demand, b.start, b.end) for b in result.sessions}
                        ),
                    }
                )
    return rows


if __name__ == "__main__":
    limit = float(next((a for a in sys.argv[1:] if a.replace(".", "").isdigit()), "10"))
    results = compare_hints(limit) if "--compare-hints" in sys.argv else run(limit)
    if "--json" in sys.argv:
        print(json.dumps(results, indent=2))
    else:
        for row in results:
            print(" | ".join(f"{k}={v}" for k, v in row.items()))
