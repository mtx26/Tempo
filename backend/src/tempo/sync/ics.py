"""The calendars Home Assistant reads and pushes, as FIXED occurrences (``from_events``, issue
#25; ``ics_repository`` applies successive syncs). Home Assistant expands their recurrences.

- An all-day event is kept, shown, never time taken; a zero-duration marker is reported in
  ``skipped``: it is not a timed commitment and must not block time.
- Floating (naive) times are interpreted in the configured default timezone; a time a change
  of clocks shifts is kept with a warning.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from tempo.domain.models import FixedEvent

type Window = tuple[datetime, datetime]

MAX_UID = 512
"""The longest UID kept (its occurrences' identity, ``activity.source_ref``, holds it with the
feed's name and the RECURRENCE-ID)."""


@dataclass(frozen=True, slots=True)
class IcsImport:
    events: list[FixedEvent]
    skipped: list[str] = field(default_factory=list)
    """Source items deliberately not imported, with the reason."""
    warnings: list[str] = field(default_factory=list)
    """Imported items whose source is suspicious and deserves user attention."""
    invalid_uids: set[str] = field(default_factory=set)
    """UIDs present in the source but unusable: stored occurrences must NOT be deleted for them."""


class _Skipped(list[str]):
    """Skipped-item messages plus the set of UIDs that were invalid in the source."""

    def __init__(self) -> None:
        super().__init__()
        self.invalid_uids: set[str] = set()
        self.dst: list[str] = []
        """Warnings about wall-clock times changed by a DST transition."""

    def invalid(self, uid: str, reason: object) -> None:
        self.invalid_uids.add(uid)
        self.append(f"{uid}: invalid event ({reason})")


def _as_aware(value: datetime, default_tz: ZoneInfo) -> datetime:
    return value.replace(tzinfo=default_tz) if value.tzinfo is None else value


def dst_normalise(value: datetime) -> tuple[datetime, str | None]:
    """Resolve wall-clock times that do not exist or exist twice because of a DST change.

    - Non-existent (spring-forward gap, e.g. 02:30 on the last Sunday of March in Brussels):
      the instant Python derives with ``fold=0`` is kept and the wall time is normalised to it
      (02:30 -> 03:30 CEST), never silently shifted.
    - Ambiguous (fall-back overlap, 02:30 happens twice): the FIRST occurrence (``fold=0``,
      summer time) is used — the earlier, conservative interpretation for a commitment.
    Both cases return a warning so the user can check the source.
    """
    if value.tzinfo is None:
        return value, None
    first = value.replace(fold=0)
    second = value.replace(fold=1)
    if first.utcoffset() == second.utcoffset():
        return first, None
    wall = first.replace(tzinfo=None)
    round_trip = first.astimezone(UTC).astimezone(value.tzinfo).replace(tzinfo=None)
    if round_trip != wall:
        normalised = first.astimezone(UTC).astimezone(value.tzinfo)
        return normalised, (
            f"{wall.isoformat(timespec='minutes')} does not exist (DST change): "
            f"interpreted as {normalised.isoformat(timespec='minutes')}"
        )
    return first, (
        f"{wall.isoformat(timespec='minutes')} is ambiguous (DST change): first occurrence "
        f"{first.isoformat(timespec='minutes')} used"
    )


def _utc_iso(value: datetime, default_tz: ZoneInfo) -> str:
    return _as_aware(value, default_tz).astimezone(UTC).isoformat()


def from_events(events: Iterable[Mapping[str, Any]], default_tz: ZoneInfo) -> IcsImport:
    """The events of a calendar Home Assistant read (issue #25: ``uid``, ``recurrence_id``,
    ``start`` and ``end`` as dates or datetimes, ``summary``, ``location``) as an import: an
    event without UID, with a UID over ``MAX_UID``, of no duration or
    whose start and end are not of one kind is reported, never kept; an all-day event is kept as
    such (shown, never time taken); several events of one identity are all kept, each known by
    its start; a time a change of time shifts is kept with a warning."""
    skipped = _Skipped()
    found: dict[tuple[str, str | None], list[Mapping[str, Any]]] = {}
    for raw in events:
        if not raw.get("uid"):
            skipped.append("event without UID")
            continue
        if len(raw["uid"]) > MAX_UID:
            skipped.invalid(raw["uid"][:80], f"UID longer than {MAX_UID} characters")
            continue
        found.setdefault((raw["uid"], raw.get("recurrence_id")), []).append(raw)
    kept: list[FixedEvent] = []
    warnings: list[str] = []
    for (uid, recurrence_id), group in found.items():
        if len(group) > 1:
            warnings.append(f"{uid}: duplicate UID in source ({len(group)} events); all kept")
        for raw in group:
            start, end = raw["start"], raw["end"]
            all_day = not isinstance(start, datetime)
            if all_day == isinstance(end, datetime):
                skipped.invalid(uid, "start and end are not both dates or both times")
                continue
            if all_day:  # dates: from midnight to the midnight of the end, local time
                start, end = (datetime.combine(d, time(), default_tz) for d in (start, end))
            elif end == start:
                summary = str(raw.get("summary") or "")[:80]
                marker = f"zero-duration marker '{summary}' not treated as a timed commitment"
                skipped.append(f"{uid}: {marker}")
                continue
            key = recurrence_id if len(group) == 1 else _utc_iso(start, default_tz)
            (start, start_issue), (end, end_issue) = (
                dst_normalise(_as_aware(moment, default_tz)) for moment in (start, end)
            )
            skipped.dst.extend(f"{uid}: {issue}" for issue in (start_issue, end_issue) if issue)
            try:
                kept.append(
                    FixedEvent(
                        uid=uid,
                        recurrence_id=key,
                        start=start,
                        end=end,
                        summary=str(raw.get("summary") or ""),
                        location=raw.get("location") or None,
                        all_day=all_day,
                    )
                )
            except ValueError as exc:
                skipped.invalid(uid, exc)
    kept.sort(key=lambda e: (e.start, e.uid))
    return IcsImport(
        events=kept,
        skipped=list(dict.fromkeys(skipped)),
        warnings=list(dict.fromkeys([*warnings, *skipped.dst])),
        invalid_uids=skipped.invalid_uids,
    )
