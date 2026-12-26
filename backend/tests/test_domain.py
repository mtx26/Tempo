import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.orm import Session

from tempo.db.models import RecurrenceSeriesRow
from tempo.domain.models import FixedEvent
from tempo.domain.ops import (
    DomainError,
    continuation_rule,
    end_series_before,
    occurrences,
    validate_rrule,
)


def aware(hour: int) -> datetime:
    return datetime(2026, 12, 1, hour, tzinfo=UTC)


def test_fixed_event_requires_timezone_aware_datetimes() -> None:
    with pytest.raises(ValueError):
        FixedEvent(
            uid="a",
            start=datetime(2026, 12, 1, 8),
            end=datetime(2026, 12, 1, 10),
            summary="Cours",
        )


def test_fixed_event_requires_end_after_start() -> None:
    with pytest.raises(ValueError):
        FixedEvent(uid="a", start=aware(10), end=aware(10), summary="Cours")


def test_fixed_event_duration() -> None:
    event = FixedEvent(uid="a", start=aware(8), end=aware(10), summary="Cours")
    assert event.duration == timedelta(hours=2)


def test_fixed_event_duration_is_elapsed_time_across_dst_change() -> None:
    brussels = ZoneInfo("Europe/Brussels")
    # 2026-10-25: clocks go back at 03:00 CEST -> 02:00 CET, so 01:00-04:00 lasts 4 hours.
    event = FixedEvent(
        uid="night",
        start=datetime(2026, 10, 25, 1, tzinfo=brussels),
        end=datetime(2026, 10, 25, 4, tzinfo=brussels),
        summary="Nuit",
    )
    assert event.duration == timedelta(hours=4)


@pytest.mark.parametrize("rule", ["freq=hourly", "RrUlE:FREQ=Minutely", "FREQ=secondly"])
def test_rrule_frequency_is_checked_case_insensitively(rule: str) -> None:
    with pytest.raises(DomainError, match="trop fréquente"):
        validate_rrule(rule)


@pytest.mark.parametrize(
    ("rule", "days"),
    [
        ("FREQ=DAILY;COUNT=2", [26, 27]),
        ("FREQ=DAILY;UNTIL=20270327T090000", [26, 27]),
        ("FREQ=DAILY;UNTIL=20270328T070000Z", [26, 27, 28]),
        ("FREQ=WEEKLY;COUNT=2", [26, 2]),
    ],
)
def test_series_preserves_wall_time_and_bounds_across_dst(rule: str, days: list[int]) -> None:
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(2027, 3, 26, 9, tzinfo=tz)
    series = RecurrenceSeriesRow(template={}, timezone=tz.key, dtstart=start, rrule=rule)
    result = occurrences(series, start, start + timedelta(days=10))
    assert [item.start.day for item in result] == days
    assert all(item.start.hour == 9 and item.key.endswith("T09:00") for item in result)


def test_series_expansion_is_bounded_by_its_window_only() -> None:
    """Decision 11: no occurrence count bounds an expansion (formerly 400): the window does."""
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(2026, 12, 7, 0, tzinfo=tz)
    hours = ",".join(str(hour) for hour in range(24))
    series = RecurrenceSeriesRow(
        template={}, timezone=tz.key, dtstart=start, rrule=f"FREQ=DAILY;BYHOUR={hours};BYMINUTE=0"
    )
    assert len(occurrences(series, start, start + timedelta(days=30))) == 30 * 24


def test_cut_series_can_still_expand_before_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(2027, 3, 26, 9, tzinfo=tz)
    series = RecurrenceSeriesRow(template={}, timezone=tz.key, dtstart=start, rrule="FREQ=DAILY")
    with Session() as session:
        monkeypatch.setattr(session, "scalars", lambda _: [])
        end_series_before(session, series, "2027-03-28T09:00", start)
    result = occurrences(series, start, start + timedelta(days=7))
    assert [item.key for item in result] == ["2027-03-26T09:00", "2027-03-27T09:00"]


@pytest.mark.parametrize(
    ("rule", "key", "expected"),
    [
        ("FREQ=WEEKLY;COUNT=4", "2027-03-26T09:00", "FREQ=WEEKLY;COUNT=4"),
        ("FREQ=WEEKLY;COUNT=4", "2027-04-09T09:00", "FREQ=WEEKLY;COUNT=2"),
        ("FREQ=WEEKLY;COUNT=4;BYDAY=FR", "2027-04-16T09:00", "FREQ=WEEKLY;COUNT=1;BYDAY=FR"),
        (
            "FREQ=DAILY;UNTIL=20270410T090000",
            "2027-03-30T09:00",
            "FREQ=DAILY;UNTIL=20270410T090000",
        ),
        ("FREQ=DAILY", "2027-03-30T09:00", "FREQ=DAILY"),
    ],
)
def test_continuation_keeps_the_bounds_of_the_series(rule: str, key: str, expected: str) -> None:
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(2027, 3, 26, 9, tzinfo=tz)  # across the clock change of 28/3
    series = RecurrenceSeriesRow(template={}, timezone=tz.key, dtstart=start, rrule=rule)
    assert continuation_rule(series, key) == expected


def test_continuation_of_a_long_series_enumerates_only_its_past() -> None:
    tz = ZoneInfo("Europe/Brussels")
    start = datetime(2027, 3, 26, 9, tzinfo=tz)
    series = RecurrenceSeriesRow(
        template={}, timezone=tz.key, dtstart=start, rrule="FREQ=DAILY;COUNT=3000000"
    )
    began = time.monotonic()
    assert continuation_rule(series, "2027-03-28T09:00") == "FREQ=DAILY;COUNT=2999998"
    assert time.monotonic() - began < 1
