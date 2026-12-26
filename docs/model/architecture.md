# Architectural model

How Tempo's code is split into modules (development view) and where it runs (physical view).
The components and their roles are described in [how Tempo works](../how-it-works.md); the
network and security rules of the deployment are in [ARCHITECTURE.md](../../ARCHITECTURE.md) §11.

## D02 — Backend packages

The Python package `tempo` (`backend/src/tempo`) is a modular monolith. An arrow is an import.
The layers are enforced by the import contracts of
[`backend/pyproject.toml`](../../backend/pyproject.toml) (`lint-imports` in CI): a package only
imports the packages below it, `api` and `worker` are independent of each other, and the worker
never imports `application` or `assistant`, so it runs without any conversation code. The arrows
to the two base packages are left out: every other package but `domain.ops` imports
`transport`, and `domain.models` is imported by `assistant`, `planning`, `sync`, `domain.ops`
and `db`. The utility modules `const`, `timeutil`, `config` and `logs` are left out too.

```mermaid
flowchart TB
  subgraph entry["Entry points"]
    api["api<br/>FastAPI, /mcp, /v1, /calendar"]
    worker["worker<br/>scheduling rounds"]
  end
  subgraph conv["Conversation"]
    application["application<br/>turns, requests, questions"]
    assistant["assistant<br/>operation catalog"]
  end
  subgraph plan["Planning"]
    planning["planning<br/>service, planner, proposals"]
    scheduler["scheduler<br/>CP-SAT model, validator"]
    sync["sync<br/>imported calendars"]
  end
  subgraph core["Rules and storage"]
    ops["domain.ops<br/>business rules"]
    db["db<br/>tables, store, migrations"]
  end
  subgraph base["Base packages"]
    transport["transport<br/>MOTIS, places, departures,<br/>relay, data update"]
    models["domain.models<br/>enums, value types"]
  end

  api --> application & assistant & planning & sync & db
  worker --> planning & ops & db
  application --> assistant & planning & ops & db
  assistant --> planning & scheduler & ops & db
  planning --> scheduler & ops & db
  sync --> db
  ops --> db
```

The Home Assistant integration (`custom_components/tempo`) is a separate package that reaches
the backend only through its HTTP client `api.py`: `coordinator.py` reads the plan for the
`calendar`, `todo` and `sensor` entities, the pushers `zones.py`, `calendars.py` and
`location.py` send Home Assistant's data, `page.py` (the Tempo page) and `calendar.py` pass on the
changes made by hand, and `notify_bridge.py` delivers Tempo's notifications
to the phones ([D24](behaviour.md#d24--sequence-of-the-home-assistant-integration)).

## D16 — Deployment

The production stack is kept outside this repository; it runs the two published images
([container image contract](../container-images.md)) as one Docker Swarm stack, with Lia and
coachbox, on the home server. The development stack
([`deploy/compose.dev.yml`](../../deploy/compose.dev.yml)) runs the same Tempo containers but the
routing data update.
PostgreSQL and the relay are never published; the API publishes one port on the server's local
network, and an optional Cloudflare tunnel publishes only `/calendar/` (ARCHITECTURE.md §11).
Claude reaches `/mcp` through the home's MCP gateway. The routing data and the MOTIS requests are
detailed in [routing](../routing.md).

```mermaid
flowchart LR
  subgraph phone["Phone"]
    companion["Home Assistant<br/>Companion app"]
    phonecal["Calendar app"]
  end
  subgraph server["Home server (Debian)"]
    ha["Home Assistant container<br/>Tempo integration"]
    subgraph stack["Docker Swarm stack"]
      api["api<br/>tempo-backend"]
      worker["worker<br/>tempo-backend"]
      migrate["migrate<br/>tempo-backend, one-shot"]
      db[("postgres<br/>PostgreSQL 16")]
      routing["routing<br/>tempo-routing, MOTIS"]
      relay["rt-relay<br/>tempo-backend"]
      update["routing-update<br/>tempo-backend, nightly"]
      lia["lia<br/>separate project"]
      coachbox["coachbox<br/>separate project"]
    end
  end
  subgraph internet["Internet"]
    claude["Claude<br/>MCP client"]
    portal["Belgian Mobility portal"]
    osm["Geofabrik OSM extract"]
  end

  companion <-->|"notifications, GPS"| ha
  phonecal -->|"tunnel: /calendar/ only"| api
  ha <-->|"published port, HA token"| api
  ha <-->|Assist| lia
  lia <-->|"/mcp, Lia token"| api
  claude <-->|"/mcp, Claude token"| api
  coachbox -->|"/v1/operations, coachbox token"| api
  api & worker & migrate --> db
  api & worker --> routing
  relay --> routing
  update -->|"shared folder, READY"| routing
  portal --> relay & update
  osm --> update
```
