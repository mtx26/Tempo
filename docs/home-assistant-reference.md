# Home Assistant integration reference

How the Tempo integration behaves, what it displays and how it relays notifications. To install
and configure it, see [Set up the Home Assistant integration](home-assistant.md).

## How it works

The calls between the integration, the backend, the phones and Lia are in the sequence
[D24](model/behaviour.md#d24--sequence-of-the-home-assistant-integration).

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
- **Position requests during a trip.** When the phone tracker belongs to a phone of the Home
  Assistant app, from 30 minutes before the departure (the earlier of the advised `leave_at`
  and the planned `departure` of `departure_check`) and while the departure check runs, the
  integration asks that phone for its position every 2 minutes (the message
  `request_location_update`), whether or not it is chosen for the notifications: an iPhone
  rarely sends it by itself. It goes on past the planned departure, so that a bus really
  missed is said, and stops once the user is on board (departure status `on_board`) or the
  trip is no longer checked (at the latest when the commitment starts).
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

All entities belong to one service device, « Tempo ». They are read-only, except the
calendars « Planning » and « Entraînements » (see
[Editing the calendars by hand](#editing-the-calendars-by-hand)). The plan is also changed on
[the Tempo page](#the-tempo-page).

Home Assistant builds an entity ID from the entity's name in the instance's language when it
creates the entity, then keeps it. The IDs below are those of an English instance; a French
instance gets, for example, `calendar.tempo_trajets`. The planning calendar of an installation
older than Tempo 0.22.0 keeps `calendar.tempo`.

### Calendars and to-do list

| Entity (English / French name) | Content |
|---|---|
| `calendar.tempo_trips` (Trips / Trajets) | One event per journey, from its departure to its arrival, with its lines and stops. |
| `calendar.tempo_training` (Training / Entraînements) | The training sessions. |
| `calendar.tempo_planning` (Planning / Planning) | The rest of what Tempo creates: events, competitions, study sessions and tasks. Never an imported class (filtered by its provenance). |
| `todo.tempo_tasks` (Tasks / Tâches) | The remaining work: open study and task activities. |

Each event is in one calendar only. An event's identifier (`uid`) is the plan item's identifier with its start
and end: it changes when the item moves.

A planning event's description lists, in French:

- its type: « Cours », « Étude », « Tâche » or « Course »;
- « Horaire fixe » or « Déplaçable par Tempo »;
- its state when it is not simply planned: « manqué », « fait », « fait en partie » or
  « à confirmer »;
- its place, block and notes, when it has them.

A training's description is its instructions alone. A journey's description is the backend's.
Both are the same as in the phone calendar feeds.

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
| Class changes / Changements de cours | Number of changes of classes still to come. | `changes`, newest first: `id` (the class's stable identifier), `change`, `title`, `start`, `end`, `previous_start`, `previous_end`, `room`, `fields`, `at` |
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

A class change's `change` is `moved` (its times), `changed` (another field, such as its title,
place or room), `disappeared` (gone from its calendar: to check) or `restored`. `fields` names
what changed: `start_at`, `end_at`, `summary` (the title), `place_id` (the place, a building),
`room` and `all_day` (it was an all-day event, or became one). `previous_start` and `previous_end` are the class's times before the change (null
for a restored class, and for a change recorded before Tempo 0.36.0). `room` is the class's location as its calendar writes it now.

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

- **Information** (the notification of a trip, reminders, changed classes, news of a
  journey, a routing outage, a coach's element kept): every unread one becomes a Home Assistant
  persistent notification.
- With phones chosen, the integration also sends it to each one in the Home Assistant app's
  format, through its `notify.mobile_app_<name>` service (the name the phone registered with):
  `title`, `message` and `data` with `tag`, `group` (`tempo`) and `push.interruption-level`. It
  waits for the results, then acknowledges the notification in the backend
  (`acknowledge_notification`) once every phone has it. A phone that failed gets it again at
  the next poll, the others never twice. A chosen device without such a service (a phone
  without push) is left out. Without a phone, the notification is acknowledged once shown. Tempo applies none of the home's rules (quiet hours, a cap on the
  level): a phone that relays to others applies its own.
- Both carry the backend's tag as `tempo_<tag>` (on the phone: letters, digits, `-` and `_`, at
  most 64 characters). A notification replaces the one shown with the same tag: a journey has
  one notification, its tag, so each update replaces the previous one in Home Assistant and on
  the phone.
- **Questions and problems** (a notification `lia: true` in `list_notifications`: a question,
  a conflict, a problem of the plan) and the proposals of a source go to Lia first (see
  [Questions through Lia](#questions-through-lia)). The integration neither shows, sends nor
  acknowledges them.

### Interruption level

| `push.interruption-level` | Notifications |
|---|---|
| `time-sensitive` | A departure alert (`departure`) for an earlier departure or a compromised trip: status `leave_earlier`, `at_risk`, `late` or `impossible`. |
| `active` | The other departure notifications, reminders, changed classes and news of a journey (kinds `departure`, `departure_reminder`, `reminder`, `ics_changed`, `transport`). |
| `passive` | An update of a trip's notification the backend marks `silent` (no more urgent than the one it replaces), every other notification and Claude's requests. |

### Live trip notification

- On the phone, a journey has one live notification (`live_update`: a Live Activity on iOS, a
  Live Update on Android), updated in place. Without an alert, it opens 60 minutes before the
  departure by default (`departure_notice_minutes`); an alert opens it at once. It rings when
  it opens or gets more urgent (an earlier departure, leave now, late, no journey, a new
  question); other updates arrive without sound.
- When the planned bus left without the user, the trip's notification asks « Tu vas au
  cours ? » (`question` in `list_notifications`). Its buttons are Lia's: the integration asks
  `lia.buttons` (Lia 0.7.0 or later) once per version and sends them to every phone. A press
  is answered by the trip's notification itself: the outcome, with the other answer to correct
  it. Without Lia, or when `lia.buttons` fails, the notification is sent without buttons and a
  warning is logged.
- The integration ends it (`clear_notification`) once the commitment has started. It stores the
  live notifications still to end, so a restart of Home Assistant still ends them.
- Once the user is on board the journey's last ride, the backend sends `departure_end`: the
  integration removes the trip's notification in Home Assistant and on the phone.

### Changes to confirm

A request prepared with Claude is sent once to the phones (`passive`), titled
« Tempo : » followed by its title: the text asks you to confirm or refuse it in your
conversation with Claude. A request prepared with Lia is confirmed in her conversation, and a
source's proposal goes to Lia (below): the integration sends neither.

### Questions through Lia

While the backend has questions or problems not yet handed to Lia (`inbox` of `get_summary`),
the integration fires the event `lia_inbox` at each refresh. Lia's integration then asks Lia to
review them, and sends what is left for the user under the subject `questions`. Lia's docs
describe the flow ([inbox](https://github.com/mtx26/Lia/blob/main/docs/inbox.md),
[questions](https://github.com/mtx26/Lia/blob/main/docs/questions.md)):

- Lia answers alone with one of the question's choices when what she reads proves it; Tempo
  applies it, and the notification shows her proof with the other choice to correct it.
- Otherwise the notification asks the question, with its choices as buttons, then *Répondre*.
  A question without fixed choices (an unknown place, a conflict, a problem of the plan) comes
  with *Répondre* only.
- A button is applied by Tempo without the model; *Répondre* talks to Lia in the question's
  thread (`lia-tempo-<id>`), where she reads the question.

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

## The Tempo page

The sidebar entry « Tempo » changes the plan by hand, in French or English as your Home Assistant
profile.

- **Planning.** Seven days, with arrows to the other weeks, and under them the work and trainings
  without a time. Tap an item to open it. Imported classes, races and what is done or missed are
  only shown.
- **Add or change** an appointment or a training (at a given time, or « Tempo chooses »), study or a
  task (total work and deadline; Tempo places the sessions). Only the fields you change are sent. An
  event of a series changes for that time only.
- **A study or task session** offers « Not at that time » (its minutes go elsewhere), « Change the
  whole work » and « Give up this work ». « Add a session at a given time » sets one yourself, with
  its own title, length and place; that one is changed or removed alone, and its minutes count in
  the work.
- **Preview.** A change is applied at once, unless another item moves, Tempo chose a time, or the
  plan gets a new problem: the page then shows the days before and after, to apply or correct.
  An overlap beyond the days planned (14 by default) is only told when its day comes within them.
- **History.** Each change, who made it and when, with *Undo*. If a later change touched the same
  item, undo that one first: the page names it.

The page says beforehand what Tempo would refuse and why. It saves nothing while journeys cannot be
computed. If the answer is lost, it says so and reads the planning again: check before you retry.
Recurrence, notes, all-day events and trips are changed in the calendar or in conversation.

Every Home Assistant user allowed to control `calendar.tempo_planning` can use the page; the entry
shows in everyone's sidebar.

## Editing the calendars by hand

`calendar.tempo_planning` and `calendar.tempo_training` accept Home Assistant's own form and its
action `calendar.create_event`. A change is applied at once, without a preview, then the plan is
computed again.

| In the form | What Tempo does |
|---|---|
| Add | A personal event in Planning, a training in Training, fixed at that time, with its notes, place and recurrence. An all-day event blocks its days. |
| Change | Only the fields you change. A flexible event or training moved is held at that time. |
| Delete an event or a training | Cancelled, kept in the history. |
| Delete a study or task session | « Not at that time »: its minutes are planned elsewhere, the total work is unchanged. One you set at a time yourself is removed; Tempo places its minutes again. |
| An event of a series | Home Assistant asks: this one, or this one and the following. The following ones take the new day and time too; one already changed or deleted alone stays so, and one already begun keeps its time. |

- The location is a place Tempo knows, by name or alias. An unknown one is refused: tell the
  assistant where it is first.
- Some changes are refused with their reason: a time or a length for a session Tempo placed itself
  (add a session at that time instead), the recurrence of an existing event, all day to a time (or
  back), a study or task session already begun, an event already done, missed or cancelled.
- Study or tasks with a volume or a deadline are added on [the Tempo page](#the-tempo-page) or in
  conversation, races in conversation.
- A change waits for the re-plan under way, up to 2 minutes.
- Every Home Assistant user or automation allowed to control these entities can edit them.

## No other business controls

Besides the page and these calendars, the integration provides no business service, button, form or
dashboard that changes the plan: every other change goes through the conversation. The buttons of a question are Lia's, and only
answer it (see [Questions through Lia](#questions-through-lia)). The integration's screens hold only technical
configuration (see [Options](home-assistant.md#options)).

Some displayed texts are in French whatever the instance's language, because they come from the
backend or from the integration's own wording: calendar and to-do descriptions, the sentences
of the page's history and refusals, notification texts and the reminder sent with a change to confirm. Entity names are translated
into English and French.
