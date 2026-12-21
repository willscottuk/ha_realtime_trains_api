"""Smoke test against a real Home Assistant instance.

The main suite (custom_components/realtime_trains_api/test) runs against a
stubbed homeassistant module tree, which is fast but can't catch drift in
HA's actual APIs. This suite uses pytest-homeassistant-custom-component to
set up a genuine config entry end to end. It lives outside the stub
conftest's directory on purpose and runs as its own CI job:

    pip install -r requirements-test-ha.txt
    pytest tests_ha -q
"""
from __future__ import annotations

from datetime import timedelta
import re
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

DOMAIN = "realtime_trains_api"

LOCATION_URL = re.compile(r"https://data\.rtt\.io/gb-nr/location.*")

# Far-future departure so the service stays "upcoming" whenever the test runs
SERVICES_RESPONSE = {
    "services": [
        {
            "scheduleMetadata": {
                "identity": "P12345",
                "inPassengerService": True,
                "departureDate": "2099-01-01",
                "trainReportingIdentity": "2A69",
                "modeType": "TRAIN",
                "operator": {"name": "Southeastern"},
            },
            "locationMetadata": {
                "platform": {"actual": "1"},
                "numberOfVehicles": 8,
            },
            "origin": [{"location": {"description": "Dartford"}}],
            "destination": [
                {"location": {"description": "London Cannon Street"}}
            ],
            "temporalData": {
                "departure": {"scheduleAdvertised": "2099-01-01T12:00:00"}
            },
        }
    ]
}


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Allow HA to load custom_components from this repo."""
    yield


async def test_config_entry_sets_up_sensors(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """A config entry sets up and produces a departure sensor with data."""
    aioclient_mock.get(LOCATION_URL, json=SERVICES_RESPONSE)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": "test-token",
            "refresh_token": "test-refresh-token",
            "queries": [{"origin": "DFD", "destination": "CST"}],
            "peak_interval": 60,
            "off_peak_interval": 300,
            "peak_windows": "07:00-09:30",
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    state = hass.states.get("sensor.next_train_from_dfd_to_cst")
    assert state is not None
    # Far-future departure -> large positive minutes value
    assert float(state.state) > 0

    trains = state.attributes.get("next_trains")
    assert trains and len(trains) == 1
    assert trains[0]["destination_name"] == "London Cannon Street"
    assert trains[0]["platform"] == "1"
    assert state.attributes.get("journey_start") == "DFD"
    assert state.attributes.get("data_stale") is False

    rate_limit = hass.states.get("sensor.realtime_trains_rate_limit")
    assert rate_limit is not None

    # And it unloads cleanly
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_setup_polls_api_only_once(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """Adding the entities must not trigger extra refreshes of the coordinator.

    The first refresh already has data; asking each entity to update before
    being added used to fire one immediate and one debounced refresh on top,
    tripling the RTT calls on every start or reload.
    """
    aioclient_mock.get(LOCATION_URL, json=SERVICES_RESPONSE)

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": "test-token",
            "refresh_token": "test-refresh-token",
            "queries": [
                {"origin": "DFD", "destination": "CST", "pinned_departure_time": "12:00"}
            ],
            "peak_interval": 3600,
            "off_peak_interval": 3600,
            "peak_windows": "00:00-23:59",
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    # Let any debounced refresh (10 s cooldown) fire
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()

    assert aioclient_mock.call_count == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_refresh_action_targets_one_sensor_without_moving_the_timer(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """The refresh action fetches one query; the polling timer keeps its time."""
    aioclient_mock.get(LOCATION_URL, json=SERVICES_RESPONSE)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": "test-token",
            "refresh_token": "test-refresh-token",
            "queries": [
                {"origin": "DFD", "destination": "CST"},
                {"origin": "DFD", "destination": "LBG"},
            ],
            "peak_interval": 600,
            "off_peak_interval": 600,
            "peak_windows": "",
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 2

    coordinator = hass.data[DOMAIN][entry.entry_id]
    scheduled = coordinator._unsub_refresh
    assert scheduled is not None
    coordinator._fetched_at.clear()  # as if the last fetch was long ago

    async def refresh(entity_id):
        response = await hass.services.async_call(
            DOMAIN,
            "refresh",
            {"entity_id": entity_id},
            blocking=True,
            return_response=True,
        )
        return response[entity_id]

    board = "sensor.next_train_from_dfd_to_cst"
    assert await refresh(board) == {"refreshed": True}
    assert aioclient_mock.call_count == 3
    assert "filterTo=CST" in str(aioclient_mock.mock_calls[-1][1])
    assert coordinator._unsub_refresh is scheduled

    assert await refresh(board) == {"refreshed": False, "reason": "too_soon"}
    assert (await refresh("sensor.realtime_trains_rate_limit"))["refreshed"] is False
    assert aioclient_mock.call_count == 3

    # Without a response requested, as in most automations
    await hass.services.async_call(DOMAIN, "refresh", {"entity_id": board}, blocking=True)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_options_flow_sets_refresh_days(hass: HomeAssistant, aioclient_mock) -> None:
    """The per-query days field renders and saves in Home Assistant's own flow."""
    aioclient_mock.get(LOCATION_URL, json=SERVICES_RESPONSE)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": "test-token",
            "refresh_token": "test-refresh-token",
            "queries": [{"origin": "DFD", "destination": "CST"}],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "edit_query"}
    )
    assert flow["type"] == "form" and flow["step_id"] == "edit_query_form"
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {"origin": "DFD", "destination": "CST", "refresh_days": "weekends"},
    )
    flow = await hass.config_entries.options.async_configure(
        flow["flow_id"], {"next_step_id": "save"}
    )
    assert flow["type"] == "create_entry"
    assert flow["data"]["queries"][0]["refresh_days"] == "weekends"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_refresh_action_reaches_a_sensor_on_its_off_day(
    hass: HomeAssistant, aioclient_mock
) -> None:
    """HA skips unavailable entities, so an off-day sensor must stay available."""
    aioclient_mock.get(LOCATION_URL, json=SERVICES_RESPONSE)
    today = dt_util.now().astimezone(ZoneInfo("Europe/London"))
    off_today = "weekdays" if today.weekday() >= 5 else "weekends"
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "token": "test-token",
            "refresh_token": "test-refresh-token",
            "queries": [{"origin": "DFD", "destination": "CST", "refresh_days": off_today}],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    board = "sensor.next_train_from_dfd_to_cst"
    state = hass.states.get(board)
    assert aioclient_mock.call_count == 0
    assert state.state == "unknown"
    assert state.attributes["next_trains"] == []
    assert state.attributes["not_refreshed_today"] is True

    response = await hass.services.async_call(
        DOMAIN, "refresh", {"entity_id": board}, blocking=True, return_response=True
    )
    assert response[board] == {"refreshed": True}
    state = hass.states.get(board)
    assert float(state.state) > 0
    assert len(state.attributes["next_trains"]) == 1
    assert "not_refreshed_today" not in state.attributes

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
