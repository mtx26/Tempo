"""Where the user is, in one place (ARCHITECTURE.md §7, D07).

- Current position: ONLY the Home Assistant phone tracker, trusted when fresh and accurate
  (``assess_position``); used for immediate trips (journey search, departure monitoring).
- Future presence follows the chronological chain of commitments and declared locations.
  The planned location or usual residence (``base_at``) provides an initial base.
- Residence alternation: residences rotate every ``period_days`` days; the change happens
  after the last class of the change day (the user leaves from the current residence, attends
  university and goes to the next one). Without classes that day and without a time stated by
  the user, the moment is unknown: Tempo asks, never guesses. Planned locations are temporary
  exceptions: they never shift the recurrence.
- An explicit origin given in the conversation is a known place.
Ambiguity is reported, never guessed.
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

from tempo.const import MAX_POSITION_ACCURACY_M, MAX_POSITION_AGE
from tempo.timeutil import utc
from tempo.transport.places import Coordinates, Place


class PositionStatus(StrEnum):
    FRESH = "fresh"
    STALE = "stale"
    INACCURATE = "inaccurate"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class PhonePosition:
    coordinates: Coordinates
    accuracy_m: float
    observed_at: datetime
    entity_id: str


@dataclass(frozen=True, slots=True)
class LocatedEvent:
    """Where the user must be, and when (official times)."""

    start: datetime
    end: datetime
    place: Place | None
    """None: the location text is unknown (asked, never guessed)."""
    ref: str = ""
    title: str = ""
    tolerance: timedelta = timedelta(0)
    """Lateness tolerated: how late the user may arrive and how early they may leave, used
    only to choose the published journey (``planner._Legs._publish``)."""
    travel_to: bool = True
    """« Aller »: a journey takes the user there. False: they go by their own means; the chain
    breaks before it, as before an unknown start."""
    travel_back: bool = True
    """« Retour »: the chain goes on from there. False: they go back by their own means and
    are at their base once it ends (``engine.leaving``)."""
    depart_from: Place | None = None
    """« Départ depuis »: the journey there leaves from this place, after the previous event,
    with no journey to that place before (a fresh phone position still comes first)."""

    def __post_init__(self) -> None:
        if utc(self.end, "end") <= utc(self.start, "start"):
            raise ValueError("event end must be after start")


@dataclass(frozen=True, slots=True)
class DeclaredStay:
    """User statement such as "from Friday evening to Sunday I am at <place>"."""

    place: Place
    start: datetime
    end: datetime
    ref: str = ""
    """Identifier of the planned location (the identity of the journeys it brings)."""

    def __post_init__(self) -> None:
        if utc(self.end, "end") <= utc(self.start, "start"):
            raise ValueError("stay end must be after start")


@dataclass(frozen=True, slots=True)
class Alternation:
    """Residences in rotation order; ``residences[0]`` is in force from the change of
    ``first_day``, then the next one every ``period_days`` days.

    The change moment of a change day is, in order: a time the user stated for that date
    (``switches``), the time the user stated for every change (``switch_at``), else the end of
    the last class that day (``switches`` too, resolved from the timetable by the caller).
    Otherwise it is unknown and the whole change day has no known residence."""

    residences: tuple[Place, ...]
    first_day: date
    period_days: int
    timezone: ZoneInfo
    switch_at: time | None = None
    switches: dict[date, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.residences or self.period_days < 1:
            raise ValueError("an alternation needs residences and a positive period")

    def change_day(self, index: int) -> date:
        return self.first_day + timedelta(days=index * self.period_days)

    def switch_moment(self, index: int) -> datetime | None:
        """Instant of the ``index``-th change (0 = the declared one); None when unknown."""
        day = self.change_day(index)
        if day in self.switches:
            return self.switches[day]
        if self.switch_at is not None:
            return datetime.combine(day, self.switch_at, tzinfo=self.timezone)
        return None

    def index_at(self, at: datetime) -> int | None:
        """Number of changes since the declared one (negative before it); None when ``at``
        falls on a change day whose moment is unknown. A moment may fall after its change day
        (a change made after an event that ends past midnight, ``engine.joined``): before it,
        the change before is in force."""
        local = utc(at, "at").astimezone(self.timezone)
        index = (local.date() - self.first_day).days // self.period_days
        moment = self.switch_moment(index)
        if moment is None:
            return None if local.date() == self.change_day(index) else index
        if utc(at) >= utc(moment):
            return index
        previous = self.switch_moment(index - 1)
        return index - 2 if previous is not None and utc(at) < utc(previous) else index - 1

    def residences_on(self, day: date) -> tuple[Place, ...]:
        """Residences the user is based at during ``day``: both on a change day, whatever the
        moment of the change."""
        index = (day - self.first_day).days // self.period_days
        indices = (index - 1, index) if day == self.change_day(index) else (index,)
        return tuple(dict.fromkeys(self.residences[i % len(self.residences)] for i in indices))

    def residence_at(self, at: datetime) -> Place | None:
        if len(self.residences) == 1:
            return self.residences[0]  # one residence: no change ever
        index = self.index_at(at)
        return None if index is None else self.residences[index % len(self.residences)]

    def changes(self, start: datetime, end: datetime) -> list[tuple[date, datetime | None]]:
        """The residence changes from the one in force at ``start`` to the day of ``end``:
        each change day with its moment (None: unknown, asked). None with one residence."""
        if len(self.residences) == 1:
            return []
        first = utc(start).astimezone(self.timezone).date()
        last = utc(end).astimezone(self.timezone).date()
        index = (first - self.first_day).days // self.period_days
        found: list[tuple[date, datetime | None]] = []
        while (day := self.change_day(index)) <= last:
            found.append((day, self.switch_moment(index)))
            index += 1
        return found


def assess_position(position: PhonePosition | None, now: datetime) -> PositionStatus:
    """Only two checks: freshness and accuracy."""
    if position is None:
        return PositionStatus.UNAVAILABLE
    if abs(now - position.observed_at) > MAX_POSITION_AGE:
        return PositionStatus.STALE
    if position.accuracy_m > MAX_POSITION_ACCURACY_M:
        return PositionStatus.INACCURATE
    return PositionStatus.FRESH


class AmbiguousLocationError(Exception):
    """Several planned locations cover the instant: Tempo asks instead of choosing."""


def planned_place(at: datetime, stays: list[DeclaredStay]) -> Place | None:
    """The planned location covering ``at`` (None if none).

    Raises ``AmbiguousLocationError`` when planned locations at different places overlap (at
    the same place there is no ambiguity)."""
    instant = utc(at, "at")
    covering = {s.place for s in stays if utc(s.start, "start") <= instant < utc(s.end, "end")}
    if len(covering) > 1:
        raise AmbiguousLocationError
    return next(iter(covering), None)


def last_change(
    at: datetime, stays: list[DeclaredStay], alternation: Alternation | None
) -> datetime:
    """The latest declared change of base up to ``at``: a planned location that begins or ends,
    or a residence change (a change day without known moment: its start while on it, the base
    being unknown during it, else its end, the user at the next residence). Until then the
    last place reached stays the origin, however long ago; ``datetime.min`` when none. Every
    declared change counts, one that leaves the base in the same place too (the planner skips
    those: ``engine._last_change``)."""
    moments = [moment for s in stays for moment in (s.start, s.end) if utc(moment) <= utc(at)]
    if alternation is not None and len(alternation.residences) > 1:
        index, tz = alternation.index_at(at), alternation.timezone
        day = utc(at).astimezone(tz).date() if index is None else alternation.change_day(index)
        moment = None if index is None else alternation.switch_moment(index)
        after = timedelta(days=0 if index is None else 1)  # its end once the day is over
        moments.append(moment or datetime.combine(day + after, time(0), tzinfo=tz))
    return max(moments, key=utc, default=datetime.min.replace(tzinfo=UTC))


def base_at(at: datetime, stays: list[DeclaredStay], alternation: Alternation) -> Place | None:
    """Where the user is based at instant ``at``: the planned location covering it (temporary
    exception), else the residence of the alternation.

    None when unknown: two overlapping planned locations, or a change day without known
    moment (Tempo asks, never guesses)."""
    try:
        planned = planned_place(at, stays)
    except AmbiguousLocationError:
        return None
    return planned if planned is not None else alternation.residence_at(at)
