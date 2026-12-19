# Tempo for Home Assistant

Home Assistant custom integration for **[Tempo](https://github.com/mtx26/Tempo)**, a self-hosted
personal planner that you manage only through conversation, with Lia (the home's assistant,
[maison](https://github.com/mtx26/maison)) or Claude. Since 0.11.0 it
lives in the Tempo repository: the integration in
[`custom_components/tempo`](../custom_components/tempo) at the root (where HACS looks for it), its
development project here, in `homeassistant/`. Up to 0.10.0 it was in the
`mtx26/tempo-homeassistant` repository.

The Tempo backend combines a university timetable, study workload, tasks, sports training and
competitions, personal events, places and public transport into a single plan. This integration
is the Home Assistant interface to that backend:

- it displays the plan as read-only Home Assistant entities: calendar, to-do list and sensors;
- it relays the backend's notifications, including departure alerts;
- it sends the phone's real position to the backend, which uses it to compute departures.

The integration contains no planning logic. Every answer, plan and alert comes from the backend.
The backend, its architecture, its configuration and its deployment are documented in the
[Tempo repository](https://github.com/mtx26/Tempo).

## Contents

- [Status](#status)
- [How it works](#how-it-works)
- [Features](#features)
- [Requirements and compatibility](#requirements-and-compatibility)
- [Installation](#installation)
- [Configuration](#configuration)
- [Using the assistant](#using-the-assistant)
- [Privacy and security](#privacy-and-security)
- [Development](#development)
- [License](#license)

## Status

| Area | Status |
|---|---|
| Integration | **Implemented and tested.** The automated tests use a simulated backend. mypy (strict) and Ruff pass. GitHub Actions also runs the hassfest and HACS checks. |
| Contract with the backend | **Tested** by the backend tests (and their CI): a contract test runs this integration's real API client against the real backend. |
| Real Home Assistant | **Exercised locally**: a disposable Home Assistant 2026.11.2 container was driven against the backend development stack (`backend/scripts/ha_e2e.py`). |
| Installation through HACS | **Verified**: installed through HACS (custom repository) in the production Home Assistant (08/12). |
| Production | **Deployed**: the backend 0.15.0 and this integration run in production since 2026-12-08 (see the root README). |

## How it works

```mermaid
flowchart LR
    coordinator["Polling coordinator"] -- "read operations" --> backend
    coordinator --> entities["Calendar, to-do list,<br/>sensors"]
    coordinator --> notifications["Persistent notifications<br/>+ optional notification script"]
    tracker["Phone device_tracker"] -- "POST /v1/location" --> backend["Tempo backend<br/>(internal network)"]
    lia["Lia (event lia_reply)"] -- "refresh" --> coordinator
```

- **Conversation.** Since 0.22.0 the integration has no conversation agent of its own: the
  conversation goes through Lia (repository maison), which drives Tempo through its `/mcp`
  server, or through Claude. The integration refreshes its entities after a change or a preview
  made through Lia (event `lia_reply`, see [Using the assistant](#using-the-assistant)).
- **Polling.** A coordinator polls the backend at the configured interval (60 s by default) and
  reads the plan, the remaining work, the proposals and the notifications through the backend's
  read operations (`/v1/operations/<name>`, `/v1/status`).
- **Position.** The integration watches the configured `device_tracker` and sends its
  coordinates to `POST /v1/location`, with the zones chosen as known places that the phone is in
  (`in_zones`, by Home Assistant's own rule: since 0.22.0, Home Assistant alone decides the
  presence at those places). A new position is sent when at least 60 s have passed since the
  previous one, when the phone has moved more than 100 m, or when it entered or left one of
  those zones.
- **Known places** (since 0.22.0). The zones chosen in the options are Tempo's known places:
  their name, position and radius are sent to `PUT /v1/zones` once Home Assistant has started
  and whenever one of them changes (not when someone enters or leaves it). Tempo keeps the
  place's public transport stop, aliases and accesses; a place linked to a zone is renamed or
  moved in Home Assistant only. A zone removed from the options stays a place in Tempo,
  unlinked. The phone inside a zone is at that place: the morning's first journey leaves from it.
- **Authentication.** Every call except `/health` carries the backend's service token as a
  bearer token. A rejected token starts Home Assistant's reauthentication flow.

## Features

| Element | Role |
|---|---|
| Calendars « Planning » (`calendar.tempo`) and « Trajets » (since 0.22.0) | Read-only. Planning: what Tempo creates (events, training sessions, competitions, study sessions and tasks), never an imported class (filtered by provenance). Trajets: one event per journey, departure to arrival, with its lines and stops. No event is in both. |
| To-do list `todo.tempo_tasks` ("Tasks") | Read-only: remaining work (open study and task activities, read through `list_activities`). |
| Sensors | Next event, Next departure, Departure status, First departure today and tomorrow (since 0.22.0: advised departure as state; attributes `status` planned / none / unavailable, so « no journey » is never mistaken for a failing computation, `steps` with lines and stops, `lines`, `home`, `computed_at`, `information_at`), Home of the day (the place the first journey leaves from, else the base location of the day), Class changes (typed: `moved`, `changed`, `disappeared` to check, `restored`, each with the class's stable `id`), Remaining study, Study today, Plan status, Pending approvals, Planning issues, Trainings to confirm, and diagnostic Service problems (`/v1/diagnostics`: what is configured and failing, listed in the `problems` attribute) and Settings sensors. |
| Position | Sends the real GPS position of the configured `device_tracker` to the backend. |
| Known places | Sends the zones chosen in the options (name, position, radius) to the backend (since 0.22.0). |
| Notifications | Every backend notification, including departure alerts and reminders, becomes a Home Assistant persistent notification. If the home's notification script is configured, the notification is also sent to it, with its urgency (since 0.22.0: `urgent` for a compromised trip or an earlier departure, `important` for a departure, a class attendance question, a reminder, a changed class or news of a journey, `info` for the rest), and the integration waits for the result before acknowledging the notification in the backend. A failed delivery is retried at the next poll. Both carry the tag given by the backend (`tag`): the alerts and reminders of the same journey share it, so the latest replaces the previous one in Home Assistant and on the phone. Pending proposals are also sent once to the notification script (`info`), with a reminder to answer the assistant; with the option *Page opened by a notification to confirm* (for example `/lovelace/lia`, the dashboard of Lia's card), a tap on that notification opens the page, where the conversation is shown, with `?conversation=<id>`: the conversation where the request is answered (`conversation_id`, read in `list_proposals` by the REST clients only, such as this integration, never by a model), which Lia's card opens (`clickAction` on Android, `url` on iOS, keys of the companion app); not for a request prepared with Claude, decided with Claude. |
| Answers on the phone | A question « tu vas au cours ? » (kind `attendance`) has the buttons *J'y vais*, *Je n'y vais pas* and *Répondre* (a text, iOS `textInput`). The answer is said to Lia, the home's assistant (`conversation.process` with Lia's agent, the phone's user as context), with the question, in a conversation of its own (`lia-tempo-<notification>`). Lia's reply replaces the question on the phone (same `tag`). When a change waits for the user's agreement in a conversation with Lia (`lia-…`), its notification, and Lia's reply to an answer given on the phone, has *Accepter*, *Refuser* and *Répondre*, said to Lia in that conversation: one notification per conversation. Lia's agent missing: « Lia ne peut pas répondre pour le moment ». Button events: `mobile_app_notification_action`, `TEMPO_<answer>_<notification or conversation>`. |
| Diagnostics | Downloadable diagnostics with the token and coordinates redacted. |

The **Departure status** sensor takes one of these states: `on_time`, `leave_now`,
`leave_earlier`, `at_risk`, `late`, `impossible`, `unknown_position`, `unknown_routing` or
`none`. The **Plan status** sensor takes one of `complete`, `partial`, `pending_approval`,
`no_solution`, `invalid` or `none`.

The integration provides **no business service, button, form or dashboard** that changes the
plan: every change goes through the conversation. A notification's buttons only answer Lia, the
home's assistant, as a message of the user would (see *Answers on the phone*). The integration
screens only hold technical configuration: URL, token, tracker, polling interval,
notification script, page opened by a notification to confirm, public calendar address and university
timetable iCal URL.

Some displayed texts come from the backend or are in French: calendar labels (for example
"Cours", "Étude", "Trajet") and the proposal reminder sent to the notification script.

## Requirements and compatibility

- **Home Assistant 2026.11.0 or later** (minimum declared in [`hacs.json`](../hacs.json)). The
  configuration forms use `probatio`, Home Assistant's schema library since 2026.9.
- **A running Tempo backend** reachable from Home Assistant over the internal network, and its
  own service token (`tempo_ha_token`). See the
  [backend README](https://github.com/mtx26/Tempo#local-development) for local development and
  the [Swarm deployment guide](https://github.com/mtx26/maison#swarm-deployment-portainer) for a
  server.
- **A phone `device_tracker`** that provides `latitude`, `longitude` and `gps_accuracy`
  attributes. Without them, no position is sent.
- **Optionally, a notification script** (`script.xxx`) that delivers every notification of the
  home to the phone (since 0.22.0 the only way: a `notify.xxx` service is no longer used). It
  takes the fields `title`, `message`, `sujet` (Tempo sends `tempo`), `urgence` (`info`,
  `important` or `urgent`, chosen by Tempo for each notification) and `data`, and must pass
  `data` to the phone unchanged (tags, buttons, `live_update`); it may add its own delivery
  rules (quiet hours, interruption level, group) but must not drop or merge notifications:
  Tempo never sends the same one twice.

| Home Assistant | Python | Result |
|---|---|---|
| 2026.12.2 | 3.14 | Full test suite passes in CI, with mypy strict and Ruff. |
| 2026.11.0, 2026.12.0 | 3.14 | Full test suite passes (run locally). |
| 2026.11.2 (local container) | — | Real acceptance run against the backend development stack (`backend/scripts/ha_e2e.py`). |

**Upgrade order.** Since 0.11.0 the integration and the backend share one version and one
release. Update the backend first, then the integration right after. From 0.9.x: integration
0.10.0 came with Tempo backend **0.10.0**; with it, the university timetable iCal URL
moves from the backend's Docker secret to this integration's options (`/v1/ics`): enter it
again in the options once both are updated, the field appears only when the backend serves
`/v1/ics`.

## Installation

### HACS (custom repository)

1. In HACS, open the menu (⋮) and choose **Custom repositories**.
2. Add `https://github.com/mtx26/Tempo` with the category **Integration**.
3. Download **Tempo**, then restart Home Assistant.

HACS installs the integration from the latest GitHub release of the repository: the first one
that contains it is **v0.11.0** (earlier releases of `mtx26/Tempo` hold the backend only and
cannot be installed). Every release of Tempo is also a release of the integration (one version).

An installation made from `mtx26/tempo-homeassistant` (0.10.0 or earlier) moves to the new
repository once v0.11.0 is published: remove that custom repository and the downloaded Tempo from HACS, add
`https://github.com/mtx26/Tempo`, download **Tempo**, then restart. The domain stays `tempo`;
that the existing configuration entry is kept has not been verified in a real HACS instance yet
(to check on a test Home Assistant before the production one).

The repository follows the HACS layout; the HACS and hassfest checks run in GitHub Actions
(`validate.yml`). Installation in a real HACS instance has not been verified yet.

### Manual

Copy [`custom_components/tempo`](../custom_components/tempo) into the `custom_components/` folder of
your Home Assistant configuration directory, then restart Home Assistant.

## Configuration

Go to **Settings → Devices & services → Add integration → Tempo**:

1. **Connection**: the backend's internal URL (for example `http://tempo-api:8000`, or
   `http://<server IP>:18000` with the production stack of
   [maison](https://github.com/mtx26/maison)), the service token, and whether to
   verify the SSL certificate. Disable verification only for a self-signed certificate on a
   trusted network.
2. **Phone location**: the phone's `device_tracker`, used as your real position.
3. **Settings**:
   - **Notification script** (optional): the home's notification script, for departure
     alerts, notifications and the questions answered on the phone.

**Options**, editable at any time from the integration's **Configure** button: phone
tracker, polling interval (default 60 s, minimum 30 s), notification script, page opened by a
notification to confirm, public calendar
address, known places (zones), calendars of deadlines and university timetable iCal URL. The **calendars of
deadlines** (since 0.22.0; for example a calendar of submissions) are sent to Tempo, which never treats
their events as busy time; Tempo's own calendars are not offered. When the public calendar address is set (the `https`
address of the host that publishes `/calendar/`, without a path), the options form shows the
phone calendar subscription URLs (« planning » and « trajets », since 0.22.0). Keep them secret.

The **university timetable iCal URL** (an `https` address) is kept by the backend
(`PUT /v1/ics`), never in the integration's entry nor its logs. The options show the saved URL in
clear (`GET /v1/ics`); change it to replace it, empty the field to erase it (like the public
calendar address). The options form shows the
last synchronisation of the timetable (status, error kind, local time). The backend synchronises
a new URL at its worker's next round, usually within a minute or two. The iCal fields appear only
when the backend serves `/v1/ics` (Tempo backend 0.10.0 or later).

If the backend rejects the token, Home Assistant asks for a new one (reauthentication).

Places, residences, rules, tasks and events are not configured here: tell Lia or Claude.

## Using the assistant

Up to 0.21 the integration provided a **Tempo** agent in Assist. Since 0.22.0, talk to Lia
(the home's assistant, with its own agent in Assist) or to Claude; Tempo's instructions ask for
answers in French. Examples, with English translations:

- « Prévois 15 heures de physique avant vendredi » (*Plan 15 hours of physics before Friday*)
- « Dentiste jeudi à 14 h au centre-ville » (*Dentist on Thursday at 2 pm downtown*)
- « Demain je pars de chez papa » (*Tomorrow I am leaving from Dad's place*)
- « Rappelle-moi deux fois avant de partir au cours » (*Remind me twice before I leave for
  class*)
- « Qu'est-ce qui a changé cette nuit ? » (*What changed overnight?*)
- « Accepte la proposition » (*Accept the proposal*)

The full list of what the assistant can do is in the
[backend README](https://github.com/mtx26/Tempo#using-tempo).

With Lia ([maison](https://github.com/mtx26/maison)), Tempo is one of
Lia's servers. The integration listens to Lia's event `lia_reply` and refreshes its entities
after a change or a preview by Tempo. It also serves the element `tempo-plan-preview`
(`/tempo_static/tempo-plan-preview.js`, loaded on every dashboard), which Lia's card uses to draw
a proposal: the days that change, before and after, with a struck-through slot for what leaves
and a highlighted one for what arrives or moves.

## Privacy and security

- Keep the Tempo backend on the internal network. Never expose its API publicly; only the
  read-only `/calendar/` path is meant to be published.
- The service token is stored in the Home Assistant configuration entry and is redacted from
  diagnostics, together with coordinates.
- The phone position is sent only to the configured Tempo backend.
- The calendar subscription URL contains a secret token. It is shown in the options form and is
  never exposed as an entity.
- The university iCal URL often contains a personal token. Home Assistant only sends it to the
  backend, which stores it in clear in its database (hence in its backups) and returns it only to
  the options form (`GET /v1/ics`).

## Development

Requirements: [uv](https://docs.astral.sh/uv/) (it installs Python 3.14.2 or later, below 3.15,
if needed). The development environment pins Home Assistant through `pytest-homeassistant`, Home
Assistant's own test plugin (currently Home Assistant 2026.12.2).

```bash
cd homeassistant
uv sync
uv run ruff check . ../custom_components
uv run ruff format --check . ../custom_components
uv run mypy              # strict, on ../custom_components/tempo
uv run pytest            # Linux or WSL only: Home Assistant does not import on Windows
```

- [`tests/test_metadata.py`](tests/test_metadata.py) covers the hassfest and HACS rules that can
  be checked locally: manifest, translation parity, absence of business services and buttons,
  and brand image sizes.
- [`scripts/make_brand.py`](scripts/make_brand.py) generates the brand icons in
  [`custom_components/tempo/brand/`](../custom_components/tempo/brand).
- The [Validate](../.github/workflows/validate.yml) workflow runs hassfest, the HACS action, Ruff,
  mypy and pytest on pushes to `main`, on pull requests, weekly and on demand.
- The backend runs a contract test against this integration's real client
  (`backend/tests/integration/test_ha_contract.py`, in its CI) and provides the real Home
  Assistant acceptance script `backend/scripts/ha_e2e.py`. See the
  [repository README](../README.md#local-development).

## License

Released under the [MIT License](../LICENSE). Copyright (c) 2026 Matis Gillet.
