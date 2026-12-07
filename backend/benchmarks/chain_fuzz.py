"""Random chains of journeys on many seeds (ARCHITECTURE.md §12 « Correctif de chaîne »): the
draws and checks of ``tests/test_chain_fuzz.py`` (never invalid, no anchor repeated, a plan said
complete valid with no place unknown), in parallel. Run from backend/:

    uv run python -m benchmarks.chain_fuzz        # 4000 extended, 3000 variants, 550 current
    uv run python -m benchmarks.chain_fuzz --extended 8000 --variants 0 --processes 6
    uv run python -m benchmarks.chain_fuzz --seeds extended:156,variants:542  # those only

Prints every seed with a problem as it comes, the progress every ``--slice`` seeds, then the
statuses of each family. A seed that runs longer than ``--timeout`` seconds is stopped and
reported. A seed without solution (the solver's budget under the load of the other processes)
is played again alone; those still without solution are listed and fail the run (exit 1), as
a seed with a problem does.
"""

import argparse
import signal
import sys
from collections import Counter
from collections.abc import Callable
from multiprocessing import Pool
from types import FrameType

from tempo.planning.engine import OutcomeStatus
from tests.test_chain_fuzz import Draw, extended, instance, problems, variants

FAMILIES: dict[str, Callable[[int], Draw]] = {
    "extended": extended,
    "variants": variants,
    "fixed": lambda seed: instance(seed, False),
    "activities": lambda seed: instance(seed, True),
}
NO_SOLUTION = OutcomeStatus.NO_SOLUTION.value


def _expired(signum: int, frame: FrameType | None) -> None:
    raise TimeoutError


def _run(job: tuple[str, int, int]) -> tuple[str, int, str, list[str]]:
    family, seed, timeout = job
    signal.signal(signal.SIGALRM, _expired)
    signal.alarm(timeout)
    try:
        status, wrong = problems(FAMILIES[family](seed))
    except TimeoutError:
        return family, seed, "timeout", [f"still running after {timeout} s"]
    finally:
        signal.alarm(0)
    return family, seed, status.value, wrong


def main() -> int:
    parser = argparse.ArgumentParser(description="Random chains of journeys on many seeds")
    parser.add_argument("--extended", type=int, default=4000, help="extended seeds from 0")
    parser.add_argument("--variants", type=int, default=3000, help="variant seeds from 0")
    parser.add_argument("--processes", type=int, default=4)
    parser.add_argument("--timeout", type=int, default=120, help="seconds per seed")
    parser.add_argument("--slice", type=int, default=1000, help="progress every N seeds")
    parser.add_argument("--seeds", help="only these family:seed (comma-separated)")
    args = parser.parse_args()
    if args.seeds:
        jobs = [(job.split(":")[0], int(job.split(":")[1])) for job in args.seeds.split(",")]
    else:
        jobs = [("extended", seed) for seed in range(args.extended)]
        jobs += [("variants", seed) for seed in range(args.variants)]
        jobs += [("fixed", seed) for seed in range(400)]
        jobs += [("activities", seed) for seed in range(1000, 1150)]
    results: dict[tuple[str, int], tuple[str, list[str]]] = {}
    with Pool(args.processes) as pool:
        timed = [(f, s, args.timeout) for f, s in jobs]
        for family, seed, status, wrong in pool.imap_unordered(_run, timed, chunksize=4):
            results[family, seed] = status, wrong
            if wrong:
                print(f"{family} {seed} {status}: {wrong[:3]}", flush=True)
            if len(results) % args.slice == 0:
                print(f"... {len(results)}/{len(jobs)}", flush=True)
    again = [job for job, (status, _) in results.items() if status == NO_SOLUTION]
    for family, seed, status, wrong in map(_run, [(f, s, args.timeout) for f, s in again]):
        results[family, seed] = status, wrong
        if wrong:
            print(f"{family} {seed} {status} (alone): {wrong[:3]}", flush=True)
    statuses: dict[str, Counter[str]] = {}
    for (family, _), (status, _) in results.items():
        statuses.setdefault(family, Counter())[status] += 1
    for family, counts in statuses.items():
        print(family, dict(counts))
    still = [f"{f}:{s}" for (f, s), (status, _) in results.items() if status == NO_SOLUTION]
    wrong_seeds = sum(1 for _, wrong in results.values() if wrong)
    print(f"played again alone: {len(again)}, still without solution: {' '.join(still) or 0}")
    print(f"seeds with a problem: {wrong_seeds}")
    return 1 if wrong_seeds or still else 0


if __name__ == "__main__":
    sys.exit(main())
