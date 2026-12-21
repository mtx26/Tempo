# Connected services API

A trusted service writes its own items into the plan through the API, with its own token and
the same operations as the conversation. An item belongs to its service through two fields:
`source` (the service name) and `external_id` (the service's stable identifier for the item).

## Authentication

- Send the service's token as `Authorization: Bearer <token>`. Each service has its own token
  (see [server settings](configuration.md#server-settings)).
- A service's token only calls `POST /v1/operations/create_event` and
  `POST /v1/operations/delete_event`, and only for its own source:

  | Service | Token | `source` |
  |---|---|---|
  | coachbox | `tempo_coachbox_token` | `coach` |
  | moodlebox | `tempo_moodlebox_token` | `moodle` |

- A missing or unknown token returns 401. Another route, or another source, returns 403.
- The OpenAPI schema, with every operation and its fields, is served at `GET /v1/openapi.json`
  to the tokens that open the whole API (Home Assistant's), not to a service's token.

## create_event

Creates the item, or updates it in place when the same `source` and `external_id` are sent
again: an item is never duplicated. The other fields are those of the conversation's
`create_event` (`title`, `kind`, `scheduling`, `start`, `duration_minutes`, `deadline`, …).

| Field | Meaning |
|---|---|
| `source` | The service name, for example `coach`. Never `ical`, which belongs to the university timetable. Required with `external_id`. |
| `external_id` | The service's stable identifier for the item. Required with `source`. |
| `suggested_day` | A date: the day the service advises. A preference: Tempo may move the item. |
| `suggested_time` | `HH:MM`: the advised time on `suggested_day` (required with it). |
| `after` | The external identifiers of items already sent by the same service that this item never starts before the end of. An unknown identifier is an error. |
| `completed` | Study and tasks only: `true` when the work is handed in. The item becomes done and its remaining sessions are removed. |

A service's item is a single activity: `rrule`, `per` and `locked` are refused.

The result's `outcome` is one of:

| `outcome` | Meaning |
|---|---|
| `created` | A new item. |
| `updated` | The item existed and changed. |
| `unchanged` | The item existed with the same values. |
| `proposed` | The item is protected (see below): the new version waits as a proposal. |
| `completed` | `completed: true` marked the item done. |

## delete_event

Takes `source` and `external_id`. Deletes the item and its sessions; the `after` order of the
service's other items no longer refers to it. An unknown or already deleted item returns
`outcome: "absent"`, without an error.

## Protected items

An item that the user locked, modified, completed or cancelled is never overwritten by its
service:

- A new version becomes a proposal for the user to approve. The same version sent again
  proposes nothing.
- A deletion only notifies the user; the item is kept and the answer contains `kept: true`.
- `completed: true` still marks a locked or modified item done.

## Items waiting for confirmation

Some items are kept but not planned until the user completes them (status `to_confirm`):

- A flexible activity sent without `duration_minutes`.
- A competition (`kind: race`) sent without `start`. It is fixed and needs the window of its
  day: `window_start` `<day>T00:00`, `window_end` the next day at `T00:00`.

The user is notified (« Séances à confirmer »), except for Moodle deadlines.

## Errors and retries

- A request the operation refuses returns 422 with the reason.
- An `Idempotency-Key` header makes a request safe to repeat: the same key returns the first
  answer while it is kept ([data retention](operations.md#data-retention)). The same key with a
  different body returns 409.

## Services

### moodlebox

The independent moodlebox service sends the Moodle deadlines:

- Each deadline is a task: `kind: task`, `deadline`, `source: moodle`.
- Without an estimate, the task is kept but not planned. It is listed with its deadline and
  never announced as « Séances à confirmer »: the user gives its duration to Lia.
- Once handed in, the task is sent again in place with `completed: true`. It is then done, even
  without an estimate.

### coachbox

The independent coachbox service (repository `coachbox`, image `ghcr.io/mtx26/coachbox`) reads
the coach's mailbox, extracts the sessions from each e-mail and sends them with `source: coach`
and the external identifier `<Message-ID>#<n>`. Tempo itself reads no e-mail. The coachbox
configuration, secrets and operation are described in its own README.
