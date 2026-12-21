"""Places, phone position freshness and the day's base (ARCHITECTURE.md §7).

Rules under test: current location only from the configured HA phone tracker, checked for
freshness and accuracy; future days start from the planned location, else home; when
ambiguous, ask instead of guessing.
"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from tempo.transport.location import (
    Alternation,
    DeclaredStay,
    PhonePosition,
    PositionStatus,
    assess_position,
    base_at,
    place_at,
    rotation,
)
from tempo.transport.places import Coordinates, Place, PlaceDirectory

NOW = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)
HOME = Place("home", "Kot", Coordinates(50.668, 4.612))
CAMPUS = Place("campus", "Campus", Coordinates(50.669, 4.615))
POOL = Place("pool", "Piscine", Coordinates(50.85, 4.35))


def directory() -> PlaceDirectory:
    return PlaceDirectory(
        places=[HOME, CAMPUS, POOL],
        aliases={"Auditoire A1": "campus", "auditoire b2": "campus", "Piscine Poseidon": "pool"},
    )


def position(age_minutes: int = 2, accuracy: float = 25.0) -> PhonePosition:
    return PhonePosition(
        coordinates=Coordinates(50.7, 4.6),
        accuracy_m=accuracy,
        observed_at=NOW - timedelta(minutes=age_minutes),
        entity_id="device_tracker.phone",
    )


# --- places -------------------------------------------------------------------------------


def test_alias_resolution_is_exact_and_case_insensitive() -> None:
    assert directory().resolve("AUDITOIRE B2") == CAMPUS
    assert directory().resolve("  Auditoire A1 ") == CAMPUS


def test_unknown_location_text_is_not_guessed() -> None:
    assert directory().resolve("Auditoire A") is None
    assert directory().resolve(None) is None


def test_a_list_of_rooms_names_the_place_of_its_rooms() -> None:
    places = directory()
    assert places.resolve("Auditoire A1, auditoire B2") == CAMPUS
    assert places.resolve("Auditoire A1;Auditoire B2;") == CAMPUS
    assert places.resolve("Auditoire A1, Auditoire Z9") is None  # an unknown room: asked
    assert places.matches("Auditoire A1, Piscine Poseidon") == (CAMPUS, POOL)  # ambiguous
    assert places.resolve("Auditoire A1, Piscine Poseidon") is None


def test_alias_to_unknown_place_is_rejected() -> None:
    with pytest.raises(ValueError):
        PlaceDirectory(places=[HOME], aliases={"x": "missing"})


@pytest.mark.parametrize(("lat", "lon"), [(91, 0), (0, 181), (-91, 0)])
def test_invalid_coordinates_are_rejected(lat: float, lon: float) -> None:
    with pytest.raises(ValueError):
        Coordinates(lat, lon)


# --- phone position -------------------------------------------------------------------------


def test_recent_accurate_position_is_fresh() -> None:
    assert assess_position(position(), NOW) is PositionStatus.FRESH


def test_old_position_is_stale() -> None:
    assert assess_position(position(age_minutes=30), NOW) is PositionStatus.STALE


def test_imprecise_position_is_inaccurate() -> None:
    assert assess_position(position(accuracy=800), NOW) is PositionStatus.INACCURATE


@pytest.mark.parametrize(
    ("age", "accuracy", "status"),
    [
        (timedelta(minutes=10), 25.0, PositionStatus.FRESH),
        (timedelta(minutes=10, seconds=1), 25.0, PositionStatus.STALE),
        (-timedelta(minutes=10), 25.0, PositionStatus.FRESH),  # a clock ahead, as much
        (-timedelta(minutes=10, seconds=1), 25.0, PositionStatus.STALE),
        (timedelta(minutes=2), 200.0, PositionStatus.FRESH),
        (timedelta(minutes=2), 200.01, PositionStatus.INACCURATE),
    ],
)
def test_freshness_and_accuracy_limits(
    age: timedelta, accuracy: float, status: PositionStatus
) -> None:
    """Boundary values (audit of 21/12): 10 min old either way and 200 m accurate still
    count."""
    found = PhonePosition(Coordinates(50.7, 4.6), accuracy, NOW - age, "device_tracker.phone")
    assert assess_position(found, NOW) is status


def test_missing_position_is_unavailable() -> None:
    assert assess_position(None, NOW) is PositionStatus.UNAVAILABLE


# --- base at an instant ---------------------------------------------------------------------


ALT = Alternation(rotation((HOME,), date(2026, 11, 27), 7), ZoneInfo("Europe/Brussels"))


def test_base_is_the_planned_location_covering_the_instant_else_the_residence() -> None:
    weekend = DeclaredStay(
        POOL, datetime(2026, 12, 2, 18, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)
    )
    assert base_at(datetime(2026, 12, 3, 12, tzinfo=UTC), [weekend], ALT) == POOL
    assert base_at(datetime(2026, 12, 3, 12, tzinfo=UTC), [], ALT) == HOME
    # The base changes during a day: home in the morning, the pool from the evening on.
    evening = DeclaredStay(
        POOL, datetime(2026, 12, 3, 18, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)
    )
    assert base_at(datetime(2026, 12, 3, 8, tzinfo=UTC), [evening], ALT) == HOME
    assert base_at(datetime(2026, 12, 3, 19, tzinfo=UTC), [evening], ALT) == POOL


def test_overlapping_planned_locations_are_ambiguous_not_guessed() -> None:
    stays = [
        DeclaredStay(HOME, datetime(2026, 12, 2, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)),
        DeclaredStay(POOL, datetime(2026, 12, 3, 6, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)),
    ]
    assert base_at(datetime(2026, 12, 3, 12, tzinfo=UTC), stays, ALT) is None


def test_the_phone_is_in_a_zone_within_its_radius() -> None:
    """Issue #34: a place of a zone of Home Assistant is reached within the zone's radius;
    the others within ``ARRIVED_RADIUS_M`` (150 m), or the position's accuracy when larger."""
    spot = Coordinates(50.7, 4.6)
    near = Coordinates(50.7027, 4.6)  # about 300 m north
    zone = Place("papa", "Chez papa", spot, radius_m=400)
    plain = Place("papa", "Chez papa", spot)
    at = PhonePosition(near, 20.0, NOW, "device_tracker.phone")
    assert place_at(at, [zone]) == zone
    assert place_at(at, [plain]) is None
    assert place_at(PhonePosition(near, 350.0, NOW, "device_tracker.phone"), [plain]) == plain
    small = Place("kot", "Kot", near, radius_m=50)  # the nearest place whose reach covers it
    assert place_at(PhonePosition(spot, 20.0, NOW, "x"), [zone, small]) == zone


def test_home_assistant_alone_decides_presence_in_its_zones() -> None:
    """Issue #34: with the zones Home Assistant puts the phone in (``in_zones``), a place of a
    zone is reached only when Home Assistant says so, wherever Tempo would measure it; the
    other places are still measured."""
    spot = Coordinates(50.7, 4.6)
    far = Coordinates(50.7090, 4.6)  # about 1 km north
    home = Place("home", "Maison", spot, radius_m=100, zone="zone.home")
    papa = Place("papa", "Chez papa", far, radius_m=100, zone="zone.papa")
    stop = Place("arret", "Arrêt", spot)  # no zone: measured
    big = Place("ville", "Ville", spot, radius_m=5000, zone="zone.ville")

    def at(where: Coordinates, zones: tuple[str, ...] | None) -> Place | None:
        return place_at(PhonePosition(where, 20.0, NOW, "x", zones), [home, papa, stop, big])

    assert at(spot, ("zone.papa",)) == papa  # Home Assistant's verdict, not the distance
    assert at(spot, ("zone.home", "zone.ville")) == home  # overlapping: the smallest zone
    assert at(spot, ()) == stop  # in no zone: the zones are never measured, the stop is
    assert at(far, ()) is None
    assert at(spot, None) in (home, stop)  # not said: measured, the nearest
