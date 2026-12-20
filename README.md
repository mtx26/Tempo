# Tempo

Tempo is a self-hosted personal planner that you manage **only through conversation**, by text
or voice, with Lia, the home's assistant in [Home Assistant](https://www.home-assistant.io/)
(a separate project). It combines your university
timetable, study workload, tasks, sports training and competitions, personal events, places and
public transport into a single plan. It recomputes the plan automatically when something
changes and tells you when to leave.

This repository contains the backend (the HTTP API, the autonomous worker, the database schema,
the planner, the routing setup and the local development stack) and, since 0.11.0, the Home Assistant
integration (calendars, sensors, notifications, phone location, known places):
`custom_components/tempo` at the root, where HACS looks for it, and its development project in
[`homeassistant/`](homeassistant) ([its README](homeassistant/README.md)). Up to 0.10.0 the
integration lived in a separate repository.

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
- [Container image contract](#container-image-contract)
- [Operations](#operations)
- [Data licenses](#data-licenses)
- [License](#license)

## Status

Tempo is functional and tested against a real PostgreSQL, a real MOTIS and a real Home Assistant
client. It runs in production; each version is tagged `vX.Y.Z`.

| Area | Status |
|---|---|
| Events, tasks, study planning, scheduling conditions, places, transport routing, combined planning, plan stability, conflicts, approvals, notifications, autonomous worker, explanations | **Implemented and tested.** Automated tests run on a real PostgreSQL 16, and on a real MOTIS where routing is involved. |
| Conversation (Lia) | **Implemented, partially verified.** Since 0.22.0 the conversation goes only through Lia, the home's assistant (a separate project), over Tempo's MCP server `/mcp`; Tempo calls no model. The conversation corpus runs through Lia's own loop with a simulated model (`tests/integration/lia_pilot.py`). |
| University timetable (iCal) | **Implemented, partially verified.** Tested on fixtures. The real university feed was validated locally on 2026-11-25. The worker runs in production since 2026-12-06 (0.9.0). |
| Coach sessions (coachbox) | **Implemented, partially verified.** The API path used by connected services is tested. coachbox itself (separate repository) is tested against simulated services. The real coachbox has not been tested against Tempo. It runs in production. |
| Docker stack | **Run locally.** The full stack (PostgreSQL, migrations, API, worker, real-time relay, national MOTIS) has been started and used locally, including a backup and a restore drill against its database. |
| Home Assistant integration | **Implemented and tested.** Its tests use a simulated backend. A backend contract test runs the real integration client against the real backend. A disposable Home Assistant 2026.11.2 container was driven against the development stack. Installed through HACS in the production Home Assistant (08/12). |
| Production | **Deployed** as a Docker Swarm stack kept outside this repository, with coachbox and Lia alongside. Versions are tagged `vX.Y.Z` and CI publishes the container images to GHCR ([Container image contract](#container-image-contract)). The restore drill is left to the owner. |

The detailed status, requirement by requirement and with the tests that prove each one, is in
[ARCHITECTURE.md §12](ARCHITECTURE.md#12-état-réel-et-recette).

## Architecture

Tempo is a modular monolith, the Python package `tempo` in [`backend/src/tempo`](backend/src/tempo).
It runs as several containers built from the same image, plus a MOTIS image. Import contracts in
[`backend/pyproject.toml`](backend/pyproject.toml) enforce the module layering described in
ARCHITECTURE.md §3.

```mermaid
flowchart LR
  user((User)) -->|text or voice| lia["Lia<br/>home's assistant, separate"]
  user -->|reads| ha["Home Assistant<br/>Tempo integration"]
  lia <-->|"/mcp: instructions, tools, turn"| api
  coachbox["coachbox<br/>separate service"] -->|"/v1/operations"| api
  ha <-->|"plan, GPS, zones"| api
  subgraph backend["Tempo backend (Docker)"]
    api["FastAPI API<br/>assistant and operation catalog"]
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
  ical["University iCal feed"] --> worker
```

### Components

| Component | Role |
|---|---|
| **FastAPI** (`python -m tempo.api`) | Authenticated HTTP API. Every read and change goes through a single typed operation catalog (`tempo.assistant.catalog`), shared by the conversation, Home Assistant and connected services. `/health` is public. `/v1/status`, `/v1/diagnostics`, `/v1/operations`, `/v1/openapi.json`, `/v1/ics`, `/v1/location` and `/v1/zones` require a client's bearer token (one per client, [Configuration](#configuration)). `/mcp` serves Lia and Claude, each with its own token. `/calendar/<token>/planning.ics` and `/calendar/<token>/trajets.ics` are optional read-only iCalendar feeds. |
| **PostgreSQL 16** | Single source of truth: activities, places, scheduling conditions, published plans, proposals and the drafts of pending requests, notifications and job state. Home Assistant never stores planning data. The schema is managed by Alembic migrations (`python -m tempo.db upgrade`). |
| **OR-Tools CP-SAT** | Runs inside the API and the worker. **One** constraint model places study and every flexible activity around fixed events and mandatory travel over a 14-day horizon. An independent validator checks the final plan before it is published. Time limit: 30 s in the worker, 20 s during a conversation. |
| **MOTIS** (v2.11.4, official binary pinned by SHA-256) | Self-hosted door-to-door routing on Belgian GTFS timetables and OpenStreetMap, plus local geocoding for address search. Real-time data for SNCB, TEC and De Lijn arrive through the GTFS-RT relay. STIB is routed on its static GTFS only. GPS coordinates are never sent to an external routing service. |
| **Lia** (separate project) | The only conversation layer: the home's assistant, in Home Assistant. Lia calls its model, keeps the history and drives Tempo through `/mcp`; Tempo serves the instructions, the catalog operations as tools and the state of the turn, validates each call and applies the business rules. Tempo itself calls no model. If the model is unavailable, Lia says so and nothing changes. |
| **Worker** (`python -m tempo.worker`) | Runs without the LLM: iCal synchronisation (every 30 min, and at its next round for a new URL), recurring series, travel profiles, replanning, reminders, departure check (every 2 min) and data retention. Job state is stored in the `job_run` table. |
| **GTFS-RT relay** (`python -m tempo.transport.rt_relay`) | Polls the Belgian Mobility real-time feeds within the portal quota and serves them to MOTIS on the internal network (port 8090, never published). |
| **Routing data updater** (`python -m tempo.transport.gtfs_update`) | Downloads GTFS timetables from the Belgian Mobility portal and OpenStreetMap extracts, validates them and replaces them atomically. The MOTIS supervisor then rebuilds the graph while the previous one keeps serving. |
| **Home Assistant integration** ([`custom_components/tempo`](custom_components/tempo), [README](homeassistant/README.md)) | Read-only calendars « Planning » and « Trajets » and task list, sensors (first departure today and tomorrow, home of the day, class changes, …), notifications, the phone position from the configured `device_tracker` and the zones chosen as known places. |
| **coachbox** (separate service) | Reads the coach's e-mails and writes the training sessions through the API, like any connected service. Tempo itself reads no mailbox. |

### How the components interact

1. **Conversation.** You talk to Lia. For each turn Lia calls Tempo's MCP server (`/mcp`):
   Tempo gives the instructions and the operation catalog as tools, and Lia's model answers with
   tool calls, which Tempo checks against strict schemas and runs through the domain rules.
2. **Preview and confirmation.** Every change, even a simple, isolated creation, is simulated,
   shown as a preview and rolled back. It is applied only when you confirm in the same thread,
   and the plan you confirm is the one the preview showed, published as it is.
3. **Planning.** CP-SAT places the flexible activities around fixed events, using MOTIS travel
   times. The validator checks the result, and the plan is published to PostgreSQL with stable
   item identifiers.
4. **Autonomy.** The worker keeps the plan up to date without the LLM. It synchronises the
   timetable, replans, computes travel profiles, sends reminders and checks departures against
   the phone position and real-time data.
5. **Display.** The integration polls the backend (every 60 s by default). It shows the plan as
   two read-only calendars (« Planning » and « Trajets »), the remaining work as a read-only
   to-do list, plus sensors and notifications. It pushes the phone's GPS position to
   `/v1/location` and the zones chosen as known places to `/v1/zones`.

## Features

- **Conversation as the only interface.** Create, move, cancel, lock or unlock items, report
  work done, decide on proposals, manage places, availability, preferences and reminders, and
  ask questions about the plan. There are no business buttons or forms.
- **University timetable.** Classes and exams synchronised from the university iCal feed are
  fixed. Changes and cancellations are applied without duplicates. Room names are mapped to
  buildings through aliases. A calendar marked as deadlines in the integration options (for
  example a calendar of submissions) is never busy time.
- **Study and tasks.** Workload per subject or task, with optional deadlines, split into
  sessions of 60 to 120 minutes by default and spread regularly until the deadline. Nothing is scheduled
  after a deadline without your approval. You report the minutes actually worked.
- **Sport.** Training sessions are flexible; competitions are fixed. The coach's sessions arrive
  through coachbox. A coach update to a session you protected becomes a proposal.
- **Personal events.** Fixed or flexible, all-day or multi-day, recurring with exceptions, with
  locations.
- **Scheduling conditions.** A single kind of rule: wanted or avoided, strict or weighted, for
  everything, a category or one activity, permanent or temporary.
- **Places and presence.** The zones of Home Assistant chosen in the integration options are the
  known places (name, position, radius; Tempo keeps their stop, aliases and accesses), plus
  residences in any rhythm, planned stays, and the real GPS position, taken only from the
  configured phone tracker. The phone inside a zone is at that place: the morning's first trip
  leaves from it.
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
- **Phone calendar feeds.** Two optional, read-only iCalendar subscriptions: « Planning Tempo »
  (what Tempo creates, never an imported class) and « Trajets Tempo » (one event per trip, with
  its lines and stops, linked to its activity).

## Using Tempo

Talk to Lia, the home's assistant in Home Assistant, and speak naturally. Tempo's instructions
ask for answers in French. Example requests, with English translations:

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
  after classes*; the switch happens after the last class, at noon without classes that day);
  « Vendredi, je change de résidence à 15 h » (*Friday I switch residence at 3 pm*: that day
  only, classes or not); « Chez papa un week-end sur deux »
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

Home Assistant displays the plan passively: the calendars « Planning » (`calendar.tempo`) and
« Trajets », the remaining work in `todo.tempo_tasks`, sensors (next event, first departure today
and tomorrow, home of the day, class changes, plan status, proposals, …) and notifications. There are no business buttons or forms: the buttons of a notification only answer
Lia, as a message would. Each calendar item keeps its identifier
from one computation to the next (an activity session, a trip). Past sessions remain displayed
with their state (done, partial, missed). Study, tasks, training and outings are a single kind
of data, the activity, planned as one block or in sessions. The remaining-work list shows open
study and tasks.

The conversation goes through Lia: if its model is unavailable, Lia says so and nothing changes.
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
approval: answer simply (« oui, vas-y », « non merci ») within 15 minutes in the same
conversation. Nothing is applied in the reply that prepares the request. One request waits per thread:
a new request in the same thread is added to it, the preview shows everything that changes, and
your answer applies to all of it. If the new request cannot be added (or the reply is cut
short), Tempo says why and the pending preview stays as it was. You can confirm and ask for
something else in the same sentence (« oui, et ajoute le dentiste demain », *yes, and add the
dentist tomorrow*): the confirmation applies to the pending request, and the new request gets
its own preview. A refusal ends the message: nothing else is prepared, and Tempo asks you to
say the other request again. Your yes publishes the plan of the preview as it is, without
computing it again. If the plan or one of its inputs has changed, a session of the preview has begun
or one under way has ended, or one of its journeys has left, ask for a new preview; a delay or
another bus meanwhile does not matter (journeys follow real time as usual). The decision goes
through Lia: during an outage of its model, nothing is decided.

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

### Connected services (API)

A trusted service (the coach, for example) writes its own items through the API, with its own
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
at `GET /v1/openapi.json`. An `Idempotency-Key` makes a request safe to repeat. Each client has
its own token; a service's token only writes the items of its source (`source: coach` for
coachbox, `source: moodle` for moodlebox, else 403).

The independent **moodlebox** service sends the Moodle deadlines the same way (since 0.22.0):
each is a task (`kind: task`, `deadline`, source `moodle`), kept but not planned until it has an
estimate, and sent again in place with `completed: true` once handed in: the task is then
done, even without an estimate. Without an estimate it is only listed with its deadline, never
told as « Séances à confirmer » (since 0.22.1): the user gives its duration to Lia.

Tempo no longer reads the coach's e-mails. The independent **coachbox** service (separate
`coachbox` repository, image `ghcr.io/mtx26/coachbox`) reads the mailbox, extracts the sessions
from each e-mail and sends them through this API (source `coach`, external identifier
`<Message-ID>#<n>`). Its configuration, secrets and operation are described in its own README.

## Repository layout

| Path | Contents |
|---|---|
| [`backend/`](backend) | Python package `tempo` (FastAPI API, worker, scheduler, transport, synchronisation), tests, benchmarks, scripts, `Dockerfile`. |
| [`routing/`](routing) | MOTIS image (`Dockerfile`); configurations `config/brussels.yml` (test) and `config/belgium.yml` (national); `scripts/supervisor.sh`, which rebuilds the graphs atomically when the data or the configuration change while the graph in service keeps answering. Local geocoding (`geocoding: true`) powers address search. |
| [`deploy/`](deploy) | `compose.dev.yml` (local stack) and its secret helper script. The production stack is not in this repository: it runs the published images ([Container image contract](#container-image-contract)). |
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
- Optional: the university iCal URL, for the timetable (entered in the Home Assistant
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
uv run --group analysis lint-imports
TEMPO_TEST_DATABASE_URL=... uv run pytest -q --cov=tempo
```

Optional test variables. Without them, the tests concerned are **skipped with their reason**,
never silently passed:

- `TEMPO_TEST_MOTIS_URL`: MOTIS Brussels.
- `TEMPO_TEST_MOTIS_BE_URL`: national MOTIS.
- `TEMPO_TEST_BMC_KEY`: real Belgian Mobility gateway (3 requests).
- `TEMPO_TEST_POSTGRES_CONTAINER`: PostgreSQL restart test. It uses a disposable Docker
  container named `tempo-audit-…`, published on a fixed local port, and restarts it.

The conversation corpus (`test_assistant.py`, `test_assistant_characterization.py`,
`test_turn_protocol.py`, part of `test_review_gaps.py`) runs through Lia's own loop
(`tests/integration/lia_pilot.py`). Lia is a development dependency, pinned to its release tag
in `[tool.uv.sources]` of `backend/pyproject.toml` (`uv sync` installs it from the public
`mtx26/Lia` repository); the images do not contain it. The coverage threshold (90 %) is
`fail_under` in `[tool.coverage.report]`: it applies to every `pytest --cov` run, so run a subset
of the tests without `--cov`.

If `dev_postgres.py` times out after an abrupt stop, PostgreSQL often starts anyway on the
displayed port (see `.pgdata/log`).

CI (`.github/workflows/ci.yml`) runs the same checks on pushes to `main`, on pull requests and
on manual runs: Ruff format and lint, mypy, the import contracts, `pip-audit`, then pytest on the
production's PostgreSQL 16 image with at least 90 % coverage (the contract with the real Home
Assistant client of `custom_components/tempo` and the conversation corpus through Lia included).
`pip-audit` skips Lia itself (a git dependency, not on PyPI); its PyPI dependencies are audited.
A version tag runs no checks: it releases what `main` already tested
([Releasing a version](#releasing-a-version)).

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
(`[tool.importlinter]` in `backend/pyproject.toml`, run with the quality checks above)
transcribe ARCHITECTURE.md §3.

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

The relay serves TripUpdates messages up to 3 min old (one poll plus the portal's delay, up to
115 s for TEC) and alerts up to 10 min old; a copy already too old is asked again at the next
poll, without back-off. A recent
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
enter its iCal URL in the Home Assistant integration options (`PUT /v1/ics`). Lia is not part of
the development stack.

### Real Home Assistant acceptance test

A disposable, real Home Assistant (never your own instance) connected to the development stack:
config flow, entities, phone GPS, task list (the conversation is Lia's, not tested here).

```bash
export PATH="$LOCALAPPDATA/Programs/DockerDesktop/resources/bin:$PATH"
docker build -t tempo-backend:dev backend
docker compose -f deploy/compose.dev.yml up -d postgres migrate api
CFG=/tmp/tempo-ha && mkdir -p $CFG/custom_components/tempo
cp -r custom_components/tempo/. $CFG/custom_components/tempo/
printf 'default_config:\n' > $CFG/configuration.yaml
MSYS_NO_PATHCONV=1 docker run -d --name tempo-ha-e2e --network tempo-dev_front \
  -p 127.0.0.1:18123:8123 -v "$(cygpath -w $CFG):/config" ghcr.io/home-assistant/home-assistant:2026.11.2
cd backend && uv run python scripts/ha_e2e.py ../deploy/secrets/tempo_ha_token  # prints "N/M checks passed"
```

An acceptance scenario on the full stack (`docker compose ... up -d`, national MOTIS) covers
stability, minimal moves, real trips, a conflict with a locked block notified and then resolved
by unlocking, an explained partial plan, a direct trip between activities, and location. It uses
development data only:
`cd backend && uv run python scripts/live_scenario.py ../deploy/secrets/tempo_ha_token`.

## Configuration

The server configuration goes through Docker secrets (`/run/secrets/<name>`) or `TEMPO_*`
variables (a secret `tempo_<setting>` mounted by the stack is read from its file). The technical
settings chosen in Home Assistant (university iCal URL, calendars of deadlines, zones) are stored
in the database. No secret is stored in Git or written to the logs.

| Setting | Service | Purpose |
|---|---|---|
| `tempo_ha_token`, `tempo_coachbox_token`, `tempo_moodlebox_token`, `tempo_claude_token`, `tempo_lia_token` (secrets) | api | One token per client, each distinct (generate each with `python -c "import secrets; print(secrets.token_urlsafe(32))"`); a client without its token is simply not served. Home Assistant's opens the API (entered in the integration); coachbox's and moodlebox's only write the elements of their source (`create_event`, `delete_event` with `source: coach`, respectively `source: moodle`, else 403); Claude's opens only the MCP server `/mcp` (read operations of the catalog, and changes that wait as a preview until the user's yes given to Claude, Streamable HTTP); Lia's opens only `/mcp` too, where Lia is served the conversation's turn: the instructions, the tools, the turn kept by Lia between calls (ARCHITECTURE.md §2). |
| `tempo_api_token` (secret, deprecated) | api | Former token shared by every client: it still opens the whole API when set. Since 0.22.0 no client needs it: remove it once each client uses its own. |
| `tempo_calendar_token` (secret) | api | Secret path segment of the read-only iCalendar feeds `/calendar/<token>/planning.ics` and `/calendar/<token>/trajets.ics` (phone calendar), distinct from every client token. Without it, there is no feed. |
| `tempo_database_url` (secret) | migrate, api, worker | `postgresql+psycopg://<role>:<password>@postgres:5432/tempo`, with a single role that owns the schema. A stack can mount a secret of another name under this one (`target: tempo_database_url`). |
| `TEMPO_MOTIS_URL` | api, worker | `http://routing:8080`. |
| `TEMPO_RT_RELAY_URL` | api | Optional internal URL of the relay for diagnostics; `http://tempo-rt-relay:8090` in the provided stacks. |
| `TEMPO_TIMEZONE` | api, worker | `Europe/Brussels` by default. |
| `COACHBOX_*` and coachbox's secrets | coachbox | Coach e-mail service: see its README. |
| `tempo_bmc_partner_key` (secret, **mandatory**) | relay, routing data update | Belgian Mobility Standard key (data.belgianmobility.io), sent only to `api-management-opendata-production.azure-api.net` in the `bmc-partner-key` header. It provides static and real-time timetables for SNCB, TEC and De Lijn (trip updates every minute, alerts every 5 min: 43 % of the 12,000 requests/day quota). Without the key, the relay refuses to start and the update stops with an explicit message; a rejected key (401/403) is reported as such. Status and any pause after a 429: `GET /health` on the relay (`paused_until`, `requests_last_24h`, `last_error`). |

On the Home Assistant side, the integration takes the internal backend URL, its token, the
phone's `device_tracker`, an optional `notify` service, the public calendar address, the zones
that are the known places, the calendars of deadlines and the university timetable iCal URL. That URL often contains a personal token: it is
saved by `PUT /v1/ics` (https only) and returned only by `GET /v1/ics` with the last
synchronisation (from `job_run`), so that the options show it in clear (user's request of 08/12);
it is never logged, audited without its value and never read by the operation catalogue. It is
stored in clear in the `app_setting` table, hence in the database
backups. The worker reads it at each round and synchronises a new URL at once. Everything else
(residences, scheduling conditions, preferences, reminders, places that are not zones) is said
to the assistant. The coordinates of a place come from the user or from a Home Assistant zone
and are never guessed.

## Observability

- Uptime Kuma can check `GET /health`. `GET /v1/diagnostics`, protected by the API token,
  gathers PostgreSQL connections, size and lock waits, the latest jobs and their last success,
  the pending replan and the worker's last heartbeat. MOTIS and the relay report their
  reachability and operational state separately. The relay publishes, per feed, the counts of
  fresh, stale and untimestamped entities. Its `problems` list names what is configured and
  failing (database, worker, MOTIS, relay, a realtime feed not served, a failed job): the Home
  Assistant integration exposes it as the diagnostic sensor "Service problems".
- The Docker logs record the latency and result of the API and MOTIS calls, as well as
  GTFS imports, graph switches and GTFS-RT matching. Glances and Docker provide CPU, memory and
  free disk space. Tempo limits the MOTIS cache to one planning computation, so that results
  are not reused between two data snapshots.

## Container image contract

The production stack (with coachbox, Lia, their secrets, upgrades and rollbacks) is kept outside
this repository. This repository publishes the images and states what they read; a stack
needs nothing else.

- **Images** (CI `.github/workflows/ci.yml`): when the checks pass on a push to `main`, CI
  publishes `ghcr.io/mtx26/tempo-backend` and `tempo-routing` (MOTIS v2.11.4 +
  `routing/config/belgium.yml`) to GHCR, tagged `sha-<short>` (the commit's first 7
  characters). A `vX.Y.Z` tag adds the tag `X.Y.Z` to these same images, without rebuilding
  them. Stacks pin `X.Y.Z`; no `latest` tag is published. The images are public.
- **`tempo-backend` commands**: `python -m tempo.db upgrade` (or `downgrade <revision>`: run it
  with the **newer** image, the only one that knows its migrations), `python -m tempo.api`
  (port 8000, `GET /health`), `python -m tempo.worker` (touches `/tmp/tempo-worker.alive` after
  each scheduling round), `python -m tempo.transport.rt_relay` (port 8090, `GET /health`,
  `TEMPO_RELAY_STATE_FILE`) and `python -m tempo.transport.gtfs_update <folder>` (writes the
  routing data and `READY` into the folder shared with `tempo-routing`). They run with a
  read-only root and a writable `/tmp`.
- **Settings**: `TEMPO_*` variables, or Docker secrets read from `/run/secrets/tempo_<setting>`
  (for example `tempo_database_url`), listed in [Configuration](#configuration). The relay
  reads `tempo.transport.rt_relay.RelaySettings` (`TEMPO_RELAY_*`, Belgian Mobility key). The
  settings classes `tempo.config.Settings` (api), `tempo.worker.__main__.WorkerSettings` and
  `tempo.db.__main__.MigrationSettings` are part of the contract: a stack's own checks may read
  them from the image, so renaming them is a breaking change.
- **`tempo-routing`**: the default entry point is `/opt/motis/motis server` (a graph already
  imported); the production stack replaces it with `/opt/tempo/supervisor.sh`, which serves
  `/data/current`, imports a new graph when `/input/READY` (read-only, the output of
  `gtfs_update`) changes, checked every `CHECK_SECONDS` (300 by default), and switches only on
  success. Port 8080 (`GET /api/v1/health`).

### Releasing a version

1. Set the version `X.Y.Z` in `backend/pyproject.toml` (then run `uv lock` in `backend/`) and in
   `custom_components/tempo/manifest.json`.
2. Push `main` and wait for its CI to pass.
3. Tag that commit with an annotated tag whose message is the short release notes, and push it:

   ```bash
   git tag -a vX.Y.Z -m "Short release notes"
   git push origin vX.Y.Z
   ```

The tag's CI checks that the tag matches both versions and that the CI of `main` passed on the
same commit (it waits while that CI runs, and fails if it is cancelled, failed or missing). It
then tags the images `sha-<short>` as `X.Y.Z` and creates the GitHub release "Tempo X.Y.Z",
marked latest, with the tag's message as notes (an existing release is left as is).

### Schema migration notes

Since 0.16.0 the schema starts at one revision, **0037** (`0037_schema.py` and its
`0037_schema.sql`, written by `pg_dump`): the 37 former migrations squashed, with the rows they
added (UMONS buildings and their aliases, the night condition « Nuit »). It keeps the id 0037:
a database already at 0037 (Tempo 0.15.0) is at head and nothing runs; an empty database gets
the same schema in one step (checked with `pg_dump`: same schema and rows as the 37
migrations). A database **older than 0037** must first be upgraded with the `tempo-backend`
image 0.15.0 (`python -m tempo.db upgrade`), then with this one. Rolling back below 0037 is no
longer possible with this image: restore a backup, or use the 0.15.0 image and its downgrades.
The notes of the former revisions are in the Git history (README of 0.15.0).

Tempo 0.21.2 adds **0038**: a nullable `replan_state.reasons` column (what asked for the waiting
re-plan, issue #9); its downgrade drops it. No data is rewritten.

Tempo 0.22.0 adds **0039**, **0040** and **0041**. 0039 drops the `conversation_turn` table and the
`llm_model` setting (Lia holds the conversation, issue #32); its downgrade recreates the table
empty. 0040 adds the nullable `place.zone` (unique) and `place.radius_m` (positive) columns
(the Home Assistant zone of a known place, issue #34) and `phone_position.in_zones` (the zones
Home Assistant puts the phone in); its downgrade drops them. 0041 lets a study or task
activity without its duration be done or cancelled (a Moodle deadline handed in before any
estimate); its downgrade turns such activities back to `to_confirm`.

Tempo 0.24.0 adds **0042**: the nullable `notification.subject` (what a question is about) and
`proposal.handed_at` (when a pending proposal of a source was handed over to Lia, issue #36)
columns. The upgrade marks the pending `coach_plan_change` proposals handed, since Home
Assistant 0.23 already pushed them to the phone; no other row is written. Its downgrade drops
both columns.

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
  15 min. The table is a cache: emptying it (`TRUNCATE travel_profile`) rebuilds everything.
- **Health**: health checks on `api` and `rt-relay`; the `job_run` table (exposed by
  `get_sources_status` and the Home Assistant sensors).
- **Backups**: a daily backup (kept 14 days) in the `backups` volume; copy it off the node. It
  contains the university iCal URL in clear, like the rest of the database: keep copies private.
  Run a restore drill regularly.
- **Retention**: read notifications are kept 90 days, decided proposals 180 days, replaced plans
  and the sessions of completed study and tasks 30 days (the recorded work remains).
  Activities are never purged (history). The drafts of conversation requests are purged 7 days
  after they expire (the conversation history is Lia's). There is no automatic purge of `audit_entry`.
- Retention and conversation purges resume independently after a failure. The last success of
  each purge is recorded in `app_setting`.
- `api`, `worker` and `rt-relay` run as a single replica each.

## Data licenses

- © OpenStreetMap contributors, under the
  [Open Database License (ODbL)](https://opendatacommons.org/licenses/odbl/): walking network
  and geocoding data used by MOTIS, and the coordinates of the UMONS buildings loaded by
  the schema (former migration 0033).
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
