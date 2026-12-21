# Home Assistant integration reference

How the Tempo integration behaves, what it displays and how it relays notifications. To install
and configure it, see [Set up the Home Assistant integration](home-assistant.md).

## How it works

```mermaid
sequenceDiagram
    participant Phone as Phone device_tracker
    participant Int as Tempo integration
    participant API as Tempo backend
    participant Script as Notification script
    participant Lia

    Note over Int,API: Home Assistant has started
    Int->>API: PUT /v1/zones (chosen zones: name, position, radius)
    Phone-)Int: state change (latitude, longitude, gps_accuracy)
    Int->>API: POST /v1/location (position, in_zones)
    loop Every polling interval (60 s by default)
        Int->>API: read operations and GET /v1/diagnostics
        API-->>Int: plan, remaining work, proposals, notifications, context, places, problems
        Int->>Int: update calendars, to-do list, sensors and persistent notifications
        Int->>API: PUT /v1/calendars (ticked calendars, when their events changed)
        opt Notification script configured
            Int->>Script: new notification (title, message, sujet, urgence, data)
            Script-->>Int: delivered
        end
        Int->>API: acknowledge_notification
    end
    Lia-)Int: event lia_reply (Tempo changed the plan or prepared a preview)
    Int->>API: read operations (refresh at once)
```

- **Conversation.** The integration has no conversation agent. You talk to Lia, which drives
  Tempo through its `/mcp` server, or to Claude (see [usage](usage.md)). The integration
  follows Lia's replies to refresh its entities (see [Lia](#lia)).
- **Polling.** At the configured interval (60 s by default), the coordinator reads the backend
  through its read operations (`POST /v1/operations/<name>`):
  - `get_summary`: the data of the sensors;
  - `get_schedule`: the plan, from one day before now to 14 days after;
  - `list_activities`: the open study and task activities (the to-do list);
  - `list_proposals`: the changes waiting for your agreement;
  - `list_notifications`: the unread notifications, at most 50;
  - `get_context` and `list_places`: the settings and the places (the Settings sensor).

  It also reads `GET /v1/diagnostics` for the Service problems sensor. At startup it checks the
  token with `GET /v1/status`. A calendar view asks the backend for the range it shows.
- **Position.** The integration watches the configured `device_tracker` and sends its real
  coordinates to `POST /v1/location`: latitude, longitude, `gps_accuracy`, the time of the
  observation and `in_zones`.
  - `in_zones` lists the zones chosen as known places that the phone is in, by Home Assistant's
    own rule: the distance to the zone's centre, less the accuracy, is within its radius. Home
    Assistant alone decides the presence at those places.
  - A new position is sent when at least 60 s have passed since the previous one, when the
    phone has moved more than 100 m, or when it entered or left one of those zones. A failed
    send is retried at the next state change.
  - A state without `latitude`, `longitude` or `gps_accuracy` is not sent. Nothing is inferred.
- **Position requests during a trip.** With the notification script configured, from 30 minutes
  before the next departure and while the departure check runs, the integration asks the phone
  for its position every 2 minutes (the message `request_location_update` through the script):
  an iPhone rarely sends it by itself. It stops asking once the user is on board (departure
  status `on_board`).
- **Known places.** The zones chosen in the [options](home-assistant.md#options) are Tempo's
  known places.
  - Their name, position and radius are sent to `PUT /v1/zones` once Home Assistant has
    started, then whenever one of them changes. Someone entering or leaving a zone is not a
    change. A zone without a position or a radius is left out.
  - Tempo keeps the place's public transport stop, aliases and accesses. A place linked to a
    zone is renamed or moved in Home Assistant only; its former name stays an alias.
  - A zone removed from the options stays a place in Tempo, unlinked.
  - The phone inside a zone is at that place: the morning's first journey leaves from it.
- **Calendars read.** The course and busy calendars ticked in the
  [options](home-assistant.md#options) are read inside Home Assistant (each entity's events,
  with their identity) at a poll at most every 5 minutes, and sent to `PUT /v1/calendars` when
  their events changed or the day changed. An unreadable calendar is sent as unavailable, never
  empty.
- **Authentication.** Every call except `/health` carries the integration's service token as a
  bearer token. A rejected token (HTTP 401 or 403) starts Home Assistant's reauthentication
  flow.

## Entities

All entities belong to one service device, « Tempo », and are read-only.

Home Assistant builds an entity ID from the entity's name in the instance's language when it
creates the entity, then keeps it. The IDs below are those of an English instance; a French
instance gets, for example, `calendar.tempo_trajets`. The planning calendar of an installation
older than Tempo 0.22.0 keeps `calendar.tempo`.

### Calendars and to-do list

| Entity (English / French name) | Content |
|---|---|
| `calendar.tempo_planning` (Planning / Planning) | What Tempo creates: events, training sessions, competitions, study sessions and tasks. Never an imported class (filtered by its provenance). |
| `calendar.tempo_trips` (Trips / Trajets) | One event per journey, from its departure to its arrival, with its lines and stops. |
| `todo.tempo_tasks` (Tasks / Tâches) | The remaining work: open study and task activities. |

No event is in both calendars. An event's identifier (`uid`) is the plan item's identifier.

A planning event's description lists, in French:

- its type: « Cours », « Étude », « Tâche », « Entraînement », « Course » or « Trajet »;
- « Horaire fixe » or « Déplaçable par Tempo », then « Verrouillé » when it is locked;
- its state when it is not simply planned: « manqué », « fait », « fait en partie » or
  « à confirmer »;
- its place, block and notes, when it has them.

A journey's description is the backend's, the same as in the phone calendar feed.

A to-do item is due on the last day of its deadline and is completed when no work remains. Its
description gives the remaining, total and done minutes and whether it has a deadline, or asks
for its duration when it is unknown. Items cannot be created, edited or deleted.

### Sensors

| Sensor (English / French name) | State | Attributes |
|---|---|---|
| Next event / Prochain événement | Title of the current or next item of the plan, journeys and sessions already done apart. | `start`, `end`, `type`, `location`, `fixed`, `event_id` |
| Next departure / Prochain départ | Advised departure of the departure check, else the planned departure of the next journey. | `title`, `origin`, `destination`, `departure`, `arrival`, `status`, `realtime`, `legs` |
| Departure status / Statut du départ | One of the [departure statuses](#departure-status). | `leave_at`, `minutes_late`, `reason`, `warnings`, `checked_at`, `event_title`, `event_start` |
| First departure today / Premier départ aujourd'hui, First departure tomorrow / Premier départ demain | Advised departure of the day's first journey still to come. | The backend's record of that departure, including `status`, `leave_at`, `arrive_at`, `steps` (lines, stops, times, platforms), `lines`, `home`, `computed_at` and `information_at`. |
| Home of the day / Domicile du jour | The residence the phone has reached, when it is one of the base locations; else the place the day's first journey leaves from; else the base location of the day. | `place_id`, `tomorrow`, `tomorrow_place_id` |
| Class changes / Changements de cours | Number of changes of classes still to come. | `changes`, newest first: `id` (the class's stable identifier), `change`, `title`, `start`, `end`, `fields`, `at` |
| Remaining study / Étude restante | Minutes of work left in the open study and task activities. | — |
| Study today / Étude aujourd'hui | Minutes of study and task sessions planned today. | — |
| Plan status / Statut du planning | One of the [plan statuses](#plan-status). | `planned_at`, `unplanned_minutes`, `missed_blocks`, `warnings`, `questions` |
| Pending approvals / Approbations en attente | Number of changes waiting for your agreement. | `proposals`, oldest first: `id`, `kind`, `title`, `created_at` |
| Planning issues / Problèmes de planification | Number of issues of the plan. | `issues`, `warnings` |
| Trainings to confirm / Entraînements à confirmer | Number of activities waiting to be confirmed. | `activities`: `id`, `title`, `kind` |
| Service problems / Problèmes de service (diagnostic) | Number of problems: what is configured and failing (`/v1/diagnostics`). | `problems` |
| Settings / Réglages (diagnostic) | Names of the residences. | `residences`, `horizon_days`, `buffer_minutes`, `stays`, `session_preferences`, `places` |

A first departure's `status` is `planned` (a routed journey), `none` (no journey that day, the
plan computed fine) or `unavailable` (no itinerary found, or the computation failing). « No
journey » is therefore never mistaken for a failing computation.

A class change's `change` is `moved` (its times), `changed` (another field, such as its title
or place), `disappeared` (gone from its calendar: to check) or `restored`.

#### Departure status

`on_time`, `leave_now`, `leave_earlier` (earlier than the departure planned before), `at_risk`,
`late`, `impossible`, `unknown_position`, `unknown_routing`, `on_board` (the phone follows a
ride of the trip), `already_there` (the phone is within 150 m of the event's place) or `none`
(no departure check).

#### Plan status

`complete`, `partial`, `no_solution`, `invalid` or `none`.

### Diagnostics

The downloadable diagnostics hold the entry's data and options, the backend version, whether
the last poll succeeded, counts and the last data read, redacted as described in
[Privacy](home-assistant.md#privacy).

## Notifications

### Delivery

- Every unread backend notification, departure alerts and reminders included, becomes a Home
  Assistant persistent notification.
- With the notification script configured, the integration also sends it to the script with
  the fields `title`, `message`, `sujet` (`tempo`), `urgence` and `data`. It waits for the
  result, then acknowledges the notification in the backend (`acknowledge_notification`). A
  failed delivery is retried at the next poll. Without the script, the notification is
  acknowledged once shown.
- Both carry the backend's tag as `tempo_<tag>` (on the phone: letters, digits, `-` and `_`, at
  most 64 characters). A notification replaces the one shown with the same tag: the alerts and
  reminders of the same journey share their tag, so the latest replaces the previous one in
  Home Assistant and on the phone.

### Urgency

| `urgence` | Notifications |
|---|---|
| `urgent` | A departure alert (`departure`) for an earlier departure or a compromised trip: status `leave_earlier`, `at_risk`, `late` or `impossible`. |
| `important` | The other departure alerts, departure reminders, class attendance questions, reminders, changed classes and news of a journey (kinds `departure`, `departure_reminder`, `attendance`, `reminder`, `ics_changed`, `transport`). |
| `info` | Every other notification, the changes to confirm and Lia's replies. |

### Live trip notification

- On the phone, the alerts and reminders of a journey are one live notification (`live_update`:
  a Live Activity on iOS, a Live Update on Android), updated in place by each new one.
- The integration ends it (`clear_notification`) once the commitment has started. It stores the
  live notifications still to end, so a restart of Home Assistant still ends them.
- Once the user is on board the journey's last ride, the backend sends `departure_end`: the
  integration removes the trip's notification in Home Assistant and on the phone.

### Changes to confirm

Each pending change is sent once to the notification script (`info`), titled « Tempo : »
followed by its title, with a reminder to answer the assistant.

- **Asked in a conversation with Lia** (a conversation ID starting with `lia-`): one notification
  per conversation, with the buttons *Accepter*, *Refuser* and *Répondre* (see
  [Answers on the phone](#answers-on-the-phone)).
- **Prepared with Claude**: the text asks you to confirm or refuse it in your conversation with
  Claude. No button, no page.
- **Page opened by a tap**: with the option *Page opened by a notification to confirm*
  ([options](home-assistant.md#options)), a tap opens that page with
  `?conversation=<id>`, the conversation where the request is answered, which Lia's card opens.
  The integration sets the companion app keys `clickAction` (Android) and `url` (iOS). It reads
  the conversation ID in `list_proposals`, which gives it to REST clients such as this
  integration, never to a model.

### Answers on the phone

A notification's buttons say the answer to Lia, as a message of the user would.

| Notification | Buttons | Said to Lia | Conversation |
|---|---|---|---|
| Question « tu vas au cours ? » (kind `attendance`) | *J'y vais*, *Je n'y vais pas*, *Répondre* | The question, then the answer | `lia-tempo-<notification>`, its own |
| Change to confirm asked in a conversation with Lia | *Accepter*, *Refuser*, *Répondre* | The answer | That conversation |
| Lia's reply to an answer given on the phone | *Accepter* and *Refuser* while a change waits in that conversation, then *Répondre* | The answer | That conversation |

- *Répondre* takes a text (iOS `textInput`).
- The integration calls `conversation.process` with Lia's agent (the conversation entity of the
  `lia` integration), in French, with the user who pressed the button as context.
- Lia's reply replaces the notification answered on the phone (same tag), under the question's
  title, or « Lia » in a conversation.
- Lia's agent missing or failing: the phone shows « Lia ne peut pas répondre pour le moment.
  Réponds-lui dans sa carte. »
- Button events: `mobile_app_notification_action`, action `TEMPO_<answer>_<key>`. The answer is
  `GO`, `SKIP` or `ASK` for a question, whose key is the notification; `YES`, `NO` or `SAY` in
  a conversation, whose key is the conversation.

## Lia

With Lia, Tempo is one of Lia's servers, named `tempo`.

- **Refresh.** Lia fires the event `lia_reply` after each reply, with the servers of the turn
  (`servers`) and the reply (`reply`). When `tempo` took part and the reply changed the plan or
  prepared a preview (`changed` or `proposal_id`), the integration refreshes its entities at
  once.
- **Plan preview.** The integration serves the element `tempo-plan-preview`
  (`/tempo_static/tempo-plan-preview.js`, loaded on every dashboard). Lia's card uses it to draw
  a proposal: the days that change, before and after, with a struck-through slot for what
  leaves and a highlighted one for what arrives or moves. Hours follow Home Assistant's time
  zone and language.

## No business controls

The integration provides no business service, button, form or dashboard that changes the plan:
every change goes through the conversation. A notification's buttons only answer Lia (see
[Answers on the phone](#answers-on-the-phone)). The integration's screens hold only technical
configuration (see [Options](home-assistant.md#options)).

Some displayed texts are in French whatever the instance's language, because they come from the
backend or from the integration's own wording: calendar and to-do descriptions, notification
texts, button labels and the reminder sent with a change to confirm. Entity names are translated
into English and French.
