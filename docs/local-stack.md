# Run Tempo locally

Run MOTIS, the full Tempo stack and a disposable Home Assistant on your machine, with
development data only. Every port is published on `127.0.0.1`. Commands run from the repository
root in Linux bash. On Windows, use WSL. The tools are listed in the
[development guide](development.md).

The Belgian Mobility key is mandatory: put it in `deploy/secrets/tempo_bmc_partner_key`
(`deploy/secrets/` is ignored by Git). What the key gives access to and its quota are in the
[server settings](configuration.md#server-settings).

## Local MOTIS

The Brussels test region (STIB and SNCB, Brussels OpenStreetMap extract) is small enough for a
quick import. It serves the tests that read `TEMPO_TEST_MOTIS_URL`.

```bash
export TEMPO_BMC_PARTNER_KEY="$(cat deploy/secrets/tempo_bmc_partner_key)"
(cd backend && uv run python -m tempo.transport.gtfs_update ../routing/data/brussels brussels)
docker build -t tempo-routing:v2.11.4 routing
V="$(cat routing/data/brussels/READY)"
docker run --rm --memory 6g \
  -v "$PWD/routing/data/brussels/snapshots/$V:/input:ro" \
  -v "$PWD/routing/config/brussels.yml:/config/config.yml:ro" \
  -v tempo-routing-brussels:/data tempo-routing:v2.11.4 import -c /config/config.yml -d /data/brussels
docker run -d --name tempo-motis-brussels --memory 4g \
  -p 127.0.0.1:18080:8080 -v tempo-routing-brussels:/data tempo-routing:v2.11.4 server -d /data/brussels
```

`gtfs_update` writes a versioned snapshot under `routing/data/<region>/snapshots/` and its
version to `READY` (`routing/data/` is ignored by Git). MOTIS then answers on
`http://127.0.0.1:18080`.

**Expired data.** GTFS feeds cover a limited period. Rerun `gtfs_update`, then the import (the
tool is described in [operations](operations.md)). How Tempo behaves outside the validity window
is explained in [routing](routing.md).

**National graph.** The development stack serves the national graph (every operator,
OpenStreetMap Belgium) from the external Docker volume `tempo-routing-belgium`
(`server -d /data/belgium`). Import it with the same commands, with the region `belgium`, the
configuration `routing/config/belgium.yml`, the volume `tempo-routing-belgium` and
`-d /data/belgium`.

Both MOTIS configurations read real-time data only through the relay
(`python -m tempo.transport.rt_relay`, port 8090, host `tempo-rt-relay`), which the development
stack runs. Never publish the relay: it spends the portal quota of your key.

## Development stack

```bash
docker build -t tempo-backend:dev backend
docker build -t tempo-routing:v2.11.4 routing
python3 deploy/make_dev_secrets.py              # secrets in deploy/secrets/ (ignored by Git)
docker compose -f deploy/compose.dev.yml up -d
```

[`deploy/compose.dev.yml`](../deploy/compose.dev.yml) starts:

| Service | Role | Local address |
|---|---|---|
| `postgres` | Database. | none |
| `migrate` | `python -m tempo.db upgrade`, before `api` and `worker`. | none |
| `api` | HTTP API. | `http://127.0.0.1:18000` |
| `worker` | Autonomous worker. | none |
| `rt-relay` | Real-time relay. | none |
| `routing` | National MOTIS. | `http://127.0.0.1:18081` |

- `make_dev_secrets.py` writes the PostgreSQL password, the database URL and the Home Assistant
  token (`tempo_ha_token`) once; rerunning it keeps the existing files. The Belgian Mobility key
  is not generated.
- The stack also needs the `tempo-routing-belgium` volume (see [Local MOTIS](#local-motis)).
- The national MOTIS on `http://127.0.0.1:18081` serves the tests that read
  `TEMPO_TEST_MOTIS_BE_URL`.
- For the university timetable, add it to Home Assistant as a calendar and tick it in the
  integration [options](home-assistant.md#options).
- Lia is not part of the development stack.
- The `front` network, needed for the local ports, gives `api` and `routing` outbound Internet
  access.

## Real Home Assistant acceptance test

A disposable, real Home Assistant (never your own instance) connected to the development stack
checks the config flow, the entities, the phone GPS and the task list. The conversation is
Lia's and is not tested here. It needs the secrets of the [development stack](#development-stack)
and starts only PostgreSQL, the migrations and the API. The script onboards Home Assistant, so
each run needs a fresh configuration folder.

```bash
docker build -t tempo-backend:dev backend
docker compose -f deploy/compose.dev.yml up -d postgres migrate api
CFG="$(mktemp -d)" && mkdir -p "$CFG/custom_components/tempo"
cp -r custom_components/tempo/. "$CFG/custom_components/tempo/"
printf 'default_config:\n' > "$CFG/configuration.yaml"
docker run -d --name tempo-ha-e2e --network tempo-dev_front \
  -p 127.0.0.1:18123:8123 -v "$CFG:/config" ghcr.io/home-assistant/home-assistant:2026.11.2
(cd backend && uv run python scripts/ha_e2e.py ../deploy/secrets/tempo_ha_token)  # prints "N/M checks passed"
docker rm -f tempo-ha-e2e
```

### Acceptance scenario

On the full stack (`docker compose -f deploy/compose.dev.yml up -d`, national MOTIS),
[`live_scenario.py`](../backend/scripts/live_scenario.py) checks through the public API:
stability, minimal moves, real trips, a task given a time under a fixed commitment left without
a slot and then placed once its time is removed, an explained partial plan, a direct trip between activities, and location. It
archives every task and creates and cancels test events: run it on development data only.

```bash
(cd backend && uv run python scripts/live_scenario.py ../deploy/secrets/tempo_ha_token)  # prints "N/M checks passed"
```
