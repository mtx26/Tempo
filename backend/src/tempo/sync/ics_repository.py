"""Persist calendar imports idempotently and safely: each occurrence is a fixed activity of the
source ``ical`` (ARCHITECTURE.md §5, §6), a class or a commitment of another calendar as its
caller says (``kind``), an all-day event shown, never time taken. The calendars are the iCal
feed of the worker and those Home Assistant pushes (issue #25, ``api.calendars``); both are
told to the user the same way (``sync_feed``).

- Occurrences are matched by (feed, UID, RECURRENCE-ID), their ``source_ref``
  (``db.models.occurrence_ref``); changes update rows in place.
- The location (iCal LOCATION) is translated by the place aliases when written: ``place_id``,
  NULL when nothing translates it (``sync_feed`` asks where it is); an alias added or changed
  updates the events at the next sync. A class's room is known by its building, the text
  before its first dot (``buildings``): the aliases are building codes; another commitment's
  place by its text as written (``written_place``). The text of every event is kept beside
  it (``ActivityRow.room``) only to tell and publish a change the place does not show, a
  room in one building (issue #38): the planner and the routing read places.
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
- Each sync writes a ``sync_run`` row and an audit entry listing occurrence keys, changed
  field names and old times (no event titles or locations, to limit personal data in the
  audit log).

The caller owns the transaction. Callers should parse the feed over the sync window plus a
margin, so that an occurrence moved just beyond the window is seen as changed, not removed.
"""

from collections.abc import Mapping
from datetime import datetime, timedelta
from math import ceil
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.orm import Session

from tempo.const import ICS_URL_SETTING, NEAR_TERM_CHANGE
from tempo.db.models import (
    ICAL,
    ActivityRow,
    AuditEntry,
    SyncRun,
    column_length,
    feed_of,
    occurrence_ref,
    series_ref,
)
from tempo.db.store import (
    audit,
    digest,
    get_setting,
    notify,
    place_directory,
    request_replan,
    resolve_absent,
    set_setting,
)
from tempo.domain.models import FixedEvent, class_late_allowed
from tempo.sync.ics import IcsImport, Window
from tempo.timeutil import utc
from tempo.transport.places import ROOMS, PlaceDirectory

type OccurrenceKey = tuple[str, str | None]


def _key(ref: str | None) -> OccurrenceKey:
    uid, recurrence_id = (ref or "").split("|", 1)[1].rsplit("|", 1)
    return uid, recurrence_id or None


def _view(row: ActivityRow) -> dict[str, Any]:
    """An occurrence as the user knows it: what the sync compares before and after applying
    its event (the audit names the fields changed) and tells (``_told``)."""
    return {
        "start_at": row.earliest_start_at,
        "end_at": row.latest_end_at,
        "summary": row.title,
        "place_id": row.place_id,
        "room": row.room,
    }


def buildings(location: str | None) -> str | None:
    """An iCal LOCATION as the aliases name it: the buildings of its rooms, each the text before
    its first dot (« NiDeVinci.Vaughan, NiDeVinci.Russel » → « NiDeVinci »)."""
    if location is None:
        return None
    rooms = (room.split(".", 1)[0].strip() for room in ROOMS.split(location))
    return ", ".join(dict.fromkeys(room for room in rooms if room))


def written_place(location: str | None, kind: str) -> str | None:
    """The text a place is known by: the buildings of a class's rooms (``buildings``), else the
    location as written, as in conversation."""
    if kind == "class":
        return buildings(location)
    return (location or "").strip() or None


def _apply(
    row: ActivityRow, event: FixedEvent, places: PlaceDirectory
) -> tuple[dict[str, Any], list[str]]:
    """Write ``event`` on its row, its location translated by ``places``; the occurrence as it
    was (``_view``) and the fields it changes. The room of a row stored before rooms were kept
    (``received`` NULL) is read for the first time: it was that room, no change."""
    before, unread = _view(row), row.received is None
    row.earliest_start_at, row.latest_end_at = event.start, event.end
    row.duration_minutes = ceil(event.duration / timedelta(minutes=1))
    row.title = event.summary[: column_length(ActivityRow.title)]
    place = places.resolve(written_place(event.location, row.kind))
    row.place_id = None if place is None else place.id
    row.received = {"room": (event.location or "").strip() or None}
    row.all_day, row.busy = event.all_day, not event.all_day
    if row.kind != "class":  # the default of a fixed activity
        row.late_allowed = True
    elif not row.user_modified:  # else the user's answer about an exam
        row.late_allowed = class_late_allowed(row.title)
    if unread:
        before["room"] = row.room
    return before, [name for name, value in _view(row).items() if before[name] != value]


def occurrence_row(
    feed: str, event: FixedEvent, now: datetime, places: PlaceDirectory, kind: str = "class"
) -> ActivityRow:
    """A new occurrence of ``feed`` as the sync writes it, of category ``kind``."""
    row = ActivityRow(
        kind=kind,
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
            if view:  # as told to the user (``_told``): its place by name
                place = self.places.get(view["place_id"])
                entry[name] = {
                    "start_at": view["start_at"].isoformat(),
                    "end_at": view["end_at"].isoformat(),
                    "summary": view["summary"],
                    "location": None if place is None else place.name,
                    "room": view["room"],
                }
        self.changes.append(entry)


def _upsert(
    session: Session,
    feed: str,
    known: dict[OccurrenceKey, ActivityRow],
    incoming: dict[OccurrenceKey, FixedEvent],
    log: _ChangeLog,
    now: datetime,
    kind: str,
) -> None:
    """Add, restore or change every occurrence of the import (``known``: those stored). A new
    occurrence takes from the stored occurrence of its series that starts last the user's
    answer about an exam (written on every occurrence, ``set_exam``: that one's, when it is
    ``user_modified``) and its journeys (``update_event``)."""
    new = [occurrence_ref(feed, *key) for key in incoming if key not in known]
    latest = _latest(session, new)
    for key, event in incoming.items():
        category = "personal" if event.all_day else kind  # its calendar's, which may change
        row = known.get(key)
        if row is not None:
            row.kind = category
        if row is None:
            row = occurrence_row(feed, event, now, log.places, category)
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
            before, fields = _apply(row, event, log.places)
            if fields:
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
    kind: str = "class",
    emptied: bool = False,
) -> tuple[SyncRun, list[dict[str, Any]]]:
    """Reconcile the occurrences of ``feed`` overlapping ``window`` with ``imported`` (``kind``:
    their category; ``emptied``: the calendar is left, an empty import is not then suspect).
    Returns the run and its changes with the old and new values (to tell the user; the audit
    keeps no event text)."""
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
        before, fields = _apply(row, event, log.places)
        fields = sorted(["recurrence_id", *fields])
        stored[event.key] = known[event.key] = row
        log.record("changed", event.key, fields, before=before, after=_view(row))
    _upsert(session, feed, known, incoming, log, now, kind)

    to_remove = [
        (key, row)
        for key, row in stored.items()
        if key not in incoming and row.status != "cancelled" and key[0] not in imported.invalid_uids
    ]
    suspect = bool(to_remove) and not incoming and not emptied  # a truncated read: kept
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
    details: dict[str, Any] = {
        "source": feed,
        **log.counts,
        "changes": [_audited(change) for change in log.changes],
    }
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


def _audited(change: dict[str, Any]) -> dict[str, Any]:
    """A change as the audit keeps it: no event text, and the old times of an occurrence
    changed or removed, which ``planning.views.class_changes`` publishes."""
    kept = {name: value for name, value in change.items() if name not in ("before", "after")}
    if before := change.get("before"):
        kept["previous"] = {name: before[name] for name in ("start_at", "end_at")}
    return kept


def sync_feed(
    session: Session,
    feed: str,
    label: str,
    imported: IcsImport,
    window: Window,
    *,
    now: datetime,
    tz: ZoneInfo,
    until: datetime,
    kind: str = "class",
    emptied: bool = False,
) -> SyncRun:
    """Reconcile ``feed`` (``apply_ics_sync``) and tell the user, under the name ``label``: a
    suspect import, the changes of the coming days, the skipped items (never dropped
    silently) and the unknown places. A new plan is asked for a change told or starting before
    ``until`` (``planning.service.read_until``: past changes count too, the day's residence
    change is the end of its last class)."""
    run, changes = apply_ics_sync(
        session, feed, imported, window, now=now, kind=kind, emptied=emptied
    )
    if run.status == "suspect":
        notify(
            session,
            "ics_suspect",
            f"{label} : lecture suspecte",
            "La lecture semble vide ou a perdu beaucoup d'événements : aucune suppression n'a "
            "été appliquée. Vérifiez la source.",
            f"ics_suspect:{feed}:{now.date()}",
        )
    elif changes:
        soon = [line for c in changes if (line := _told(c, now, tz))]
        if soon:
            notify(
                session,
                "ics_changed",
                f"{label} modifié",
                " ; ".join(soon) + ". Le planning d'étude et les trajets sont recalculés ; "
                "les éléments commencés restent en place.",
                f"ics_changed:{run.id}",
            )
        if soon or any(_starts_before(c, until) for c in changes):
            request_replan(session, now, "ics")
    for warning in [*imported.warnings, *imported.skipped]:
        notify(session, "ics_warning", f"{label} : élément à vérifier", warning, f"icsw:{warning}")
    _ask_locations(session, feed, imported.events, now, kind)
    session.flush()
    return run


def _ask_locations(
    session: Session, feed: str, events: list[FixedEvent], now: datetime, kind: str
) -> None:
    """Where a location no alias translates is (``written_place``): asked once per text, the
    first event to come named, due at its start, until an alias translates it and the next sync
    places the events; the question goes once no event of the feed names it. An all-day event
    has no journey, so no question."""
    places = place_directory(session)
    unknown: dict[str, FixedEvent] = {}
    for event in sorted(events, key=lambda e: utc(e.start)):
        written = written_place(event.location, kind)
        if event.all_day or not written or utc(event.end) <= utc(now):
            continue
        if places.resolve(written) is None:
            unknown.setdefault(written, event)
    asked: set[str] = set()
    for written, event in unknown.items():
        key = f"location:{feed}:{digest(written)}"
        asked.add(key)
        notify(
            session,
            "question",
            "Tempo a besoin d'une précision",
            f"Où a lieu « {event.summary} » (lieu indiqué : « {written} ») ? Donnez le lieu ou son "
            "adresse pour que je planifie le trajet.",
            key,
            due_at=event.start,
            subject={"type": "location", "feed": feed, "text": written},
        )
    resolve_absent(session, ("question",), asked, now, f"location:{feed}:")


def _starts_before(change: dict[str, Any], until: datetime) -> bool:
    """Its old or new time starts before ``until``."""
    return any(
        datetime.fromisoformat(v["start_at"]) < until
        for v in (change.get("before"), change.get("after"))
        if v
    )


def _told(change: dict[str, Any], now: datetime, tz: ZoneInfo) -> str | None:
    """A change of the coming days as told to the user (None: later, or nothing the user sees
    of it differs: an occurrence its series only renumbered). An occurrence added or removed:
    its times and place; else all that differs of it, old → new: its title, times, place,
    room (issue #38: every change is told)."""
    before, after = change.get("before"), change.get("after")
    starts = [datetime.fromisoformat(s["start_at"]) for s in (before, after) if s]
    if not any(now <= start <= now + NEAR_TERM_CHANGE for start in starts):
        return None

    def times(value: dict[str, Any]) -> str:
        start = datetime.fromisoformat(value["start_at"]).astimezone(tz)
        end = datetime.fromisoformat(value["end_at"]).astimezone(tz)
        return f"{start:%d/%m %H:%M}-{end:%H:%M}"

    def slot(value: dict[str, Any]) -> str:
        return times(value) + (f", {value['location']}" if value["location"] else "")

    def seen(value: dict[str, Any]) -> list[str]:
        return [
            f"« {value['summary']} »",
            times(value),
            value["location"] or "lieu inconnu",
            value["room"] or "aucun lieu indiqué",
        ]

    if before is None:
        return None if after is None else f"« {after['summary']} » ajouté : {slot(after)}"
    if after is None:
        return f"« {before['summary']} » du {slot(before)} supprimé"
    differs = [
        f"{old} → {new}" for old, new in zip(seen(before), seen(after), strict=True) if old != new
    ]
    start = datetime.fromisoformat(after["start_at"]).astimezone(tz)
    return (
        f"« {after['summary']} » du {start:%d/%m %H:%M} : {', '.join(differs)}" if differs else None
    )


HA_FEED = "calendar."
"""The beginning of a feed that is a calendar of Home Assistant (its entity, issue #25); the
other one is the worker's iCal feed."""


def _over(window: Window) -> ColumnElement[bool]:
    """The active imported events over ``window``."""
    return and_(
        ActivityRow.source == ICAL,
        ActivityRow.status == "active",
        ActivityRow.earliest_start_at < window[1],
        ActivityRow.latest_end_at > window[0],
    )


def active_feeds(session: Session, window: Window) -> set[str]:
    """The feeds with an active event over ``window``."""
    feeds = func.distinct(func.split_part(ActivityRow.source_ref, "|", 1))
    return set(session.scalars(select(feeds).where(_over(window))))


def take_over(
    session: Session,
    courses: Mapping[str, IcsImport],
    read: Window,
    *,
    now: datetime,
    tz: ZoneInfo,
    until: datetime,
) -> bool:
    """The calendars of courses of Home Assistant (feed: its events) replace the worker's iCal
    feed (issue #25, the switch), judged once for all of them. While that feed has classes
    over ``read``, they apply only if one of them names one of those classes (same UID, same
    start): they replace the feed then, else it is reported and nothing changes (an empty read,
    a wrong calendar). Each class named becomes the calendar's own, so keeps the user's answers
    and its journeys; the rest of the feed over ``read`` is cancelled and the iCal URL erased,
    so the worker stops. Returns whether the calendars apply."""
    of_ha = ActivityRow.source_ref.startswith(HA_FEED, autoescape=True)
    old = session.scalars(
        select(ActivityRow).where(_over(read), ActivityRow.kind == "class", ~of_ha)
    ).all()
    named = {
        (event.uid, utc(event.start)): occurrence_ref(feed, *event.key)
        for feed, imported in courses.items()
        for event in imported.events
    }
    matched = [
        (row, named[found])
        for row in old
        if (found := (_key(row.source_ref)[0], utc(row.earliest_start_at))) in named
    ]
    if old and not matched:
        notify(
            session,
            "ics_suspect",
            "Agendas de cours : horaire non reconnu",
            "Aucun agenda de cours choisi ne contient un cours de l'horaire actuel : rien n'a "
            "été remplacé ni importé. Vérifiez les agendas choisis.",
            f"ics_unrecognised:{now.date()}",
        )
        return False
    left = sorted({feed_of(row.source_ref) for row in old})  # before a class taken is renamed
    refs = [ref for _, ref in matched]
    taken = set(
        session.scalars(select(ActivityRow.source_ref).where(ActivityRow.source_ref.in_(refs)))
    )
    for row, ref in matched:
        if ref not in taken:
            row.source_ref = ref
            taken.add(ref)
    session.flush()
    for feed in left:
        label, empty = f"Horaire « {feed} »", IcsImport([])
        sync_feed(session, feed, label, empty, read, now=now, tz=tz, until=until, emptied=True)
    if get_setting(session, ICS_URL_SETTING) is not None:
        set_setting(session, ICS_URL_SETTING, None)
        replaced_by = sorted(courses)
        audit(
            session, "home_assistant", "update", "setting", ICS_URL_SETTING, replaced_by=replaced_by
        )
    return True
