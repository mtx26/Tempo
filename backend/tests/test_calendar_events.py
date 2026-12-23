"""The rules of the events of a Home Assistant calendar (``sync.ics.from_events``) that no test of
``PUT /v1/calendars`` states: an event that cannot be trusted is reported and never kept, a
duplicate UID keeps every event, a time a change of time shifts is kept with a warning."""

from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from tempo.sync.ics import IcsImport, from_events

BRUSSELS = ZoneInfo("Europe/Brussels")


def event(uid: str, start: datetime | date, end: datetime | date, **more: Any) -> dict[str, Any]:
    return {
        "uid": uid,
        "recurrence_id": None,
        "start": start,
        "end": end,
        "summary": "Cours",
        "location": None,
        **more,
    }


def read(*events: dict[str, Any]) -> IcsImport:
    return from_events(events, BRUSSELS)


def test_an_event_ending_before_its_start_is_reported_with_its_uid() -> None:
    result = read(event("broken@univ.test", datetime(2026, 10, 22, 14), datetime(2026, 10, 22, 13)))
    assert result.events == []
    assert result.skipped and result.skipped[0].startswith("broken@univ.test: invalid event")
    assert result.invalid_uids == {"broken@univ.test"}


def test_an_invalid_occurrence_only_drops_that_occurrence() -> None:
    week = [datetime(2026, 10, 19, 8), datetime(2026, 10, 26, 8), datetime(2026, 11, 2, 8)]
    occurrences = [
        event("series", start, start.replace(hour=10), recurrence_id=start.isoformat())
        for start in week
    ]
    occurrences[1]["end"] = occurrences[1]["start"].replace(hour=7)  # ends before it starts
    result = read(*occurrences)
    assert [e.start.date().isoformat() for e in result.events] == ["2026-10-19", "2026-11-02"]
    assert any("series" in s and "invalid" in s for s in result.skipped)
    assert len({e.key for e in result.events}) == 2


def test_duplicate_uids_keep_every_event_and_warn() -> None:
    result = read(
        event("dup", datetime(2026, 10, 22, 8), datetime(2026, 10, 22, 9)),
        event("dup", datetime(2026, 10, 23, 8), datetime(2026, 10, 23, 9)),
    )
    assert [e.start.day for e in result.events] == [22, 23]
    assert len({e.key for e in result.events}) == 2
    assert any("dup" in w and "duplicate" in w for w in result.warnings)


def test_a_zero_duration_marker_is_reported_and_is_not_invalid() -> None:
    """A holiday at local midnight is a dated marker: neither a timed commitment nor broken
    data, so its UID is not listed as invalid (a stored occurrence of it is not protected)."""
    midnight = datetime(2026, 11, 1)
    result = read(
        event("holiday", midnight, midnight, summary="Congé"),
        event("class", datetime(2026, 10, 22, 8), datetime(2026, 10, 22, 10)),
    )
    assert [e.uid for e in result.events] == ["class"]
    assert len(result.skipped) == 1 and "holiday" in result.skipped[0]
    assert result.invalid_uids == set()


def test_naive_and_aware_times_of_one_event_do_not_crash() -> None:
    result = read(
        event("mixed", datetime(2026, 10, 22, 13), datetime(2026, 10, 22, 14, tzinfo=UTC)),
    )
    assert [e.uid for e in result.events] == ["mixed"]


def test_a_nonexistent_spring_forward_time_is_normalised_and_reported() -> None:
    result = read(event("dst@u", datetime(2027, 3, 28, 2, 30), datetime(2027, 3, 28, 4)))
    [kept] = result.events
    assert kept.start == datetime(2027, 3, 28, 1, 30, tzinfo=UTC)  # 03:30 CEST, real instant
    assert kept.start.astimezone(BRUSSELS).hour == 3
    assert any("does not exist" in w for w in result.warnings)


def test_an_ambiguous_fall_back_time_uses_the_first_occurrence_and_is_reported() -> None:
    result = read(event("dst@u", datetime(2027, 10, 31, 2, 30), datetime(2027, 10, 31, 3, 30)))
    [kept] = result.events
    # PEP 495: ambiguous wall times never compare equal across zones; compare in UTC.
    assert kept.start.astimezone(UTC) == datetime(2027, 10, 31, 0, 30, tzinfo=UTC)  # 02:30 CEST
    assert any("ambiguous" in w for w in result.warnings)


def test_ordinary_times_produce_no_change_of_time_warning() -> None:
    result = read(event("dst@u", datetime(2027, 3, 29, 10), datetime(2027, 3, 29, 12)))
    assert len(result.events) == 1
    assert result.warnings == []
