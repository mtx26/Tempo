# Develop Tempo

This repository holds the Tempo backend (HTTP API, autonomous worker, database schema, planner,
routing setup and local development stack) and the Home Assistant integration. Commands are
written for Linux bash. On Windows, use WSL.

## Repository layout

| Path | Contents |
|---|---|
| [`backend/`](../backend) | Python package `tempo` (FastAPI API, worker, scheduler, transport, synchronisation), tests, [benchmarks](benchmarks.md), scripts, `Dockerfile`. |
| [`routing/`](../routing) | MOTIS image (`Dockerfile`); configurations `config/brussels.yml` (test region) and `config/belgium.yml` (national); `scripts/supervisor.sh`, the graph supervisor ([operations](operations.md)), and its test `tests/supervisor.sh`, run inside the routing image against the Brussels graph. Local geocoding (`geocoding: true`) powers address search. |
| [`deploy/`](../deploy) | `compose.dev.yml` (the [development stack](local-stack.md#development-stack)) and its secret helper script; `field-bench/`, Tempo on a simulated clock ([field bench](field-bench.md)). The production stack is not in this repository: it runs the published images ([container image contract](container-images.md)). |
| [`.github/workflows/`](../.github/workflows) | CI: format, lint, type checks, tests, dependency audit, image publication and releases. |
| [`.claude/`](../.claude), [`.agents/`](../.agents) | Development agents, skills and hooks (see [Static analysis and development agents](#static-analysis-and-development-agents)). |
| [`custom_components/tempo/`](../custom_components/tempo), [`hacs.json`](../hacs.json) | Home Assistant integration, at the root of the repository, where HACS looks for it. |
| [`homeassistant/`](../homeassistant) | Development project of the integration: tests, `pyproject.toml`, `uv.lock`, brand script. |
| [`docs/`](.) | This documentation. |

## Prerequisites

- [`uv`](https://docs.astral.sh/uv/). It installs, if needed, the Python each project asks for:
  3.13 for the backend, 3.14.2 or later (below 3.15) for the integration.
- Docker Engine with the Compose plugin, for MOTIS and the development stack.
- For routing data: a Belgian Mobility Standard key
  ([server settings](configuration.md#server-settings)).
- Optional: a calendar of courses in Home Assistant, ticked in the integration
  [options](home-assistant.md#options).

## Tests and quality checks

### Backend

```bash
cd backend
uv sync
# Disposable PostgreSQL for the tests: keep it running, it prints TEMPO_TEST_DATABASE_URL
uv run --no-project --python 3.12 --with pgserver python scripts/dev_postgres.py .pgdata
# In another terminal, from backend/
uv run ruff format --check . && uv run ruff check . && uv run mypy src tests
uv run --group analysis lint-imports
PGTZ=UTC TEMPO_TEST_DATABASE_URL=... uv run pytest -q --cov=tempo
```

`dev_postgres.py` runs with Python 3.12 because `pgserver` ships wheels for it. It listens on
`127.0.0.1` only. If it times out after an abrupt stop, PostgreSQL often starts anyway on the
displayed port (see `.pgdata/log`).

`PGTZ=UTC` gives the tests UTC sessions, as in CI. The disposable server takes the time zone
of the machine: without it, two tests of `test_agreed_preview.py` that compare published times
as text fail on a machine that is not in UTC.

The coverage threshold (90 %) is `fail_under` in `[tool.coverage.report]` of
[`backend/pyproject.toml`](../backend/pyproject.toml). It applies to every `pytest --cov` run:
run a subset of the tests without `--cov`.

Optional test variables. Without them, the tests concerned are **skipped with their reason**,
never silently passed:

| Variable | Enables |
|---|---|
| `TEMPO_TEST_MOTIS_URL` | Tests against the Brussels MOTIS, for example `http://127.0.0.1:18080` ([local MOTIS](local-stack.md#local-motis)). |
| `TEMPO_TEST_MOTIS_BE_URL` | Tests against a national MOTIS, for example `http://127.0.0.1:18081` ([development stack](local-stack.md#development-stack)). |
| `TEMPO_TEST_BMC_KEY` | Tests against the real Belgian Mobility gateway. Each run spends 3 requests of the key's quota. |
| `TEMPO_TEST_POSTGRES_CONTAINER` | PostgreSQL restart test. It needs a dedicated Docker container named `tempo-audit-…`, published on a fixed local port and used as `TEMPO_TEST_DATABASE_URL`; the test restarts it, so it runs alone (skipped with several xdist workers). |
| `TEMPO_TEST_COACHBOX_REPO` | Contract test of the real coachbox client: path of a checkout of the `coachbox` repository. |

The contract test of the Home Assistant integration
([`test_ha_contract.py`](../backend/tests/integration/test_ha_contract.py)) runs the real client
of `custom_components/tempo` against the real backend. It only needs
`TEMPO_TEST_DATABASE_URL`.

The conversation corpus (`test_assistant.py`, `test_assistant_characterization.py`,
`test_turn_protocol.py`, part of `test_review_gaps.py`) runs through Lia's own loop
([`tests/integration/lia_pilot.py`](../backend/tests/integration/lia_pilot.py)) with a scripted
model. Lia is a development dependency, pinned to a release tag in `[tool.uv.sources]` of
`backend/pyproject.toml`: `uv sync` installs it from the public `mtx26/Lia` repository. The
images do not contain it.

### Continuous integration

[`ci.yml`](../.github/workflows/ci.yml) runs on pushes to `main`, on pull requests and on manual
runs:

1. Ruff format and lint, mypy, the import contracts.
2. `pip-audit` on the locked dependencies. It skips Lia itself (a git dependency, not on PyPI);
   Lia's PyPI dependencies are audited.
3. pytest on the production's PostgreSQL 16 image, in six parallel jobs that each run one test in
   six (`pytest --shard 1/6`, [`tests/conftest.py`](../backend/tests/conftest.py)), then at least
   90 % coverage by the six together. The Home Assistant contract test and the conversation
   corpus are included.
4. On a pull request, both images are built without being published, and every module of the
   backend loads in its image: a dependency declared only for development is missing there.

Image publication and releases: [container image contract](container-images.md) and
[releasing](releasing.md).

## Home Assistant integration

The integration's development project is [`homeassistant/`](../homeassistant). It pins Home
Assistant through `pytest-homeassistant`, Home Assistant's own test plugin (the version in
[`homeassistant/pyproject.toml`](../homeassistant/pyproject.toml)). Run the checks on Linux or
WSL: Home Assistant does not import on Windows.

```bash
cd homeassistant
uv sync
uv run ruff check . ../custom_components
uv run ruff format --check . ../custom_components
uv run mypy              # strict, on ../custom_components/tempo
uv run pytest
```

- [`tests/test_metadata.py`](../homeassistant/tests/test_metadata.py) covers the hassfest and
  HACS rules that can be checked locally: manifest (with the same version as the backend),
  `hacs.json`, translation parity, absence of business services and buttons, and brand image
  sizes.
- `uv run python scripts/make_brand.py` generates the brand icons in
  [`custom_components/tempo/brand/`](../custom_components/tempo/brand).
- Ruff targets Python 3.13 for the integration: the backend's contract test loads
  `custom_components/tempo/api.py` and `const.py` with the backend's Python.
- The [Validate](../.github/workflows/validate.yml) workflow runs hassfest, the HACS action,
  Ruff, mypy and pytest on pushes to `main`, on pull requests, weekly and on demand.
- The backend's CI runs the contract test against the integration's real client (see
  [Backend](#backend)). A disposable, real Home Assistant can be driven against the development
  stack: see the [real Home Assistant acceptance test](local-stack.md#real-home-assistant-acceptance-test).

## Static analysis and development agents

```bash
# From the repository root: complexity (radon, complexipy), duplication (jscpd through npx),
# dead code (vulture), dependencies (deptry), import contracts (import-linter), coupling, hotspots.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --label before-x
# After the change; --coverage adds pytest with branch coverage.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --compare before-x
```

Results are written to `.analysis/<label>/` (ignored by Git). Without `npx`, the duplication
measure is skipped. The import contracts (`[tool.importlinter]` in `backend/pyproject.toml`, run
with the quality checks above) transcribe ARCHITECTURE.md §3.

Claude Code loads:

- the specialised agents from `.claude/agents/`;
- the skills from `.claude/skills/` (`/audit`, `/design-architecture`, `/refactor`, `/validate`,
  `/metrics` and others);
- the hooks from `.claude/settings.json`: Ruff after each backend Python edit, Ruff and mypy at
  the end of each turn, and a background refresh of the Graphify graph.

The rules shared by Claude Code and Codex are in [AGENTS.md](../AGENTS.md). The
[Superpowers](https://github.com/obra/superpowers) plugin, installed per user for Claude Code
and Copilot, provides the brainstorming, planning, TDD and debugging workflows: specs and plans
go to `docs/superpowers/`, working files to `.superpowers/` (ignored by Git).
