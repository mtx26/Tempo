# Editing the plan from Home Assistant's calendar — design

Status: approved by the user on 26/12/2026 (issue #77).

## Why

A small change (add an appointment, shift an hour) takes too long to write to Lia. The user
wants to make it by hand, without an AI, mostly on the phone.

## Approaches

| | What it is | Trade-off |
|---|---|---|
| **A. Home Assistant's own calendar form** | The Tempo calendars declare create, update and delete | Very little code, works in the app; applied at once without a preview; only the fields of that form |
| B. A Tempo card | Own form (kind, duration, deadline, fixed or free) and a preview | Complete, but much more code and slower to fill in |
| Separate site | — | Dropped: its own login and address, for a longer gesture |

The user chose A and B (26/12). They are two pieces of work: this document is A; B gets its own
design once A is in service.

## Decided by the user

- The conversation is no longer the only interface for changes: the calendar form is a second one.
- Deleting one session of study work means « not at that time »: its minutes are planned
  elsewhere before the deadline, the total is unchanged. Moving one session of work split in
  sessions is refused with a clear message.

## Behaviour

- **Editable:** « Planning » and « Entraînements ». « Trajets » stays read-only; imported
  classes are in none of them.
- **Add:** « Planning » creates a personal event, « Entraînements » a training, both fixed at the
  time given, with the title, notes, place, all-day and recurrence of the form.
- **Change:** only the fields that differ from the plan are sent (`update_event`). A flexible
  event or training moved is held at the time given, as in conversation.
- **Delete:** an event or a training is cancelled (`cancel_event`, kept in history). A study or
  task session: `clear_time`, then an avoided strict condition of its activity on that slot.
- **Recurring:** Home Assistant asks « this one » or « this one and the following », mapped to
  `occurrence` and `following`. After review: « following » works to delete only; to change, it is
  refused until the operation stops losing occurrences (#78).
- A change is applied at once; the existing re-plan follows. Home Assistant then refreshes.
- The backend's refusal is shown as it is (time already past, race made flexible, etc.).

## Calls made without the user (to correct if wrong)

- The delete rule applies to every study or task session, in one block or several: a tap on the
  calendar never abandons the work itself.
- Changing the length of a study or task session is refused: it would change the whole estimate.
- An unknown place is refused rather than saved without a journey, which would lose the departure
  alert. Known names and aliases work.
- Refused, with a message: changing the recurrence rule, switching between all-day and timed,
  changing or deleting a session already done, partly done or missed.
- An all-day event is given to Home Assistant as dates, so that its form shows « all day ».
- The generated lines of a description (« Type : … ») stay for the tablet; whatever else the user
  writes there is saved as notes.
- Deleting a study or task session already begun is refused: the plan keeps a session under way,
  so nothing would change.

## Constraints

- No new business rule in the integration: it only translates the form into catalog operations.
  No backend change is expected.
- Whoever may control these calendar entities in Home Assistant may edit them. Assistants gain
  nothing: Home Assistant only gives them a tool that reads calendars.
- Updated with the code: ARCHITECTURE.md §1 and §2, AGENTS.md (product rules), the « No business
  controls » section of docs/home-assistant-reference.md, README.md.

## Not in A

Study or tasks with a volume or a deadline, races, a preview, undo: Lia, or B later.

## Done when

- Home Assistant tests cover add, change, delete, a series, a study session and a refusal.
- On the real phone: an appointment added, moved and deleted; a study session deleted comes back
  at another time.

## Left to the builder

How the edited item is found from its `uid`, how a series is told to Home Assistant
(`recurrence_id`), the wording of the messages.
