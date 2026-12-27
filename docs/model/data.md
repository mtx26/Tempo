# Data model

The persistent data of Tempo: the PostgreSQL schema (`backend/src/tempo/db/models.py`, Alembic
migrations up to `0043`), plus the small store of the Home Assistant integration. PostgreSQL is
the single source of truth; Home Assistant keeps no planning data. Only the backend writes the
database: the API (operations of the catalogue, pushes of Home Assistant), the worker and the
migrations (`python -m tempo.db`).

Notation: a class is a table, an attribute a column (`?`: nullable), `{PK}`, `{FK}` and
`{unique}` are its constraints; a filled diamond means the rows are deleted with their owner
(`ON DELETE CASCADE`), a plain line keeps them (`SET NULL` or `RESTRICT`, named on the line). A
dotted arrow is a reference kept in JSON or text, without a foreign key.

## D04 — Activities, plan and requests

```mermaid
classDiagram
  %% sync: tables
  class activity {
    id: uuid #123;PK#125;
    kind: str #123;study, task, training, race, personal, class#125;
    title: str
    notes: text
    scheduling: str #123;fixed, flexible#125;
    status: str #123;active, to_confirm, done, partial, missed, cancelled#125;
    duration_minutes: int?
    session_min, session_max: int?
    earliest_start_at: timestamptz
    latest_end_at: timestamptz?
    place_id, depart_place_id: str? #123;FK#125;
    source: str
    source_ref: str? #123;unique with source#125;
    series_id: uuid? #123;FK#125;
    occurrence_key: str? #123;unique with series_id#125;
    part_of: uuid? #123;FK activity#125;
    travel_to, travel_back, all_day, busy, indoor: bool
    late_allowed: bool?
    user_modified: bool
    received: json?
    created_at: timestamptz
  }
  class recurrence_series {
    id: uuid #123;PK#125;
    rrule: str
    dtstart: timestamptz
    timezone: str
    template: json
    created_at: timestamptz
    ended_at: timestamptz?
  }
  class plan_item {
    id: uuid #123;PK#125;
    kind: str #123;session, travel#125;
    activity_id: uuid? #123;FK#125;
    anchor: str? #123;unique#125;
    start_at, end_at: timestamptz
    state: str?
    origin_id, destination_id: str?
    journey, observed: json?
    version_id: uuid? #123;FK#125;
  }
  class work_log {
    id: uuid #123;PK#125;
    activity_id: uuid #123;FK#125;
    block_id: uuid? #123;FK#125;
    minutes: int
    recorded_at: timestamptz
    note: text
    idempotency_key: str? #123;unique#125;
  }
  class class_attendance {
    activity_id: uuid #123;PK, FK#125;
    absent: bool
    arrive_at, leave_at: timestamptz?
  }
  class slot {
    id: uuid #123;PK#125;
    wanted: bool
    weight: int?
    category: str?
    activity_id: uuid? #123;FK#125;
    trips: bool
    criteria: json?
    ranges: json
    source: str #123;user, coach, time#125;
    note: text
    created_at: timestamptz
  }
  class schedule_version {
    id: uuid #123;PK#125;
    created_at: timestamptz
    state: str #123;active, superseded, rejected#125;
    solver_status: str
    summary: json
  }
  class proposal {
    id: uuid #123;PK#125;
    kind: str
    title: str
    status: str #123;pending, approved, rejected, obsolete#125;
    details: json
    dedupe_key: str #123;unique#125;
    input_revision: str?
    user_id, conversation_id: str?
    created_at: timestamptz
    expires_at, decided_at, handed_at: timestamptz?
  }
  class notification {
    id: uuid #123;PK#125;
    kind: str
    title: str
    message: text
    dedupe_key: str #123;unique#125;
    created_at: timestamptz
    due_at, acknowledged_at, resolved_at: timestamptz?
    subject: json?
  }
  class reminder {
    id: uuid #123;PK#125;
    message: str
    target_type: str #123;time, activity#125;
    target_id: str?
    offset_minutes: int
    remind_at: timestamptz?
    rrule: str?
    status: str #123;active, cancelled, done#125;
    created_at: timestamptz
  }
  recurrence_series "0..1" -- "0..*" activity : occurrences, SET NULL
  activity "0..1" *-- "0..*" plan_item : sessions
  activity "0..1" *-- "0..*" activity : sessions at a time (part_of)
  activity "1" *-- "0..*" work_log
  activity "1" *-- "0..1" class_attendance
  activity "0..1" *-- "0..*" slot : scope
  plan_item "0..1" -- "0..*" work_log : block, SET NULL
  schedule_version "0..1" -- "0..*" plan_item : published by, SET NULL
  reminder ..> activity : target_id
  proposal ..> activity : details.activity_id
  notification ..> activity : subject
```

A `plan_item` of kind `session` belongs to an activity; a `travel` has none and is known by its
`anchor` (what it serves). A `slot` is a scheduling condition: on everything, a category or one
activity, or on journeys (`trips`, `criteria`). At most one `schedule_version` is `active` (a
unique partial index): the plan in force. States and their changes: [behaviour](behaviour.md)
(D05 activity, D21 session, D14 proposal, D23 notification).

## D17 — Places and presence

```mermaid
classDiagram
  %% sync: tables
  class place {
    id: str #123;PK#125;
    name: str
    latitude, longitude: float
    motis_stop_id: str?
    zone: str? #123;unique#125;
    radius_m: float?
  }
  class place_alias {
    alias: str #123;PK#125;
    place_id: str #123;FK#125;
  }
  class base_location {
    id: uuid #123;PK#125;
    place_id: str #123;FK#125;
    start_day: date
    length_days: int
    every_days: int
  }
  class planned_location {
    id: uuid #123;PK#125;
    place_id: str #123;FK#125;
    start_at, end_at: timestamptz
    travel_to, travel_back: bool
  }
  class place_access {
    id: uuid #123;PK#125;
    place_id, access_place_id: str #123;FK#125;
    access_minutes: int
    start_at, end_at: timestamptz?
  }
  class travel_profile {
    feed_version: str #123;PK#125;
    origin_place_id, destination_place_id: str #123;PK, FK#125;
    service_date: date #123;PK#125;
    context_hash: str #123;PK#125;
    journeys: json
    computed_at: timestamptz
  }
  class phone_position {
    entity_id: str #123;PK#125;
    latitude, longitude, accuracy_m: float
    observed_at, received_at: timestamptz
    in_zones: json?
  }
  class activity {
    place_id, depart_place_id: str? #123;FK#125;
  }
  place "1" *-- "0..*" place_alias
  place "1" -- "0..*" base_location : RESTRICT
  place "1" -- "0..*" planned_location : RESTRICT
  place "1" -- "0..*" place_access : place, RESTRICT
  place "1" -- "0..*" place_access : access point, RESTRICT
  place "1" -- "0..*" travel_profile : origin, CASCADE
  place "1" -- "0..*" travel_profile : destination, CASCADE
  place "0..1" -- "0..*" activity : place or departure, SET NULL
  phone_position ..> place : in_zones names zones
```

A place used by a base location, a planned location or an access point cannot be deleted
(`RESTRICT`); the catalogue also refuses while activities, series or trip conditions still use
it. Base locations tile the days in a cycle (one place each day). A profile is deleted with
either of its places.

## Technical tables

| Table | What it keeps | Written by | Read by |
|---|---|---|---|
| `app_setting` | Settings (`SETTING_DEFAULTS`), `departure_check`, `vehicle_sighting`, `phone_place`, the times stated for change days, idempotency keys (`idem:*`, 2 days) | API, worker | API, worker |
| `replan_state` | One row: the re-plan request, its causes and the worker's last attempt | API, worker | worker, previews |
| `job_run` | State, last success and last error of each worker job | worker | `/v1/diagnostics` |
| `sync_run` | Each reconciliation of an imported calendar, with its counts and status | API | `get_sources_status` |
| `audit_entry` | Every change, by actor and entity, never purged; the entries of one decision share `change_id` | API, worker | `get_history` |
| `change_row` | The rows a change wrote, before and after it, never purged | the trigger `record_change` | `undo_change`, `get_history` |

The worker's retention purges notifications acknowledged 90 days ago, proposals decided
180 days ago, expired drafts after 7 days, replaced plan versions and finished study and task sessions after 30 days, and
idempotency keys after 2 days; activities are history and stay
([operations](../operations.md#data-retention)).

## Home Assistant

The integration stores only the live notifications of trips still to end
(`Store` `tempo.live.<entry>`, `notify_bridge.py`), so that a restart of Home Assistant still
ends them. Its options (backend URL, phones, chosen zones and calendars) are those of its
config entry.
