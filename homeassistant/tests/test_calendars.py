"""Calendar push tests (issue #25): the calendars ticked in the options are sent to Tempo."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.components.calendar import CalendarEntity, CalendarEvent
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, setup_test_component_platform
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.const import (
    CONF_BUSY_CALENDARS,
    CONF_COURSE_CALENDARS,
    CONF_TRACKER_ENTITY_ID,
    READ_EVERY,
)

from .conftest import BASE, TRACKER, calls, mock_backend, poll, setup_entry

TZ = ZoneInfo("Europe/Brussels")


class FakeCalendar(CalendarEntity):
    """A calendar of another integration, read through Home Assistant's calendar entity API."""

    def __init__(self, name: str, *events: CalendarEvent, available: bool = True) -> None:
        """Initialize the calendar with its events."""
        self._attr_name = name
        self._attr_available = available
        self.events = list(events)
        self.error: Exception | None = None
        self.reads: list[tuple[datetime, datetime]] = []

    @property
    def event(self) -> CalendarEvent | None:
        """No current event (the state is not what Tempo reads)."""
        return None

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Return the events, as the calendar's integration would."""
        self.reads.append((start_date, end_date))
        if self.error is not None:
            raise self.error
        return list(self.events)


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=TZ)


def _pushes(aioclient_mock: AiohttpClientMocker) -> list[dict[str, Any]]:
    return [call[2] for call in calls(aioclient_mock, "PUT", "/v1/calendars")]


async def _start(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    entry: MockConfigEntry,
    calendars: list[FakeCalendar],
    options: dict[str, Any],
) -> None:
    """Load the other integration's calendars, then Tempo with the calendars ticked."""
    setup_test_component_platform(hass, CALENDAR_DOMAIN, calendars)
    assert await async_setup_component(
        hass, CALENDAR_DOMAIN, {CALENDAR_DOMAIN: {"platform": "test"}}
    )
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options=options)
    mock_backend(aioclient_mock)
    await setup_entry(hass, entry)


@pytest.fixture
async def brussels(hass: HomeAssistant) -> None:
    """Events are built in local time, as the calendar entities give them."""
    await hass.config.async_set_time_zone("Europe/Brussels")


@pytest.mark.usefixtures("brussels")
async def test_the_ticked_calendars_are_sent_as_they_are(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Every event goes with its uid and recurrence_id, timed or all-day, without its
    description; the backend decides which ones count. Courses first, then the busy ones."""
    course = FakeCalendar(
        "Horaire",
        CalendarEvent(
            start=_at(24, 10),
            end=_at(24, 12),
            summary="Algèbre",
            location="Plaine A",
            description="notes privées",
            uid="cours-1@uni",
        ),
        CalendarEvent(
            start=_at(25, 8, 30),
            end=_at(25, 10, 30),
            summary="Analyse",
            uid="serie@uni",
            recurrence_id="20261125T083000",
            rrule="FREQ=WEEKLY",
        ),
        CalendarEvent(start=date(2026, 11, 26), end=date(2026, 11, 27), summary="Congé"),
    )
    busy = FakeCalendar(
        "Travail", CalendarEvent(start=_at(24, 18), end=_at(24, 22), summary="Garde")
    )
    await _start(
        hass,
        aioclient_mock,
        mock_config_entry,
        [busy, course],
        {CONF_BUSY_CALENDARS: ["calendar.travail"], CONF_COURSE_CALENDARS: ["calendar.horaire"]},
    )
    (pushed,) = _pushes(aioclient_mock)
    assert pushed == {
        "read_from": "2026-11-22T08:00:00+01:00",
        "read_to": "2027-01-29T08:00:00+01:00",
        "calendars": [
            {
                "entity_id": "calendar.horaire",
                "name": "Horaire",
                "role": "class",
                "available": True,
                "events": [
                    {
                        "uid": "cours-1@uni",
                        "recurrence_id": None,
                        "start": "2026-11-24T10:00:00+01:00",
                        "end": "2026-11-24T12:00:00+01:00",
                        "summary": "Algèbre",
                        "location": "Plaine A",
                    },
                    {
                        "uid": "serie@uni",
                        "recurrence_id": "20261125T083000",
                        "start": "2026-11-25T08:30:00+01:00",
                        "end": "2026-11-25T10:30:00+01:00",
                        "summary": "Analyse",
                        "location": None,
                    },
                    {
                        "uid": None,
                        "recurrence_id": None,
                        "start": "2026-11-26",
                        "end": "2026-11-27",
                        "summary": "Congé",
                        "location": None,
                    },
                ],
            },
            {
                "entity_id": "calendar.travail",
                "name": "Travail",
                "role": "busy",
                "available": True,
                "events": [
                    {
                        "uid": None,
                        "recurrence_id": None,
                        "start": "2026-11-24T18:00:00+01:00",
                        "end": "2026-11-24T22:00:00+01:00",
                        "summary": "Garde",
                        "location": None,
                    }
                ],
            },
        ],
    }
    assert course.reads == [(_at(22, 8), datetime(2027, 1, 29, 8, tzinfo=TZ))]


@pytest.mark.usefixtures("brussels")
async def test_a_calendar_that_cannot_be_read_is_unavailable_never_empty(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """An unavailable or missing entity, or one whose read fails, is sent as unavailable: Tempo
    keeps its events."""
    down = FakeCalendar("Horaire", available=False)
    broken = FakeCalendar("Cassé")
    broken.error = HomeAssistantError("remote calendar unreachable")
    odd = FakeCalendar("Bizarre")
    odd.error = ValueError("bug of its integration")
    await _start(
        hass,
        aioclient_mock,
        mock_config_entry,
        [down, broken, odd],
        {
            CONF_COURSE_CALENDARS: ["calendar.horaire", "calendar.disparu"],
            CONF_BUSY_CALENDARS: ["calendar.casse", "calendar.bizarre"],
        },
    )
    (pushed,) = _pushes(aioclient_mock)
    unavailable = {"available": False, "events": []}
    assert pushed["calendars"] == [
        {"entity_id": "calendar.horaire", "name": "Horaire", "role": "class", **unavailable},
        {
            "entity_id": "calendar.disparu",
            "name": "calendar.disparu",
            "role": "class",
            **unavailable,
        },
        {"entity_id": "calendar.casse", "name": "Cassé", "role": "busy", **unavailable},
        {"entity_id": "calendar.bizarre", "name": "Bizarre", "role": "busy", **unavailable},
    ]


@pytest.mark.usefixtures("brussels")
async def test_calendars_are_sent_again_only_when_they_change_or_the_day_does(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    frozen_now: FrozenDateTimeFactory,
) -> None:
    """A refresh reads the calendars at most every READ_EVERY; nothing is sent while they stay
    the same, a moved event is, and so is the next day's window."""
    course = FakeCalendar("Horaire", CalendarEvent(start=_at(24, 10), end=_at(24, 12), summary="A"))
    await _start(
        hass,
        aioclient_mock,
        mock_config_entry,
        [course],
        {CONF_COURSE_CALENDARS: ["calendar.horaire"]},
    )
    await poll(hass)  # within READ_EVERY: not read again
    assert len(course.reads) == 1
    frozen_now.tick(READ_EVERY)
    await poll(hass)
    assert len(course.reads) == 2
    assert len(_pushes(aioclient_mock)) == 1

    course.events = [CalendarEvent(start=_at(24, 14), end=_at(24, 16), summary="A")]
    frozen_now.tick(READ_EVERY)
    await poll(hass)
    assert len(_pushes(aioclient_mock)) == 2
    assert _pushes(aioclient_mock)[-1]["calendars"][0]["events"][0]["start"] == (
        "2026-11-24T14:00:00+01:00"
    )
    frozen_now.tick(READ_EVERY)
    await poll(hass)
    assert len(_pushes(aioclient_mock)) == 2

    frozen_now.tick(timedelta(days=1))
    await poll(hass)
    assert len(_pushes(aioclient_mock)) == 3
    assert _pushes(aioclient_mock)[-1]["read_from"] == "2026-11-23T08:15:00+01:00"


@pytest.mark.parametrize(("status", "logged"), [(422, "HTTP 422"), (500, "server error 500")])
@pytest.mark.usefixtures("brussels")
async def test_a_failed_push_keeps_the_refresh_and_is_retried(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    caplog: pytest.LogCaptureFixture,
    frozen_now: FrozenDateTimeFactory,
    status: int,
    logged: str,
) -> None:
    """The backend refusing or failing does not fail the refresh; the next one sends the
    calendars again. The log never quotes an event (a refusal's detail may)."""
    course = FakeCalendar(
        "Horaire", CalendarEvent(start=_at(24, 10), end=_at(24, 12), summary="Algèbre")
    )
    refused = {"detail": [{"msg": "invalid", "input": "Algèbre"}]}
    aioclient_mock.put(f"{BASE}/v1/calendars", status=status, json=refused)  # the first one wins
    await _start(
        hass,
        aioclient_mock,
        mock_config_entry,
        [course],
        {CONF_COURSE_CALENDARS: ["calendar.horaire"]},
    )
    frozen_now.tick(READ_EVERY)
    await poll(hass)
    assert len(_pushes(aioclient_mock)) == 2
    assert mock_config_entry.runtime_data.coordinator.last_update_success
    assert logged in caplog.text
    assert "Algèbre" not in caplog.text


@pytest.mark.usefixtures("brussels")
async def test_unticking_every_calendar_sends_an_empty_list_once(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    mock_config_entry: MockConfigEntry,
    frozen_now: FrozenDateTimeFactory,
) -> None:
    """A calendar no longer ticked is left out (Tempo removes its events); with none left, the
    empty list is sent once, not at each refresh nor each day."""
    course = FakeCalendar("Horaire", CalendarEvent(start=_at(24, 10), end=_at(24, 12), summary="A"))
    await _start(
        hass,
        aioclient_mock,
        mock_config_entry,
        [course],
        {CONF_COURSE_CALENDARS: ["calendar.horaire"]},
    )
    result = await hass.config_entries.options.async_init(mock_config_entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_TRACKER_ENTITY_ID: TRACKER, "scan_interval": 60}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await poll(hass)
    frozen_now.tick(timedelta(days=1))
    await poll(hass)
    first, *after = [pushed["calendars"] for pushed in _pushes(aioclient_mock)]
    assert [calendar["entity_id"] for calendar in first] == ["calendar.horaire"]
    assert after == [[]]
