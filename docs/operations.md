# Operations

How to watch, upgrade and maintain a running Tempo. The commands of the images are in the
[container image contract](container-images.md), the settings in
[configuration](configuration.md).

## Monitoring

- **`GET /health`** on the API is public: an uptime checker such as Uptime Kuma can call it.
- **`GET /v1/diagnostics`** needs a token that opens the API (Home Assistant's). It gathers:
  - PostgreSQL connections, deadlocks, size and lock waits;
  - the latest jobs and their last success, and the pending re-plan;
  - the worker's last heartbeat (the end of its latest job; stale after 5 minutes);
  - the reachability and state of MOTIS and of the relay, separately, with the relay's counts
    of fresh, stale and untimestamped entities per feed;
  - `problems`: what is configured and failing (database, worker, MOTIS, relay, a real-time
    feed not served, a failed job). The Home Assistant integration exposes this list as the
    diagnostic sensor "Service problems" ([entities](home-assistant-reference.md#entities)).
- **The `job_run` table** holds the last run of each worker job. The `get_sources_status`
  operation and the Home Assistant sensors expose it.
- **The relay's `GET /health`** (port 8090, internal network only) reports, per feed: its
  state, the validation of the last parsed message, the last success, the age of the data, the
  latency, the consecutive errors and the last error (`last_error`). The trip and alert
  counters describe the last message the relay accepted. A stale copy stays visible there and
  is not served to MOTIS. The quota is reported as `requests_last_24h` and, after an HTTP 429,
  `paused_until`. The freshness limits are explained in [routing](routing.md).
- **Logs.** The Docker logs record the latency and result of the API and MOTIS calls, the GTFS
  imports, the graph switches and the GTFS-RT matching. The API logs each call's route
  template, never the requested path: a calendar feed path contains its token.
- **Resources.** Glances and Docker provide CPU, memory and free disk space.

## Upgrading

Update the backend first, then the integration right after ([releasing](releasing.md)):

1. **Backend.** Switch both images, `tempo-backend` and `tempo-routing`, to the new version.
   `python -m tempo.db upgrade`, run with the new `tempo-backend` image, brings the schema to
   its head.
2. **Integration.** Install the release with the same number in Home Assistant
   ([install](home-assistant.md#install)).

To go back to a version with an older schema, downgrade first with the newer image (see the
[container image contract](container-images.md)), or restore a backup.

## Database migrations

The schema starts at revision 0037, a single step that creates the whole schema
(`0037_schema.py` and its `0037_schema.sql`, written by `pg_dump`). The migrations are in
[`backend/src/tempo/db/alembic/versions`](../backend/src/tempo/db/alembic/versions).

| Revision | Change | Downgrade | First Tempo version |
|---|---|---|---|
| 0037 | The whole schema, the 37 former migrations squashed, with the rows they added: the UMONS buildings and their aliases, and the night condition « Nuit » of the default activity hours. | Drops everything. | 0.10.0 (one step from 0.16.0) |
| 0038 | Adds the nullable `replan_state.reasons`: what asked for the waiting re-plan. No data is rewritten. | Drops the column. | 0.21.2 |
| 0039 | Drops the `conversation_turn` table and the `llm_model` setting: Lia holds the conversation. | Recreates the table, empty. The `llm_model` setting is not restored. | 0.22.0 |
| 0040 | Adds the nullable `place.zone` (unique) and `place.radius_m` (positive): the Home Assistant zone of a known place. Adds `phone_position.in_zones`: the zones Home Assistant puts the phone in. | Drops these columns. The places stay. | 0.22.0 |
| 0041 | Lets a study or task activity without its duration be done or cancelled (a Moodle deadline handed in before any estimate). | Turns such activities back to `to_confirm`. | 0.22.0 |
| 0042 | Drops the `residence_switch_at` setting, no longer read since 0.23.0 (a time is given for one change day, in `residence_switches`). | Nothing is restored. | 0.23.1 |
| 0044 | Checks the values of `activity.status` and of a session's `plan_item.state`, and allows one `active` `schedule_version` at most (unique partial index). Lets an activity without its duration be partly done or missed too (a coach's race reported before its duration is known). No data is rewritten. | Drops the checks and the index; such partly done or missed activities go back to `to_confirm`. | 0.32.0 |
| 0045 | Drops `plan_item.locked` and its check (#43: no more padlock). Each activity with locked planned sessions gets a strict wanted condition of source `time` (one range per locked session, local wall clock of `TEMPO_TIMEZONE`) and is marked edited by the user; the slot source check allows `time`. | Locks again the planned sessions of an activity held by a time, removes the `time` conditions and `time_minutes` from the series templates. | 0.33.0 |
| 0046 | Deletes the `job_run` row of the `ics_sync` job and the `ics_url` setting: the worker no longer reads an iCal feed. The classes it imported stay. | Nothing is restored. | 0.39.0 |
| 0047 | Deletes the stored daylight conditions of outdoor trainings and their `daylight` source: the planner reads the daylight at each calculation. | The source is allowed again; nothing is restored. | 0.40.0 |
| 0048 | Gives the split activities and series that carried the former default (no shortest session, stored as 1 minute) the new one, 30 minutes. | Back to 1 minute for those at 30 (one asked for at exactly 30 is not told apart). | 0.41.0 |
| 0049 | Adds `change_row` and the trigger `record_change`, which keep what each change writes, to undo it, and four columns to `audit_entry`. Changes made before it are shown in the history but cannot be undone. | Drops them: the changes made meanwhile can no longer be undone. | 0.43.0 |
| 0050 | Adds `activity.part_of`: the study or task an activity is a session of, set at a day and time. | Drops it: such a session becomes a task of its own again, its minutes then counted twice. | 0.44.0 |

**Databases older than 0037.** Nothing runs for a database already at 0037, and an empty
database gets the same schema and rows as the 37 former migrations in one step. A database
older than 0037 must first be upgraded with the `tempo-backend` image 0.15.0
(`python -m tempo.db upgrade`), then with the current image. The current image cannot roll back
below 0037: restore a backup, or use the 0.15.0 image and its downgrades. The effect of each
former revision and of its downgrade is described in the README of the `v0.15.0` tag.

## Routing data updates

- `gtfs_update` downloads each feed conditionally (ETag), validates it, writes a complete,
  versioned batch under `snapshots/` and points `READY` to it.
- The supervisor of `tempo-routing` imports that batch, or imports again when the MOTIS
  configuration changes, while the current graph keeps serving. It starts the candidate on a
  loopback port and checks its health, street routing, a reference train journey and the stops
  of each GTFS dataset. It switches only when every check passes.
- The previous graph stays in the routing data volume for a restore.
- On a failure, `import-<version>.log` in that volume contains the cause. A failed version is
  not retried until a newer one appears.

## Travel profiles

The worker keeps the journeys between known places in the `travel_profile` table (job
`travel_profiles`):

- The worker reads the version of the served graph from MOTIS's `GET /metrics`.
- At the end of a round, after re-planning, reminders and the departure check, it fills in the
  missing profiles of the horizon, nearest dates first. It spends at most 30 s per round on
  this, and the next re-plan reads what is ready. A missing pair is routed directly.
- After a new import, the profiles of the previous version are deleted at the next round and
  rebuilt for the new one.
- When MOTIS does not answer, nothing is deleted: `job_run` shows `RoutingUnavailableError` and
  the next round waits 15 minutes.
- The table is a cache: emptying it (`TRUNCATE travel_profile`) rebuilds everything.

Beyond these profiles, Tempo keeps MOTIS answers for one planning computation only, so that
results are not reused between two data snapshots.

## Backups

- The production stack keeps a daily backup of the database for 14 days in its `backups`
  volume. Copy the backups off the node.
- A backup contains the events of the calendars Home Assistant sends, in clear like the rest
  of the database ([privacy](home-assistant.md#privacy)): keep copies private.
- Run a restore drill regularly.

## Data retention

The worker purges technical data once a day, after 04:00 local time. A failed purge is retried
at the next round until it succeeds that day.

| Data | Purged |
|---|---|
| Read notifications | 90 days after being read. |
| Decided proposals | 180 days after the decision. A pending plan-change proposal: 180 days after it expired. |
| Replaced or rejected plans | 30 days after their creation. |
| Sessions of study and tasks | 30 days after they ended. The recorded work remains. |
| Drafts of conversation requests | 7 days after they expired. The conversation history is Lia's. |
| `Idempotency-Key` answers | After 2 days. |

Activities are never purged: they are the history. `audit_entry` and `change_row`, which the undo
of a change reads, are never purged automatically.

Two purges run independently: `retention` (the first four rows) and `conversation_retention`
(the last two). Each records its last success in `app_setting`.
