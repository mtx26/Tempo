# Connected services API

A trusted service writes its own items into the plan, and reads them back, through the API, with its own token and
the same operations as the conversation. An item belongs to its service through two fields:
`source` (the service name) and `external_id` (the service's stable identifier for the item).

## Authentication

- Send the service's token as `Authorization: Bearer <token>`. Each service has its own token
  (see [server settings](configuration.md#server-settings)).
- A service's token only calls `POST /v1/operations/create_event`,
  `POST /v1/operations/delete_event` and `POST /v1/operations/list_activities`, and only for
  its own source:

  | Service | Token | `source` |
  |---|---|---|
  | coachbox | `tempo_coachbox_token` | `coach` |

- A missing or unknown token returns 401. Another route, or another or missing source, returns 403.
- The OpenAPI schema, with every operation and its fields, is served at `GET /v1/openapi.json`
  to the tokens that open the whole API (Home Assistant's), not to a service's token.

## create_event

Creates the item, or updates it in place when the same `source` and `external_id` are sent
again: an item is never duplicated. The other fields are those of the conversation's
`create_event` (`title`, `kind`, `scheduling`, `start`, `duration_minutes`, `deadline`, …).

| Field | Meaning |
|---|---|
| `source` | The service name, for example `coach`. Never `ical`, which belongs to the calendars imported from Home Assistant. Required with `external_id`. |
| `external_id` | The service's stable identifier for the item. Required with `source`. |
| `suggested_day` | A date: the day the service advises. A preference: Tempo may move the item. |
| `suggested_time` | `HH:MM`: the advised time on `suggested_day` (required with it). |
| `after` | The external identifiers of items already sent by the same service that this item never starts before the end of. An unknown identifier is an error. |

A service's item is a single activity: `rrule` and `per` are refused, and so is `start` for a
flexible item (`suggested_time` advises a time).

The result's `outcome` is one of:

| `outcome` | Meaning |
|---|---|
| `created` | A new item. |
| `updated` | The item existed and changed. |
| `unchanged` | The item existed with the same values. |
| `proposed` | The item is protected (see below): the new version waits as a proposal. |

## delete_event

Takes `source` and `external_id`. Deletes the item and its sessions; the `after` order of the
service's other items no longer refers to it. [Protected](#protected-items), or given a session at
a time by the user, it is kept. An unknown or already deleted item returns
`outcome: "absent"`, without an error.

## list_activities

With `source`, lists only that service's items; a service's token must send its own. The other
fields are those of the conversation's `list_activities` (`start`, `end`, `kind`, `text`,
`include_inactive`); without `start`, the upcoming items. Each item carries its `external_id`
and its `planned_start`: for a fixed item, its start; for a flexible one, the start of its
first planned session, `null` until Tempo places it (for example just after `create_event`).

## Protected items

An item that the user modified (a time given included), or that is done, partly done, missed
or cancelled, is never overwritten by its service:

- A new version becomes a proposal for the user to approve. The same version sent again
  proposes nothing. Approved, it changes nothing on an item done, partly done or missed: the
  user's report stays.
- A deletion only notifies the user; the item is kept and the answer contains `kept: true`.
- `completed: true` still marks a modified item done.

## Items waiting for confirmation

Some items are kept but not planned until the user completes them (status `to_confirm`):

- A flexible activity sent without `duration_minutes`.
- A competition (`kind: race`) sent without `start`. It is fixed and needs the window of its
  day: `window_start` `<day>T00:00`, `window_end` the next day at `T00:00`.

The user is notified (« Séances à confirmer »).

## Errors and retries

- A request the operation refuses returns 422 with the reason.
- An `Idempotency-Key` header makes a request safe to repeat: the same key returns the first
  answer while it is kept ([data retention](operations.md#data-retention)). The same key with a
  different body returns 409.

## Services

### coachbox

The independent coachbox service (repository `coachbox`, image `ghcr.io/mtx26/coachbox`) reads
the coach's mailbox, extracts the sessions from each e-mail and sends them with `source: coach`
and the external identifier `<Message-ID>#<n>`. It reads them back with `list_activities` to
learn the day Tempo chose for a flexible session. Tempo itself reads no e-mail. The coachbox
configuration, secrets and operation are described in its own README.
