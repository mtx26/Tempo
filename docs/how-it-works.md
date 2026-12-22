# How Tempo works

Tempo is a modular monolith: the Python package `tempo` in
[`backend/src/tempo`](../backend/src/tempo). Several containers run from the same image, plus a
MOTIS image. Import contracts in [`backend/pyproject.toml`](../backend/pyproject.toml) enforce the
module layers described in [ARCHITECTURE.md](../ARCHITECTURE.md) §3.

```mermaid
flowchart LR
  user((User)) -->|text or voice| lia["Lia<br/>home's assistant, separate"]
  user -->|text| claude["Claude<br/>MCP client"]
  user -->|reads| ha["Home Assistant<br/>Tempo integration"]
  lia <-->|"/mcp: instructions, tools, turn"| api
  claude <-->|"/mcp: reads, previews"| api
  services["coachbox<br/>separate service"] -->|"/v1/operations"| api
  ha <-->|"plan, GPS, zones"| api
  subgraph backend["Tempo backend (Docker)"]
    api["FastAPI API<br/>operation catalog"]
    worker["Worker<br/>no LLM"]
    solver["OR-Tools CP-SAT<br/>in-process"]
    db[("PostgreSQL 16")]
    motis["MOTIS<br/>routing and geocoding"]
    relay["GTFS-RT relay"]
    updater["Routing data updater"]
  end
  api --> solver
  worker --> solver
  api <--> db
  worker <--> db
  api --> motis
  worker --> motis
  relay -->|real-time feeds| motis
  updater -->|"GTFS and OSM snapshots"| motis
  portal["Belgian Mobility<br/>open data portal"] --> relay
  portal --> updater
  osm["OpenStreetMap extracts"] --> updater
  ical["University iCal feed"] --> worker
```

## Components

| Component | Role |
|---|---|
| **API** (FastAPI, `python -m tempo.api`) | Authenticated HTTP API. Every business read and change goes through one typed operation catalog (`tempo.assistant.catalog`), shared by the conversation, Home Assistant and connected services; Home Assistant's technical paths (`/v1/location`, `/v1/zones`, `/v1/calendars`, `/v1/ics` (until the switch to calendars), `/v1/status`, `/v1/diagnostics`) are separate. `/health` is public. The `/v1/` paths and `/mcp` need the client's own token ([which token opens what](configuration.md#server-settings)). `/mcp` serves Lia and Claude. Two optional read-only iCalendar feeds under `/calendar/` serve a phone calendar: « Planning Tempo » (what Tempo creates, never an imported class) and « Trajets Tempo » (one event per trip, with its lines and stops, linked to its activity). |
| **PostgreSQL 16** | Single source of truth: activities, places, scheduling conditions, published plans, proposals and the drafts of pending requests, notifications and job state. Home Assistant stores no planning data. Alembic migrations manage the schema ([database migrations](operations.md#database-migrations)). |
| **OR-Tools CP-SAT** | Runs inside the API and the worker. **One** constraint model places study and every flexible activity around fixed events and mandatory travel, using MOTIS travel times, over a rolling horizon of 14 days by default. An independent validator checks the plan before it is published. Time limit: 30 s in the worker, 20 s for a request from the conversation. |
| **MOTIS** ([image](container-images.md)) | Self-hosted door-to-door routing on Belgian GTFS timetables and OpenStreetMap, plus local geocoding for address search. Real-time data for SNCB, TEC and De Lijn arrive through the GTFS-RT relay; STIB is routed on its static GTFS only. GPS coordinates never go to an external routing service. Details: [routing](routing.md). |
| **GTFS-RT relay** (`python -m tempo.transport.rt_relay`) | Polls the Belgian Mobility real-time feeds within the portal quota and serves them to MOTIS on the internal network (port 8090, never published). |
| **Routing data updater** (`python -m tempo.transport.gtfs_update`) | Downloads and validates the GTFS timetables of the Belgian Mobility portal and the OpenStreetMap extracts, from which MOTIS builds its graph ([updates](operations.md)). |
| **Worker** (`python -m tempo.worker`) | Runs without any language model: iCal synchronisation (also at its next round for a new URL), recurring series, travel profiles, replanning, reminders, the departure check against the phone position and real-time data, and [data retention](operations.md#data-retention) (intervals: [server settings](configuration.md#server-settings)). Each job records its state in the `job_run` table. |
| **Lia** (separate project, [mtx26/Lia](https://github.com/mtx26/Lia)) | The home's assistant in Home Assistant, and the conversation layer. Lia calls its model, keeps the history and drives Tempo through `/mcp`, where Tempo serves the instructions, the tools and the state of the turn ([interactions](#how-the-components-interact)). Tempo itself calls no model. |
| **Claude** (MCP client) | Reads the plan through `/mcp` and prepares changes, which wait as a preview until you confirm them to Claude ([Confirm a change](usage.md#confirm-a-change)). |
| **Home Assistant integration** ([`custom_components/tempo`](../custom_components/tempo)) | Read-only calendars « Planning » and « Trajets », a read-only task list, sensors and notifications. Details: [reference](home-assistant-reference.md). |
| **coachbox** (separate service) | Reads the coach's e-mails and writes the training sessions through the API like any [connected service](connected-services.md). Tempo itself reads no mailbox. Moodle deadlines stay out of Tempo: moodlebox shows them in Home Assistant, and Lia creates a task when you ask for time. |

## How the components interact

A conversation turn runs every change for real, then previews it and rolls it back. Tempo's MCP
server gives Lia its instructions and the catalog operations as tools; Lia's model answers with
tool calls, which Tempo checks against strict schemas and runs through the business rules.

```mermaid
sequenceDiagram
  actor User
  participant Lia
  participant API as Tempo API (/mcp)
  participant Planner as Planner (CP-SAT, MOTIS times)
  participant DB as PostgreSQL
  User->>Lia: request, in words
  Lia->>API: start_turn (the message)
  loop each tool call chosen by Lia's model
    Lia->>API: catalog operation
    API->>API: check the schema and the business rules, run it
    API-->>Lia: real result
  end
  Lia->>API: end_turn (the model's answer)
  API->>Planner: replan with the changes
  Planner-->>API: plan checked by the validator
  API->>DB: roll the changes back, save the request with that plan
  API-->>Lia: reply with the preview
  Lia-->>User: preview, asks for agreement
  User->>Lia: « oui »
  Lia->>API: decide_proposal, in the next turn
  API->>DB: replay the changes, publish the previewed plan
```

Outside a conversation, the worker replans and publishes the plan itself. Home Assistant polls
the backend for the plan, the remaining work, proposals and notifications. It pushes the GPS
position of the phone's configured `device_tracker` to `/v1/location`, the zones chosen as
known places to `/v1/zones` and the events of the ticked calendars to `/v1/calendars`.

## Activities and the plan

- Study, tasks, training, competitions, outings and personal events are a single kind of data,
  the activity, planned as one block or in sessions.
- Each plan item (an activity session, a trip) keeps its identifier from one computation to the
  next.
- Past sessions stay displayed with their state: done, partial or missed.
- A trip takes time from the moment you actually need to leave. For an 8:20 bus with a
  five-minute walk to the stop, the trip starts at 8:15. The time before that departure stays
  available, including after a commitment while you wait for the return trip.

## Core rules

- **Conversation only.** You change the plan only by talking to Lia or Claude. Home Assistant
  displays the plan and holds the technical setup; it has no business buttons or forms.
  [Connected services](connected-services.md) write only their own items, through the same
  operations as the conversation.
- **Preview first.** Every change, even a single creation, is shown as a preview and applied only
  when you confirm it ([Confirm a change](usage.md#confirm-a-change)).
- **Nothing invented.** Tempo uses only the times, durations, places, coordinates, trips and
  results it actually has, and says when a plan is partial. Its explanations (why something is
  or is not planned, what changed, source status, history) rest on real results only.
- **Fixed and flexible.** Classes and exams from the university iCal feed are fixed. The feed is
  authoritative: its changes and cancellations apply without duplicates. Competitions and fixed
  appointments never move. Study, tasks, training and outings are flexible. A personal event is
  fixed or flexible, all-day or multi-day, recurring with exceptions, with or without a place.
- **Deadlines.** Nothing is scheduled after a deadline without your approval. Work is split
  into sessions of 60 to 120 minutes by default, spread regularly until the deadline. When work
  does not fit, Lia proposes a new deadline and simulates it; it applies only if you agree. You
  report the minutes actually worked.
- **Scheduling conditions.** One kind of rule: wanted or avoided, strict or weighted, for
  everything, a category or one activity, permanent or temporary.
- **Stability.** Replanning preserves the existing schedule. A global reorganisation happens
  only on explicit request. Fixed, locked and started items never move; anything else can move,
  including today.
- **Presence.** You are at your residence (base places in any rhythm, or a planned stay) except
  during outings. Known places are the Home Assistant zones chosen in the integration options
  and the places you name in the conversation. The real position comes only from the configured
  phone tracker.
- **Trips.** Trips between consecutive commitments are mandatory and direct. Itineraries are
  door to door, by arrival deadline, earliest departure or time window, with preferred or
  avoided lines and modes and a maximum journey time (3 hours by default).
- **Way back.** When a place is over (an activity or a planned place), Tempo sends you back to
  where you should be (the planned place in force, else your residence) if you can stay there
  at least an hour and a half before leaving for the next place, margins included. Otherwise
  the trip goes straight to the next place. After the last place of the evening you always go
  back, and the next day starts from there.
- **Reminders and alerts.** Reminders relative to an item, one live notification per trip
  (opened 60 minutes before the advised departure by default, it rings only when it opens or
  gets more urgent), disruption and conflict alerts.
- **Autonomy.** Synchronisation, planning, trips, reminders and the departure check never
  depend on a language model. If Lia's model is unavailable, Lia says so and nothing changes:
  no request is prepared or decided.
