# Container image contract

The production stack (with coachbox, Lia, their secrets, upgrades and rollbacks) is kept outside
this repository. This repository publishes the images and states what they read; a stack needs
nothing else.

## Images

| Image | Content |
|---|---|
| `ghcr.io/mtx26/tempo-backend` | The Tempo backend: API, worker, migrations, real-time relay and routing data update. |
| `ghcr.io/mtx26/tempo-routing` | The official MOTIS v2.11.4 binary, pinned by SHA-256, with [`routing/config/belgium.yml`](../routing/config/belgium.yml) as `/config/config.yml`. |

- When the checks pass on a push to `main`, CI
  ([`.github/workflows/ci.yml`](../.github/workflows/ci.yml)) publishes both images to GHCR,
  tagged `sha-<short>` (the commit's first 7 characters).
- A `vX.Y.Z` tag adds the tags `X.Y.Z` and `latest` to these same images, without
  rebuilding them (see [releasing](releasing.md)).
- Stacks pin `X.Y.Z`. `latest` follows the last release; no stack uses it. The images are public.

## tempo-backend

| Command | Role | Port and health |
|---|---|---|
| `python -m tempo.db upgrade` | Upgrades the database schema to the image's head. | One-shot. |
| `python -m tempo.db downgrade <revision>` | Rolls the schema back to `<revision>` (four digits). Run it with the **newer** image, the only one that knows its migrations, before switching back to the older version. | One-shot. |
| `python -m tempo.api` | The API (the image's default command). | Port 8000, `GET /health`. |
| `python -m tempo.worker` | The worker. Touches `/tmp/tempo-worker.alive` after each scheduling round: a health check fails when the file gets old. | No port. |
| `python -m tempo.transport.rt_relay` | The GTFS-RT relay. Keeps its request log in `TEMPO_RELAY_STATE_FILE`. | Port 8090, `GET /health`. |
| `python -m tempo.transport.gtfs_update <folder> [belgium\|brussels]` | Writes the routing data and `READY` into the folder shared with `tempo-routing`. Region `belgium` by default. | One-shot. |

- Every command runs with a read-only root filesystem and a writable `/tmp`, as the user
  `tempo` (uid 10002), which owns `/state` and `/routing-input`.
- Concurrent `python -m tempo.db` runs are serialised by a PostgreSQL advisory lock. The effect
  of each revision and of its downgrade is in [database migrations](operations.md#database-migrations).
- Run `api`, `worker` and `rt-relay` as a single replica each.

### Settings

- `TEMPO_*` variables, or Docker secrets read from `/run/secrets/tempo_<setting>` (for example
  `tempo_database_url`), listed in [server settings](configuration.md#server-settings).
- The settings classes `tempo.config.Settings` (api), `tempo.worker.__main__.WorkerSettings`
  and `tempo.db.__main__.MigrationSettings` are part of the contract: a stack's own checks may
  read them from the image, so renaming them is a breaking change.
- The relay reads `tempo.transport.rt_relay.RelaySettings` (`TEMPO_RELAY_*` and the Belgian
  Mobility key).

## tempo-routing

- The default entry point is `/opt/motis/motis server`, for a graph already imported in `/data`.
- The production stack replaces it with `/opt/tempo/supervisor.sh`. The supervisor serves
  `/data/current`, imports a new graph when `/input/READY` (read-only, the output of
  `gtfs_update`) or its configuration changes, checked every `CHECK_SECONDS` (300 by default),
  and switches only on success (details in [operations](operations.md)).
- Port 8080, `GET /api/v1/health`.
- Runs as the user `motis` (uid 10001), which owns `/data`.
