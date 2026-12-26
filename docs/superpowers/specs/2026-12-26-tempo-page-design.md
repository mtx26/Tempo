# A Tempo page in Home Assistant — design

Status: approved by the user on 26/12/2026 (issues #77 part B and #80).

## Why

The calendar form (0.42.0) makes a small change quickly, but it only knows appointments and
trainings at a fixed time, shows nothing of what the change moves, and cannot be undone. The user
wants the rest without an AI, mostly on the phone: every kind of activity, « Tempo chooses the
time », the effect before it is applied, and a history to look back and undo, which Lia can use too.

## Approaches

| | Trade-off |
|---|---|
| A card in the dashboards | One more thing to place in each dashboard; recommended first, not chosen |
| Home Assistant's native forms | Less code; no real preview, slower on the phone |
| **A page of its own, in the sidebar** | More room, always at the same address; one more screen to open |

For undo:

| | Trade-off |
|---|---|
| An inverse operation for each operation | One more rule for each of them, and no exact return for a deletion |
| **What each change wrote, before and after, restored** | One mechanism for every operation; only changes made after the update can be undone |
| Restore a copy of the whole planning | Loses everything done since |

## Decided by the user

- A new page in Home Assistant (26/12).
- The preview opens only when something else moves; a simple change is applied at once (26/12).
- The history is seen and undone on screen, and Lia can undo, changes made by hand included (26/12).
- A change whose element was changed again since is refused, naming the change to undo first (26/12).
- From 0.42.0: deleting a study or task session means « not at that time », its total is unchanged.

## The page

Clickable mock-up shown to the user on 26/12; it settles the layout and the words. A sidebar entry
« Tempo », one centred column on a computer, French or English as Home Assistant.

- **Planning**: a strip of seven days with arrows to the other weeks; the chosen day's activities with
  time, title, kind, place, and « Fixed » or « Movable ». Tapping one opens it.
- **Without a time**: under the days, the work and trainings that did not fit or that miss a length,
  with the same form. Otherwise they would appear nowhere on the page.
- **Add**: appointment, study, task or training; title; place among the known ones; then
  - appointment or training: at a given time (day, start, length), or « Tempo chooses » (length, at
    the latest);
  - study or task: total work and deadline; Tempo places the sessions.
- **Edit**: the same form. Only what the user changes is sent; the rest (notes, recurrence) stays.
  A recurring event is changed for that occurrence only.
- **A study or task session** offers three gestures instead: « Not at that time », « Change the whole
  work », « Give up this work ».
- **Read-only**: imported classes, races, and what is done or missed.
- **Preview**: before and after by day, with the existing `tempo-plan-preview`; Correct or Apply.
- **History**: what changed, who (by hand, Lia, Claude, a service), when, and Undo. Newest first,
  with a way to load older ones. After an immediate change, a message offers Undo as well.

While the plan is computed (up to about 20 s on a full week), the page says so and blocks a second
save. If the answer is lost, it says that the result is unknown and reloads the planning.

## When the preview opens

One rule, in the backend, for every change of the page, undo included. The change is computed once,
as a preview; it is applied at once with that same plan unless:

1. a session or activity that the change does not name moves, appears or disappears; journeys do
   not count, since they follow their activity;
2. Tempo chose a time in this change: a movable activity, work, a session placed elsewhere;
3. the plan has a new problem: overlap, late journey, work that no longer fits.

## What would be refused

Decided by the user (26/12): the page handles beforehand what is known to be refused.

- The form does not offer a refused choice, or says why next to the field and keeps Save disabled:
  a missing title or length, a time already past, an end before the start, a deadline before the
  work can fit, an element that cannot be edited, a change that cannot be undone (with the one to
  undo first).
- The backend keeps the rules: the page shows what the backend says of each element and does not
  write them a second time. A refusal nobody could foresee is shown in the form, which stays filled.
- When the plan cannot be computed (journeys unavailable), the page says so as soon as it opens and
  Save is disabled. If this happens while saving, nothing is changed and the form stays filled.
  *My reading of the user's answer: no change is saved without its plan.*

## Undo

- Each history entry of a change keeps its sentence in French, as in the previews, and the state,
  before and after, of the rows it wrote. The plan itself is not kept: it is computed again.
- **One line for one decision**: a request of Lia or Claude with several changes is one line, undone
  as a whole. A gesture of the page or of the calendar form is one line, even when it takes two
  operations. A coach's change that the user accepts is one too.
- In a request that also adds a place, for instance, undoing takes back what can be undone and says
  what stays. Such a remainder never blocks an older undo.
- `undo_change` is an operation of the catalog like the others. Lia and Claude get it with no
  special case, with their usual preview; `get_history` gives them the sentence, the identifier, and
  whether it can be undone.
- Undoing puts back what the change wrote, then the usual re-plan runs. Fixed activities return
  exactly; movable sessions may get another time, and the preview shows it.
- **Reverse order**: refused if a later change, not undone, touched the same element; the answer names
  it. The same element is the same activity with its conditions, attendance and work (a reminder, or
  the order after an activity, only holds what adds or removes that activity); for a
  series, each occurrence is its own, and a change of the series touches all of them; for planned
  locations, periods that overlap. What Tempo writes by itself (a re-plan, an event over) does not
  count as a change.
- Undoing an addition removes the activity. For a series, this includes the occurrences Tempo has
  added since. An activity added on a past day by mistake can be removed this way.
- An undone line stays in the history, marked as undone, with who did it. The undo adds no line of
  its own: a request that undoes one change and makes another has a line for the other only. There
  is no « redo ».
- **Can be undone**: activities and series, work and « done » reports, conditions, class attendance,
  exam marks, planned locations, reminders. **Shown, not undone**: places and their access,
  residences, settings, calendar synchronisations, a re-plan the user asked for, and changes made
  before the update.
- If a service sends again an element whose change was undone, it is written again: a source keeps
  authority over its own elements.

## Constraints

- No model is called. Home Assistant passes the page's requests to the backend; the browser never
  gets the backend's address or token.
- The page and the calendar form share one translation of gestures into operations (« not at that
  time » exists there already), and the preview uses the existing `prepare` and `confirm`.
- Whoever may control the « Planning » calendar in Home Assistant may use the page, as for the form.
- The page has its own thread: it never joins or cancels a preview of Lia or Claude. A new save
  replaces the page's own waiting preview, never joins it.
- Plain JavaScript without a build step, like the existing elements.
- Migration of the history table tested up and down. Import contracts unchanged.
- Updated with the code: ARCHITECTURE.md (§1, §2 with rule 13, §4, §5, §9, §12), AGENTS.md (product
  rules), README.md, `docs/`, the `tempo-integrations` skill in both folders.

## Calls made without the user (to correct if wrong)

- The three cases that open the preview, and journeys left out of them.
- The « Without a time » list, which the mock-up does not show.
- What « the same element » is.
- No save from the page while the plan cannot be computed; the calendar form still accepts one.
- One line for a whole request; no « redo »; places, residences and settings not undone.
- Recurrence, notes, all-day events and journeys are not in the page yet: the calendar form and
  Lia do them.
- « This one and the following » stays out until #78 is fixed.

## Not in this work

Places, residences, settings, conditions, class attendance and reminders as forms; races; drag and
drop; a card for dashboards.

## Order of delivery

1. History with undo in the backend: Lia and Claude can use it at once.
2. The page: planning, add, edit, preview, history.

## Done when

- One test for each operation that can be undone: make it, undo it, and find the same state again;
  plus a series extended since, the reverse order, a request mixed with a place, and an activity on a
  past day. A « done » report on a session already over is planned again rather than put back.
- Backend tests for each case that opens the preview, and for a simple change applied at once.
- The page is driven in a browser at phone width against a test backend: add, edit, preview, undo.
- On the real phone: an appointment added in one go, another that moves a study session and shows its
  preview, both undone, one from the page and one by Lia.

## Left to the builder

How the rows are captured, the routes and websocket commands, where the sentence is computed within
the import contracts, the file split, the wording of messages.
