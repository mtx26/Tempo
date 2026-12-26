# Tempo

[![Marketplace | HACS: custom repository](https://img.shields.io/badge/Marketplace%20%7C%20HACS-custom%20repository-41BDF5.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mtx26&repository=Tempo&category=integration)
[![Release](https://img.shields.io/github/v/release/mtx26/Tempo)](https://github.com/mtx26/Tempo/releases/latest)
[![CI](https://github.com/mtx26/Tempo/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mtx26/Tempo/actions/workflows/ci.yml?query=branch%3Amain)
[![Validate](https://github.com/mtx26/Tempo/actions/workflows/validate.yml/badge.svg?branch=main)](https://github.com/mtx26/Tempo/actions/workflows/validate.yml?query=branch%3Amain)
[![Home Assistant 2026.11+](https://img.shields.io/badge/Home%20Assistant-2026.11%2B-41BDF5.svg)](https://www.home-assistant.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Tempo is a self-hosted personal planner that you manage through conversation, by text or
voice, with [Lia](https://github.com/mtx26/Lia), a conversational assistant for
[Home Assistant](https://www.home-assistant.io/), or with Claude. It combines your university
timetable, study workload, tasks, sports training and competitions, personal events, places and
public transport into a single plan. It recomputes the plan when something changes and tells you
when to leave.

## Features

- **Conversation first.** You create, move, give a time to or cancel items and ask about the plan in natural language; each change is previewed and applied once you agree. You can also make changes by hand in Home Assistant, on the Tempo page or in its calendar.
- **Fixed and flexible.** Classes and commitments from your Home Assistant calendars, and competitions, are fixed; study, tasks and training are placed around them.
- **Deadlines.** Study and tasks are split into sessions spread before their deadline, never after it without your approval.
- **Transport.** Trips between commitments are mandatory and routed door to door on Belgian public transport by a self-hosted MOTIS.
- **Stability.** Replanning keeps the existing schedule; fixed and started items never move, and a time you give holds its activity.
- **Undo.** The history lists every change, whoever made it, and takes one back.
- **Home Assistant.** A Tempo page and calendars to change the plan by hand, a to-do list, sensors and notifications, including departure alerts checked against the phone's real position.
- **Questions through Lia.** Tempo's questions and planning problems go to Lia first: she answers alone when her tools prove it, and otherwise asks you with one notification.
- **Connected services.** coachbox adds the coach's sessions through the same operations as the conversation.

## Requirements

- A Docker host for the server images, with PostgreSQL 16.
- Home Assistant 2026.11 or newer, for the integration.
- [Lia](https://github.com/mtx26/Lia) or Claude (MCP client), for the conversation.
- Public transport routing covers Belgium (self-hosted MOTIS).

## Install

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=mtx26&repository=Tempo&category=integration)
[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=tempo)

1. **Server.** Run the container images that each release publishes, with PostgreSQL 16: see the
   [container image contract](docs/container-images.md) and the
   [server settings](docs/configuration.md#server-settings). To try Tempo on your machine, start
   the [development stack](docs/local-stack.md#development-stack).
2. **Home Assistant integration.** Use the first button, or follow
   [Install](docs/home-assistant.md#install). Check the
   [requirements](docs/home-assistant.md#requirements) first: the integration needs a running
   backend.

## Configure

- **Server**: secrets and `TEMPO_*` variables, one token per client:
  [server settings](docs/configuration.md#server-settings).
- **Home Assistant**: the connection, the phone tracker and the phones to notify
  ([Configure](docs/home-assistant.md#configure)), then the known places, the calendars of
  deadlines and the university timetable ([Options](docs/home-assistant.md#options)).
- **Everything else** (places, residences, scheduling conditions, preferences, reminders) is
  said to Lia: see [usage](docs/usage.md).
- **Connected services** write their own items with their own token:
  [connected services API](docs/connected-services.md).

## Use

Talk to Lia in Home Assistant and speak naturally. Tempo's instructions ask for answers in
French. For example:

- « Prévois 15 heures de physique avant vendredi » (*plan 15 hours of physics before Friday*)
- « Dentiste jeudi à 14 h au centre-ville » (*dentist on Thursday at 2 pm in the city centre*)
- « Comment j'arrive au campus pour 8 h ? » (*how do I get to campus by 8 am?*)

Tempo shows each change as a preview and applies it only when you
[confirm](docs/usage.md#confirm-a-change). More requests and answers are in [usage](docs/usage.md).

## Documentation

| Group | Topic | File |
|---|---|---|
| Use | Talking to Lia: requests, confirmations, clarifications | [docs/usage.md](docs/usage.md) |
| Use | Set up the Home Assistant integration | [docs/home-assistant.md](docs/home-assistant.md) |
| Use | Home Assistant entities, notifications and behaviour | [docs/home-assistant-reference.md](docs/home-assistant-reference.md) |
| Operate | Server settings and secrets | [docs/configuration.md](docs/configuration.md) |
| Operate | Container image contract | [docs/container-images.md](docs/container-images.md) |
| Operate | Monitoring, upgrades, database migrations, backups, data retention | [docs/operations.md](docs/operations.md) |
| Operate | Connected services API | [docs/connected-services.md](docs/connected-services.md) |
| Develop | Repository layout, tests, CI, integration development | [docs/development.md](docs/development.md) |
| Develop | Local MOTIS, development stack, real Home Assistant acceptance test | [docs/local-stack.md](docs/local-stack.md) |
| Develop | Play whole days on a simulated clock with fictional data | [docs/field-bench.md](docs/field-bench.md) |
| Develop | Trip chain fuzz and planner replay bench | [docs/benchmarks.md](docs/benchmarks.md) |
| Develop | Releasing a version | [docs/releasing.md](docs/releasing.md) |
| Develop | Development rules | [AGENTS.md](AGENTS.md) |
| Understand | Components, interactions and core rules | [docs/how-it-works.md](docs/how-it-works.md) |
| Understand | Software model: architecture, classes, behaviour and data, in UML | [docs/model/](docs/model/README.md) |
| Understand | Routing: MOTIS, real-time relay, itinerary search | [docs/routing.md](docs/routing.md) |
| Understand | Reference specification, in French, with the detailed status (§12) | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Understand | Licenses of third-party data and files | [docs/licenses.md](docs/licenses.md) |

## Support

Report bugs and ask questions in [GitHub issues](https://github.com/mtx26/Tempo/issues).

## License

Tempo's source code is released under the [MIT License](LICENSE). Third-party data, dependencies
and some copied files keep their own licenses: see [licenses](docs/licenses.md).
