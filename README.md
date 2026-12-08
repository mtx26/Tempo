# Tempo

Tempo is a self-hosted personal planner that you manage **only through conversation**, by text
or voice, in [Home Assistant](https://www.home-assistant.io/). It combines your university
timetable, study workload, tasks, sports training and competitions, personal events, places and
public transport into a single plan. It recomputes the plan automatically when something
changes and tells you when to leave.

This repository contains the backend (the HTTP API, the autonomous worker, the database schema,
the planner, the routing setup and the deployment files) and, since 0.11.0, the Home Assistant
integration (conversation agent, calendar, sensors, notifications, phone location):
`custom_components/tempo` at the root, where HACS looks for it, and its development project in
[`homeassistant/`](homeassistant) ([its README](homeassistant/README.md)). Up to 0.10.0 the
integration lived in [mtx26/tempo-homeassistant](https://github.com/mtx26/tempo-homeassistant).

> [!NOTE]
> The reference specification, [ARCHITECTURE.md](ARCHITECTURE.md), and the development rules,
> [AGENTS.md](AGENTS.md) (loaded by Claude Code through [CLAUDE.md](CLAUDE.md)), are written in
> French. ARCHITECTURE.md covers the product, the business rules, the architecture, the current
> status and the known gaps.

## Contents

- [Status](#status)
- [Architecture](#architecture)
- [Features](#features)
- [Using Tempo](#using-tempo)
- [Repository layout](#repository-layout)
- [Local development](#local-development)
- [Configuration](#configuration)
- [Observability](#observability)
- [Swarm deployment (Portainer)](#swarm-deployment-portainer)
- [Operations](#operations)
- [Data licenses](#data-licenses)
- [License](#license)

## Status

Tempo is functional and tested locally against a real PostgreSQL, a real MOTIS and a real Home
Assistant client. Version 0.9.0 runs in production since 2026-12-06; 0.10.0, released on
2026-12-07, is not deployed yet.

| Area | Status |
|---|---|
| Events, tasks, study planning, scheduling conditions, places, transport routing, combined planning, plan stability, conflicts, approvals, notifications, autonomous worker, explanations | **Implemented and tested.** Automated tests run on a real PostgreSQL 16, and on a real MOTIS where routing is involved. |
| Conversation (Gemini) | **Implemented, partially verified.** The tests use a simulated Gemini client. Real Gemini was exercised on 2026-11-26 on earlier conversation flows. The newer clarification tool selection has not been verified against real Gemini yet. |
| University timetable (iCal) | **Implemented, partially verified.** Tested on fixtures. The real university feed was validated locally on 2026-11-25. The worker runs in production since 2026-12-06 (0.9.0). |
| Coach sessions (coachbox) | **Implemented, partially verified.** The API path used by connected services is tested. coachbox itself (separate repository) is tested against simulated services. The real coachbox has not been tested against Tempo. It is deployed in production since 2026-12-06 (one replica, with 0.9.0). |
| Docker stack | **Run locally.** The full stack (PostgreSQL, migrations, API, worker, real-time relay, national MOTIS) has been started and used locally, including a backup and a restore drill against its database. |
| Home Assistant integration | **Implemented and tested.** Its tests use a simulated backend. A backend contract test runs the real integration client against the real backend. A disposable Home Assistant 2026.11.2 container was driven against the development stack. Installation through HACS in a real instance has not been verified yet. |
| Production | **Deployed.** 0.9.0 runs since 2026-12-06 (Swarm stack `tempo` in Portainer, worker active, coachbox 1/1); 0.10.0, released on 2026-12-07, is not deployed yet. Versions are tagged `vX.Y.Z` and CI publishes the container images to GHCR. The restore drill on the server is left to the owner. |

The detailed status, requirement by requirement and with the tests that prove each one, is in
[ARCHITECTURE.md §12](ARCHITECTURE.md#12-état-réel-et-recette).

## Architecture

Tempo is a modular monolith, the Python package `tempo` in [`backend/src/tempo`](backend/src/tempo).
It runs as several containers built from the same image, plus a MOTIS image. Import contracts in
[`backend/pyproject.toml`](backend/pyproject.toml) enforce the module layering described in
ARCHITECTURE.md §3.

```mermaid
flowchart LR
  user((User)) -->|text or voice| ha["Home Assistant<br/>Tempo integration"]
  coachbox["coachbox<br/>separate service"] -->|"/v1/operations"| api
  ha <-->|"conversation, plan, GPS"| api
  subgraph backend["Tempo backend (Docker)"]
    api["FastAPI API<br/>assistant and operation catalog"]
    worker["Worker<br/>no LLM"]
    solver["OR-Tools CP-SAT<br/>in-process"]
    db[("PostgreSQL 16")]
    motis["MOTIS<br/>routing and geocoding"]
    relay["GTFS-RT relay"]
    updater["Routing data updater"]
  end
  api <-->|tool calls| gemini["Gemini<br/>Vertex AI"]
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
  ical["University iCal feed"] --> worker
```

### Components

| Component | Role |
|---|---|
| **FastAPI** (`python -m tempo.api`) | Authenticated HTTP API. Every read and change goes through a single typed operation catalog (`tempo.assistant.catalog`), shared by the conversation, Home Assistant and connected services. `/health` is public. `/v1/status`, `/v1/diagnostics`, `/v1/conversation`, `/v1/operations`, `/v1/openapi.json`, `/v1/llm`, `/v1/ics` and `/v1/location` require the bearer token. `/calendar/<token>.ics` is an optional read-only iCalendar feed. |
| **PostgreSQL 16** | Single source of truth: activities, places, scheduling conditions, published plans, proposals, notifications, conversations and job state. Home Assistant never stores planning data. The schema is managed by Alembic migrations (`python -m tempo.db upgrade`). |
| **OR-Tools CP-SAT** | Runs inside the API and the worker. **One** constraint model places study and every flexible activity around fixed events and mandatory travel over a 14-day horizon. An independent validator checks the final plan before it is published. Time limit: 30 s in the worker, 20 s during a conversation. |
| **MOTIS** (v2.11.4, official binary pinned by SHA-256) | Self-hosted door-to-door routing on Belgian GTFS timetables and OpenStreetMap, plus local geocoding for address search. Real-time data for SNCB, TEC and De Lijn arrive through the GTFS-RT relay. STIB is routed on its static GTFS only. GPS coordinates are never sent to an external routing service. |
| **Gemini** on Google Cloud Vertex AI | Interprets the conversation only. It calls catalog operations as tools; the code validates each call and applies the business rules. The default model is `gemini-3.5-flash-lite`, selectable from Home Assistant. A conversation turn has a 60 s budget. If Gemini is unavailable, Tempo says so and changes nothing. |
| **Worker** (`python -m tempo.worker`) | Runs without the LLM: iCal synchronisation (every 30 min, and at its next round for a new URL), recurring series, travel profiles, replanning, reminders, departure check (every 2 min) and data retention. Job state is stored in the `job_run` table. |
| **GTFS-RT relay** (`python -m tempo.transport.rt_relay`) | Polls the Belgian Mobility real-time feeds within the portal quota and serves them to MOTIS on the internal network (port 8090, never published). |
| **Routing data updater** (`python -m tempo.transport.gtfs_update`) | Downloads GTFS timetables from the Belgian Mobility portal and OpenStreetMap extracts, validates them and replaces them atomically. The MOTIS supervisor then rebuilds the graph while the previous one keeps serving. |
| **Home Assistant integration** ([`custom_components/tempo`](custom_components/tempo), [README](homeassistant/README.md)) | Conversation agent, read-only calendar and task list, sensors, notifications, and the phone position from the configured `device_tracker`. |
| **coachbox** (separate service) | Reads the coach's e-mails and writes the training sessions through the API, like any connected service. Tempo itself reads no mailbox. |

### How the components interact

1. **Conversation.** You talk to the Tempo agent in Assist. The integration sends the text to
   `POST /v1/conversation` with the Assist conversation ID and an `Idempotency-Key`. The backend
   gives Gemini the conversation and the operation catalog. Gemini answers with tool calls,
   which the backend checks against strict schemas and runs through the domain rules.
2. **Preview and confirmation.** Every change, even a simple, isolated creation, is simulated,
   shown as a preview and rolled back. It is applied only when you confirm in the same thread.
3. **Planning.** CP-SAT places the flexible activities around fixed events, using MOTIS travel
   times. The validator checks the result, and the plan is published to PostgreSQL with stable
   item identifiers.
4. **Autonomy.** The worker keeps the plan up to date without the LLM. It synchronises the
   timetable, replans, computes travel profiles, sends reminders and checks departures against
   the phone position and real-time data.
5. **Display.** The integration polls the backend (every 60 s by default). It shows the plan as
   a read-only calendar, the remaining work as a read-only to-do list, plus sensors and
   notifications. It pushes the phone's GPS position to `/v1/location`.

## Features

- **Conversation as the only interface.** Create, move, cancel, lock or unlock items, report
  work done, decide on proposals, manage places, availability, preferences and reminders, and
  ask questions about the plan. There are no business buttons or forms.
- **University timetable.** Classes and exams synchronised from the university iCal feed are
  fixed. Changes and cancellations are applied without duplicates. Room names are mapped to
  buildings through aliases.
- **Study and tasks.** Workload per subject or task, with optional deadlines, split into
  sessions of 60 to 120 minutes by default and spread regularly until the deadline. Nothing is scheduled
  after a deadline without your approval. You report the minutes actually worked.
- **Sport.** Training sessions are flexible; competitions are fixed. The coach's sessions arrive
  through coachbox. A coach update to a session you protected becomes a proposal.
- **Personal events.** Fixed or flexible, all-day or multi-day, recurring with exceptions, with
  locations.
- **Scheduling conditions.** A single kind of rule: wanted or avoided, strict or weighted, for
  everything, a category or one activity, permanent or temporary.
- **Places and presence.** Known places and aliases, residences in any rhythm, planned stays, and
  the real GPS position, taken only from the configured phone tracker.
- **Transport.** Mandatory, direct trips between consecutive commitments. Door-to-door
  itineraries by arrival deadline, earliest departure or time window. Preferred or avoided
  lines and modes, maximum journey time.
- **Stability.** Replanning preserves the existing schedule. A global reorganisation happens
  only on explicit request. Fixed, locked and started items never move.
- **Reminders and alerts.** Reminders relative to an item, several departure reminders,
  disruption and conflict alerts.
- **Explanations.** Why something is or is not planned, what changed, source status and
  history, based only on real results.
- **Connected services.** Trusted services write their own items through the same operations
  as the conversation ([details](#connected-services-api)).
- **Phone calendar feed.** An optional, read-only iCalendar subscription to the published plan.

## Using Tempo

In Home Assistant, select the **Tempo** conversation agent in Assist and speak naturally. The
assistant is instructed to answer in French. Example requests, with English translations:

- « Prévois 15 heures de physique avant vendredi » (*plan 15 hours of physics before Friday*;
  nothing is scheduled after the deadline without your approval).
- « Dentiste jeudi à 14 h au centre-ville » (*dentist on Thursday at 2 pm in the city centre*);
  « Cinéma samedi soir, 2 h 30, quand ça m'arrange » (*cinema on Saturday evening, 2 h 30,
  whenever it suits me*).
- « Solfège tous les mardis à 19 h jusqu'à fin janvier » (*music theory every Tuesday at 7 pm
  until the end of January*); « Annule celui de la semaine prochaine » (*cancel next week's*);
  « À partir de février, c'est à 20 h » (*from February, it's at 8 pm*).
- « J'ai fait 45 minutes de physique » (*I did 45 minutes of physics*); « En fait c'était 30 »
  (*actually it was 30*); « Session terminée » (*session finished*).
- « Demain je dors chez papa » (*tomorrow I sleep at Dad's*); « Je ne suis pas disponible samedi
  matin » (*I'm not available on Saturday morning*: all activities); « Pas d'entraînement
  jeudi » (*no training on Thursday*: that category only); « Cette semaine, plutôt le soir pour
  le sport » (*this week, preferably evenings for sport*: a temporary preference that expires
  on its own).
- « J'alterne entre chez maman et chez papa chaque vendredi : ce vendredi je vais chez papa après
  les cours » (*I alternate between Mum's and Dad's every Friday: this Friday I go to Dad's
  after classes*; the switch happens after the last class, and without classes that day Tempo
  asks for the time, which then applies to every switch); « Chez papa un week-end sur deux »
  (*Dad's one weekend in two*: unequal rhythms); « Cette semaine je reste chez maman » (*this
  week I stay at Mum's*: an exception); « Où je dors la semaine prochaine ? » (*where do I sleep next week?*).
- « Ajoute le lieu Chez papa : rue de l'Exemple 12, 7000 Mons » (*add the place "Chez papa": rue
  de l'Exemple 12, 7000 Mons*; the address is looked up in the local geocoder and must be
  confirmed); « Depuis chez maman, on me dépose à l'arrêt de bus du village en 10 minutes »
  (*from Mum's, someone drops me at the village bus stop in 10 minutes*: a transport access
  point); « Ne me propose pas de trajet de plus de 2 h 30 » (*don't suggest trips longer than
  2 h 30*).
- « Comment j'arrive au campus pour 8 h ? » (*how do I get to campus by 8 am?*);
  « Rappelle-moi 30 min avant le médecin » (*remind me 30 min before the doctor*);
  « Préviens-moi 60 et 15 minutes avant chaque départ » (*warn me 60 and 15 minutes before each
  departure*).
- « Qu'est-ce qui a changé cette nuit ? » (*what changed overnight?*); « Pourquoi la chimie
  n'est pas planifiée ? » (*why isn't chemistry planned?*); « Accepte la proposition »
  (*accept the proposal*); « Réorganise toute ma semaine » (*reorganise my whole week*);
  « J'ai fini mon rapport » (*I finished my report*: the remaining sessions are removed);
  « Verrouille mon entraînement » (*lock my training*).

The plan books a trip from the time you actually need to leave. For an 8:20 bus with a
five-minute walk to the stop, the trip starts at 8:15. The time before that departure remains
available, including after a commitment while you wait for the return trip.

Home Assistant displays the plan passively: the `calendar.tempo` calendar, the remaining work in
`todo.tempo_tasks`, sensors (next event, next departure, plan status, proposals, …) and
notifications. There are no business buttons or forms. Each calendar item keeps its identifier
from one computation to the next (an activity session, a trip). Past sessions remain displayed
with their state (done, partial, missed). Study, tasks, training and outings are a single kind
of data, the activity, planned as one block or in sessions. The remaining-work list shows open
study and tasks.

The conversation goes through Gemini: if it is unavailable, Tempo says so and changes nothing.
Synchronisation, planning, trips, reminders and the departure check never depend on the LLM and
remain automatic. Anything that is not fixed, started or locked can be moved, including today.
Lock an item (« Verrouille mon entraînement ») to keep it in place, and unlock it to release it.
Giving an activity a time (« Mets la marche jeudi à 15 h », *put the walk on Thursday at 3 pm*)
fixes it at that time: it is locked, and its conditions have no effect until it is unlocked. A
conflict with a locked item is notified and nothing moves. The coach's proposals (a new version
of a session you protected) appear in the "Pending approvals" sensor.

When a place is over (an activity or a planned place), Tempo sends you back to where you
should be (the planned place in force, else your residence) if you can stay there at least an
hour and a half before leaving for the next place, margins included; otherwise it goes
straight to the next place. After the last one of the evening you always go back; the next day
starts from there. To sleep elsewhere, or to stay somewhere for a while, state the place and the period (a
planned place, from the start to the end you give; Tempo asks for an end you did not give).
Say « on m'y conduit » (*I'm driven there*: no trip there, you are there from its start) or
« je rentre avec ma mère » (*my mother takes me home*: no trip back, you are home from its
end); a trip with nothing to do there (« l'aller en bus, le retour en voiture ») is a planned
place too. For an activity, classes included, say « je rentre par
mes propres moyens » (*I'll get home on my own*: no return trip is booked, and you are home
afterwards), « j'y vais par mes propres moyens » (*I'll get there on my own*) or « je pars de
chez Léa » (*I'm leaving from Léa's*: the trip starts there). You can say « Privilégie toujours le bus E110 de 7 h 14 »
(*always prefer the 7:14 E110 bus*), « Jamais le bus 12 pour aller à l'entraînement » (*never
bus 12 to go to training*) or « Cette semaine, plutôt le train » (*this week, preferably the
train*), ask for your preferences or delete one. A soft preference stays recorded if another
departure is needed. A strict preference that makes a class unreachable is reported by name.

To review a compound request, ask for example « Simule l'annulation de mon rendez-vous de sport
et le déplacement de ma séance de physique » (*simulate cancelling my sports appointment and
moving my physics session*). Tempo records the batch after the simulation and asks for your
approval: answer simply (« oui, vas-y », « non merci ») within 15 minutes in the same Assist
thread. Nothing is applied in the reply that prepares the request. One request waits per thread:
a new request in the same thread is added to it, the preview shows everything that changes, and
your answer applies to all of it. If the new request cannot be added (or the reply is cut
short), Tempo says why and the pending preview stays as it was. You can confirm and ask for
something else in the same sentence (« oui, et ajoute le dentiste demain », *yes, and add the
dentist tomorrow*): the confirmation applies to the pending request, and the new request gets
its own preview. A refusal ends the message: nothing else is prepared, and Tempo asks you to
say the other request again. If the plan or one of its inputs has changed, ask for a new
preview. The decision goes through Gemini: during an outage, nothing is decided.

If Tempo asks for a clarification, answer in the same thread. Prepared operations and their
constraints stay as a draft for 24 hours after the last clarification. The preview groups the
steps once the answers are in. To abandon the draft, just say so. Another request in the
meantime is added to the draft, which keeps its question: the preview of everything follows
your answer. An event that blocks a whole day goes through a preview. You can specify its times
in the same thread after receiving the preview; Tempo edits the prepared steps and computes a new
preview.

A place is given by its name or an alias. If Tempo does not know it, it asks where it is, has
you confirm the address found and saves it under that name. A class location is translated the
same way during synchronisation, each room by its building, which is the part before the first
dot (« NiDeVinci.Vaughan »: alias « NiDeVinci »). An unknown building is asked once, and the
class is placed at the next synchronisation (at most 30 minutes) after the alias is added.

Home Assistant sends one `Idempotency-Key` per turn and reuses the same key after a dropped
connection. Other HTTP clients can provide this key too. Update the backend before the Home
Assistant integration so that the API accepts the `user_id` field sent by Assist.

### Connected services (API)

A trusted service (the coach, for example) writes its own items through the API, with the API
token (`Authorization: Bearer …`) and the same operations as the conversation:

- `POST /v1/operations/create_event` with `source` (the service name, for example `coach`, not
  `ical`) and `external_id` (the service's stable identifier for the item). Sent again with the
  same pair, the item is updated; the result says `created`, `updated`, `unchanged` or
  `proposed`.
- `POST /v1/operations/delete_event` with the same pair deletes the item. An unknown or already
  deleted item returns `outcome: "absent"`, without an error.

An item that you locked, modified, completed or cancelled is never overwritten: a new version
from the service becomes a proposal to approve (the same version sent again proposes nothing),
and a deletion is only reported. A flexible activity sent without a duration, or a competition
without a start time (fixed, with the window of its day: `window_start` `<day>T00:00`,
`window_end` the next day at `T00:00`), waits for your confirmation and you are notified.
`suggested_day` (a date) and `suggested_time` (`HH:MM`) give the advised day and time (these are
preferences: Tempo may move the session). `after` lists the external identifiers of
already-sent items that the item must never precede.

The OpenAPI schema of the API, with every operation and its fields, is served behind the token
at `GET /v1/openapi.json`. An `Idempotency-Key` makes a request safe to repeat. The API token is
shared: the rule that a service only writes the items of its own source is a trust convention,
not an enforced check.

Tempo no longer reads the coach's e-mails. The independent **coachbox** service (separate
`coachbox` repository, image `ghcr.io/mtx26/coachbox`) reads the mailbox, has Gemini read each
e-mail and sends the sessions through this API (source `coach`, external identifier
`<Message-ID>#<n>`). Its configuration, secrets and operation are described in its own README.
Tempo's Swarm stack runs it (see [Swarm deployment](#swarm-deployment-portainer)).

## Repository layout

| Path | Contents |
|---|---|
| [`backend/`](backend) | Python package `tempo` (FastAPI API, worker, scheduler, transport, synchronisation), tests, benchmarks, scripts, `Dockerfile`. |
| [`routing/`](routing) | MOTIS image (`Dockerfile`); configurations `config/brussels.yml` (test) and `config/belgium.yml` (national); `scripts/supervisor.sh`, which rebuilds the graphs atomically when the data or the configuration change while the graph in service keeps answering. Local geocoding (`geocoding: true`) powers address search. |
| [`deploy/`](deploy) | `stack.yml` (Swarm), `compose.dev.yml` (local stack), secret helper scripts, backup restore drill. |
| [`.github/workflows/`](.github/workflows) | CI: format, lint, type checks, tests, dependency audit and image publication. |
| [`.claude/`](.claude), [`.agents/`](.agents) | Development agents, skills and hooks (see [Static analysis and development agents](#static-analysis-and-development-agents)). |
| [`custom_components/tempo/`](custom_components/tempo), [`hacs.json`](hacs.json) | Home Assistant integration, at the root as HACS requires. |
| [`homeassistant/`](homeassistant) | Development project of the integration: tests, `pyproject.toml`, `uv.lock`, brand script, [README](homeassistant/README.md). |

## Local development

### Prerequisites

- Python 3.13 and [`uv`](https://docs.astral.sh/uv/).
- Docker Desktop for MOTIS and the development stack. On Windows, `docker.exe` is in
  `$LOCALAPPDATA/Programs/DockerDesktop/resources/bin`.
- For routing data: a Belgian Mobility Standard key (data.belgianmobility.io). It is mandatory
  for the real-time relay and the routing data updater.
- Optional: a Google Cloud project with Vertex AI and a service account key, for the
  conversation; the university iCal URL, for the timetable (entered in the Home Assistant
  integration options).

The commands below use Bash. On Windows they are written for Git Bash (`cygpath`,
`MSYS_NO_PATHCONV`).

### Tests and quality checks

```bash
cd backend
uv sync
# Disposable PostgreSQL 16 for the tests (keep it running; it prints TEMPO_TEST_DATABASE_URL)
uv run --no-project --python 3.12 --with pgserver python scripts/dev_postgres.py .pgdata
# Quality checks (in another terminal)
uv run ruff format --check . && uv run ruff check . && uv run mypy src tests
TEMPO_TEST_DATABASE_URL=... uv run pytest -q --cov=tempo
```

Optional test variables. Without them, the tests concerned are **skipped with their reason**,
never silently passed:

- `TEMPO_TEST_MOTIS_URL`: MOTIS Brussels.
- `TEMPO_TEST_MOTIS_BE_URL`: national MOTIS.
- `TEMPO_TEST_BMC_KEY`: real Belgian Mobility gateway (3 requests).
- `TEMPO_TEST_POSTGRES_CONTAINER`: PostgreSQL restart test. It uses a disposable Docker
  container named `tempo-audit-…`, published on a fixed local port, and restarts it.

If `dev_postgres.py` times out after an abrupt stop, PostgreSQL often starts anyway on the
displayed port (see `.pgdata/log`).

CI (`.github/workflows/ci.yml`) runs the same checks on pushes to `main`, on `v*` tags and on
pull requests: Ruff format and lint, mypy, pytest on PostgreSQL 16 with at least 90 % coverage
(the contract with the real Home Assistant client of `custom_components/tempo` included), and
`pip-audit`.

The Home Assistant integration is tested on Linux or WSL only, from `homeassistant/`
(`.github/workflows/validate.yml`: hassfest, HACS, Ruff, mypy strict, pytest): see
[its README](homeassistant/README.md#development).

### Static analysis and development agents

```bash
# From the repository root: complexity (radon, complexipy), duplication (jscpd through npx),
# dead code (vulture), dependencies (deptry), import contracts (import-linter), coupling, hotspots.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --label before-x
# After the change; --coverage adds pytest with branch coverage.
uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py --compare before-x
```

Results are written to `.analysis/<label>/` (ignored by Git). The import contracts
(`[tool.importlinter]` in `backend/pyproject.toml`) transcribe ARCHITECTURE.md §3:
`cd backend && uv run --group analysis lint-imports`.

Claude Code loads the specialised agents from `.claude/agents/`, the skills from
`.claude/skills/` (`/audit`, `/design-architecture`, `/refactor`, `/validate`, `/metrics`, and
others) and the hooks from `.claude/settings.json`: Ruff after each backend Python edit, Ruff and
mypy at the end of each turn, and a background refresh of the Graphify graph. The rules shared
by Claude Code and Codex are in [AGENTS.md](AGENTS.md). The
[Superpowers](https://github.com/obra/superpowers) plugin, installed per user for Claude Code
and Copilot, provides the brainstorming, planning, TDD and debugging workflows: specs and plans
go to `docs/superpowers/`, working files to `.superpowers/` (ignored by Git).

### Local MOTIS

```bash
export PATH="$LOCALAPPDATA/Programs/DockerDesktop/resources/bin:$PATH"
export TEMPO_BMC_PARTNER_KEY="$(cat deploy/secrets/tempo_bmc_partner_key)"  # mandatory key
(cd backend && uv run python -m tempo.transport.gtfs_update ../routing/data/brussels brussels)  # or belgium
docker build -t tempo-routing:v2.11.4 routing
W="$(cygpath -w "$PWD/routing")"
V="$(cat routing/data/brussels/READY)"
MSYS_NO_PATHCONV=1 docker run --rm --memory 6g \
  -v "$W\data\brussels\snapshots\$V:/input:ro" -v "$W\config\brussels.yml:/config/config.yml:ro" \
  -v tempo-routing-brussels:/data tempo-routing:v2.11.4 import -c /config/config.yml -d /data/brussels
MSYS_NO_PATHCONV=1 docker run -d --name tempo-motis-brussels --memory 4g \
  -p 127.0.0.1:18080:8080 -v tempo-routing-brussels:/data tempo-routing:v2.11.4 server -d /data/brussels
```

The data expire (the STIB GTFS dated 2026-11-23 is valid until 2026-12-20). Rerun `gtfs_update`
(the same tool as the nightly production update: ETag, validation, atomic replacement), then the
import. Outside the validity window, MOTIS answers 400: the trips concerned are impossible, with
that cause, and the plan is published. An error specific to one request (a 4xx or malformed
response) is not an outage. Only a failed probe, connection or timeout, or a 5xx response, stops
the computation and keeps the previous plan.

For the national graph, `config/belgium.yml` reads real-time data through the relay
(`python -m tempo.transport.rt_relay`, port 8090). Never publish the relay: it consumes the
portal quota. The development stack expects the national graph in the external Docker volume
`tempo-routing-belgium` (`server -d /data/belgium`), imported with `config/belgium.yml`.

The relay rejects TripUpdates messages older than 90 s and alerts older than 10 min. A recent
feed header allows relaying entities without an individual timestamp, and cancellations.
Expired dated predictions are filtered out. The worker refreshes nearby native itineraries and
distinguishes scheduled times and platforms from predictions in iCal and Home Assistant.

An itinerary search queries MOTIS (`POST /api/v6/plan`) over its whole window, or only for the
first trips when the objective follows the search direction. An empty native response before the
bound triggers a single request for the whole window. There is never any pagination. Saved places
and aliases are searched before the local geocoder. The identifier of the confirmed stop is used
directly for routing; for an access point, public transport starts from or arrives at its
platforms. A homonym triggers a clarification question.

### Trip chain fuzz

The trip chain fuzz (`benchmarks/chain_fuzz.py`, ARCHITECTURE.md §12) replays the draws of
`tests/test_chain_fuzz.py` over more seeds, in parallel, without a database or MOTIS:

```bash
uv run python -m benchmarks.chain_fuzz
```

It runs 4000 extended seeds, 3000 variants and the 550 seeds of the test. Options:
`--extended N`, `--variants N`, `--processes N`, `--timeout S` per seed, `--slice N` for
progress, `--seeds variants:542,extended:156`. It reports as it goes any invalid plan, any
repeated anchor, any invalid complete plan without an unknown position and any seed that
exceeds the timeout. A seed without a solution under load is replayed on its own.

### Planner replay bench

The planner replay bench (`benchmarks/replay_bench.py`, ARCHITECTURE.md §12) runs from
`backend/` and executes `replan` as in production. It uses a disposable database on the test
PostgreSQL server and recorded MOTIS responses, kept outside the repository:

```bash
export TEMPO_BENCH_REPLAY_DIR=<folder of the journeys-*.json files> TEMPO_TEST_DATABASE_URL=<test server>
uv run python -m benchmarks.replay_bench --seeds 0 --families tolerance,perturbation --runs 1  # trial
uv run python -m benchmarks.replay_bench                  # full pass: 30 and 20 s, 2 runs
uv run python -m benchmarks.replay_bench --reference      # reference: 120 s per solve
uv run python -m benchmarks.replay_bench --summarize <results.jsonl>
```

Measurements are written to the data folder: one JSONL line per planning run and a text summary
next to it. `--out` chooses the JSONL file and `--workers` sets the CP-SAT workers. The bench
measures `planning.planner.plan`: it reads the replayed travel profiles, built before the timer
starts as during the nightly run, and its budget covers the whole computation. Each line also
records the time spent in the travel tables and in CP-SAT. The `fenetres-larges` family gives
every flexible activity the whole horizon.

### Development stack

```bash
docker build -t tempo-backend:dev backend
docker build -t tempo-routing:v2.11.4 routing
python deploy/make_dev_secrets.py              # secrets in deploy/secrets/ (ignored by Git)
docker compose -f deploy/compose.dev.yml up -d # postgres -> migrate -> api (127.0.0.1:18000), relay, MOTIS (127.0.0.1:18081)
```

The stack also needs the Belgian Mobility key in `deploy/secrets/tempo_bmc_partner_key` and the
`tempo-routing-belgium` volume (see [Local MOTIS](#local-motis)). For the university timetable,
enter its iCal URL in the Home Assistant integration options (`PUT /v1/ics`). The development
stack does not pass Vertex AI settings to the API.

### Real Home Assistant acceptance test

A disposable, real Home Assistant (never your own instance) connected to the development stack:
config flow, entities, Assist conversation, phone GPS, task list.

```bash
export PATH="$LOCALAPPDATA/Programs/DockerDesktop/resources/bin:$PATH"
docker build -t tempo-backend:dev backend
docker compose -f deploy/compose.dev.yml up -d postgres migrate api
CFG=/tmp/tempo-ha && mkdir -p $CFG/custom_components/tempo
cp -r custom_components/tempo/. $CFG/custom_components/tempo/
printf 'default_config:\n' > $CFG/configuration.yaml
MSYS_NO_PATHCONV=1 docker run -d --name tempo-ha-e2e --network tempo-dev_front \
  -p 127.0.0.1:18123:8123 -v "$(cygpath -w $CFG):/config" ghcr.io/home-assistant/home-assistant:2026.11.2
cd backend && uv run python scripts/ha_e2e.py ../deploy/secrets/tempo_api_token  # prints "N/M checks passed"
```

An acceptance scenario on the full stack (`docker compose ... up -d`, national MOTIS) covers
stability, minimal moves, real trips, a conflict with a locked block notified and then resolved
by unlocking, an explained partial plan, a direct trip between activities, and location. It uses
development data only:
`cd backend && uv run python scripts/live_scenario.py ../deploy/secrets/tempo_api_token`.

## Configuration

The server configuration goes through Docker secrets (`/run/secrets/<name>`) or `TEMPO_*`
variables. The technical settings chosen in Home Assistant (AI model, university iCal URL) are
stored in the database. No secret is stored in Git or written to the logs.

| Setting | Service | Purpose |
|---|---|---|
| `tempo_api_token` (secret) | api | Service token entered in Home Assistant: `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `tempo_ha_token`, `tempo_coachbox_token`, `tempo_claude_token` (secrets, optional) | api | One token per service, each distinct: Home Assistant's opens the API; coachbox's only writes the elements of its source (`create_event`, `delete_event` with `source: coach`, else 403); Claude's opens only the MCP server `/mcp` (mounted when it is set; read operations of the catalogue, and changes that wait as a preview until the user's yes given to Claude, Streamable HTTP). Not yet mounted by `deploy/stack.yml`: the shared `tempo_api_token` keeps working until both services use their own. |
| `tempo_calendar_token` (secret) | api | Token of the read-only iCalendar feed `/calendar/<token>.ics` (phone calendar), distinct from `tempo_api_token`. Without it, there is no feed. |
| `tempo_database_url` (secret) | migrate, api, worker | `postgresql+psycopg://<role>:<password>@postgres:5432/tempo`, with a single role that owns the schema. The Swarm stack mounts the `tempo_owner_database_url` secret under this name. |
| `TEMPO_VERTEX_PROJECT_ID`, secret `tempo_gcp_credentials`, `TEMPO_LLM_MODEL` (default `gemini-3.5-flash-lite`, can be changed from Home Assistant in the integration settings), `TEMPO_VERTEX_REGION` (default `global`) | api | LLM of the conversational assistant: Gemini on Google Cloud Vertex AI. You need a Google Cloud project (with the Vertex AI / Agent Platform API enabled) and the JSON key of a service account with the Vertex AI User role; the model must be available to the project. Without a project or key, the conversation announces that Gemini is unavailable. The Swarm stack also passes the project and the key to coachbox. Each call logs one `llm usage` line (usage, model, latency, input tokens including those served by the implicit cache, output and thinking tokens), never the content. |
| `TEMPO_MOTIS_URL` | api, worker | `http://routing:8080`. |
| `TEMPO_RT_RELAY_URL` | api | Optional internal URL of the relay for diagnostics; `http://tempo-rt-relay:8090` in the provided stacks. |
| `TEMPO_TIMEZONE` | api, worker | `Europe/Brussels` by default. |
| `COACHBOX_VERSION`, `COACHBOX_IMAP_HOST`, `COACHBOX_IMAP_USER`, `COACHBOX_SENDER`, `COACHBOX_AUTHSERV_ID`, `COACHBOX_SINCE`, secret `coachbox_imap_password` | coachbox | Coach e-mail service (see the coachbox README): image version; IMAP mailbox, read in read-only mode; exact address of the coach; receiving server whose DMARC/DKIM verdict alone is trusted (first word of its `Authentication-Results` header, for example `mx.google.com`); ISO 8601 date-time with time zone before which no sent e-mail is read (mandatory in the stack: the time Tempo without e-mails was deployed, see [step 12](#swarm-deployment-portainer); an empty value prevents coachbox from starting); application password of the mailbox. The stack also gives it `COACHBOX_TEMPO_URL` (`http://api:8000`), `tempo_api_token` mounted as `coachbox_tempo_token`, `TEMPO_VERTEX_PROJECT_ID`, and `tempo_gcp_credentials` mounted as `coachbox_gcp_credentials`. |
| `tempo_bmc_partner_key` (secret, **mandatory**) | relay, routing data update | Belgian Mobility Standard key (data.belgianmobility.io), sent only to `api-management-opendata-production.azure-api.net` in the `bmc-partner-key` header. It provides static and real-time timetables for SNCB, TEC and De Lijn (trip updates every minute, alerts every 5 min: 43 % of the 12,000 requests/day quota). Without the key, the relay refuses to start and the update stops with an explicit message; a rejected key (401/403) is reported as such. Status and any pause after a 429: `GET /health` on the relay (`paused_until`, `requests_last_24h`, `last_error`). |

On the Home Assistant side, the integration takes the internal backend URL, the token, the
phone's `device_tracker`, an optional `notify` service, the AI model, the public calendar
address and the university timetable iCal URL. That URL often contains a personal token: it is
write-only (`PUT /v1/ics`, https only; `GET /v1/ics` only says whether one is saved and gives the
last synchronisation, from `job_run`), never logged, audited without its value and never read by
the operation catalogue. It is stored in clear in the `app_setting` table, hence in the database
backups. The worker reads it at each round and synchronises a new URL at once. Everything else
(places, residences, scheduling conditions, preferences, reminders) is said to the assistant.
The coordinates of a place come from the user and are never guessed.

## Observability

- Uptime Kuma can check `GET /health`. `GET /v1/diagnostics`, protected by the API token,
  gathers PostgreSQL connections, size and lock waits, the latest jobs and their last success,
  the pending replan and the worker's last heartbeat. MOTIS and the relay report their
  reachability and operational state separately. The relay publishes, per feed, the counts of
  fresh, stale and untimestamped entities.
- The Docker logs record the latency and result of the API, MOTIS and Gemini calls, as well as
  GTFS imports, graph switches and GTFS-RT matching. Glances and Docker provide CPU, memory and
  free disk space. Tempo limits the MOTIS cache to one planning computation, so that results
  are not reused between two data snapshots.

## Swarm deployment (Portainer)

The user deploys manually through Portainer on the Debian server (Docker Swarm). The
[`deploy/stack.yml`](deploy/stack.yml) stack is self-contained: GHCR images, no repository file
to mount.

1. **Images** (CI `.github/workflows/ci.yml`): tests run on pushes to `main`, on `v*` tags and
   on pull requests. When they pass on a push, CI publishes `ghcr.io/mtx26/tempo-backend` and
   `tempo-routing` (MOTIS v2.11.4 + `routing/config/belgium.yml`) to GHCR: `latest` and
   `sha-<short>` on every push to `main`, and `X.Y.Z` for a `vX.Y.Z` tag (the version to pin in
   `TEMPO_VERSION`). PostgreSQL and its backup use the official `postgres:16.16-alpine3.24`
   image, the exact tested version, also pinned by digest in the stack. The images are public:
   no registry needs to be declared in Portainer.
2. **Server**: MOTIS and the data update run on the manager node (shared local volume). Plan for
   about 8 GB of free RAM (MOTIS: 6 GB maximum).
3. **Home Assistant access**: Home Assistant runs as a container with `host` networking, so
   `api` publishes a single port on the node, `TEMPO_API_PORT` (default `18000`, `host` mode).
   The integration uses `http://<server IP>:18000`; the token is mandatory. Do not open this port
   to the Internet (router or firewall): Tempo has no limit on failed attempts.
4. **Secrets**: `python deploy/make_swarm_secrets.py` writes the 7 files into
   `deploy/secrets/swarm/` (ignored by Git). The database password, the database URL and the
   tokens are generated once. The validated keys are copied from `deploy/secrets/`, where
   `tempo_bmc_partner_key`, `tempo_gcp_credentials` and `coachbox_imap_password`
   (the password of the mailbox read by coachbox) must exist first. Then
   `sh deploy/push_secrets.sh <ssh host>` creates them on the server through SSH standard input
   (no value is displayed; existing secrets are kept): `tempo_owner_db_password`,
   `tempo_owner_database_url`, `tempo_api_token`, `tempo_calendar_token`,
   `tempo_bmc_partner_key`, `tempo_gcp_credentials` and `coachbox_imap_password`. There is a
   single PostgreSQL role, `tempo_owner`, which owns the schema: `migrate`, `api` and `worker`
   receive `tempo_owner_database_url` under the name `tempo_database_url`. This role is a
   superuser in the official image (an accepted choice, decision 13 in ARCHITECTURE.md: personal
   use, database never published).
5. **Stack**: *Stacks > Add stack*, name `tempo`, *Web editor* = content of `deploy/stack.yml`,
   *Environment variables* (values in `deploy/.env`, ignored by Git, copied from the commented
   template `deploy/.env.example`): `TEMPO_VERSION` (the `X.Y.Z` release to deploy),
   `TEMPO_VERTEX_PROJECT_ID`, `COACHBOX_VERSION`, `COACHBOX_IMAP_HOST`, `COACHBOX_IMAP_USER`,
   `COACHBOX_SENDER`, `COACHBOX_AUTHSERV_ID`, `COACHBOX_SINCE`; optionally `TEMPO_REGISTRY`
   (default `ghcr.io/mtx26`) and `TEMPO_API_PORT` (default `18000`). A missing value blocks the
   deployment and names the variable. *Deploy the stack*.
6. **First start**: `migrate` creates the schema. `routing-update` downloads the GTFS and OSM
   data (about 1 GB), then `routing` imports the graph (about 4 min; its health stays "starting"
   until then). Check that `tempo_api` is healthy and that the `/health` endpoint of
   `tempo_rt-relay` shows no `last_error`.
7. **Home Assistant**: in HACS, add the custom repository
   `https://github.com/mtx26/Tempo` (category *Integration*), download "Tempo",
   restart, then add the Tempo integration: URL `http://<server IP>:18000`, token =
   `deploy/secrets/swarm/tempo_api_token`, "Verify SSL certificate" unchecked (internal network),
   then the phone's `device_tracker`. Then, in the integration options (*Configure*), paste the
   university timetable iCal URL (https).
8. **Upgrade**: take a backup, create a new `vX.Y.Z` tag, then *Update the stack* with
   `TEMPO_VERSION` (stop-first, automatic rollback if the start fails).
   **Rolling back to a version with an older schema**: first downgrade the schema with the
   **newer** image (the only one that knows its migrations), then deploy the older version:
   `docker run --rm --network <backend network> -e TEMPO_DATABASE_URL=<owner URL>
   ghcr.io/mtx26/tempo-backend:<newer> python -m tempo.db downgrade <revision>` (for 0.6.x:
   `0007`). The downgrade keeps the data the older schema can hold; otherwise, restore the
   backup taken before the upgrade. Read the [schema migration notes](#schema-migration-notes)
   before upgrading or rolling back. Rolling back from 0.10.0 or later to 0.9.x: the 0.9.x stack
   declares `tempo_ics_url` as an external secret, and Swarm refuses to deploy a stack whose
   external secret is missing; create it again first if it was removed (step 13).
9. **Phone calendar** (optional): publish only the `/calendar/` path through a Cloudflare tunnel
   (*Zero Trust > Networks > Tunnels > Public Hostname*: path `^/calendar/`, service
   `http://localhost:18000`, without a Cloudflare Access application on that hostname, because a
   calendar client cannot authenticate to it). Then subscribe on the iPhone to
   `https://<host>/calendar/<tempo_calendar_token>.ics` (*Settings > Calendar > Accounts > Add
   Account > Other > Add Subscribed Calendar*). The URL is the secret: regenerating it means a
   new secret and a new subscription.
10. **Changing the API token**: only one token is accepted. Create the new secret, mount it as
    `tempo_api_token` in `api` and as `coachbox_tempo_token` in `coachbox` (*Update the stack*),
    then enter it in Home Assistant (reauthentication). The old token stops working immediately.
11. **Switching from a two-role stack** (`tempo-postgres` image, application role `tempo_app`):
    take a backup, then *Update the stack* with the new `deploy/stack.yml` and the new
    `TEMPO_VERSION`. Nothing else is required. The `pgdata` volume is reused as is by
    `postgres:16.16-alpine3.24` (the base of the former image: same PostgreSQL 16 and same C
    library, hence the same collations). The switch itself migrates no data. When it is chained
    with step 12 and the new `TEMPO_VERSION`, however, `migrate` upgrades from 0017 to the latest
    revision, 0033, data migrations included: hence the backup. `migrate`, `api` and `worker`
    connect with the owner role through the existing `tempo_owner_database_url` secret. After
    checking (`tempo_api` healthy, "backup ok" for the day's backup), the
    `tempo_app_db_password` and `tempo_database_url` secrets are no longer used
    (`docker secret rm tempo_app_db_password tempo_database_url`). The `tempo_app` role can stay,
    unused, or be removed:
    `docker exec -i <postgres container> psql -U tempo_owner -d tempo -c 'REASSIGN OWNED BY tempo_app TO tempo_owner' -c 'DROP OWNED BY tempo_app' -c 'DROP ROLE tempo_app'`
    (the role owns no object: only its permissions disappear). Until this clean-up is done, the
    former stack remains usable for a rollback.
12. **Switching to coachbox** (Tempo no longer reads the coach's e-mails): Tempo first, coachbox
    second, so that coachbox never talks to an API that ignores sources (a rejection is only
    returned at the next change of the session). Take a backup. Production still runs on the
    `main` stack (two roles, `grant-runtime` in `migrate`, migration 0017): first chain step 11
    with the `deploy/stack.yml` from before M2 (commit `921a7cc`:
    `git show 921a7cc:deploy/stack.yml`) and the new `TEMPO_VERSION`, then continue with this
    step. That deployment is Tempo without e-mails: `migrate` upgrades to 0031 (or later) and the
    worker no longer reads the mailbox (it ignores the former `TEMPO_TRAINING_*` variables and the
    `tempo_training_imap_password` secret). Note the time of this deployment, time zone
    included. Once `tempo_api` is healthy, create the `coachbox_imap_password` secret (the same
    password: rename `deploy/secrets/tempo_training_imap_password`, then run
    `make_swarm_secrets.py` and `push_secrets.sh`). Then *Update the stack* with the new
    `deploy/stack.yml` and the `COACHBOX_*` variables (the values of the former
    `TEMPO_TRAINING_IMAP_HOST`, `TEMPO_TRAINING_IMAP_USER`, `TEMPO_TRAINING_ALLOWED_SENDER` and
    `TEMPO_TRAINING_AUTHSERV_ID`), including `COACHBOX_SINCE` set to the noted time (ISO 8601 with
    time zone, for example `2026-12-04T10:00:00+01:00`), and remove the four `TEMPO_TRAINING_*`
    variables. coachbox never reads e-mails sent before that time, which Tempo already imported
    (sources `coach_plan`, `email`): no duplicates. The setting can stay: after 14 days it no
    longer excludes anything. The `tempo_training_imap_password` secret is no longer used
    (`docker secret rm tempo_training_imap_password`). The former Tempo read the mailbox every
    30 minutes: a coach e-mail received in the half hour before Tempo's deployment may have been
    read by neither service. Check the mailbox and, if needed, give its sessions in the
    conversation. Sessions imported before remain in the history, but the coach no longer
    updates them: a correction or cancellation sent by the coach after the switch for one of them
    (sources `coach_plan`, `email`) creates a duplicate `coach` session or cancels nothing. Clean
    it up manually in the conversation.
13. **University iCal URL in Home Assistant** (Tempo 0.10.0: the worker no longer reads the
    `tempo_ics_url` secret). Update the integration first (HACS): its options show the iCal
    fields once the backend serves `/v1/ics`. Then upgrade (step 8) with the new
    `deploy/stack.yml`, which no longer mounts the secret; the former stack also works, the
    worker ignores it. Until the URL is entered, the timetable is no longer synchronised (the
    classes already imported stay). In Home Assistant, *Settings > Devices & services > Tempo >
    Configure*: paste the URL (the content of `deploy/secrets/tempo_ics_url`) into "University
    timetable iCal URL" and submit. The worker synchronises it at its next round: reopen the
    options a minute or two later, the last synchronisation reads `ok`. The secret is then
    unused, but the 0.9.x stack declares `tempo_ics_url` as an external secret, and Swarm refuses
    to deploy a stack whose external secret is missing: keep it as long as a rollback to 0.9.x
    remains possible, or create it again before such a rollback (step 8). Once no rollback is
    planned, remove it (`docker secret rm tempo_ics_url`) and the files
    `deploy/secrets/tempo_ics_url` and `deploy/secrets/swarm/tempo_ics_url`.

### Schema migration notes

Revisions are listed by number. "Downgrade" describes what `python -m tempo.db downgrade`
restores. A conversational request still pending at upgrade time that uses a removed argument or
operation fails cleanly when replayed, with the French error message quoted below.

- **0008 (downgrade)**: study windows are attached to the first residence; the switch time is
  reset to 12:00 if none was given. Lost: unavailabilities specific to a category other than
  study, and `indoor` sessions.
- **0012 (downgrade)**: planned places, temporary accesses, class attendance, daily refusals and
  the recompute request are rewritten into their JSON settings, with timestamps in the
  `TEMPO_TIMEZONE` time zone (Europe/Brussels by default).
- **0013 (downgrade)**: the published plan is rewritten into `study_block`,
  `activity.planned_start_at` and the trips of the active version, with trip timestamps in UTC.
  `flexible_slots` is recomputed by the old code. Only the unrouted trips of a rejected attempt
  are kept.
- **0014 (upgrade)**: changes the trip identifiers in subscribed calendars once
  (`travel:<version>:<rank>` becomes the trip's stable identifier). Pending proposals remain
  valid.
- **0015 (downgrade)**: the owner, thread and expiry of requests are rewritten into
  `proposal.details`.
- **0017 (downgrade)**: `activity.rest_days` is reset to 0.
- **0018**: the upgrade clears recovery (`rest_days`) from activities, training preferences and
  series. Downgrade: nothing comes back, and automatic proposals made obsolete stay obsolete.
- **0019**: the upgrade makes the planner's still-pending move and unlock proposals obsolete
  (history kept) and removes `allow_today` from pending conversational requests. After a
  downgrade below 0019, the old code does not propose these same proposals again (unique
  deduplication key).
- **0020**: the upgrade removes `preferred_block_minutes` from study preferences (the preferred
  length of a session is its maximum length). The downgrade restores it, equal to
  `max_block_minutes` when that value is stored. A pending request that contains it fails
  cleanly (« préférences d'étude inconnues », *unknown study preferences*).
- **0021**: the upgrade removes the deadline type (`target_kind`: there is a single kind of
  deadline, never exceeded without approval) and priorities (`priority` of tasks, activities and
  series templates). The downgrade restores their default values (`soft`, 2); the previous values
  are lost. A pending request that contains `priority` or `hard_deadline` fails cleanly
  (« arguments invalides », *invalid arguments*).
- **0024**: the upgrade removes the `training_preferences` setting (days without classes, time
  of day, darkness) and temporary training preferences. Temporary transport and activity-hours
  preferences remain. The downgrade does not restore them (the old code reads the default
  values). A pending request that contains `training_preferences` fails cleanly (« arguments
  invalides »).
- **0025**: the upgrade replaces the following with the `slot` condition table
  (ARCHITECTURE.md §5): study and category windows (which become preferences), availability
  exceptions, the `activity_hours` setting (the night, a strict avoided condition, reduced where
  a window or extra time exceeded it) and its temporary values, the suggested day, the preferred
  time and the coach's order. It also creates daylight conditions for outdoor training sessions
  (`TEMPO_TIMEZONE` time zone, Europe/Brussels by default). Extra time and temporary hours of
  past days, already ignored, are not carried over. The downgrade restores windows, exceptions
  (without the reason for extra time), suggested days, preferred times, the coach's order and
  activity hours when the night kept its simple form; the rest (daylight, reduced or temporary
  night, other forms) is lost. A pending request that contains a former availability operation,
  `activity_hours` or `preferred_start` fails cleanly (« opération inconnue », *unknown
  operation*, or « arguments invalides »).
- **0026**: the upgrade turns transport preferences (permanent and temporary, settings
  `transport_preferences` and `temporary_preferences`) into travel conditions in the same table:
  the preference's name becomes a note, a boarding time becomes a ±15 min window and a place is
  stored by its identifier. A temporary preference that replaced or disabled another one splits
  the other's ranges; a temporary preference entirely in the past is ignored. A preference whose
  place name matches no place, and was therefore never applied, is dropped and logged. The
  downgrade restores both settings for the conditions they can hold; the others (avoided, per
  activity, weekdays, leg, departure or arrival times) are lost and logged. A pending request
  that contains `transport_preferences` or `period_start` fails cleanly (« arguments
  invalides »).
- **0027**: the upgrade turns each task (`study_task`) into the activity with the same
  identifier: category `study` or `task`, its estimate as duration, the local end of its due day,
  split into sessions of 30 to 90 min if it was splittable (or within the bounds of the former
  study preferences if they had been changed), `done` if archived. Each recurring goal becomes a
  series whose occurrences each last one period (the current period keeps the identifier; past
  or future periods that have work or sessions get one too). Study sessions and placements become
  sessions of their activity (same identifier). The session activity of a located or
  non-splittable task disappears in favour of a session of the task (anchors and reminders
  rewritten). The work log points to the activity. The `study_preferences` setting becomes
  `session_preferences` (key `min_gap_same_activity_minutes`). The downgrade rebuilds tasks,
  study sessions and session activities (with the identifier of their session); goal occurrences
  and task conditions are lost. A pending request that contains `create_task`, `update_task` or
  `list_tasks` fails cleanly (« opération inconnue »).
- **0028**: the upgrade turns each iCal class (`fixed_event`) into the fixed activity with the
  same identifier (source `ical`; place translated through the existing aliases, without keeping
  the text; cancelled if it had disappeared from the feed; "tolerated lateness" derived from the
  `exam_answers` answer or from the title). Declared attendance, synchronisations (feed name),
  reminders, travel anchors, computation summaries, proposals and notification keys follow
  (`event:<id>` becomes `activity:<id>`, and the `event_id` argument of `set_exam` and
  `set_class_attendance` becomes `activity_id`). An exception on a series occurrence becomes the
  state of the occurrence's row (created if it was not materialised). The `fixed_event`,
  `calendar_source` and `recurrence_exception` tables and the `exam_answers` setting disappear.
  The downgrade rebuilds them: the feed is identified again by its name, the status is
  `confirmed`, the `updated_at` and `deleted_at` timestamps are those of the downgrade, only the
  moved time of an occurrence is kept in its `overrides`, and a class location is the name of
  its place (the original text is lost).
- **0029**: the upgrade replaces `activity.remote` with `travel_to`, `travel_back` (true by
  default) and `depart_place_id`. A `remote` activity no longer has an outbound or return trip.
  This equivalence is inexact, and was decided: the user is now considered on site during the
  activity and then at their base, whereas `remote` left the activity outside the chain. This
  also applies to series templates and proposals (step arguments and results). The downgrade
  restores `remote` (no outbound or return trip); the departure place is lost.
- **0031** (Tempo no longer reads e-mails): the upgrade makes obsolete the still-pending
  proposals for a plan whose week was to be specified and for interpreted e-mail content
  (history kept), resolves their questions, and removes the `training_mail` job and the
  already-read e-mails (`training_mail_seen`). Sessions already imported keep their source
  (`coach_plan`, `email`, `email_llm`), and a pending coach change on a protected session still
  awaits a decision. The downgrade restores nothing (the old worker would re-read its 14 days of
  e-mails, without duplicates).
- **0032**: the upgrade removes the 240 min upper bound of an access duration (no data changes).
  The downgrade brings a longer duration back to 240 min.
- **0033**: the upgrade adds the 26 UMONS buildings as places, with their building code as an
  alias (« NiDeVinci »…). A place that already named a building (by its name, an alias or a room
  alias such as « nidevinci.vaughan »), carries its identifier or sits at its coordinates
  receives the code instead of a duplicate; nothing is overwritten. All room aliases (those with
  a dot) are deleted. The downgrade removes the added buildings that were left unchanged and are
  used nowhere; codes given to existing places remain, and room aliases are lost
  (ARCHITECTURE.md §12, "Lot du 04/12, point 3").
- **0036**: a planned place gets its trips there and back (`travel_to`, `travel_back`, both on
  for existing places: unchanged behaviour); the unused `home_place_id` setting is removed. The
  downgrade drops both columns (a planned place stated without a trip has its trips again)
  and does not restore the setting.
- **0037**: a study or a task (activity or series) still split into the former default
  sessions, 30 to 90 minutes exactly, gets the new defaults, 60 to 120 minutes; other bounds
  were stated and stay. The downgrade does the reverse, under the same conditions.

## Operations

- **GTFS-RT relay health**: `GET /health` reports, per feed, its state, the validation of the
  last parsed message, the last success, the age of the data, the latency and consecutive
  errors. The trip and alert counters describe the last message accepted by the relay. A stale
  copy remains visible in the diagnostics and is no longer served.
- **Routing update**: `READY` designates a batch under `snapshots/`. The supervisor checks that
  the candidate starts on a loopback port, that it has the expected set of stops, and a
  reference trip. The previous graph remains available in the `routing-data` volume for a
  restore. The `import-<version>.log` file contains the cause of a failure.
- **Travel profiles** (worker job `travel_profiles`, table `travel_profile`): the worker reads
  the version of the served graph from MOTIS's `GET /metrics`. At the end of a tick, after
  replanning, reminders and the departure check, it fills in the missing profiles of the
  horizon. It spends at most 30 s per tick on this (`TICK_SECONDS`), and the next replan reads
  what is ready. After a new import, the profiles of the previous version are deleted at the next
  tick and rebuilt for the new one; a missing pair is routed directly. When MOTIS does not
  answer, nothing is deleted: `job_run` shows `RoutingUnavailableError` and the next tick waits
  15 min. The table is a cache: emptying it (`TRUNCATE travel_profile`) rebuilds everything, and
  a schema downgrade below 0015 drops it.
- **Health**: health checks on `api` and `rt-relay`; the `job_run` table (exposed by
  `get_sources_status` and the Home Assistant sensors).
- **Backups**: a daily backup (kept 14 days) in the `backups` volume; copy it off the node. It
  contains the university iCal URL in clear, like the rest of the database: keep copies private.
  Monthly drill, from a copy of the repository on the node running the `backup` task:
  `docker exec -i <backup container> sh -s < deploy/backup/restore_drill.sh` (restores the latest
  dump into a temporary database, compares the counts, then drops it).
- **Retention**: read notifications are kept 90 days, decided proposals 180 days, replaced plans
  and the sessions of completed study and tasks 30 days (the recorded work remains), and
  conversations 7 days. Activities are never purged (history). Conversation drafts are purged
  7 days after they expire. There is no automatic purge of `audit_entry`.
- Retention and conversation purges resume independently after a failure. The last success of
  each purge is recorded in `app_setting`.
- `api`, `worker` and `rt-relay` run as a single replica each.

## Data licenses

- © OpenStreetMap contributors, under the
  [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/): walking network
  and geocoding data used by MOTIS, and the coordinates of the UMONS buildings loaded by
  migration 0033.
- STIB, SNCB/NMBS, TEC and De Lijn: Open Data through Belgian Mobility
  ([CC BY 4.0](https://creativecommons.org/licenses/by/4.0/); attribution « Source : <opérateur>
  – Open Data – <date> »).

## License

Tempo's source code is released under the [MIT License](LICENSE). Copyright (c) 2026 Matis
Gillet.

The MIT License does not cover:

- third-party data, listed in [Data licenses](#data-licenses);
- third-party dependencies and container images (Python packages, MOTIS, PostgreSQL), which keep
  their own licenses;
- the Graphify skill files in [`.claude/skills/graphify/`](.claude/skills/graphify) (mirrored in
  `.agents/skills/graphify/`), copied from the `graphifyy` package and distributed under the
  Apache License 2.0: see the `LICENSE`, `LICENSE-MIT` and `NOTICE` files in that directory.
