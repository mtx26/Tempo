"""Sensor tests."""

from __future__ import annotations

from copy import deepcopy

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .conftest import DIAGNOSTICS, SUMMARY, mock_backend, setup_entry


async def test_sensor_states(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Sensors expose the summary."""
    next_event = hass.states.get("sensor.tempo_next_event")
    assert next_event is not None
    assert next_event.state == "Algèbre"
    assert next_event.attributes["type"] == "class"
    assert next_event.attributes["location"] == "Campus Plaine"
    assert next_event.attributes["start"] == "2026-11-23T10:00:00+01:00"

    departure = hass.states.get("sensor.tempo_next_departure")
    assert departure is not None
    # leave_at from departure_check wins over the planned travel departure.
    assert departure.state == "2026-11-23T08:10:00+00:00"
    assert departure.attributes["origin"] == "Home"
    assert departure.attributes["destination"] == "Campus Plaine"
    assert departure.attributes["realtime"] is True
    assert departure.attributes["status"] == "routed"
    assert len(departure.attributes["legs"]) == 2

    status = hass.states.get("sensor.tempo_departure_status")
    assert status is not None
    assert status.state == "leave_earlier"
    assert status.attributes["reason"] == "Bus 71 delayed"

    remaining = hass.states.get("sensor.tempo_remaining_study")
    assert remaining is not None
    assert remaining.state == "600"
    assert remaining.attributes["unit_of_measurement"] == "min"
    assert hass.states.get("sensor.tempo_study_today").state == "90"  # type: ignore[union-attr]

    plan = hass.states.get("sensor.tempo_plan_status")
    assert plan is not None
    assert plan.state == "partial"
    assert plan.attributes["unplanned_minutes"] == 30
    assert plan.attributes["missed_blocks"] == 2
    assert plan.attributes["questions"] == ["Où a lieu « TP » ?"]

    proposals = hass.states.get("sensor.tempo_pending_approvals")
    assert proposals is not None
    assert proposals.state == "1"
    assert proposals.attributes["proposals"][0]["id"] == "prop-1"
    assert hass.states.get("sensor.tempo_unread_notifications") is None

    issues = hass.states.get("sensor.tempo_planning_issues")
    assert issues is not None
    assert issues.state == "1"
    assert issues.attributes["issues"] == SUMMARY["issues"]

    problems = hass.states.get("sensor.tempo_service_problems")
    assert problems is not None
    assert problems.state == "1"
    assert problems.attributes["problems"] == DIAGNOSTICS["problems"]


async def test_sensor_empty_summary(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Without events or departure check, sensors report unknown / none."""
    summary = deepcopy(SUMMARY)
    summary.update(
        next_event=None,
        next_departure=None,
        departure_check=None,
        plan_status="none",
        issues=[],
    )
    mock_backend(aioclient_mock, summary=summary, notifications=[], proposals=[], diagnostics={})
    await setup_entry(hass, mock_config_entry)
    assert hass.states.get("sensor.tempo_service_problems").state == "0"  # type: ignore[union-attr]
    assert hass.states.get("sensor.tempo_next_event").state == "unknown"  # type: ignore[union-attr]
    assert hass.states.get("sensor.tempo_next_departure").state == "unknown"  # type: ignore[union-attr]
    assert hass.states.get("sensor.tempo_departure_status").state == "none"  # type: ignore[union-attr]
    assert hass.states.get("sensor.tempo_plan_status").state == "none"  # type: ignore[union-attr]
    assert hass.states.get("sensor.tempo_planning_issues").state == "0"  # type: ignore[union-attr]


async def test_departure_falls_back_to_travel(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Without departure check, the planned travel departure is used."""
    summary = deepcopy(SUMMARY)
    summary["departure_check"] = None
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, mock_config_entry)
    assert hass.states.get("sensor.tempo_next_departure").state == "2026-11-23T08:20:00+00:00"  # type: ignore[union-attr]


async def test_first_departures_home_and_class_changes(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Issue #22: the first departure of today and tomorrow (no journey told apart from a
    failing computation), the home of the day and the typed class changes."""
    summary = deepcopy(SUMMARY)
    home = {"id": "home", "name": "Home"}
    summary["departures"] = {
        "today": {"date": "2026-11-23", "status": "none", "home": home},
        "tomorrow": {
            "date": "2026-11-24",
            "status": "planned",
            "leave_at": "2026-11-24T07:40:00+01:00",
            "lines": ["71"],
            "steps": [{"mode": "BUS", "line": "71", "from": "Home", "to": "Campus"}],
            "computed_at": "2026-11-23T07:55:00+01:00",
            "home": home,
        },
    }
    summary["home"] = home
    summary["class_changes"] = [
        {"id": "activity:c1", "change": "moved", "title": "Algèbre", "start": "x", "end": "y"}
    ]
    mock_backend(aioclient_mock, summary=summary, notifications=[])
    await setup_entry(hass, mock_config_entry)
    today = hass.states.get("sensor.tempo_first_departure_today")
    assert today is not None and today.state == "unknown"
    assert today.attributes["status"] == "none"
    tomorrow = hass.states.get("sensor.tempo_first_departure_tomorrow")
    assert tomorrow is not None and tomorrow.state == "2026-11-24T06:40:00+00:00"
    assert tomorrow.attributes["status"] == "planned"
    assert tomorrow.attributes["steps"][0]["line"] == "71"
    assert hass.states.get("sensor.tempo_home_of_the_day").state == "Home"  # type: ignore[union-attr]
    changes = hass.states.get("sensor.tempo_class_changes")
    assert changes is not None and changes.state == "1"
    assert changes.attributes["changes"][0] == summary["class_changes"][0]


async def test_trainings_to_confirm(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Only activities with status to_confirm are counted and listed."""
    state = hass.states.get("sensor.tempo_trainings_to_confirm")
    assert state is not None
    assert state.state == "2"
    assert state.attributes["activities"] == [
        {
            "id": "act-2",
            "title": "Fractionné 10x400",
            "kind": "training",
        },
        {
            "id": "act-3",
            "title": "Cross de Bruxelles",
            "kind": "race",
        },
    ]


async def test_trainings_to_confirm_empty(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """No activity to confirm gives 0 and an empty list."""
    mock_backend(aioclient_mock, summary={**SUMMARY, "to_confirm": []})
    await setup_entry(hass, mock_config_entry)
    state = hass.states.get("sensor.tempo_trainings_to_confirm")
    assert state is not None
    assert state.state == "0"
    assert state.attributes["activities"] == []


async def test_proposal_attributes_sorted_oldest_first(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, mock_config_entry: MockConfigEntry
) -> None:
    """Pending proposals are listed oldest first (created_at), decided ones are skipped."""
    proposals = [
        {"id": "p-new", "title": "New", "status": "pending", "created_at": "2026-11-23T09:00"},
        {"id": "p-done", "title": "Done", "status": "approved", "created_at": "2026-11-20T09:00"},
        {"id": "p-old", "title": "Old", "status": "pending", "created_at": "2026-11-22T09:00"},
    ]
    mock_backend(aioclient_mock, proposals=proposals)
    await setup_entry(hass, mock_config_entry)
    state = hass.states.get("sensor.tempo_pending_approvals")
    assert state is not None
    assert [p["id"] for p in state.attributes["proposals"]] == ["p-old", "p-new"]
    assert hass.states.get("button.tempo_approve_oldest_proposal") is None
