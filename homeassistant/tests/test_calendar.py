"""Calendar entity tests."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.components.calendar import DOMAIN as CALENDAR_DOMAIN
from homeassistant.components.calendar import CalendarEntity
from homeassistant.components.calendar.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.tempo.calendar import describe_item, item_to_event

from .conftest import BASE, CHANGES, SCHEDULE, calls, mock_backend, mock_result

ENTITY = "calendar.tempo_planning"  # calendar.tempo on an install before 0.22.0
TRIPS = "calendar.tempo_trips"  # calendar.tempo_trajets in French
TRAININGS = "calendar.tempo_training"  # calendar.tempo_entrainements in French
TZ = ZoneInfo("Europe/Brussels")
IMPORTED = {
    "type": "class",
    "id": "activity:imported",
    "source": "ical",
    "title": "Physique",
    "start": "2026-11-23T15:00:00+01:00",
    "end": "2026-11-23T17:00:00+01:00",
    "fixed": True,
}


async def test_state_is_next_event(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Each calendar's state is its next upcoming item: the journey in « Trajets », the
    next activity in « Planning » (issue #28)."""
    state = hass.states.get(TRIPS)
    assert state is not None
    assert state.state == "off"
    assert state.attributes["message"] == "Home → Campus Plaine"
    assert state.attributes["start_time"] == "2026-11-23 09:20:00"
    assert state.attributes["description"].startswith("Départ 09:20, arrivée 09:55")
    planning = hass.states.get(ENTITY)
    assert planning is not None and planning.attributes["message"] == "Algèbre"


async def _get_events(
    hass: HomeAssistant, start: datetime, end: datetime, entity: str = ENTITY
) -> list[dict[str, Any]]:
    response = await hass.services.async_call(
        CALENDAR_DOMAIN,
        "get_events",
        {"start_date_time": start, "end_date_time": end},
        target={"entity_id": entity},
        blocking=True,
        return_response=True,
    )
    assert response is not None
    return list(response[entity]["events"])  # type: ignore[index, call-overload]


async def test_get_events_mapping(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Every item type becomes an event with uid, location and description."""
    aioclient_mock.mock_calls.clear()
    events = await _get_events(
        hass, datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ)
    )
    assert [e["summary"] for e in events] == ["Algèbre", "Étude : Analyse"]
    assert events[0]["location"] == "Campus Plaine"
    assert "Horaire fixe" in events[0]["description"]
    assert "Déplaçable" in events[1]["description"]
    assert "État" not in events[1]["description"]
    fetched = calls(aioclient_mock, "POST", "/v1/operations/get_schedule")
    assert len(fetched) == 1
    assert fetched[0][2]["start"] == "2026-11-23T00:00:00+01:00"


async def test_each_item_is_in_one_calendar_and_an_imported_class_in_none(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Issues #28 and #38: journeys in « Trajets », trainings in « Entraînements » with their
    instructions as the whole description, the rest in « Planning » (a race included); an
    imported class (its provenance) in no calendar of Tempo."""
    aioclient_mock.clear_requests()
    race = {**IMPORTED, "type": "race", "id": "activity:race", "source": "coach", "title": "10 km"}
    mock_backend(aioclient_mock, schedule=[*SCHEDULE, IMPORTED, race])
    day = (datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ))
    shown = {
        entity: [(e["summary"], e["description"]) for e in await _get_events(hass, *day, entity)]
        for entity in (ENTITY, TRIPS, TRAININGS)
    }
    assert [title for title, _ in shown[ENTITY]] == ["Algèbre", "Étude : Analyse", "10 km"]
    assert [title for title, _ in shown[TRIPS]] == ["Home → Campus Plaine"]
    assert shown[TRAININGS] == [("Footing", "Zone 2")]


async def test_the_calendars_keep_their_identity(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Home Assistant finds an entity again by its unique ID: another one would leave the
    calendars of an installation (its ``calendar.tempo``) without data."""
    registry = er.async_get(hass)
    assert {
        entity: registry.async_get(entity).unique_id  # type: ignore[union-attr]
        for entity in (ENTITY, TRIPS, TRAININGS)
    } == {
        ENTITY: f"{init_integration.entry_id}_calendar",
        TRIPS: f"{init_integration.entry_id}_travel_calendar",
        TRAININGS: f"{init_integration.entry_id}_training_calendar",
    }


async def test_get_events_long_range_in_one_request(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """The backend accepts any range: a long one is one request."""
    aioclient_mock.mock_calls.clear()
    await _get_events(hass, datetime(2026, 9, 1, tzinfo=TZ), datetime(2027, 1, 1, tzinfo=TZ))
    fetched = calls(aioclient_mock, "POST", "/v1/operations/get_schedule")
    assert len(fetched) == 1
    assert datetime.fromisoformat(fetched[0][2]["start"]) == datetime(2026, 9, 1, tzinfo=TZ)
    assert datetime.fromisoformat(fetched[0][2]["end"]) == datetime(2027, 1, 1, tzinfo=TZ)


async def test_get_events_error(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Backend failures surface as HomeAssistantError."""
    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{BASE}/v1/operations/get_schedule", status=500)
    with pytest.raises(HomeAssistantError):
        await _get_events(
            hass, datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ)
        )


def test_item_mapping_helpers() -> None:
    """Malformed items are skipped; impossible travel is explicit."""
    assert item_to_event({"id": "x", "title": "t", "start": "bad", "end": "bad"}) is None
    assert (
        item_to_event(
            {"id": "x", "title": "t", "start": "2026-11-23T10:00:00", "end": "2026-11-23T11:00:00"}
        )
        is None
    ), "naive timestamps are rejected"
    impossible = {"type": "travel", "status": "impossible", "fixed": False}
    text = describe_item({**impossible, "travel_details": "Aucun trajet possible à temps."})
    assert text == "Aucun trajet possible à temps."
    event = item_to_event(SCHEDULE[0])
    assert event is not None
    assert event.uid == "travel-1|2026-11-23T09:20:00+01:00|2026-11-23T09:55:00+01:00"


def test_every_item_with_a_state_shows_it() -> None:
    """A task, a study session or a class shows its state when it is not the planned one."""
    task = describe_item({"type": "task", "state": "partial", "fixed": False})
    assert "Type : Tâche" in task
    assert "État : fait en partie" in task
    assert "État : manqué" in describe_item({"type": "study", "state": "missed"})
    assert "État : à confirmer" in describe_item({"type": "task", "state": "to_confirm"})
    assert "État" not in describe_item({"type": "class", "state": "active", "fixed": True})
    assert "État" not in describe_item({"type": "study", "state": "planned"})
    assert "État" not in describe_item({"type": "travel", "status": "routed"})


def test_a_training_is_described_by_its_instructions_alone() -> None:
    """The tablet shows the description as the instructions (issue #38): no other line, even
    for a missed training; none without instructions."""
    training = {"type": "training", "state": "missed", "fixed": False, "location": "Club"}
    assert describe_item({**training, "notes": "3 x 10 min en côte"}) == "3 x 10 min en côte"
    assert describe_item(training) == ""


def test_a_journey_is_described_as_in_the_ical_feed() -> None:
    """A journey's description is the backend's text alone (``travel_details``, the iCal
    feed's), without the lines of the other items."""
    details = "Départ 07:15, arrivée 08:00.\n\n07:15 → 08:00  Train IC\n   de Mons à Bruxelles"
    item = {
        "type": "travel",
        "status": "routed",
        "fixed": False,
        "location": "Bruxelles",
        "stale_snapshot": True,
        "travel_details": details,
        "legs": [{"realtime": True}],
    }
    assert describe_item(item) == details


# --- changes made with Home Assistant's form (issue #77) ------------------------------------------

DAY = (datetime(2026, 11, 23, tzinfo=TZ), datetime(2026, 11, 24, tzinfo=TZ))
DENTIST: dict[str, Any] = {
    "type": "personal",
    "id": "activity:dentist",
    "activity_id": "dentist",
    "title": "Dentiste",
    "start": "2026-11-23T14:00:00+01:00",
    "end": "2026-11-23T14:30:00+01:00",
    "location": "Campus Plaine",
    "notes": "Carte",
    "fixed": True,
    "state": "active",
}
STUDY: dict[str, Any] = {**SCHEDULE[2], "source": "assistant"}


DENTIST_UID = f"{DENTIST['id']}|{DENTIST['start']}|{DENTIST['end']}"
STUDY_UID = f"{STUDY['id']}|{STUDY['start']}|{STUDY['end']}"


async def _form(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    *items: dict[str, Any],
    conditions: list[dict[str, Any]] | None = None,
) -> CalendarEntity:
    """The planning calendar, ``items`` displayed, every change accepted."""
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock, schedule=list(items))
    aioclient_mock.post(CHANGES, json={"status": "completed"})
    mock_result(aioclient_mock, "get_rules", {"conditions": conditions or []})
    await _get_events(hass, *DAY)
    await _get_events(hass, *DAY, TRAININGS)
    aioclient_mock.mock_calls.clear()
    return _entity(hass, ENTITY)


def _entity(hass: HomeAssistant, entity_id: str) -> CalendarEntity:
    entity = hass.data[DATA_COMPONENT].get_entity(entity_id)
    assert entity is not None
    return entity


def _sent(aioclient_mock: AiohttpClientMocker) -> list[tuple[str, dict[str, Any]]]:
    """The changes sent, in order, always applied at once."""
    sent = [call[2] for call in aioclient_mock.mock_calls if call[1].path == "/v1/changes"]
    assert all(body["at_once"] for body in sent)
    return [(one["name"], one["arguments"]) for body in sent for one in body["changes"]]


def _saved(item: dict[str, Any], **changed: Any) -> dict[str, Any]:
    """What the form sends for ``item``: every field, as displayed or ``changed``."""
    event = item_to_event(item)
    assert event is not None
    shown = {
        "summary": event.summary,
        "description": event.description,
        "location": event.location,
        "dtstart": event.start,
        "dtend": event.end,
    }
    return {name: value for name, value in {**shown, **changed}.items() if value is not None}


async def test_only_the_calendars_of_the_plan_are_edited(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Journeys are computed: « Trajets » has no form."""
    features = {
        entity: hass.states.get(entity).attributes.get("supported_features", 0)  # type: ignore[union-attr]
        for entity in (ENTITY, TRAININGS, TRIPS)
    }
    assert features == {ENTITY: 7, TRAININGS: 7, TRIPS: 0}


async def test_an_all_day_item_and_a_series_are_told_to_the_form(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Whole days are dates (the last one excluded); an occurrence of a series lets Home
    Assistant ask « this one or the following », a session of a study goal does not."""
    days = {**DENTIST, "all_day": True, "start": "2026-11-23T00:00:00+01:00"}
    event = item_to_event({**days, "end": "2026-11-25T00:00:00+01:00"})
    assert event is not None
    assert (event.start, event.end) == (date(2026, 11, 23), date(2026, 11, 25))
    assert event.recurrence_id is None
    weekly = item_to_event({**DENTIST, "series_id": "s"})
    assert weekly is not None and weekly.recurrence_id
    goal = item_to_event({**STUDY, "series_id": "s"})
    assert goal is not None and goal.recurrence_id is None


async def test_an_event_is_added_at_the_time_of_the_form(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    planning = await _form(hass, aioclient_mock)
    start, end = datetime(2026, 11, 24, 14, tzinfo=TZ), datetime(2026, 11, 24, 15, tzinfo=TZ)
    await planning.async_create_event(
        summary="Dentiste", dtstart=start, dtend=end, location="Campus Plaine", description="Carte"
    )
    weekly = "FREQ=WEEKLY;COUNT=3"
    training = _entity(hass, TRAININGS)
    await training.async_create_event(summary="Piste", dtstart=start, dtend=end, rrule=weekly)
    await planning.async_create_event(
        summary="Vacances", dtstart=date(2026, 11, 24), dtend=date(2026, 11, 27)
    )
    times = {"start": "2026-11-24T14:00:00+01:00", "end": "2026-11-24T15:00:00+01:00"}
    fixed = {"scheduling": "fixed"}
    assert _sent(aioclient_mock) == [
        (
            "create_event",
            {
                **fixed,
                **times,
                "kind": "personal",
                "title": "Dentiste",
                "notes": "Carte",
                "place_id": "Campus Plaine",
            },
        ),
        (
            "create_event",
            {**fixed, **times, "kind": "training", "title": "Piste", "notes": "", "rrule": weekly},
        ),
        (
            "create_event",
            {
                **fixed,
                "kind": "personal",
                "title": "Vacances",
                "notes": "",
                "start": "2026-11-24",
                "all_day": True,
                "all_day_last_day": "2026-11-26",
            },
        ),
    ]


@pytest.mark.parametrize(
    ("changed", "sent"),
    [
        ({}, None),
        ({"summary": "Médecin"}, {"title": "Médecin"}),
        (
            {
                "dtstart": datetime(2026, 11, 23, 16, tzinfo=TZ),
                "dtend": datetime(2026, 11, 23, 16, 30, tzinfo=TZ),
            },
            {"start": "2026-11-23T16:00:00+01:00"},
        ),
        ({"dtend": datetime(2026, 11, 23, 15, tzinfo=TZ)}, {"duration_minutes": 60}),
        ({"location": "Parents"}, {"place_id": "Parents"}),
        ({"location": None}, {"place_id": ""}),
        ({"description": None}, {"notes": ""}),
        ({"description": "Ordonnance"}, {"notes": "Ordonnance"}),
        (
            {"description": describe_item(DENTIST) + "\nOrdonnance"},
            {"notes": "Carte\nOrdonnance"},
        ),
    ],
)
async def test_only_what_the_form_changes_is_sent(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    changed: dict[str, Any],
    sent: dict[str, Any] | None,
) -> None:
    planning = await _form(hass, aioclient_mock, DENTIST)
    await planning.async_update_event(DENTIST_UID, _saved(DENTIST, **changed))
    target = {"activity_id": "dentist", "scope": "occurrence"}
    assert _sent(aioclient_mock) == ([] if sent is None else [("update_event", {**target, **sent})])


async def test_what_the_form_showed_stays_after_a_replan(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """A session moved under the same identifier while the form is open, the calendar read again:
    its old time is not sent back, and the slot avoided is the one the user saw."""
    planning = await _form(hass, aioclient_mock, STUDY)
    later = {"start": "2026-11-23T17:00:00+01:00", "end": "2026-11-23T18:30:00+01:00"}
    planning = await _form(hass, aioclient_mock, {**STUDY, **later})
    await planning.async_update_event(STUDY_UID, _saved(STUDY, summary="Étude : Chimie"))
    await planning.async_delete_event(STUDY_UID)
    renamed, avoided = _sent(aioclient_mock)
    assert renamed[1] == {"activity_id": "task-1", "scope": "occurrence", "title": "Chimie"}
    assert avoided[1]["ranges"] == [{"from": "2026-11-23T13:00", "to": "2026-11-23T14:30"}]


async def test_this_and_the_following_are_changed_together(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    planning = await _form(hass, aioclient_mock, {**DENTIST, "series_id": "s"})
    await planning.async_update_event(
        DENTIST_UID, _saved(DENTIST, summary="x"), "x", "THISANDFUTURE"
    )
    assert _sent(aioclient_mock) == [
        ("update_event", {"activity_id": "dentist", "scope": "following", "title": "x"})
    ]


async def test_an_event_is_cancelled_alone_or_with_the_following(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    planning = await _form(hass, aioclient_mock, {**DENTIST, "series_id": "s"})
    await planning.async_delete_event(DENTIST_UID, "x", "")
    await planning.async_delete_event(DENTIST_UID, "x", "THISANDFUTURE")
    assert _sent(aioclient_mock) == [
        ("cancel_event", {"activity_id": "dentist", "scope": "occurrence"}),
        ("cancel_event", {"activity_id": "dentist", "scope": "following"}),
    ]


@pytest.mark.parametrize("held", [True, False])
async def test_a_study_session_deleted_is_avoided_there_never_given_up(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    held: bool,
) -> None:
    """User's decision of 26/12: « not at that time ». A time given is freed first; without one
    the activity is left as it is (an occurrence stays with its goal)."""
    time = {"source": "time", "activity_id": "task-1" if held else "other"}
    planning = await _form(hass, aioclient_mock, STUDY, conditions=[time])
    await planning.async_delete_event(STUDY_UID)
    slot = {"from": "2026-11-23T13:00", "to": "2026-11-23T14:30"}
    freed = [("update_event", {"activity_id": "task-1", "clear_time": True})] if held else []
    assert _sent(aioclient_mock) == [
        *freed,
        (
            "set_condition",
            {"activity_id": "task-1", "wanted": False, "strict": True, "ranges": [slot]},
        ),
    ]
    assert len(calls(aioclient_mock, "post", "/v1/changes")) == 1  # one line of the history


async def test_a_session_set_at_a_time_is_changed_and_removed_alone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    """Issue #90: its length is its own, and removed, its work takes its minutes back."""
    planning = await _form(hass, aioclient_mock, {**STUDY, "part_of": "work-1"})
    longer = _saved(STUDY, dtend=datetime(2026, 11, 23, 16, tzinfo=TZ))
    await planning.async_update_event(STUDY_UID, longer)
    await planning.async_delete_event(STUDY_UID)
    assert _sent(aioclient_mock) == [
        (
            "update_event",
            {"activity_id": "task-1", "scope": "occurrence", "duration_minutes": 180},
        ),
        ("cancel_event", {"activity_id": "task-1", "scope": "occurrence"}),
    ]


async def test_a_study_title_is_its_subject(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    planning = await _form(hass, aioclient_mock, STUDY)
    await planning.async_update_event(STUDY_UID, _saved(STUDY, summary="Étude : Chimie"))
    assert _sent(aioclient_mock)[0][1]["title"] == "Chimie"


@pytest.mark.parametrize(
    ("item", "changed", "key"),
    [
        (STUDY, {"dtend": datetime(2026, 11, 23, 16, tzinfo=TZ)}, "work_length_not_editable"),
        (DENTIST, {"rrule": "FREQ=DAILY"}, "recurrence_not_editable"),
        (
            DENTIST,
            {"dtstart": date(2026, 11, 23), "dtend": date(2026, 11, 24)},
            "all_day_not_editable",
        ),
        ({**DENTIST, "state": "done"}, {"summary": "x"}, "event_closed"),
    ],
)
async def test_a_change_the_form_cannot_make_is_refused(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    item: dict[str, Any],
    changed: dict[str, Any],
    key: str,
) -> None:
    planning = await _form(hass, aioclient_mock, item)
    with pytest.raises(HomeAssistantError) as refused:
        await planning.async_update_event(
            f"{item['id']}|{item['start']}|{item['end']}", _saved(item, **changed)
        )
    assert refused.value.translation_key == key
    assert _sent(aioclient_mock) == []


async def test_a_session_begun_or_gone_is_not_deleted(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, init_integration: MockConfigEntry
) -> None:
    begun = {**STUDY, "start": "2026-11-23T07:30:00+01:00", "end": "2026-11-23T09:00:00+01:00"}
    planning = await _form(hass, aioclient_mock, begun)
    begun_uid = f"study-1|{begun['start']}|{begun['end']}"
    for uid, key in ((begun_uid, "session_begun"), ("unknown", "event_not_found")):
        with pytest.raises(HomeAssistantError) as refused:
            await planning.async_delete_event(uid)
        assert refused.value.translation_key == key
    assert _sent(aioclient_mock) == []


@pytest.mark.parametrize(
    ("answer", "key"),
    [
        ({"status": 422, "json": {"detail": "lieu inconnu : « x »"}}, "change_refused"),
        ({"status": 500}, "change_failed"),
        ({"exc": TimeoutError()}, "change_unknown"),
    ],
)
async def test_a_failed_change_is_told(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    init_integration: MockConfigEntry,
    answer: dict[str, Any],
    key: str,
) -> None:
    """The backend's reason, or an outcome told as unknown: never a silent success."""
    aioclient_mock.clear_requests()
    mock_backend(aioclient_mock)
    aioclient_mock.post(CHANGES, **answer)
    with pytest.raises(HomeAssistantError) as failed:
        await _entity(hass, ENTITY).async_create_event(
            summary="x",
            dtstart=datetime(2026, 11, 24, 14, tzinfo=TZ),
            dtend=datetime(2026, 11, 24, 15, tzinfo=TZ),
        )
    assert failed.value.translation_key == key
    if key == "change_refused":
        assert failed.value.translation_placeholders == {"error": "lieu inconnu : « x »"}
