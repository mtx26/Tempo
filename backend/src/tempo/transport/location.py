"""Where the user is, in one place (ARCHITECTURE.md §7, D07).

- Current position: ONLY the Home Assistant phone tracker, trusted when fresh and accurate
  (``assess_position``); used for immediate trips (journey search, departure monitoring).
- Future presence follows the chronological chain of commitments and declared locations.
  The planned location or usual residence (``base_at``) provides an initial base.
- Base locations (residences): each place for some days of a recurring cycle, exactly one each
  day; the change happens after the last class of the change day (the user leaves from the
  current residence, attends university and goes to the next one). Without classes that day
  and without a time stated by the user for every change, the moment is unknown: Tempo asks,
  never guesses. Planned locations are temporary exceptions: they never shift the
  recurrence.
- An explicit origin given in the conversation is a known place.
Ambiguity is reported, never guessed.
"""

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from fractions import Fraction
from zoneinfo import ZoneInfo

from tempo.const import ARRIVED_RADIUS_M, MAX_POSITION_ACCURACY_M, MAX_POSITION_AGE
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
    zones: tuple[str, ...] | None = None
    """The zones chosen in Home Assistant that the phone is in, as Home Assistant decides
    (``in_zones``, issue #34); None: not said (an older integration), Tempo measures."""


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
    travel_to: bool = True
    """« Aller »: a journey takes the user there; False: they are taken there (« on m'y
    conduit »), at the place from its start wherever they were, with no journey."""
    travel_back: bool = True
    """« Retour »: a journey takes the user from there at its end; False: they leave by other
    means (« je rentre avec ma mère ») and are at their base from its end, with no journey."""

    def __post_init__(self) -> None:
        if utc(self.end, "end") <= utc(self.start, "start"):
            raise ValueError("stay end must be after start")


@dataclass(frozen=True, slots=True)
class BaseLocation:
    """A base location (table ``base_location``): ``place`` for ``length_days`` days every
    ``every_days`` days, one of those periods starting on ``start_day``. The rhythm runs before
    that day as after it (a phase anchor, never a beginning)."""

    place: Place
    start_day: date
    length_days: int
    every_days: int

    def covers(self, day: date) -> bool:
        return (day - self.start_day).days % self.every_days < self.length_days

    def start_before(self, day: date) -> date:
        """The latest start of one of its periods on or before ``day``."""
        return day - timedelta(days=(day - self.start_day).days % self.every_days)


def _overlap(a: BaseLocation, b: BaseLocation) -> bool:
    """Whether two rhythms ever share a day: a + x = b + y (mod gcd of their cycles) for some
    day x of a period of ``a`` and y of ``b`` (Chinese remainder theorem)."""
    cycle = math.gcd(a.every_days, b.every_days)
    gap = (b.start_day - a.start_day).days % cycle
    return gap < a.length_days or cycle - gap < b.length_days


def tiling_problem(bases: Sequence[BaseLocation]) -> str | None:
    """Why ``bases`` do not give exactly one base location to every day (None: they do): each
    period at least one day and at most its cycle, no two sharing a day over a whole cycle, and
    together every day (their shares of the days sum to one)."""
    for base in bases:
        if not 1 <= base.length_days <= base.every_days:
            return (
                f"lieu de base {base.place.name} : la durée ({base.length_days} j) doit être d'au "
                f"moins un jour et au plus le cycle ({base.every_days} j)"
            )
    for a, b in itertools.combinations(bases, 2):
        if _overlap(a, b):
            return f"les lieux de base {a.place.name} et {b.place.name} se chevauchent"
    if sum(Fraction(b.length_days, b.every_days) for b in bases) != 1:
        return "les lieux de base laissent des jours sans lieu de base"
    return None


def rotation(
    residences: Sequence[Place], first_day: date, period_days: int
) -> tuple[BaseLocation, ...]:
    """Residences in rotation order, ``residences[0]`` in force from the change of
    ``first_day``, the next one every ``period_days`` days (``set_residence_alternation``)."""
    cycle = len(residences) * period_days
    return tuple(
        BaseLocation(place, first_day + timedelta(days=i * period_days), period_days, cycle)
        for i, place in enumerate(residences)
    )


@dataclass(frozen=True, slots=True)
class Alternation:
    """The base locations (residences), exactly one each day (``tiling_problem``); a change
    day is a day whose place differs from the day before's (two periods of one place in a row
    are no change).

    The change moment of a change day is, in order: a moment known for that day (``switches``:
    the end of the last class that day, resolved by the caller, or a change made later by the
    chain), the time the user stated for every change (``switch_at``). Otherwise it is unknown
    and the whole change day has no known residence."""

    bases: tuple[BaseLocation, ...]
    timezone: ZoneInfo
    switch_at: time | None = None
    switches: dict[date, datetime] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.bases:
            raise ValueError("aucun lieu de base")
        if (problem := tiling_problem(self.bases)) is not None:
            raise ValueError(problem)

    @property
    def residences(self) -> tuple[Place, ...]:
        """The places, by the start day of their first base location."""
        ordered = sorted(self.bases, key=lambda b: b.start_day)
        return tuple(dict.fromkeys(b.place for b in ordered))

    def place_on(self, day: date) -> Place:
        """The base location of ``day`` (on a change day, the one the user changes to)."""
        return next(b.place for b in self.bases if b.covers(day))

    def is_change(self, day: date) -> bool:
        return self.place_on(day) != self.place_on(day - timedelta(days=1))

    def change_before(self, day: date) -> date | None:
        """The latest change day on or before ``day`` (None with one place: no change ever)."""
        return None if len(self.residences) == 1 else self._change_before(day)

    def _change_before(self, day: date) -> date:
        """``change_before`` with several places. Every change day starts a period of some
        base location: the latest such start that is a change."""
        while not self.is_change(day := max(b.start_before(day) for b in self.bases)):
            day -= timedelta(days=1)
        return day

    def switch_moment(self, day: date) -> datetime | None:
        """Instant of the change of change day ``day``; None when unknown."""
        if day in self.switches:
            return self.switches[day]
        if self.switch_at is not None:
            return datetime.combine(day, self.switch_at, tzinfo=self.timezone)
        return None

    def change_at(self, at: datetime) -> date | None:
        """The change day whose change is in force at ``at``; None when ``at`` falls on a
        change day whose moment is unknown. A moment may fall after its change day (a change
        made after an event that ends past midnight, ``engine.joined``): before it, the change
        before is in force. With one place: None too (no change, ``residence_at``)."""
        local = utc(at, "at").astimezone(self.timezone).date()
        day = self.change_before(local)
        if day is None:
            return None
        moment = self.switch_moment(day)
        if moment is None:
            return None if local == day else day
        if utc(at) >= utc(moment):
            return day
        previous = self._change_before(day - timedelta(days=1))
        before = self.switch_moment(previous)
        if before is not None and utc(at) < utc(before):
            return self._change_before(previous - timedelta(days=1))
        return previous

    def residences_on(self, day: date) -> tuple[Place, ...]:
        """Residences the user is based at during ``day``: both on a change day, whatever the
        moment of the change."""
        if self.is_change(day):
            return (self.place_on(day - timedelta(days=1)), self.place_on(day))
        return (self.place_on(day),)

    def residence_at(self, at: datetime) -> Place | None:
        if len(self.residences) == 1:
            return self.residences[0]  # one place: no change ever
        day = self.change_at(at)
        return None if day is None else self.place_on(day)

    def changes(self, start: datetime, end: datetime) -> list[tuple[date, datetime | None]]:
        """The residence changes from the one in force at ``start`` to the day of ``end``:
        each change day with its moment (None: unknown, asked). None with one place."""
        first = utc(start).astimezone(self.timezone).date()
        last = utc(end).astimezone(self.timezone).date()
        day = self.change_before(first)
        if day is None:
            return []
        found: list[tuple[date, datetime | None]] = []
        while day <= last:
            if day <= first or self.is_change(day):
                found.append((day, self.switch_moment(day)))
            day = max(day, first) + timedelta(days=1)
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


def place_at(position: PhonePosition, places: Sequence[Place]) -> Place | None:
    """The known place the phone is at. Home Assistant alone decides for the places of its
    zones (issue #34): the place of a zone the phone is in (``position.zones``), the smallest
    one when they overlap. The other places, and all of them when Home Assistant said nothing,
    by distance: the nearest within its reach, its zone's radius or ``ARRIVED_RADIUS_M``, or
    the position's accuracy when larger; None elsewhere."""
    if position.zones is not None:
        inside = [p for p in places if p.zone is not None and p.zone in position.zones]
        if inside:
            return min(inside, key=lambda p: p.radius_m or ARRIVED_RADIUS_M)
        places = [p for p in places if p.zone is None]
    _, place = min(
        (
            (distance, p)
            for p in places
            if (distance := p.coordinates.distance_m(position.coordinates))
            <= max(p.radius_m or ARRIVED_RADIUS_M, position.accuracy_m)
        ),
        key=lambda pair: pair[0],
        default=(math.inf, None),
    )
    return place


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
        change, tz = alternation.change_at(at), alternation.timezone
        day = utc(at).astimezone(tz).date() if change is None else change
        moment = None if change is None else alternation.switch_moment(change)
        after = timedelta(days=0 if change is None else 1)  # its end once the day is over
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
