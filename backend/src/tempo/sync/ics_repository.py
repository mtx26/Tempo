"""Persist iCal imports idempotently and safely: each occurrence is a class, a fixed personal
activity of the source ``ical`` (ARCHITECTURE.md §5, §6).

- Occurrences are matched by (feed, UID, RECURRENCE-ID), their ``source_ref``
  (``occurrence_ref``); changes update rows in place.
- Disappeared occurrences are cancelled to keep history; reappearing ones are restored.
  Occurrences whose UID is invalid in the current feed are never cancelled.
- An empty feed while classes are active is recorded as ``suspect`` and nothing is removed
  (protects the classes from truncated downloads); real cancellations, even many, apply.
- The lateness tolerated (« retard toléré ») comes from the title
  (``domain.models.class_late_allowed``) unless the user answered for the series
  (``set_exam``, ``user_modified``): an occurrence added later takes that answer.
- Concurrent syncs of one feed are serialised by a transaction-scoped advisory lock.
- Each sync writes a ``sync_run`` row and an audit entry listing occurrence keys and changed
  field names (no event titles or locations, to limit personal data in the audit log).

The caller owns the transaction. Callers should parse the feed over the sync window plus a
margin, so that an occurrence moved just beyond the window is seen as changed, not removed.
"""

from datetime import datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from tempo.db.models import ICAL, ActivityRow, AuditEntry, SyncRun, column_length
from tempo.domain.models import FixedEvent, class_late_allowed
from tempo.sync.ics import IcsImport, Window

type OccurrenceKey = tuple[str, str | None]

_FIELDS = ("start_at", "end_at", "summary", "location")


def occurrence_ref(feed: str, uid: str, recurrence_id: str | None) -> str:
    """The identity of an occurrence (``activity.source_ref``): the feed's name, the UID and
    the RECURRENCE-ID (empty for a single event)."""
    return f"{feed}|{uid}|{recurrence_id or ''}"


def series_ref(ref: str) -> str:
    """The beginning of the identity of every occurrence of the same series (feed, UID)."""
    return ref.rsplit("|", 1)[0] + "|"


def _key(ref: str | None) -> OccurrenceKey:
    uid, recurrence_id = (ref or "").split("|", 1)[1].rsplit("|", 1)
    return uid, recurrence_id or None


def _values(row: ActivityRow) -> dict[str, Any]:
    return {
        "start_at": row.earliest_start_at,
        "end_at": row.latest_end_at,
        "summary": row.title,
        "location": row.location,
    }


def _incoming(event: FixedEvent) -> dict[str, Any]:
    return {
        "start_at": event.start,
        "end_at": event.end,
        "summary": event.summary[: column_length(ActivityRow.title)],
        "location": event.location,
    }


def _changed_fields(row: ActivityRow, event: FixedEvent) -> list[str]:
    stored, incoming = _values(row), _incoming(event)
    return [name for name in _FIELDS if stored[name] != incoming[name]]


def _snapshot(values: dict[str, Any]) -> dict[str, Any]:
    """One occurrence as the user knows it (the sync log describes changes with it)."""
    return {
        "title": values["summary"],
        "start": values["start_at"].isoformat(),
        "end": values["end_at"].isoformat(),
        "location": values["location"],
    }


def _apply(row: ActivityRow, event: FixedEvent) -> None:
    row.earliest_start_at, row.latest_end_at = event.start, event.end
    row.duration_minutes = ceil(event.duration / timedelta(minutes=1))
    row.title, row.location = event.summary[: column_length(ActivityRow.title)], event.location
    if not row.user_modified:  # else the user's answer about an exam
        row.late_allowed = class_late_allowed(row.title)


def class_row(feed: str, event: FixedEvent, now: datetime) -> ActivityRow:
    """A new occurrence of ``feed`` as the sync writes it: a class."""
    row = ActivityRow(
        kind="personal",
        scheduling="fixed",
        source=ICAL,
        source_ref=occurrence_ref(feed, *event.key),
        status="active",
        created_at=now,
    )
    _apply(row, event)
    return row


def _find(session: Session, feed: str, key: OccurrenceKey) -> ActivityRow | None:
    return session.scalars(
        select(ActivityRow).where(
            ActivityRow.source == ICAL, ActivityRow.source_ref == occurrence_ref(feed, *key)
        )
    ).first()


def _answered(session: Session, ref: str) -> ActivityRow | None:
    """An occurrence of the same series the user said is an exam or not (``set_exam``)."""
    return session.scalars(
        select(ActivityRow)
        .where(
            ActivityRow.source == ICAL,
            ActivityRow.user_modified,
            ActivityRow.source_ref.startswith(series_ref(ref), autoescape=True),
        )
        .limit(1)
    ).first()


class _ChangeLog:
    def __init__(self) -> None:
        self.counts = {"added": 0, "removed": 0, "changed": 0, "restored": 0}
        self.changes: list[dict[str, Any]] = []

    def record(
        self,
        change: str,
        key: OccurrenceKey,
        fields: list[str] | None = None,
        *,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
    ) -> None:
        self.counts[change] += 1
        entry: dict[str, Any] = {"change": change, "uid": key[0], "recurrence_id": key[1]}
        if fields is not None:
            entry["fields"] = fields
        entry.update({k: v for k, v in (("before", before), ("after", after)) if v})
        self.changes.append(entry)


def _upsert(
    session: Session,
    feed: str,
    stored: dict[OccurrenceKey, ActivityRow],
    incoming: dict[OccurrenceKey, FixedEvent],
    log: _ChangeLog,
    now: datetime,
) -> None:
    for key, event in incoming.items():
        row = stored.get(key) or _find(session, feed, key)
        after = _snapshot(_incoming(event))
        if row is None:
            row = class_row(feed, event, now)
            if (answered := _answered(session, row.source_ref or "")) is not None:
                row.user_modified, row.late_allowed = True, answered.late_allowed
            session.add(row)
            log.record("added", key, after=after)
        elif row.status == "cancelled":
            _apply(row, event)
            row.status = "active"
            log.record("restored", key, after=after)
        elif fields := _changed_fields(row, event):
            before = _snapshot(_values(row))
            _apply(row, event)
            log.record("changed", key, fields, before=before, after=after)


def _pair_moves(
    session: Session,
    feed: str,
    stored: dict[OccurrenceKey, ActivityRow],
    incoming: dict[OccurrenceKey, FixedEvent],
) -> list[tuple[ActivityRow, FixedEvent]]:
    """Occurrences whose key changed because the series moved (new RECURRENCE-ID) or a single
    event became recurring: pair vanished and new occurrences of the same UID so they are
    reported as CHANGED rows, not removed + added.

    Same count for a UID: chronological one-to-one pairing (the whole series shifted).
    Otherwise: pairing only when an old and a new occurrence fall on the same local date."""
    vanished: dict[str, list[ActivityRow]] = {}
    for key, row in stored.items():
        if key not in incoming and row.status != "cancelled":
            vanished.setdefault(key[0], []).append(row)
    appeared: dict[str, list[FixedEvent]] = {}
    for key, event in incoming.items():
        if key not in stored and _find(session, feed, key) is None:
            appeared.setdefault(key[0], []).append(event)
    pairs: list[tuple[ActivityRow, FixedEvent]] = []
    for uid in vanished.keys() & appeared.keys():
        old = sorted(vanished[uid], key=lambda r: r.earliest_start_at)
        new = sorted(appeared[uid], key=lambda e: e.start)
        if len(old) == len(new):
            pairs.extend(zip(old, new, strict=True))
            continue
        free = list(new)
        for row in old:
            day = row.earliest_start_at.astimezone(new[0].start.tzinfo).date()
            match = next((e for e in free if e.start.date() == day), None)
            if match is not None:
                free.remove(match)
                pairs.append((row, match))
    return pairs


def apply_ics_sync(
    session: Session,
    feed: str,
    imported: IcsImport,
    window: Window,
    *,
    now: datetime,
) -> tuple[SyncRun, list[dict[str, Any]]]:
    """Reconcile the classes of ``feed`` overlapping ``window`` with ``imported``. Returns the
    run and its changes with the old and new values (to tell the user; the audit keeps no
    event text)."""
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"ics:{feed}"))))
    w_start, w_end = window
    rows = session.scalars(
        select(ActivityRow).where(
            ActivityRow.source == ICAL,
            ActivityRow.source_ref.startswith(f"{feed}|", autoescape=True),
            ActivityRow.earliest_start_at < w_end,
            ActivityRow.latest_end_at > w_start,
        )
    ).all()
    stored: dict[OccurrenceKey, ActivityRow] = {_key(r.source_ref): r for r in rows}
    incoming = {event.key: event for event in imported.events}
    log = _ChangeLog()
    for row, event in _pair_moves(session, feed, stored, incoming):
        fields = ["recurrence_id", *_changed_fields(row, event)]
        del stored[_key(row.source_ref)]
        row.source_ref = occurrence_ref(feed, *event.key)
        before = _snapshot(_values(row))
        _apply(row, event)
        stored[event.key] = row
        log.record(
            "changed",
            event.key,
            sorted(set(fields)),
            before=before,
            after=_snapshot(_incoming(event)),
        )
    _upsert(session, feed, stored, incoming, log, now)

    to_remove = [
        (key, row)
        for key, row in stored.items()
        if key not in incoming and row.status != "cancelled" and key[0] not in imported.invalid_uids
    ]
    suspect = bool(to_remove) and not incoming  # an empty feed, never applied
    if not suspect:
        for key, row in to_remove:
            row.status = "cancelled"
            log.record("removed", key, before=_snapshot(_values(row)))

    run = SyncRun(
        source=feed,
        started_at=now,
        window_start=w_start,
        window_end=w_end,
        status="suspect" if suspect else "success",
        skipped={"skipped": imported.skipped, "warnings": imported.warnings},
        **log.counts,
    )
    session.add(run)
    session.flush()
    private = ("before", "after")
    changes = [{k: v for k, v in c.items() if k not in private} for c in log.changes]
    details: dict[str, Any] = {"source": feed, **log.counts, "changes": changes}
    if suspect:
        details["withheld_removals"] = len(to_remove)
    session.add(
        AuditEntry(
            at=now,
            actor="worker",
            action="ics_sync",
            entity="sync_run",
            entity_id=str(run.id),
            details=details,
        )
    )
    session.flush()
    return run, log.changes
