# Tempo page Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** a « Tempo » page in Home Assistant's sidebar: see the planning, add and edit, preview when something else moves, history with undo.

**Architecture:** one backend route takes the changes of a gesture, computes them once with the existing `prepare`, and applies them at once with `confirm` unless the preview must be shown. The integration serves the page and passes its requests on by websocket commands; the calendar form uses the same route and the same translation of « not at that time ».

**Tech Stack:** FastAPI, SQLAlchemy, Home Assistant 2026.12 (`panel_custom`, `websocket_api`), plain JavaScript.

**Spec:** [2026-12-26-tempo-page-design.md](../specs/2026-12-26-tempo-page-design.md), delivery 2. Needs [the undoable history](2026-12-26-undoable-history.md).

## Global Constraints

- No model called; the browser never gets the backend's address or token.
- Import contracts of `backend/pyproject.toml` unchanged; no migration.
- Plain JavaScript without a build step; French or English as Home Assistant.
- Whoever may control the « Planning » calendar may use the page.
- The page's requests have their own owner (`PAGE = "page"`, `const.py`): never Lia's or Claude's.
- No deployment and no release without the user's agreement.

## Review Focus

- The answer is lost (timeout): the page says that the result is unknown and reloads, it never says « nothing changed ».
- A title of an imported calendar holds HTML: shown as text.
- The browser is in another time zone than Home Assistant: hours and « today » are Home Assistant's.
- Save tapped twice while the plan is computed: one request.
- The session shown was moved by a re-plan since: « not at that time » avoids the time shown, and the other session of the same work is not touched.

## File Structure

| File | Role |
|---|---|
| `backend/src/tempo/application/requests.py` | `submit`, `apply_together`, `Reply.asks`, `Reply.problems` |
| `backend/src/tempo/planning/history.py` | `elements` made public for the preview rule |
| `backend/src/tempo/api/assistant.py` | routes `POST /v1/changes`, `POST /v1/changes/{proposal_id}` |
| `custom_components/tempo/gestures.py` | « not at that time » as operations, for the page and the calendar |
| `custom_components/tempo/page.py` | panel and websocket commands |
| `custom_components/tempo/frontend/tempo-page.js` | the page |

---

### Task 1: the route of a gesture (backend)

**Interfaces — produces:**
- `requests.submit(ctx: OpContext, changes: list[Change]) -> Reply`: the waiting request of the thread lapses, `prepare`, then `confirm` at once unless `reply.asks`.
- `requests.apply_together(ctx: OpContext, changes: list[Change]) -> None`: applied without a preview as one line of the history (calendar form); one that fails raises `OpError`.
- `POST /v1/changes` `{"changes": [{"name", "arguments"}], "at_once": false}` → `{"status": "completed", "change_id", "text"}` or `{"status": "pending_confirmation", "proposal_id", "text", "problems", "days"}`; 422 `{"detail"}` when refused; 403 for a service's token.
- `POST /v1/changes/{proposal_id}` applies the preview → `{"status", "change_id", "text"}`; 422 when obsolete or over. One given up needs no call: it lapses, or the next one replaces it.

The preview is asked when (`_asks`), over the items before and after without the journeys, compared by activity, start, end and mode:
an activity the change does not write differs; or a movable one gets a time it did not have; or the plan has new problems.
What the change writes is read from its recorded rows (`history.elements`), those of the undone change for an undo.

- [ ] Tests in `backend/tests/integration/test_page_changes.py`: `test_a_simple_change_is_applied_at_once` (a fixed appointment in a free slot: `completed`, one history line, `change_id` undoable), `test_it_asks_when_a_session_moves`, `test_it_asks_when_tempo_chose_the_time`, `test_it_asks_for_a_new_problem` (two fixed at the same time), `test_a_title_changed_does_not_ask` (movable training), `test_an_undo_follows_the_same_rule`, `test_a_new_request_replaces_the_page_s_own` (and leaves Claude's), `test_a_refusal_changes_nothing` (detail without « lot interrompu »), `test_no_plan_no_change` (journeys unavailable: 422, nothing kept), `test_two_operations_are_one_line` (`at_once`), `test_a_service_cannot`, `test_the_page_s_preview_is_not_a_pending_proposal`.
- [ ] Run them: they fail (404). Implement. Run them with `test_mcp.py test_history.py test_api_ha.py`: pass.
- [ ] Commit.

### Task 2: the integration

**Interfaces — produces:**
- `TempoApiClient.submit(changes, *, at_once=False) -> dict`, `TempoApiClient.confirm(proposal_id) -> dict` (120 s); `change` removed.
- `gestures.avoid_session(client, activity_id, start, end) -> list[dict]`: `clear_time` first when a time given holds it.
- Websocket commands, refused without control of « Planning »: `tempo/page` → `{"places", "horizon_days", "journeys"}`; `tempo/read` `{operation: get_schedule|list_activities|get_history, arguments}`; `tempo/submit` `{name, arguments}` (create_event, update_event, cancel_event, undo_change); `tempo/avoid` `{activity_id, start, end}`; `tempo/confirm` `{proposal_id}`. Error codes: `refused` (the backend's words), `unknown` (no answer in time), `unavailable`.
- Panel `tempo`, registered with the entry, removed with it.

- [ ] Tests in `homeassistant/tests/test_page.py`: panel registered and removed; each command's request to the backend; permission refused; an operation outside the list refused; the three error codes; the coordinator refreshed after a change. In `test_calendar.py`: a session deleted is one request with both operations and `at_once`.
- [ ] Implement, run the Home Assistant suite, Ruff, mypy. Extend `test_ha_contract.py` with `submit` and `confirm`. Commit.

### Task 3: the page

`tempo-page.js` defines `tempo-page` (properties `hass`, `narrow`, `panel`): the layout and words of the approved mock-up, with « Without a time » (open movable activities whose window begins within the horizon and whose placed time is under their need).

- Form of an element: read by `list_activities` over its own period; only what differs from what was shown is sent.
- Read-only: `source` ical, `class`, `race`, a state done, partly done or missed, and what is over.
- Save disabled with the reason next to the field: no title (study excepted), no length, end of the window before the length fits, a deadline or an edited time already past, journeys unavailable.
- Undo refused beforehand: the line says which change to undo first.
- [ ] Write it. Drive it in a browser at phone width (390 px) against a test backend through the real websocket handlers: add, edit, preview, apply, correct, undo, « not at that time », « give up », the five lines of Review Focus. Commit.

### Task 4: documentation and delivery

- [ ] ARCHITECTURE.md (§1, §2 rule 13, §4, §5, §9, §12), AGENTS.md (product rules), README.md, `docs/` (home-assistant, usage), `tempo-integrations` skill in both folders. `validate`, independent review, PR « Refs #77, #80 ».
