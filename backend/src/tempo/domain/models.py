"""Core planning domain objects.

Rules encoded here (see ARCHITECTURE.md):
- Events of an imported calendar (classes included) are FIXED source events.
- Personal study work is FLEXIBLE; never planned after its deadline without the user's approval.
All datetimes must be timezone-aware to keep scheduling DST-safe.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tempo.const import EXAM_DOUBT_WORDS, EXAM_WORDS
from tempo.timeutil import Interval, end_of_day, local_midnight, utc


def class_late_allowed(title: str) -> bool | None:
    """The « retard toléré » of a class from its title, accents and case ignored: never for an
    examination (``EXAM_WORDS``), unknown when it may be one (``EXAM_DOUBT_WORDS``: None, the
    user is asked), else yes."""
    import unicodedata

    plain = unicodedata.normalize("NFKD", title.casefold())
    words = set(
        "".join(c if c.isalnum() else " " for c in plain if not unicodedata.combining(c)).split()
    )
    if EXAM_WORDS & words:
        return False
    return None if EXAM_DOUBT_WORDS & words else True


@dataclass(frozen=True, slots=True)
class FixedEvent:
    """An immovable event imported from a source calendar (one concrete occurrence)."""

    uid: str
    start: datetime
    end: datetime
    summary: str
    location: str | None = None
    recurrence_id: str | None = None
    all_day: bool = False
    """From midnight to midnight, local time: shown, never time taken (issue #25)."""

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


DAY_OR_INSTANT = r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?$"
"""A date (YYYY-MM-DD) or a local instant (YYYY-MM-DDTHH:MM)."""


class Range(BaseModel):
    """One range of a condition (``slot.ranges``: a session meets the condition in ONE of
    them), in local wall-clock time: weekdays, a dated period and the hours of each day, each
    optional (none: always); or ``after`` an activity: the time before that activity ends (an
    avoided strict condition on an activity: never before its end, the order)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    days: list[Annotated[int, Field(ge=0, le=6)]] | None = Field(
        default=None, min_length=1, description="Weekdays, 0 = Monday (omitted: every day)"
    )
    from_: str | None = Field(
        default=None,
        alias="from",
        pattern=DAY_OR_INSTANT,
        description="First day (YYYY-MM-DD) or local instant (YYYY-MM-DDTHH:MM) of a dated range",
    )
    to: str | None = Field(
        default=None,
        pattern=DAY_OR_INSTANT,
        description="Last day, included (YYYY-MM-DD), or local instant, excluded",
    )
    start: str | None = Field(
        default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="Each day from (HH:MM)"
    )
    end: str | None = Field(
        default=None,
        pattern=r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$",
        description="Each day until (HH:MM, 24:00 = midnight after)",
    )
    after: str | None = Field(
        default=None,
        description="Activity id: before its end (ordering: avoided strict only, nothing else "
        "in this range)",
    )

    @model_validator(mode="after")
    def _consistent(self) -> "Range":
        if self.after is not None and self.model_fields_set - {"after"}:
            raise ValueError("after : aucun autre champ dans la même plage")
        if self.start is not None and self.end is not None and self.end <= self.start:
            raise ValueError("plage : la fin doit suivre le début")
        if self.from_ is not None and self.to is not None:
            first, last = self.period(ZoneInfo("UTC"))
            if first is not None and last is not None and last <= first:
                raise ValueError("plage : la période finit avant de commencer")
        return self

    @classmethod
    def at(cls, local: datetime, minutes: int) -> "Range":
        """The weekday and hours of a session of ``minutes`` starting at ``local`` (a time
        wished for an activity; until midnight at most, or then without a known duration)."""
        ends = min(local.hour * 60 + local.minute + minutes, 24 * 60)
        return cls(
            days=[local.weekday()],
            start=local.strftime("%H:%M"),
            end=f"{ends // 60:02d}:{ends % 60:02d}" if minutes > 0 else None,
        )

    def payload(self) -> dict[str, object]:
        """As stored in ``slot.ranges``."""
        return self.model_dump(by_alias=True, exclude_none=True)

    def dated(self) -> bool:
        return self.from_ is not None or self.to is not None

    def period(self, tz: ZoneInfo) -> tuple[datetime | None, datetime | None]:
        """Its dated period as instants (None: unbounded on that side)."""

        def bound(text: str | None, last: bool) -> datetime | None:
            if text is None:
                return None
            if "T" in text:
                return datetime.fromisoformat(text).replace(tzinfo=tz)
            day = date.fromisoformat(text)
            return end_of_day(day, tz) if last else local_midnight(day, tz)

        return bound(self.from_, False), bound(self.to, True)

    def over(self, instant: datetime, tz: ZoneInfo) -> bool:
        """Whether its dated period has ended by ``instant``: the one criterion of a condition
        that no longer counts, for the calculation and for what is listed."""
        last = self.period(tz)[1]
        return last is not None and utc(last) <= utc(instant)

    def concerns(self, day: date, tz: ZoneInfo) -> bool:
        """Whether local ``day`` is one of its days: its weekday, inside its period."""
        if self.after is not None or (self.days is not None and day.weekday() not in self.days):
            return False
        first, last = self.period(tz)
        return (first is None or utc(first) < utc(end_of_day(day, tz))) and (
            last is None or utc(local_midnight(day, tz)) < utc(last)
        )

    def on(self, day: date, tz: ZoneInfo) -> Interval | None:
        """Its time on local ``day`` (wall clock, DST-safe), if any."""
        if not self.concerns(day, tz):
            return None
        begin = datetime.combine(day, time.fromisoformat(self.start or "00:00"), tzinfo=tz)
        finish = (
            end_of_day(day, tz)
            if self.end in (None, "24:00")
            else datetime.combine(day, time.fromisoformat(self.end or ""), tzinfo=tz)
        )
        first, last = self.period(tz)
        begin = begin if first is None else max(begin, first, key=utc)
        finish = finish if last is None else min(finish, last, key=utc)
        return Interval(begin, finish) if utc(begin) < utc(finish) else None
