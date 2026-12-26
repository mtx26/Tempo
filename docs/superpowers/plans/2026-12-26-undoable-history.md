# Undoable history Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every change is one readable history line that Lia, Claude and later the page can undo.

**Architecture:** A PostgreSQL trigger on the tables of the plan's elements writes each row before and
after into `change_row`, only while a change is being recorded (`tempo.change` set for the
transaction). It sees ORM writes, SQL statements and cascades alike. `planning/history.py` starts the
recording, finds what blocks an undo and restores the rows; `undo_change` is a catalog operation, so
the existing previews, confirmations and re-plan apply without a special case.

**Tech Stack:** PostgreSQL 17 plpgsql, Alembic, SQLAlchemy 2, FastAPI, pytest on a real PostgreSQL.

**Spec:** `docs/superpowers/specs/2026-12-26-tempo-page-design.md` (delivery 1: sections « Undo »,
« Constraints », « Done when »). The page is delivery 2, with a plan of its own.

## Global Constraints

- Import contracts unchanged; migration `0049` tested up and down.
- The plan itself is never restored: the usual re-plan runs.
- Can be undone: activities and series, work and « done » reports, conditions, class attendance, exam
  marks, planned locations, reminders. Shown, not undone: places and their access, residences,
  settings, calendar synchronisations, a re-plan asked for, changes made before the update.
- No « redo »; an undo adds no line of its own.
- Messages to the user in French; code, comments and docs in English.

## Review Focus

- A place of a deleted activity has been deleted since: a clear refusal, nothing half restored (Task 4).
- The worker extended the series between the change and its undo: no orphan or stale occurrence (Task 4).
- The worker marked the session missed, or the retention purged it, since the change: the undo still
  works (Task 4).
- A preview is refused or expires: no line and no recorded row remain (Task 2).
- Two undos of the same change confirmed one after the other: the second is refused (Task 5).

---

### Task 1: Record what a change writes

**Files:** create `backend/src/tempo/db/alembic/versions/0049_undoable_history.py`,
`backend/src/tempo/planning/history.py`; modify `backend/src/tempo/db/models.py`; test
`backend/tests/integration/test_history.py`.

**Produces:**
- `AuditEntry.change_id: uuid | None` (indexed), `.words: str | None`, `.undone_at: datetime | None`,
  `.undone_by: str | None`
- `ChangeRow` (`change_row`): `id` bigint identity, `change_id` uuid indexed, `table_name`, `before`,
  `after` (jsonb, null for an insert, a delete)
- `history.recording(session, change_id) -> Iterator[None]` (context manager)

- [ ] Tests: inside `recording`, an ORM update, an SQL `delete` and the cascade of a deleted activity
  each leave their row with exact `before` / `after`; outside it, nothing; an exception in a savepoint
  leaves no row and stops the recording.
- [ ] Run them, see them fail.
- [ ] Migration: columns, table, function `record_change()` and one `AFTER INSERT OR UPDATE OR DELETE`
  row trigger on `activity`, `recurrence_series`, `condition`, `class_attendance`,
  `planned_location`, `reminder`, `work_log`, `plan_item`. The function returns at once when
  `current_setting('tempo.change', true)` is null or empty. `recording` flushes, then
  `set_config('tempo.change', id, true)`, and flushes before it clears it; no `finally`: the
  savepoint's rollback restores the setting.
- [ ] Tests pass; `test_persistence.py` (migrations up and down, models match) passes. Commit.

### Task 2: One change per decision

**Files:** modify `assistant/catalog.py` (`OpContext`, `Operation`, `run_operation`),
`application/requests.py` (`replay`), `planning/proposals.py` (`decide`), `db/store.py` (`audit`).

**Produces:** `OpContext.change_id: uuid | None` (None: each operation is its own change),
`Operation.undoable: bool`, `audit(...) -> AuditEntry` with `change_id=`.

- [ ] Tests: two operations confirmed together share one `change_id`; two direct ones do not; a refused
  preview leaves neither entry nor row; an `upsert_place` in the request has an entry without rows; a
  coach's change that is accepted has rows.
- [ ] `undoable=True` on create_event, update_event, cancel_event, delete_event, report_activity,
  log_work, set_condition, delete_condition, set_class_attendance, set_planned_location,
  clear_planned_location, create_reminder, cancel_reminder, set_exam: `run_operation` runs their
  handler in `recording`. `replay` gives its context one new `change_id`.
- [ ] Tests pass. Commit.

### Task 3: The sentence and the list

**Files:** modify `application/requests.py`, `api/assistant.py`, `assistant/catalog.py`
(`get_history`), `planning/history.py`; adapt `test_catalog_characterization.py`, `test_operations.py`.

**Produces:** `requests.run_change(ctx, name, arguments) -> dict` = `run_operation` then its `_effect`
words on the entry, used by `replay` and `POST /v1/operations/{name}`. `get_history(limit, before)`:
`{"entries": [{id, at, actor, text, undoable, undo_first?, undone_at?, undone_by?}], "more": bool}`;
`id` is the change, newest first, `before` an ISO time. An entry without words has its operation's label.

- [ ] Tests: the text of a line equals the words of its preview; one line for a two-step request;
  `undoable` false for a place, a synchronisation and an entry without `change_id`; `undo_first` names
  the later line; paging with `before`. A re-plan of the worker, journeys and acknowledged
  notifications are not lines.
- [ ] Implement, tests pass. Commit.

### Task 4: Undo

**Files:** modify `planning/history.py`, `assistant/catalog.py`; test `test_history.py`.

**Produces:** `history.blocking(session, change_id) -> AuditEntry | None`,
`history.undo(session, change_id, *, actor, now) -> None` (raises `DomainError`), operation
`undo_change(change_id)` (mutates, replan, label « annulation du changement »), result
`{"undone": <text>, "kept": [<text of what stays>]}`.

- [ ] Test `test_every_undoable_operation_comes_back`: for each `undoable` operation (the test fails if
  one has no case), snapshot the eight tables, run, undo, compare. `plan_item` is left out except for
  sessions already begun.
- [ ] Tests of the Review Focus lines for this task; of the reverse order (same activity refused with
  « annule d'abord « … » », another occurrence allowed, overlapping planned locations refused, an
  undone line no longer blocks); of an activity on a past day; of a request mixed with a place.
- [ ] Restore: collapse the rows of a change to first `before` and last `after`. Created: deleted
  (activities by `delete_activity`; a series with every occurrence it has now). Deleted: inserted
  again, parents first. Updated: only the columns the change altered. A series put back: its future
  occurrences materialised since and not edited are deleted, then `expand_series`. Finally
  `session.expire_all()` and the entries marked undone. An `IntegrityError` becomes « impossible :
  un élément lié n'existe plus ».
- [ ] Tests pass. Commit.

### Task 5: Lia and Claude

**Files:** modify `application/requests.py` (`_effect`), `application/conversation.py` (one line on
history and undo); test `test_history.py`, `test_mcp.py`, `test_assistant_characterization.py`.

- [ ] Tests: `propose_changes` with `undo_change` shows « Annulation : … » and the days changed;
  confirming applies it and adds no line; refusing changes nothing; a second confirmed undo is refused;
  `[undo_change, create_event]` gives a line for the event only; a change made through
  `POST /v1/operations` by Home Assistant is undone from a turn of Lia.
- [ ] Implement, tests pass. Commit.

### Task 6: Documentation and checks

- [ ] ARCHITECTURE.md §2, §4, §5, §9, §12; `docs/model/data.md`, `docs/usage.md`; one line on the
  size of `change_row` in `docs/operations.md`.
- [ ] `validate` skill, import contracts, independent review of the branch, PR « Refs #80 », CI green.
