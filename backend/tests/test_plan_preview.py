"""The preview of a plan (``planning.views.changes_by_day``): what Lia's card shows."""

from zoneinfo import ZoneInfo

from tempo.planning.views import changes_by_day

TZ = ZoneInfo("Europe/Brussels")


def journey(row_id: str, start: str, end: str) -> dict[str, object]:
    return {
        "id": f"travel:{row_id}",
        "type": "travel",
        "title": "Trajet Chez maman → Barbençon",
        "start": start,
        "end": end,
        "location": None,
        "fixed": True,
    }


def test_a_journey_published_again_under_a_new_row_is_no_change() -> None:
    """A planned location written again gets a new row, so its journey a new anchor and row id
    (08/12): at the same times, the preview shows no change for it."""
    before = [journey("a", "2026-12-08T13:00:00+01:00", "2026-12-08T16:00:00+01:00")]
    after = [journey("b", "2026-12-08T13:00:00+01:00", "2026-12-08T16:00:00+01:00")]
    assert changes_by_day(before, after, TZ) == []
    moved = [journey("b", "2026-12-08T13:15:00+01:00", "2026-12-08T16:00:00+01:00")]
    [day] = changes_by_day(before, moved, TZ)
    assert day["date"] == "2026-12-08" and "id" not in day["after"][0]
