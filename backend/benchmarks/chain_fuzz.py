"""Random chains of journeys on many seeds (ARCHITECTURE.md §12 « Correctif de chaîne »): the
draws and checks of ``tests/test_chain_fuzz.py`` (never invalid, no anchor repeated, a plan said
complete valid with no place unknown), in parallel. Run from backend/:

    uv run python -m benchmarks.chain_fuzz                  # 4000 extended seeds, 550 current
    uv run python -m benchmarks.chain_fuzz --extended 8000 --processes 4
    uv run python -m benchmarks.chain_fuzz --seeds 156,2237 # extended draws of those seeds

Prints the statuses of each family and every seed with a problem. A seed without solution (the
solver's budget under the load of the other processes) is played again alone; those still
without solution are listed.
"""

import argparse
import sys
from collections import Counter
from multiprocessing import Pool

from tempo.planning.engine import OutcomeStatus
from tests.test_chain_fuzz import extended, instance, problems


def _run(job: tuple[str, int]) -> tuple[str, int, OutcomeStatus, list[str]]:
    family, seed = job
    drawn = extended(seed) if family == "extended" else instance(seed, family == "activities")
    return family, seed, *problems(drawn)


def main() -> int:
    parser = argparse.ArgumentParser(description="Random chains of journeys on many seeds")
    parser.add_argument("--extended", type=int, default=4000, help="extended seeds from 0")
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--seeds", help="only these extended seeds (comma-separated)")
    args = parser.parse_args()
    if args.seeds:
        jobs = [("extended", int(seed)) for seed in args.seeds.split(",")]
    else:
        jobs = [("extended", seed) for seed in range(args.extended)]
        jobs += [("fixed", seed) for seed in range(400)]
        jobs += [("activities", seed) for seed in range(1000, 1150)]
    with Pool(args.processes) as pool:
        results = pool.map(_run, jobs, chunksize=8)
    again = [(f, s) for f, s, status, _ in results if status is OutcomeStatus.NO_SOLUTION]
    alone = {(f, s): (status, wrong) for f, s, status, wrong in map(_run, again)}
    statuses: dict[str, Counter[str]] = {}
    wrong_seeds = 0
    for family, seed, status, wrong in results:
        status, wrong = alone.get((family, seed), (status, wrong))
        statuses.setdefault(family, Counter())[status.value] += 1
        if wrong:
            wrong_seeds += 1
            print(f"{family} {seed} {status.value}: {wrong[:3]}")
    for family, counts in statuses.items():
        print(family, dict(counts))
    still = [
        f"{f}:{s}" for (f, s), (status, _) in alone.items() if status is OutcomeStatus.NO_SOLUTION
    ]
    print(f"played again alone: {len(again)}, still without solution: {' '.join(still) or 0}")
    print(f"seeds with a problem: {wrong_seeds}")
    return 1 if wrong_seeds else 0


if __name__ == "__main__":
    sys.exit(main())
