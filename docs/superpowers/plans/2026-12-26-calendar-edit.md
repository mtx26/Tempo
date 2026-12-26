# Calendar editing (A) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** « Planning » and « Entraînements » accept create, update and delete from Home Assistant's own calendar form.

**Architecture:** `TempoCalendarEntity` translates the form into existing catalog operations through `TempoApiClient.result`. It compares the form with the item it last showed under that `uid`, so a re-plan in between is never sent back as the user's change. No backend change.

**Tech Stack:** Home Assistant custom integration, `pytest-homeassistant`.

**Spec:** docs/superpowers/specs/2026-12-26-calendar-edit-design.md

## Global Constraints

- One implementation per business rule: refusals of the backend are shown, not re-implemented.
- Messages through `strings.json`, `translations/en.json`, `translations/fr.json` (same keys).
- `uid`, unique IDs and the generated description lines do not change (the tablet reads them).

## Review Focus

- The plan moved a session after the page was opened: a title change must not send the old time.
- All-day event across several days: Home Assistant's end day is excluded, Tempo's last day included.
- Backend unreachable while saving: an error in the form, never a silent success.
- Notes emptied, or typed without « Notes : »: saved as typed.
- « This and following » on an event of a series, and never on a study goal.

### Task 1: Show what the form needs

**Files:** `custom_components/tempo/calendar.py`, `homeassistant/tests/test_calendar.py`

- [ ] Tests: an `all_day` item becomes an event with `date` bounds; an item with `series_id` has a `recurrence_id`, a study one does not; features are 7 on both editable calendars and 0 on « Trajets ».
- [ ] `item_to_event`: dates when `all_day`; `recurrence_id = item["start"]` for an event of a series; range filter on `start_datetime_local`.
- [ ] `_attr_supported_features` by calendar; `_seen: dict[str, dict]` filled by `async_get_events` (items shown, older ones dropped once over), completed by the coordinator's items.

### Task 2: Create, change, delete

**Files:** the same, `strings.json`, `translations/{en,fr}.json`

- [ ] Tests on the websocket commands `calendar/event/create|update|delete`, asserting the exact body sent to each operation, including every line of Review Focus and every refusal of the spec (nothing sent).
- [ ] `async_create_event(**kwargs)`: `create_event` with `scheduling: fixed`, `kind` personal or training.
- [ ] `async_update_event(uid, event, recurrence_id, recurrence_range)`: `update_event` with the changed fields only; none changed: no call.
- [ ] `async_delete_event(uid, recurrence_id, recurrence_range)`: `cancel_event`; study and tasks: `update_event {clear_time}` then `set_condition` (avoided, strict, the slot in local instants).
- [ ] After a change, the coordinator refreshes.

### Task 3: The replanning rule, on the real planner

**Files:** a backend integration test beside the existing condition tests

- [ ] A split study planned, one session avoided as the calendar does it: after the re-plan no session overlaps the slot and the planned total is unchanged.

### Task 4: Documentation and checks

**Files:** `ARCHITECTURE.md` §1 and §2, `AGENTS.md`, `README.md`, `docs/home-assistant-reference.md`, `docs/how-it-works.md`

- [ ] The conversation and the calendar form are the two interfaces for changes.
- [ ] `validate` skill, independent review, pull request « Refs #77 ».
