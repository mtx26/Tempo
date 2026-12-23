# Run the benchmarks

Two benchmarks extend the tests; [ARCHITECTURE.md §12](../ARCHITECTURE.md#12-état-réel-et-recette)
keeps their reference measures (« Mesures de référence ») and their known limits. Both run from `backend/` in Linux bash. On Windows, use WSL.

## Trip chain fuzz

[`benchmarks/chain_fuzz.py`](../backend/benchmarks/chain_fuzz.py) replays the random draws and
checks of `tests/test_chain_fuzz.py` over more seeds, in parallel, without a database or MOTIS.

```bash
cd backend
uv run python -m benchmarks.chain_fuzz
uv run python -m benchmarks.chain_fuzz --seeds variants:542,extended:156  # only these seeds
```

By default it runs 4000 extended seeds, 3000 variants and the test's `fixed` (400) and
`activities` (150) seeds.

| Option | Effect | Default |
|---|---|---|
| `--extended N` | Extended seeds, from 0. | 4000 |
| `--variants N` | Variant seeds, from 0. | 3000 |
| `--processes N` | Parallel processes. | 4 |
| `--timeout S` | Seconds per seed before it is stopped and reported. | 120 |
| `--slice N` | Progress printed every N seeds. | 1000 |
| `--seeds family:seed,...` | Only these seeds; families `extended`, `variants`, `fixed` and `activities`. | all |

It reports as it goes any invalid plan, any repeated anchor, any invalid complete plan without
an unknown position and any seed that exceeds the timeout. A seed without a solution under the
load of the other processes is replayed on its own. The run fails (exit code 1) when a seed has
a problem or is still without a solution.

## Planner replay bench

[`benchmarks/replay_bench.py`](../backend/benchmarks/replay_bench.py) executes `replan` as in
production. It writes the planner's input to a disposable database on the test PostgreSQL
server, dropped at the end, and replays recorded MOTIS responses. The recordings
(`journeys-weekday.json`, `journeys-saturday.json`, `journeys-sunday.json`) are kept outside the
repository.

```bash
cd backend
export TEMPO_BENCH_REPLAY_DIR=<folder of the journeys-*.json files> TEMPO_TEST_DATABASE_URL=<test server>
uv run python -m benchmarks.replay_bench --seeds 0 --families tolerance,perturbation --runs 1  # trial
uv run python -m benchmarks.replay_bench                  # full pass: 30 and 20 s, 2 runs
uv run python -m benchmarks.replay_bench --reference      # reference: 120 s per solve, 1 run
uv run python -m benchmarks.replay_bench --summarize <results.jsonl>
```

| Option | Effect | Default |
|---|---|---|
| `--families a,b` | Situation families, named in `FAMILIES` of the script. | all |
| `--seeds 0,1` | Instances of the design benchmark, for the families `graines`, `tolerance`, `perturbation` and `fenetres-larges`. | all ten |
| `--feature-seeds 0,5` | Instances for the other families. | `0,5` |
| `--budgets 30,20` | CP-SAT seconds per solve, one pass per budget. | `30,20` |
| `--runs N` | Repetitions. | 2 |
| `--workers N` | CP-SAT workers. | 8 |
| `--reference [S]` | One run with this budget per solve, at least 120 s. | off |
| `--out FILE` | JSONL file of the results. | in the data folder |
| `--summarize FILE` | Only summarise an existing JSONL file. | off |

Measurements are written to the data folder: one JSONL line per planning run and a text summary
next to it. The bench measures `planning.planner.plan`: it reads the replayed travel profiles,
built before the timer starts as the worker builds them, and its budget covers the building of
the model and the solver, not the search for journeys. Each line also records the time spent in the travel tables and in CP-SAT. The
`fenetres-larges` family gives every flexible activity the whole horizon.
