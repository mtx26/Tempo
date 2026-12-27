"""The history of the changes, each undone as a whole (ARCHITECTURE.md §9, issue #80).

A change is one decision of the user, whatever its operations: the entries of the audit that
share its ``change_id``. While it is recorded, the trigger ``record_change`` (revision 0049)
keeps the rows it writes, before and after it. Undoing it puts them back; the plan itself is
never put back: the usual re-plan runs."""

import uuid
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import and_, bindparam, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tempo.db.models import (
    ActivityRow,
    AuditEntry,
    Base,
    ChangeRow,
    PlanItemRow,
    RecurrenceSeriesRow,
)
from tempo.domain.ops import DomainError, delete_activity, update_series

ORDER = (
    "recurrence_series",
    "activity",
    "plan_item",
    "work_log",
    "slot",
    "class_attendance",
    "planned_location",
    "reminder",
)
"""The tables recorded, a row after those it refers to."""
KEYS = {"class_attendance": "activity_id"}
"""The key of a table, when it is not ``id``."""
OF_ACTIVITY = frozenset({"plan_item", "work_log", "slot", "class_attendance"})
"""The tables whose rows belong to an activity: the same element as it."""
SILENT = ("op:acknowledge_notification", "op:undo_change")
"""Operations that are not a change of the user's: no line."""


@contextmanager
def recording(session: Session, change_id: uuid.UUID) -> Iterator[None]:
    """What is written inside belongs to ``change_id``. An error leaves the setting to the
    rollback of the savepoint it is in, which every change has (a failed transaction would
    refuse the statement)."""
    session.flush()  # what was pending before is not part of it
    setting = text("SELECT set_config('tempo.change', :change, true)")
    session.execute(setting, {"change": str(change_id)})
    yield
    session.flush()
    session.execute(setting, {"change": ""})


# --- the lines ---


@dataclass(frozen=True, slots=True)
class Line:
    """A line of the history: a change, or an entry made before the changes were recorded."""

    id: uuid.UUID
    entries: list[AuditEntry]
    recorded: bool
    undo_first: uuid.UUID | None

    @property
    def undoable(self) -> bool:
        return self.recorded and self.undo_first is None and self.entries[0].undone_at is None


def lines(
    session: Session,
    limit: int,
    before: datetime | None = None,
    *,
    preparing: uuid.UUID | None = None,
) -> tuple[list[Line], bool]:
    """The last ``limit`` changes made before ``before``, newest first, and whether there are
    older ones. What Tempo does by itself (re-plans, departures) is not a change, nor is what
    the turn is ``preparing``, undone at its end."""
    key = func.coalesce(AuditEntry.change_id, AuditEntry.id)
    shown = or_(
        and_(AuditEntry.action.startswith("op:"), AuditEntry.action.not_in(SILENT)),
        and_(
            AuditEntry.action == "ics_sync",
            func.jsonb_array_length(AuditEntry.details["changes"]) > 0,
        ),
        and_(  # a source's change the user accepted; a preview's changes have their own entries
            AuditEntry.action == "proposal_approved",
            AuditEntry.details["kind"].astext == "coach_plan_change",
        ),
    )
    at = func.max(AuditEntry.at)
    said = or_(AuditEntry.words.is_(None), AuditEntry.words != "")  # "": it changed nothing
    page = select(key).where(shown, said).group_by(key).order_by(at.desc(), key).limit(limit + 1)
    if preparing is not None:
        page = page.where(key != preparing)
    if before is not None:
        page = page.having(at < before)
    found = list(session.scalars(page))
    ids, more = found[:limit], len(found) > limit
    entries: dict[uuid.UUID, list[AuditEntry]] = defaultdict(list)
    for entry in session.scalars(
        select(AuditEntry).where(shown, key.in_(ids)).order_by(AuditEntry.at)
    ):
        entries[entry.change_id or entry.id].append(entry)
    kept = set(
        session.scalars(select(ChangeRow.change_id).where(ChangeRow.change_id.in_(ids)).distinct())
    )
    first = blocking(session, [i for i in kept if entries[i][0].undone_at is None])
    return [Line(i, entries[i], i in kept, first.get(i)) for i in ids], more


def blocking(session: Session, changes: Collection[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    """For each of these changes that cannot be undone yet, the last change made since, not
    undone, that wrote one of the same elements: undone first (user's decision of 26/12)."""
    if not changes:
        return {}
    start = select(func.min(ChangeRow.id)).where(ChangeRow.change_id.in_(changes))
    undone = select(AuditEntry.change_id).where(
        AuditEntry.undone_at.is_not(None), AuditEntry.change_id.is_not(None)
    )
    rows = session.scalars(
        select(ChangeRow)
        .where(
            ChangeRow.id >= start.scalar_subquery(),
            or_(ChangeRow.change_id.in_(changes), ChangeRow.change_id.not_in(undone)),
        )
        .order_by(ChangeRow.id)
    )
    written: dict[uuid.UUID, list[ChangeRow]] = {}
    for row in rows:
        written.setdefault(row.change_id, []).append(row)
    order = list(written)  # oldest first
    touched = {change: _elements(session, own) for change, own in written.items()}
    periods = {change: _periods(own) for change, own in written.items()}
    found: dict[uuid.UUID, uuid.UUID] = {}
    for change in changes:
        for later in reversed(order[order.index(change) + 1 :] if change in written else []):
            if touched[change] & touched[later] or any(
                start < other_end and other_start < end
                for start, end in periods[change]
                for other_start, other_end in periods[later]
            ):
                found[change] = later
                break
    return found


def elements(session: Session, changes: Collection[uuid.UUID]) -> set[str]:
    """What these changes wrote (``_elements``), those being prepared included."""
    rows = session.scalars(select(ChangeRow).where(ChangeRow.change_id.in_(changes)))
    return _elements(session, rows)


def _states(row: ChangeRow) -> Iterable[dict[str, Any]]:
    return (state for state in (row.before, row.after) if state is not None)


def _elements(session: Session, rows: Iterable[ChangeRow]) -> set[str]:
    """The elements these rows belong to: an activity with its conditions, attendance, sessions
    and work; a series with every occurrence it has now, those the worker added since included. A
    reminder of an activity, a session set at a time of it, or the order after it, depends only on
    its being there: it shares an element (``there:``) with what adds or removes it, not with its
    other changes. A session set at a time depends on the deadline of its task too (``end:``)."""
    found: set[str] = set()
    series: set[str] = set()
    for row in rows:
        if row.table_name == "activity" and None in (row.before, row.after):
            found |= {f"there:{state['id']}" for state in _states(row)}
        elif row.table_name == "activity" and (row.before or {}).get("latest_end_at") != (
            row.after or {}
        ).get("latest_end_at"):
            found |= {f"end:{state['id']}" for state in _states(row)}
        for state in _states(row):
            own = state.get("activity_id") if row.table_name in OF_ACTIVITY else None
            found.add(str(own or state[KEYS.get(row.table_name, "id")]))
            if row.table_name == "recurrence_series":
                series.add(state["id"])
            elif row.table_name == "activity" and state.get("part_of"):
                found |= {f"there:{state['part_of']}", f"end:{state['part_of']}"}
            elif row.table_name == "reminder" and state["target_id"]:
                found.add(f"there:{state['target_id']}")
            elif row.table_name == "slot":
                found |= {f"there:{r['after']}" for r in state["ranges"] if r.get("after")}
    if series:
        occurrences = select(ActivityRow.id).where(ActivityRow.series_id.in_(series))
        for value in session.scalars(occurrences):  # it may add or remove any of them
            found |= {str(value), f"there:{value}"}
    return found


def _periods(rows: Iterable[ChangeRow]) -> list[tuple[datetime, datetime]]:
    """The periods of the planned locations: they never overlap, so neither do their changes."""
    return [
        (datetime.fromisoformat(state["start_at"]), datetime.fromisoformat(state["end_at"]))
        for row in rows
        if row.table_name == "planned_location"
        for state in _states(row)
    ]


# --- undo ---


def undo(session: Session, change_id: uuid.UUID, *, actor: str, now: datetime) -> list[AuditEntry]:
    """Put back what the change wrote and mark its entries undone. Inside the savepoint of its
    operation: everything or nothing. Returns its entries."""
    made = select(AuditEntry).where(AuditEntry.change_id == change_id).order_by(AuditEntry.at)
    entries = list(session.scalars(made))
    if any(entry.undone_at is not None for entry in entries):
        raise DomainError("ce changement est déjà annulé")
    rows = list(
        session.scalars(
            select(ChangeRow).where(ChangeRow.change_id == change_id).order_by(ChangeRow.id)
        )
    )
    if not entries or not rows:
        raise DomainError("ce changement ne peut pas être annulé")
    if later := blocking(session, [change_id]).get(change_id):
        raise DomainError(
            f"le même élément a changé depuis : annulez d'abord « {words(session, later)} »"
        )
    try:
        _put_back(session, rows, now)
    except IntegrityError as exc:  # a place deleted since, for instance
        raise DomainError("impossible : un élément dont il dépend n'existe plus") from exc
    session.execute(
        update(AuditEntry)
        .where(AuditEntry.change_id == change_id)
        .values(undone_at=now, undone_by=actor)
    )
    session.expire_all()  # read again: the rows were written without the ORM
    return entries


def recorded(session: Session, change_id: uuid.UUID) -> bool:
    """Whether the change wrote anything that can be put back."""
    row = select(ChangeRow.id).where(ChangeRow.change_id == change_id).limit(1)
    return session.scalar(row) is not None


def words(session: Session, change_id: uuid.UUID) -> str:
    """What a change did, in its preview's words."""
    said = session.scalars(
        select(AuditEntry.words)
        .where(AuditEntry.change_id == change_id, AuditEntry.words.is_not(None))
        .order_by(AuditEntry.at)
    )
    return " ".join(filter(None, said)).rstrip(".")


def _put_back(session: Session, rows: list[ChangeRow], now: datetime) -> None:
    first: dict[tuple[str, str], dict[str, Any] | None] = {}
    last: dict[tuple[str, str], dict[str, Any] | None] = {}
    for row in rows:
        state = row.before or row.after or {}
        key = (row.table_name, str(state[KEYS.get(row.table_name, "id")]))
        first.setdefault(key, row.before)
        last[key] = row.after
    # A session set at a time refers to its task, in the same table.
    keys = sorted(
        first,
        key=lambda key: (
            ORDER.index(key[0]),
            bool((first[key] or last[key] or {}).get("part_of")),
        ),
    )
    # Created: removed, a row before those it refers to; a series or a task once the activities
    # it took are back as they were.
    took = {
        str((last[key] or {}).get("part_of"))
        for key in keys
        if key[0] == "activity" and first[key] is not None
    }
    created = [k for k in reversed(keys) if first[k] is None and last[k] is not None]
    late = [k for k in created if k[0] == "recurrence_series" or k[1] in took]
    for table, value in created:
        if (table, value) not in late:
            _remove(session, table, value)
    session.flush()
    for table, value in keys:
        before, after = first[table, value], last[table, value]
        if before is None:
            continue
        if after is None:
            if table == "plan_item":  # the plan that published it may be purged since
                before = {**before, "version_id": None}
            _write(session, table, before, insert=True)
            continue
        changed = {k: v for k, v in before.items() if after.get(k) != v}
        if table == "activity" and "part_of" in changed:
            # The worker closes a session of a task once missed, never an activity of its own.
            changed["status"] = before["status"]
        if table == "plan_item" and _moved(session, value, after):
            changed = {k: v for k, v in changed.items() if k not in ("start_at", "end_at")}
        if changed:
            _write(session, table, changed, insert=False, value=value)
    session.expire_all()
    for table, value in late:
        _remove(session, table, value)
    session.flush()
    for table, value in keys:
        if table == "recurrence_series" and first[table, value] is not None:
            series = session.get(RecurrenceSeriesRow, uuid.UUID(value))
            if series is not None and series.ended_at is None:
                # The occurrences the worker added since follow the series as it was; those
                # still to add are the worker's.
                update_series(session, series, {}, now)


def _moved(session: Session, value: str, left: dict[str, Any]) -> bool:
    """Whether a session is no longer at the time the change left it: a re-plan moved it since,
    and the next one places it."""
    row = session.get(PlanItemRow, uuid.UUID(value))
    return row is not None and (row.start_at, row.end_at) != (
        datetime.fromisoformat(left["start_at"]),
        datetime.fromisoformat(left["end_at"]),
    )


def _remove(session: Session, table: str, value: str) -> None:
    if table == "activity":
        if activity := session.get(ActivityRow, uuid.UUID(value)):
            delete_activity(session, activity)
    elif table == "recurrence_series":  # with the occurrences the worker added since
        for row in session.scalars(select(ActivityRow).where(ActivityRow.series_id == value)):
            delete_activity(session, row)
        session.flush()
        session.delete(session.get_one(RecurrenceSeriesRow, uuid.UUID(value)))
    else:
        model = Base.metadata.tables[table]
        session.execute(model.delete().where(model.c[KEYS.get(table, "id")] == value))


def _write(
    session: Session, table: str, values: dict[str, Any], *, insert: bool, value: str = ""
) -> None:
    """Write the columns kept in ``values`` (JSON), as PostgreSQL reads them back. Updated, a
    row gone since (a session the plan or the retention removed) stays so."""
    names = [c.name for c in Base.metadata.tables[table].columns if c.name in values]
    columns = ", ".join(f'"{name}"' for name in names)
    source = f"SELECT {columns} FROM jsonb_populate_record(NULL::{table}, :row)"  # noqa: S608
    if insert:
        statement = f"INSERT INTO {table} ({columns}) {source}"
    else:
        key = KEYS.get(table, "id")
        statement = f"UPDATE {table} SET ({columns}) = ({source}) WHERE {key} = :value"  # noqa: S608
    row = bindparam("row", type_=ChangeRow.before.type)
    session.execute(
        text(statement).bindparams(row), {"row": values} | ({} if insert else {"value": value})
    )
