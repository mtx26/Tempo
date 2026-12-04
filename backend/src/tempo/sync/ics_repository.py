"""Persist iCal imports idempotently and safely: each occurrence is a class, a fixed personal
activity of the source ``ical`` (ARCHITECTURE.md §5, §6).

- Occurrences are matched by (feed, UID, RECURRENCE-ID), their ``source_ref``
  (``db.models.occurrence_ref``); changes update rows in place.
- The location (iCal LOCATION) is translated by the place aliases when written, never stored
  as text: ``place_id``, NULL when nothing translates it (``worker.jobs.ics_sync`` asks where
  it is); an alias added or changed updates the classes at the next sync. A room is known by
  its building, the text before its first dot (``buildings``): the aliases are building codes.
- Disappeared occurrences are cancelled to keep history; reappearing ones are restored.
  Occurrences whose UID is invalid in the current feed are never cancelled.
- An empty feed while classes are active is recorded as ``suspect`` and nothing is removed
  (protects the classes from truncated downloads); real cancellations, even many, apply.
- The lateness tolerated (« retard toléré ») comes from the title
  (``domain.models.class_late_allowed``) unless the user answered for the series
  (``set_exam``, ``user_modified``): an occurrence added later takes that answer, and the
  journeys of the latest occurrence of its series (there, back, departure place), read for
  the whole import in one query.
- Concurrent syncs of one feed are serialised by a transaction-scoped advisory lock.
- Each sync writes a ``sync_run`` row and an audit entry listing occurrence keys and changed
  field names (no event titles or locations, to limit personal data in the audit log).

The caller owns the transaction. Callers should parse the feed over the sync window plus a
margin, so that an occurrence moved just beyond the window is seen as changed, not removed.
"""

from datetime import datetime, timedelta
from math import ceil
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from tempo.db.models import (
    ICAL,
    ActivityRow,
    AuditEntry,
    SyncRun,
    column_length,
    occurrence_ref,
    series_ref,
)
from tempo.db.store import place_directory
from tempo.domain.models import FixedEvent, class_late_allowed
from tempo.sync.ics import IcsImport, Window
from tempo.transport.places import ROOMS, PlaceDirectory

type OccurrenceKey = tuple[str, str | None]


def _key(ref: str | None) -> OccurrenceKey:
    uid, recurrence_id = (ref or "").split("|", 1)[1].rsplit("|", 1)
    return uid, recurrence_id or None


def _view(row: ActivityRow) -> dict[str, Any]:
    """An occurrence as the user knows it: what the sync compares before and after applying
    its event (the audit names the fields changed) and tells (``worker.jobs._ics_change``)."""
    return {
        "start_at": row.earliest_start_at,
        "end_at": row.latest_end_at,
        "summary": row.title,
        "place_id": row.place_id,
    }


def buildings(location: str | None) -> str | None:
    """An iCal LOCATION as the aliases name it: the buildings of its rooms, each the text before
    its first dot (« NiDeVinci.Vaughan, NiDeVinci.Russel » → « NiDeVinci »)."""
    if location is None:
        return None
    rooms = (room.split(".", 1)[0].strip() for room in ROOMS.split(location))
    return ", ".join(dict.fromkeys(room for room in rooms if room))


def _apply(row: ActivityRow, event: FixedEvent, places: PlaceDirectory) -> list[str]:
    """Write ``event`` on its row, its location translated by ``places``; the fields of the
    occurrence it changes."""
    before = _view(row)
    row.earliest_start_at, row.latest_end_at = event.start, event.end
    row.duration_minutes = ceil(event.duration / timedelta(minutes=1))
    row.title = event.summary[: column_length(ActivityRow.title)]
    place = places.resolve(buildings(event.location))
    row.place_id = None if place is None else place.id
    if not row.user_modified:  # else the user's answer about an exam
        row.late_allowed = class_late_allowed(row.title)
    return [name for name, value in _view(row).items() if before[name] != value]


def class_row(feed: str, event: FixedEvent, now: datetime, places: PlaceDirectory) -> ActivityRow:
    """A new occurrence of ``feed`` as the sync writes it: a class."""
    row = ActivityRow(
        kind="class",
        scheduling="fixed",
        source=ICAL,
        source_ref=occurrence_ref(feed, *event.key),
        status="active",
        created_at=now,
    )
    _apply(row, event, places)
    return row


def _latest(session: Session, refs: list[str]) -> dict[str, ActivityRow]:
    """The stored occurrence of the series of each of ``refs`` that starts last, by series: one
    query, one condition per series."""
    latest: dict[str, ActivityRow] = {}
    if series := {series_ref(ref) for ref in refs}:
        for row in session.scalars(
            select(ActivityRow)
            .where(or_(*(ActivityRow.in_series(prefix) for prefix in series)))
            .order_by(ActivityRow.earliest_start_at)
        ):
            latest[series_ref(row.source_ref or "")] = row
    return latest


class _ChangeLog:
    def __init__(self, places: PlaceDirectory) -> None:
        self.places = places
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
        for name, view in (("before", before), ("after", after)):
            if view:  # as told to the user (``worker.jobs._ics_change``): its place by name
                place = self.places.get(view["place_id"])
                entry[name] = {
                    "start_at": view["start_at"].isoformat(),
                    "end_at": view["end_at"].isoformat(),
                    "summary": view["summary"],
                    "location": None if place is None else place.name,
                }
        self.changes.append(entry)


def _upsert(
    session: Session,
    feed: str,
    known: dict[OccurrenceKey, ActivityRow],
    incoming: dict[OccurrenceKey, FixedEvent],
    log: _ChangeLog,
    now: datetime,
) -> None:
    """Add, restore or change every occurrence of the import (``known``: those stored). A new
    occurrence takes from the stored occurrence of its series that starts last the user's
    answer about an exam (written on every occurrence, ``set_exam``: that one's, when it is
    ``user_modified``) and its journeys (``update_event``)."""
    new = [occurrence_ref(feed, *key) for key in incoming if key not in known]
    latest = _latest(session, new)
    for key, event in incoming.items():
        row = known.get(key)
        if row is None:
            row = class_row(feed, event, now, log.places)
            if (last := latest.get(series_ref(row.source_ref or ""))) is not None:
                if last.user_modified:
                    row.user_modified, row.late_allowed = True, last.late_allowed
                row.travel_to, row.travel_back = last.travel_to, last.travel_back
                row.depart_place_id = last.depart_place_id
            session.add(row)
            log.record("added", key, after=_view(row))
        elif row.status == "cancelled":
            _apply(row, event, log.places)
            row.status = "active"
            log.record("restored", key, after=_view(row))
        else:
            before = _view(row)
            if fields := _apply(row, event, log.places):
                log.record("changed", key, fields, before=before, after=_view(row))


def _pair_moves(
    stored: dict[OccurrenceKey, ActivityRow],
    incoming: dict[OccurrenceKey, FixedEvent],
    known: dict[OccurrenceKey, ActivityRow],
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
        if key not in known:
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
    # Every stored occurrence the import names, in the window or not: one query.
    known = stored | {
        _key(r.source_ref): r
        for r in session.scalars(
            select(ActivityRow).where(
                ActivityRow.source == ICAL,
                ActivityRow.source_ref.in_([occurrence_ref(feed, *k) for k in incoming]),
            )
        )
    }
    log = _ChangeLog(place_directory(session))
    for row, event in _pair_moves(stored, incoming, known):
        del stored[_key(row.source_ref)]
        row.source_ref = occurrence_ref(feed, *event.key)
        before = _view(row)
        fields = ["recurrence_id", *_apply(row, event, log.places)]
        stored[event.key] = known[event.key] = row
        log.record("changed", event.key, sorted(fields), before=before, after=_view(row))
    _upsert(session, feed, known, incoming, log, now)

    to_remove = [
        (key, row)
        for key, row in stored.items()
        if key not in incoming and row.status != "cancelled" and key[0] not in imported.invalid_uids
    ]
    suspect = bool(to_remove) and not incoming  # an empty feed, never applied
    if not suspect:
        for key, row in to_remove:
            row.status = "cancelled"
            log.record("removed", key, before=_view(row))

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
