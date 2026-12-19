"""Named places and exact alias resolution of free-text locations (e.g. iCal LOCATION).

Resolution is deliberately exact (case- and whitespace-insensitive): an unknown text returns
``None`` so the caller asks the user, instead of guessing a place. A location listing
several rooms (``"A.1, A.2"``) names a place when every room does, the same one.
"""

import itertools
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field

EARTH_RADIUS_M = 6_371_008.8


@dataclass(frozen=True, slots=True)
class Coordinates:
    lat: float
    lon: float
    stop_id: str | None = None

    def __post_init__(self) -> None:
        if not -90 <= self.lat <= 90 or not -180 <= self.lon <= 180:
            raise ValueError("coordinates out of range")

    def as_motis(self) -> str:
        return f"{self.lat:.6f},{self.lon:.6f}"

    def distance_m(self, other: "Coordinates") -> float:
        """Great-circle (haversine) distance in metres."""
        lat1, lat2 = math.radians(self.lat), math.radians(other.lat)
        d_lat, d_lon = lat2 - lat1, math.radians(other.lon - self.lon)
        h = math.sin(d_lat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(d_lon / 2) ** 2
        return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))

    def distance_to_path_m(self, path: Sequence["Coordinates"]) -> float:
        """Distance in metres to the polyline ``path`` (its segments, projected flat around
        this point: exact enough over a few kilometres)."""
        scale = math.cos(math.radians(self.lat))

        def flat(c: "Coordinates") -> tuple[float, float]:
            return (
                math.radians(c.lon - self.lon) * scale * EARTH_RADIUS_M,
                math.radians(c.lat - self.lat) * EARTH_RADIUS_M,
            )

        points = [flat(c) for c in path]
        best = min((math.hypot(*p) for p in points), default=math.inf)
        for (ax, ay), (bx, by) in itertools.pairwise(points):
            dx, dy = bx - ax, by - ay
            length = dx * dx + dy * dy
            t = 0.0 if length == 0 else max(0.0, min(1.0, -(ax * dx + ay * dy) / length))
            best = min(best, math.hypot(ax + t * dx, ay + t * dy))
        return best


@dataclass(frozen=True, slots=True)
class Place:
    id: str
    name: str
    coordinates: Coordinates
    radius_m: float | None = None
    """The phone is there within it (a zone of Home Assistant); None: ``ARRIVED_RADIUS_M``."""
    zone: str | None = None
    """The zone of Home Assistant the place is (``place.zone``, issue #34)."""


ROOMS = re.compile(r"[,;\n]")
"""Separators of a list of rooms in one location text."""


def normalise(text: str) -> str:
    """A location text as names and aliases are matched and stored: spaces collapsed, case
    folded."""
    return " ".join(text.split()).casefold()


@dataclass(slots=True)
class PlaceDirectory:
    places: list[Place]
    aliases: dict[str, str] = field(default_factory=dict)
    """Location text -> place id, configured by the user."""
    _by_id: dict[str, Place] = field(init=False, repr=False)
    _by_alias: dict[str, list[Place]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._by_id = {p.id: p for p in self.places}
        if len(self._by_id) != len(self.places):
            raise ValueError("duplicate place id")
        missing = sorted(set(self.aliases.values()) - self._by_id.keys())
        if missing:
            raise ValueError(f"aliases point to unknown places: {missing}")
        self._by_alias = {}
        for place in self.places:
            self._by_alias.setdefault(normalise(place.name), []).append(place)
        for alias, place_id in self.aliases.items():
            self._by_alias[normalise(alias)] = [self._by_id[place_id]]

    def get(self, place_id: str | None) -> Place | None:
        return None if place_id is None else self._by_id.get(place_id)

    def resolve(self, text: str | None) -> Place | None:
        """The place ``text`` names, the one translation of a text into a place (an iCal
        LOCATION, a field of an operation): its id, else its name or an alias, or a list of
        rooms all of one place. None: unknown or ambiguous (asked, never guessed)."""
        if text in self._by_id:
            return self._by_id[text]
        matches = self.matches(text)
        return matches[0] if len(matches) == 1 else None

    def matches(self, text: str | None) -> tuple[Place, ...]:
        if not text:
            return ()
        if (exact := self._by_alias.get(normalise(text))) is not None:
            return tuple(exact)
        rooms = [self._by_alias.get(normalise(r), []) for r in ROOMS.split(text) if r.strip()]
        if len(rooms) < 2 or not all(len(places) == 1 for places in rooms):
            return ()  # a single unknown text, or an unknown room: asked, never guessed
        return tuple(dict.fromkeys(places[0] for places in rooms))
