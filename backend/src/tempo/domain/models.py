"""Core planning domain objects.

Rules encoded here (see ARCHITECTURE.md):
- University iCal events are FIXED source events.
- Personal study work is FLEXIBLE; never planned after its deadline without the user's approval.
All datetimes must be timezone-aware to keep scheduling DST-safe.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from tempo.const import EXAM_DOUBT_WORDS, EXAM_WORDS
from tempo.timeutil import utc


def exam_status(title: str) -> bool | None:
    """True: an examination; False: not one; None: uncertain (to ask). From the title,
    accents and case ignored (``EXAM_WORDS``, ``EXAM_DOUBT_WORDS``)."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", title.casefold())
    words = set(
        "".join(c if c.isalnum() else " " for c in plain if not unicodedata.combining(c)).split()
    )
    if EXAM_WORDS & words:
        return True
    return None if EXAM_DOUBT_WORDS & words else False


class EventStatus(StrEnum):
    CONFIRMED = "confirmed"
    TENTATIVE = "tentative"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class FixedEvent:
    """An immovable event imported from a source calendar (one concrete occurrence)."""

    uid: str
    start: datetime
    end: datetime
    summary: str
    location: str | None = None
    recurrence_id: str | None = None
    status: EventStatus = EventStatus.CONFIRMED

    def __post_init__(self) -> None:
        utc(self.start, "start")
        utc(self.end, "end")
        if self.end.astimezone(UTC) <= self.start.astimezone(UTC):
            raise ValueError("end must be after start")

    @property
    def duration(self) -> timedelta:
        # Same-tzinfo subtraction ignores UTC offsets (wrong across DST): compare in UTC.
        return self.end.astimezone(UTC) - self.start.astimezone(UTC)

    @property
    def key(self) -> tuple[str, str | None]:
        """Stable identity of an occurrence across syncs (UID + RECURRENCE-ID)."""
        return (self.uid, self.recurrence_id)
