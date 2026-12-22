from datetime import date, datetime, time, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from freezegun import freeze_time
import pytest

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.realtime_trains_api.coordinator import (
    RealtimeTrainsUpdateCoordinator,
    TIMEZONE,
)
from custom_components.realtime_trains_api.rtt_api import (
    RealtimeTrainsApiAuthError,
    RealtimeTrainsApiRateLimitError,
    RealtimeTrainsApiError,
)

@pytest.mark.asyncio
async def test_coordinator_auth_error():
    hass = MagicMock()
    api = MagicMock()
    api.fetch_location_services = AsyncMock(side_effect=RealtimeTrainsApiAuthError("Auth failed"))
    api.async_get_access_token = AsyncMock(side_effect=RealtimeTrainsApiAuthError("Auth failed"))
    
    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(minutes=1),
        api=api,
        queries=[{"origin": "WAL", "destination": "WAT"}]
    )
    
    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()

@pytest.mark.asyncio
async def test_coordinator_rate_limit_error():
    hass = MagicMock()
    api = MagicMock()
    api.fetch_location_services = AsyncMock(side_effect=RealtimeTrainsApiRateLimitError("Rate limit", retry_after=120))
    api.async_get_access_token = AsyncMock()
    
    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(seconds=30),
        api=api,
        queries=[{"origin": "WAL", "destination": "WAT"}]
    )
    coordinator.current_polling_interval = 30
    
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.current_polling_interval == 120
    assert coordinator.update_interval == timedelta(seconds=120)

@pytest.mark.asyncio
async def test_coordinator_rate_limit_error_fallback_and_stale_data():
    hass = MagicMock()
    api = MagicMock()
    api.fetch_location_services = AsyncMock(side_effect=RealtimeTrainsApiRateLimitError("Rate limit", retry_after=None))
    api.async_get_access_token = AsyncMock()

    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(seconds=20),
        api=api,
        queries=[{"origin": "WAL", "destination": "WAT"}]
    )
    coordinator.current_polling_interval = 20
    coordinator.data = {"WAL_WAT_all_0": {"next_trains": []}}

    data = await coordinator._async_update_data()
    assert data == {"WAL_WAT_all_0": {"next_trains": [], "data_stale": True}}
    assert coordinator.data_stale is True
    assert coordinator.current_polling_interval == 60
    assert coordinator.update_interval == timedelta(seconds=60)

@pytest.mark.asyncio
async def test_coordinator_fetches_and_structures_data():
    hass = MagicMock()
    api = MagicMock()
    
    # Mock location services response
    api.fetch_location_services = AsyncMock(return_value={
        "services": [{
            "scheduleMetadata": {
                "identity": "123", 
                "inPassengerService": True,
                "departureDate": "2026-04-07"
            },
            "temporalData": {
                "departure": {
                    "scheduleAdvertised": "2026-04-07T12:05:00Z"
                }
            }
        }]
    })
    # Mock service details response
    api.fetch_service_details = AsyncMock(return_value={"service": {"locations": []}})
    
    # Mock token refresh
    api.async_get_access_token = AsyncMock(return_value="new_token")
    
    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(minutes=1),
        api=api,
        queries=[{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 1, "platforms_of_interest": [], "time_offset": timedelta()}]
    )
    
    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()
        
    assert "WAL_WAT_all_0" in data
    assert len(data["WAL_WAT_all_0"]["next_trains"]) == 1
    train = data["WAL_WAT_all_0"]["next_trains"][0]
    assert "scheduled" in train
    assert "estimated" in train
    assert train["scheduled"].startswith("2026-04-07T12:05:00")
    assert train["scheduled_time"] == "12:05"
    assert "scheduled_iso" not in train
    assert "estimated_iso" not in train
    api.fetch_location_services.assert_called_once_with(
        "WAL",
        "WAT",
        date(2026, 4, 7),
        "1200",
        time_window=180,
    )

@pytest.mark.asyncio
async def test_coordinator_custom_lookback():
    hass = MagicMock()
    api = MagicMock()
    
    api.fetch_location_services = AsyncMock(return_value={"services": []})
    api.async_get_access_token = AsyncMock(return_value="new_token")
    
    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(minutes=1),
        api=api,
        queries=[{"origin": "WAL", "destination": "WAT", "lookback_minutes": 30, "platforms_of_interest": [], "time_offset": timedelta()}]
    )
    
    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
        
    api.fetch_location_services.assert_called_once_with(
        "WAL",
        "WAT",
        date(2026, 4, 7),
        "1230",
        time_window=150,
    )

@pytest.mark.asyncio
async def test_coordinator_dynamic_interval():
    hass = MagicMock()
    logger = MagicMock()
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": []})
    
    coordinator = RealtimeTrainsUpdateCoordinator(
        hass, logger, "test", timedelta(seconds=60), api, [{}]
    )
    coordinator.peak_interval = 60
    coordinator.off_peak_interval = 300
    coordinator.peak_windows = [(time(7, 0), time(9, 30))]
    
    # Test during peak
    mock_now_peak = datetime(2026, 4, 11, 8, 0, tzinfo=TIMEZONE)
    with patch("custom_components.realtime_trains_api.coordinator.dt_util.now", return_value=mock_now_peak):
        await coordinator._async_update_data()
        assert getattr(coordinator, "update_interval", None) == timedelta(seconds=60)
        assert coordinator.current_polling_interval == 60
        
    # Test during off-peak
    mock_now_off_peak = datetime(2026, 4, 11, 10, 0, tzinfo=TIMEZONE)
    with patch("custom_components.realtime_trains_api.coordinator.dt_util.now", return_value=mock_now_off_peak):
        await coordinator._async_update_data()
        assert getattr(coordinator, "update_interval", None) == timedelta(seconds=300)
        assert coordinator.current_polling_interval == 300


def _service(uid: str, sched: str = "2026-04-07T12:05:00Z") -> dict:
    return {
        "scheduleMetadata": {
            "identity": uid,
            "inPassengerService": True,
            "departureDate": "2026-04-07",
        },
        "temporalData": {"departure": {"scheduleAdvertised": sched}},
    }


def _make_coordinator(api, queries, **kwargs):
    return RealtimeTrainsUpdateCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        name="test",
        update_interval=timedelta(minutes=1),
        api=api,
        queries=queries,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_journey_data_zero_still_lists_trains():
    """Regression: with journey data disabled, next_trains used to come back empty."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={
        "services": [_service("S1"), _service("S2", "2026-04-07T12:10:00Z"), _service("S3", "2026-04-07T12:15:00Z")]
    })
    api.fetch_service_details = AsyncMock()

    coordinator = _make_coordinator(api, [{"origin": "WAL", "destination": "WAT"}])

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert len(data["WAL_WAT_all_0"]["next_trains"]) == 3
    api.fetch_service_details.assert_not_called()
    assert data["WAL_WAT_all_0"]["state"] == 5


@pytest.mark.asyncio
async def test_journey_data_enriches_only_first_n():
    """journey_data_for_next_X_trains controls enrichment, max_trains list length."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={
        "services": [_service("S1"), _service("S2", "2026-04-07T12:10:00Z"), _service("S3", "2026-04-07T12:15:00Z")]
    })
    api.fetch_service_details = AsyncMock(return_value={"service": {"locations": []}})

    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 1, "max_trains": 10}],
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert len(data["WAL_WAT_all_0"]["next_trains"]) == 3
    assert api.fetch_service_details.call_count == 1


@pytest.mark.asyncio
async def test_journey_data_default_max_preserves_old_length():
    """Without an explicit max_trains, board length defaults to journey_data_count."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={
        "services": [_service("S1"), _service("S2", "2026-04-07T12:10:00Z"), _service("S3", "2026-04-07T12:15:00Z")]
    })
    api.fetch_service_details = AsyncMock(return_value={"service": {"locations": []}})

    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 2}],
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert len(data["WAL_WAT_all_0"]["next_trains"]) == 2
    assert api.fetch_service_details.call_count == 2


@pytest.mark.asyncio
async def test_max_trains_caps_list():
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={
        "services": [_service(f"S{i}", f"2026-04-07T12:{5 + i:02d}:00Z") for i in range(5)]
    })

    coordinator = _make_coordinator(
        api, [{"origin": "WAL", "destination": "WAT", "max_trains": 2}]
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert len(data["WAL_WAT_all_0"]["next_trains"]) == 2


@pytest.mark.asyncio
async def test_auto_adjust_scans_backs_off_when_no_trains():
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": []})

    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT"}],
        peak_interval=60,
        off_peak_interval=300,
        auto_adjust_scans=True,
    )

    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
    assert coordinator.current_polling_interval == 1800

    # Trains appear again -> interval returns to normal
    api.fetch_location_services = AsyncMock(return_value={"services": [_service("S1")]})
    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
    assert coordinator.current_polling_interval == 60


@pytest.mark.asyncio
async def test_stale_data_served_on_rate_limit():
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": [_service("S1")]})

    coordinator = _make_coordinator(api, [{"origin": "WAL", "destination": "WAT"}])

    with freeze_time("2026-04-07 12:00:00"):
        good_data = await coordinator._async_update_data()
    coordinator.data = good_data  # normally done by DataUpdateCoordinator
    assert coordinator.data_stale is False

    api.fetch_location_services = AsyncMock(
        side_effect=RealtimeTrainsApiRateLimitError("Rate limit", retry_after=60)
    )
    with freeze_time("2026-04-07 12:01:00"):
        stale = await coordinator._async_update_data()

    assert stale == {
        key: {**value, "data_stale": True} for key, value in good_data.items()
    }
    assert stale["WAL_WAT_all_0"]["last_successful_update"] == (
        good_data["WAL_WAT_all_0"]["last_successful_update"]
    )
    assert coordinator.data_stale is True
    assert coordinator.last_successful_update is not None


@pytest.mark.asyncio
async def test_one_failed_query_keeps_fresh_results_of_the_others():
    """A failure part-way through a poll must not discard the queries that worked."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": [_service("S1")]})

    queries = [
        {"origin": "WAL", "destination": "WAT"},
        {"origin": "WAL", "destination": "CLJ"},
    ]
    coordinator = _make_coordinator(api, queries)

    with freeze_time("2026-04-07 12:00:00"):
        coordinator.data = await coordinator._async_update_data()

    async def second_query_rate_limited(origin, destination, *args, **kwargs):
        if destination == "CLJ":
            raise RealtimeTrainsApiRateLimitError("Rate limit", retry_after=600)
        return {"services": [_service("S2", "2026-04-07T12:10:00Z")]}

    api.fetch_location_services = AsyncMock(side_effect=second_query_rate_limited)
    with freeze_time("2026-04-07 12:01:00"):
        data = await coordinator._async_update_data()

    fresh = data["WAL_WAT_all_0"]
    assert fresh["data_stale"] is False
    assert [t["service_uid"] for t in fresh["next_trains"]] == ["S2"]
    assert fresh["last_successful_update"].startswith("2026-04-07T13:01")

    stale = data["WAL_CLJ_all_0"]
    assert stale["data_stale"] is True
    assert [t["service_uid"] for t in stale["next_trains"]] == ["S1"]

    assert coordinator.data_stale is True
    assert coordinator.current_polling_interval == 600


@pytest.mark.asyncio
async def test_failed_query_without_previous_data_is_omitted():
    api = MagicMock()

    async def first_query_fails(origin, destination, *args, **kwargs):
        if destination == "WAT":
            raise RealtimeTrainsApiError("boom")
        return {"services": [_service("S1")]}

    api.fetch_location_services = AsyncMock(side_effect=first_query_fails)
    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT"}, {"origin": "WAL", "destination": "CLJ"}],
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert set(data) == {"WAL_CLJ_all_0"}
    assert coordinator.data_stale is True


@pytest.mark.asyncio
async def test_all_queries_failing_without_previous_data_raises():
    api = MagicMock()
    api.fetch_location_services = AsyncMock(side_effect=RealtimeTrainsApiError("boom"))
    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT"}, {"origin": "WAL", "destination": "CLJ"}],
    )

    with freeze_time("2026-04-07 12:00:00"), pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


@pytest.mark.asyncio
async def test_enrichment_error_keeps_state_numeric():
    """Journey-data failures surface via the error field, not the state."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": [_service("S1")]})
    api.fetch_service_details = AsyncMock(
        side_effect=RealtimeTrainsApiRateLimitError("Rate limit", retry_after=60)
    )

    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 1, "max_trains": 5}],
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    result = data["WAL_WAT_all_0"]
    assert result["state"] == 5
    assert result["error"] == "Rate Limited"


@pytest.mark.asyncio
async def test_coordinator_journey_enrichment_canonical_contract():
    """Verify that journey enrichment populates contract v2 fields."""
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={
        "services": [{
            "scheduleMetadata": {
                "identity": "S123",
                "inPassengerService": True,
                "departureDate": "2026-04-07",
                "trainReportingIdentity": "2A10",
                "modeType": "TRAIN",
                "operator": {"name": "Southeastern"},
            },
            "locationMetadata": {
                "platform": {"actual": "2"},
                "numberOfVehicles": 8,
                "stockBranding": "City Beam",
            },
            "temporalData": {
                "departure": {
                    "scheduleAdvertised": "2026-04-07T12:10:00Z",
                    "realtimeForecast": "2026-04-07T12:15:00Z",
                }
            },
            "origin": [{"location": {"description": "London Cannon Street"}}],
            "destination": [{"location": {"description": "Dartford"}}],
        }]
    })

    api.fetch_service_details = AsyncMock(return_value={
        "service": {
            "reasons": [{"shortText": "Awaiting track inspection"}],
            "locations": [
                {
                    "location": {"shortCodes": ["CST"], "description": "London Cannon Street"},
                    "temporalData": {
                        "displayAs": "ORIGIN",
                        "departure": {"scheduleAdvertised": "2026-04-07T12:10:00Z", "realtimeActual": "2026-04-07T12:15:00Z"},
                    },
                },
                {
                    "location": {"shortCodes": ["LEW"], "description": "Lewisham"},
                    "temporalData": {
                        "displayAs": "CALL",
                        "arrival": {"scheduleAdvertised": "2026-04-07T12:25:00Z", "realtimeForecast": "2026-04-07T12:29:00Z"},
                    },
                },
                {
                    "location": {"shortCodes": ["DFD"], "description": "Dartford"},
                    "temporalData": {
                        "displayAs": "DEST",
                        "arrival": {"scheduleAdvertised": "2026-04-07T12:45:00Z", "realtimeForecast": "2026-04-07T12:50:00Z"},
                    },
                },
            ],
        }
    })

    coordinator = _make_coordinator(
        api,
        [{"origin": "CST", "destination": "DFD", "journey_data_for_next_X_trains": 1, "max_trains": 5}],
    )

    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    query_res = data["CST_DFD_all_0"]
    assert len(query_res["next_trains"]) == 1
    train = query_res["next_trains"][0]

    # Origin timings & status
    assert train["scheduled_time"] == "12:10"
    assert train["estimated_time"] == "12:15"
    assert train["delay_minutes"] == 5
    assert train["status"] == "delayed"
    assert train["status_class"] == "delayed"
    assert train["status_label"] == "Exp 12:15"
    assert train["offset_label"] == "+5m"
    assert train["operator_name"] == "Southeastern"
    assert train["stock"] == "City Beam"

    # Destination arrival
    assert train["destination_arrival_time"] == "12:50"
    assert train["destination_status"] == "delayed"
    assert train["destination_delay_minutes"] == 5
    assert train["journey_duration_minutes"] == 35  # 12:50 - 12:15 = 35 mins
    assert train["stops_count"] == 1
    assert train["disruption_reason"] == "Awaiting track inspection"

    # Calling points (includes departed origin injected before first call)
    assert len(train["calling_points"]) == 3
    assert train["calling_points"][0]["crs"] == "CST"
    assert train["calling_points"][0]["is_passed"] is True
    assert train["calling_points"][1]["crs"] == "LEW"
    assert train["calling_points"][1]["station_name"] == "Lewisham"
    assert train["calling_points"][1]["time"] == "12:25"
    assert train["calling_points"][1]["status"] == "delayed"
    assert train["calling_points"][1]["status_label"] == "Exp 12:29"
    assert train["calling_points"][1]["is_between_previous"] is True
    assert train["calling_points"][2]["crs"] == "DFD"
    assert train["calling_points"][2]["station_name"] == "Dartford"
    assert train["calling_points"][2]["status_label"] == "Exp 12:50"

    for legacy_field in [
        "scheduled_iso",
        "estimated_iso",
        "subsequent_stops",
        "reason",
        "scheduled_arrival",
        "estimate_arrival",
        "scheduled_arrival_iso",
        "estimate_arrival_iso",
        "journey_time_mins",
        "stops",
        "last_report_time_iso",
    ]:
        assert legacy_field not in train


def test_build_train_field_type_normalization():
    now = datetime(2026, 4, 7, 12, 0, tzinfo=timezone.utc)
    scheduled_dt = datetime(2026, 4, 7, 12, 10, tzinfo=timezone.utc)
    estimated_dt = datetime(2026, 4, 7, 12, 10, tzinfo=timezone.utc)

    # All primitives None or uncoercible or non-string
    raw_departure = {
        "origin": [],
        "destination": [],
        "scheduleMetadata": {
            "identity": None,
            "trainReportingIdentity": 1234,  # non-string int
            "modeType": None,
            "operator": {"name": None},
        },
        "locationMetadata": {
            "platform": {"actual": "  "},  # whitespace
            "stockBranding": "   ",  # whitespace
            "numberOfVehicles": "invalid",  # non-int
        },
        "temporalData": {
            "departure": {
                "realtimeAdvertisedLateness": "not_an_int",
            }
        },
    }

    train = RealtimeTrainsUpdateCoordinator._build_train(
        raw_departure, scheduled_dt, estimated_dt, now, platform="  "
    )

    # Documented always-present primitive strings
    assert isinstance(train["origin_name"], str) and train["origin_name"] == ""
    assert isinstance(train["destination_name"], str) and train["destination_name"] == ""
    assert isinstance(train["service_uid"], str) and train["service_uid"] == ""
    assert isinstance(train["headcode"], str) and train["headcode"] == "1234"
    assert isinstance(train["type"], str) and train["type"] == ""
    assert isinstance(train["operator_name"], str) and train["operator_name"] == ""

    # Platform and stock should be string-or-null
    assert train["platform"] is None
    assert train["stock"] is None

    # Length and lateness integer-or-null
    assert train["length"] is None
    assert train["lateness"] is None

    # Test valid coercible values
    raw_valid = {
        "scheduleMetadata": {
            "identity": "P123",
            "trainReportingIdentity": "2A69",
            "modeType": "TRAIN",
            "operator": {"name": "Southeastern"},
        },
        "locationMetadata": {
            "stockBranding": "City Beam",
            "numberOfVehicles": "8",  # coercible string int
        },
        "temporalData": {
            "departure": {
                "realtimeAdvertisedLateness": "3",  # coercible string int
            }
        },
    }
    train_valid = RealtimeTrainsUpdateCoordinator._build_train(
        raw_valid, scheduled_dt, estimated_dt, now, platform=1
    )
    assert train_valid["platform"] == "1"
    assert train_valid["stock"] == "City Beam"
    assert train_valid["length"] == 8
    assert train_valid["lateness"] == 3


@pytest.mark.asyncio
async def test_coordinator_merges_disruptions_and_empty_board_numeric_none():
    mock_hass = MagicMock()
    mock_api = MagicMock()
    mock_api.fetch_location_services = AsyncMock(return_value={"services": []})

    mock_disruption = MagicMock()
    mock_disruption.get_disruptions_for_query = AsyncMock(
        return_value=(
            "no_departures",
            ["Station announcement 1"],
            [{"id": "D1", "title": "Planned Work", "is_planned": True, "summary": "Buses run", "alternative_travel": None, "url": None}],
        )
    )

    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=mock_hass,
        logger=MagicMock(),
        name="test_coordinator",
        update_interval=timedelta(seconds=60),
        api=mock_api,
        queries=[{"origin": "VIC", "destination": None}],
        disruption_manager=mock_disruption,
    )

    data = await coordinator._async_update_data()
    key = list(data.keys())[0]
    result = data[key]

    # Numeric None on empty board
    assert result["state"] is None
    assert result["next_trains"] == []
    # Merged disruption data
    assert result["service_status"] == "no_departures"
    assert result["station_messages"] == ["Station announcement 1"]
    assert len(result["disruptions"]) == 1
    assert result["disruptions"][0]["id"] == "D1"


def _service_details(uid: str) -> dict:
    return {
        "service": {
            "locations": [
                {
                    "location": {"shortCodes": ["WAL"]},
                    "temporalData": {
                        "displayAs": "ORIGIN",
                        "departure": {"scheduleAdvertised": "2026-04-07T12:05:00Z"},
                    },
                },
                {
                    "location": {"shortCodes": ["WAT"]},
                    "temporalData": {
                        "displayAs": "DEST",
                        "arrival": {"scheduleAdvertised": f"2026-04-07T12:{30 if uid == 'S1' else 40}:00Z"},
                    },
                },
            ]
        }
    }


def _journey_cache_coordinator(services, journey_data=2):
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": services})
    api.fetch_service_details = AsyncMock(side_effect=lambda uid, run_date: _service_details(uid))
    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": journey_data, "max_trains": 5}],
    )
    return api, coordinator


@pytest.mark.asyncio
async def test_journey_data_is_cached_between_polls():
    api, coordinator = _journey_cache_coordinator(
        [_service("S1"), _service("S2", "2026-04-07T12:15:00Z")]
    )

    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
    assert api.fetch_service_details.call_count == 2

    with freeze_time("2026-04-07 12:01:00"):
        data = await coordinator._async_update_data()
    assert api.fetch_service_details.call_count == 2

    trains = data["WAL_WAT_all_0"]["next_trains"]
    assert trains[0]["destination_arrival_time"] == "12:30"
    assert trains[1]["destination_arrival_time"] == "12:40"
    # Served from cache within its refresh policy: not stale, with its age
    assert trains[0]["journey_data_stale"] is False
    assert datetime.fromisoformat(trains[0]["journey_data_updated_at"]) == datetime(
        2026, 4, 7, 12, 0, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_only_next_departure_is_refreshed_after_ttl():
    api, coordinator = _journey_cache_coordinator(
        [_service("S1"), _service("S2", "2026-04-07T12:15:00Z")]
    )

    with freeze_time("2026-04-07 11:50:00"):
        await coordinator._async_update_data()
    assert api.fetch_service_details.call_count == 2

    with freeze_time("2026-04-07 12:01:00"):
        await coordinator._async_update_data()
    refreshed = [c.args[0] for c in api.fetch_service_details.call_args_list[2:]]
    assert refreshed == ["S1"]


@pytest.mark.asyncio
async def test_next_departure_not_refreshed_while_far_off():
    api, coordinator = _journey_cache_coordinator(
        [_service("S1", "2026-04-07T13:00:00Z")], journey_data=1
    )

    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
    with freeze_time("2026-04-07 12:20:00"):
        await coordinator._async_update_data()
    # Leaves in 40 minutes: outside the refresh window, so still cached
    assert api.fetch_service_details.call_count == 1

    with freeze_time("2026-04-07 12:40:00"):
        await coordinator._async_update_data()
    assert api.fetch_service_details.call_count == 2


@pytest.mark.asyncio
async def test_failed_refresh_falls_back_to_cached_journey_data():
    api, coordinator = _journey_cache_coordinator([_service("S1")], journey_data=1)

    with freeze_time("2026-04-07 11:50:00"):
        await coordinator._async_update_data()

    api.fetch_service_details = AsyncMock(
        side_effect=RealtimeTrainsApiRateLimitError("Rate limit", retry_after=60)
    )
    with freeze_time("2026-04-07 12:01:00"):
        data = await coordinator._async_update_data()

    result = data["WAL_WAT_all_0"]
    assert api.fetch_service_details.call_count == 1
    # The board itself is fine; the cached arrival is served but flagged
    assert result["error"] is None
    train = result["next_trains"][0]
    assert train["destination_arrival_time"] == "12:30"
    assert train["journey_data_stale"] is True
    assert datetime.fromisoformat(train["journey_data_updated_at"]) == datetime(
        2026, 4, 7, 11, 50, tzinfo=timezone.utc
    )

    # A later successful refresh clears the flag
    api.fetch_service_details = AsyncMock(
        side_effect=lambda uid, run_date: _service_details(uid)
    )
    with freeze_time("2026-04-07 12:02:00"):
        data = await coordinator._async_update_data()
    train = data["WAL_WAT_all_0"]["next_trains"][0]
    assert train["journey_data_stale"] is False
    assert datetime.fromisoformat(train["journey_data_updated_at"]) == datetime(
        2026, 4, 7, 12, 2, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_journey_cache_drops_old_entries():
    api, coordinator = _journey_cache_coordinator([_service("S1")], journey_data=1)

    with freeze_time("2026-04-07 12:00:00"):
        await coordinator._async_update_data()
    assert coordinator._journey_cache

    api.fetch_location_services = AsyncMock(return_value={"services": []})
    with freeze_time("2026-04-07 16:30:00"):
        await coordinator._async_update_data()
    assert not coordinator._journey_cache


@pytest.mark.asyncio
async def test_disruption_reason_comes_from_location_lineup():
    service = _service("S1")
    service["reasons"] = [{"type": "DELAY", "shortText": "Signalling fault"}]
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": [service]})
    api.fetch_service_details = AsyncMock()

    coordinator = _make_coordinator(api, [{"origin": "WAL", "destination": "WAT"}])
    with freeze_time("2026-04-07 12:00:00"):
        data = await coordinator._async_update_data()

    assert data["WAL_WAT_all_0"]["next_trains"][0]["disruption_reason"] == "Signalling fault"
    api.fetch_service_details.assert_not_called()

@pytest.mark.asyncio
async def test_quiet_hours_skip_api_calls_until_window_ends():
    api = MagicMock()
    api.fetch_location_services = AsyncMock(return_value={"services": [_service("S1")]})
    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT"}],
        quiet_windows=[(time(23, 30), time(5, 30))],
    )

    # Intentional exception: a start or reload in quiet hours with no data
    # yet fetches once, then waits for the window to end
    with freeze_time("2026-04-07 23:00:00"):  # 00:00 BST
        coordinator.data = await coordinator._async_update_data()
    assert api.fetch_location_services.call_count == 1
    assert coordinator.current_polling_interval == int(timedelta(hours=5, minutes=30).total_seconds()) + 1

    with freeze_time("2026-04-07 23:10:00"):  # 00:10 BST
        data = await coordinator._async_update_data()
    assert api.fetch_location_services.call_count == 1
    assert data is coordinator.data
    # Next poll lands when the window ends at 05:30 BST
    assert coordinator.current_polling_interval == int(timedelta(hours=5, minutes=20).total_seconds()) + 1

    with freeze_time("2026-04-08 04:30:00"):  # 05:30 BST
        await coordinator._async_update_data()
    assert api.fetch_location_services.call_count == 2
    assert coordinator.current_polling_interval == 60


def test_quiet_window_end():
    coordinator = _make_coordinator(
        MagicMock(),
        [],
        quiet_windows=[(time(1, 0), time(5, 0)), (time(23, 0), time(0, 30))],
    )
    def at(hh, mm):
        return datetime(2026, 4, 7, hh, mm, tzinfo=TIMEZONE)

    assert coordinator._quiet_window_end(at(12, 0)) is None
    assert coordinator._quiet_window_end(at(5, 0)) is None
    assert coordinator._quiet_window_end(at(1, 0)) == at(5, 0)
    assert coordinator._quiet_window_end(at(23, 15)) == at(0, 30) + timedelta(days=1)
    assert coordinator._quiet_window_end(at(0, 10)) == at(0, 30)

def _budget_coordinator(hour, day, calls_per_poll=4, peak_windows=None):
    api = MagicMock()
    api.request_count = 0
    api.rate_limits = {
        "minute": {"limit": 10, "remaining": 10},
        "hour": {"limit": 100, "remaining": hour},
        "day": {"limit": 1000, "remaining": day},
        "week": {"limit": 10000, "remaining": 9000},
    }
    coordinator = _make_coordinator(
        api,
        [{"origin": "WAL", "destination": "WAT"}],
        peak_interval=60,
        off_peak_interval=300,
        peak_windows=peak_windows or [],
    )
    coordinator._calls_per_poll = float(calls_per_poll)
    return api, coordinator


def test_budget_leaves_interval_alone_when_affordable():
    api, coordinator = _budget_coordinator(hour=100, day=1000, calls_per_poll=1, peak_windows=[(time(7, 0), time(8, 0))])
    now = datetime(2026, 4, 7, 22, 0, tzinfo=TIMEZONE)  # 21:00 UTC, off-peak
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    # 3 h to the day reset at 12 polls/h = 36 calls; hour = 12 calls
    assert coordinator._budget_interval(now, 300) == 300
    assert coordinator.budget_limited is False


def test_budget_stretches_interval_to_fit_the_hour():
    api, coordinator = _budget_coordinator(hour=95, day=1000, calls_per_poll=4)
    now = datetime(2026, 4, 7, 22, 0, tzinfo=TIMEZONE)  # 21:00 UTC: an hour to go
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    # 60 polls x 4 calls = 240 wanted, 90 usable (5 held back) -> 160 s
    assert coordinator._budget_interval(now, 60) == 160
    assert coordinator.budget_limited is True


def test_budget_waits_for_reset_when_exhausted():
    api, coordinator = _budget_coordinator(hour=3, day=1000, calls_per_poll=4)
    now = datetime(2026, 4, 7, 22, 40, tzinfo=TIMEZONE)  # 21:40 UTC
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    assert coordinator._budget_interval(now, 60) == 20 * 60 + 1


def test_budget_ignores_counters_from_an_earlier_window():
    api, coordinator = _budget_coordinator(hour=0, day=1000, calls_per_poll=1)
    now = datetime(2026, 4, 7, 22, 5, tzinfo=TIMEZONE)  # 21:05 UTC
    # Last heard from the API at 20:59 UTC: the hourly counter has reset since
    api.rate_limits_updated_at = datetime(2026, 4, 7, 20, 59, tzinfo=timezone.utc)

    assert coordinator._budget_interval(now, 300) == 300


def test_budget_stretches_for_the_day_keeping_peak_faster():
    api, coordinator = _budget_coordinator(
        hour=100, day=400, calls_per_poll=4, peak_windows=[(time(7, 0), time(9, 0))]
    )
    now = datetime(2026, 4, 7, 2, 0, tzinfo=TIMEZONE)  # 01:00 UTC, 23 h to reset
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    # Planned: 2 h of peak at 60 polls/h + 21 h off-peak at 12/h = 372 polls,
    # x4 calls = 1488 wanted vs 350 usable -> every interval x4.25
    assert coordinator._budget_interval(now, 300) == pytest.approx(1275, abs=5)
    assert coordinator._budget_interval(now, 60) == pytest.approx(255, abs=2)


@pytest.mark.asyncio
async def test_calls_per_poll_is_measured_from_the_client():
    api = MagicMock()
    api.request_count = 0
    coordinator = _make_coordinator(
        api, [{"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 3}]
    )

    # Before anything is measured, assume every lookup happens
    assert coordinator._estimate_calls_per_poll() == 4
    api.request_count = 2
    assert coordinator._estimate_calls_per_poll() == 2
    api.request_count = 6
    # A bigger poll (cache misses) is taken at face value, not averaged
    assert coordinator._estimate_calls_per_poll() == 4
    api.request_count = 8
    # A smaller one only pulls the estimate down gradually
    assert coordinator._estimate_calls_per_poll() == 3
    assert coordinator.estimated_calls_per_poll == 3


def test_budget_reserves_a_worst_case_poll_for_cache_misses():
    api, coordinator = _budget_coordinator(hour=20, day=1000, calls_per_poll=4)
    # Cached enrichment keeps the average at 4, but if all 13 enriched
    # trains missed the cache at once a poll would make 14 calls
    coordinator.queries = [
        {"origin": "WAL", "destination": "WAT", "journey_data_for_next_X_trains": 13}
    ]
    now = datetime(2026, 4, 7, 22, 40, tzinfo=TIMEZONE)  # 21:40 UTC
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    # 20 left - 14 held back = 6 usable, enough for one average poll: polls
    # are spaced out, and the worst case never overruns the hour
    interval = coordinator._budget_interval(now, 60)
    assert 60 < interval <= 20 * 60 + 1
    assert coordinator.budget_limited is True

    # With 17 left only 3 are usable, less than an average poll: wait for reset
    api.rate_limits["hour"]["remaining"] = 17
    assert coordinator._budget_interval(now, 60) == 20 * 60 + 1


def test_budget_does_not_plan_polls_in_quiet_hours():
    api, coordinator = _budget_coordinator(hour=100, day=400, calls_per_poll=4)
    now = datetime(2026, 4, 7, 2, 0, tzinfo=TIMEZONE)  # 01:00 UTC, 23 h to reset
    api.rate_limits_updated_at = now.astimezone(timezone.utc)
    without_quiet = coordinator._budget_interval(now, 300)

    coordinator.quiet_windows = [(time(0, 30), time(6, 0)), (time(22, 0), time(23, 59))]
    with_quiet = coordinator._budget_interval(now, 300)

    # Fewer planned polls means each one can come sooner
    assert 300 < with_quiet < without_quiet


def _morning_budget_coordinator():
    """The setup from a live report: 2 queries, 8 enriched trains, quiet nights."""
    api = MagicMock()
    api.request_count = 0
    api.rate_limits = {
        "minute": {"limit": 10, "remaining": 2},
        "hour": {"limit": 100, "remaining": 77},
        "day": {"limit": 1000, "remaining": 965},
        "week": {"limit": 10000, "remaining": 9279},
    }
    coordinator = _make_coordinator(
        api,
        [
            {"origin": "ECR", "destination": "VIC", "journey_data_for_next_X_trains": 5},
            {"origin": "ECR", "destination": "LBG", "journey_data_for_next_X_trains": 3},
        ],
        peak_interval=60,
        off_peak_interval=300,
        peak_windows=[(time(7, 0), time(9, 30)), (time(16, 0), time(19, 0))],
        quiet_windows=[(time(0, 30), time(5, 30))],
    )
    coordinator._calls_per_poll = 8.0
    return api, coordinator


def test_budget_prices_cached_journey_lookups_by_time_not_per_poll():
    api, coordinator = _morning_budget_coordinator()
    now = datetime(2026, 10, 20, 6, 45, tzinfo=TIMEZONE)  # 05:45 UTC
    api.rate_limits_updated_at = now.astimezone(timezone.utc)

    # Before any journey rate is measured: every poll is priced at 8 calls,
    # which stretched 5-minute polling to about 20 minutes
    assert coordinator._budget_interval(now, 300) == pytest.approx(1250, abs=30)

    # Measured: 27 journey lookups over the last hour, however often we polled
    coordinator._journey_call_log.extend(
        (now - timedelta(minutes=60 - 20 * i), 9) for i in range(3)
    )
    rate = coordinator._journey_call_rate(now)
    assert rate * 3600 == pytest.approx(27)

    off_peak = coordinator._budget_interval(now, 300)
    peak = coordinator._budget_interval(now, 60)
    assert off_peak < 800
    assert peak == pytest.approx(off_peak / 5, abs=2)

    # ...and the plan still fits what's left of the day
    reset = datetime(2026, 10, 21, 0, 0, tzinfo=timezone.utc).astimezone(TIMEZONE)
    planned, active = coordinator._planned_schedule(now, reset)
    usable = 965 - 50
    spent = planned * (300 / off_peak) * 2 + rate * active
    assert spent <= usable


def test_journey_call_rate_is_logged_from_each_poll():
    api, coordinator = _morning_budget_coordinator()
    start = datetime(2026, 10, 20, 10, 0, tzinfo=TIMEZONE)

    # Each poll makes 2 location calls plus some journey lookups
    for minute, made in [(0, 0), (10, 6), (20, 3), (30, 2)]:
        api.request_count += made
        coordinator._estimate_calls_per_poll(start + timedelta(minutes=minute))
    # The first poll's calls predate the log; then 4, 1 and 0 journey calls
    assert [calls for _, calls in coordinator._journey_call_log] == [4, 1, 0]
    assert coordinator._journey_call_rate(start + timedelta(minutes=30)) == pytest.approx(5 / 1800)

    # Too short a history isn't trusted
    _, fresh = _morning_budget_coordinator()
    fresh._journey_call_log.append((start, 4))
    assert fresh._journey_call_rate(start + timedelta(minutes=5)) is None


def test_tight_budget_stretches_polls_instead_of_waiting_for_reset():
    api, coordinator = _morning_budget_coordinator()
    now = datetime(2026, 10, 20, 22, 0, tzinfo=TIMEZONE)  # 21:00 UTC
    api.rate_limits["hour"]["remaining"] = 100
    api.rate_limits["day"]["remaining"] = 100
    api.rate_limits_updated_at = now.astimezone(timezone.utc)
    coordinator._journey_call_log.extend(
        (now - timedelta(minutes=60 - 20 * i), 9) for i in range(3)
    )
    seconds_to_reset = 3 * 3600

    # 50 usable calls can't cover 27 journey lookups an hour until quiet
    # hours, but those only happen when we poll: poll sparsely, don't stop
    interval = coordinator._budget_interval(now, 300)
    assert 300 < interval < seconds_to_reset
    assert interval == pytest.approx(300 * 30 * 8 / 50, abs=30)


def test_journey_calls_are_counted_at_the_api_when_it_can():
    api, coordinator = _morning_budget_coordinator()
    api.journey_request_count = 0
    start = datetime(2026, 10, 20, 10, 0, tzinfo=TIMEZONE)
    coordinator._estimate_calls_per_poll(start)

    # A location lookup retried after an auth refresh: 3 location calls, 1 journey
    api.request_count += 4
    api.journey_request_count += 1
    coordinator._estimate_calls_per_poll(start + timedelta(minutes=10))
    assert [calls for _, calls in coordinator._journey_call_log] == [1]


def test_budget_survives_the_cache_refill_after_a_restart():
    """Replay of 2026-12-21: a restart at 08:26 led to a 12618 s interval."""
    now = datetime(2026, 12, 21, 8, 42, 6, tzinfo=TIMEZONE)
    for span in range(900, 1000, 10):
        api, coordinator = _morning_budget_coordinator()
        coordinator._calls_per_poll = 5.0
        api.rate_limits["hour"]["remaining"] = 46
        api.rate_limits["day"]["remaining"] = 800
        api.rate_limits_updated_at = now.astimezone(timezone.utc)
        # Refilling 8 trains' details, plus 5 more lookups, in ~15 minutes
        coordinator._journey_call_log.append((now - timedelta(seconds=span), 13))

        assert 60 <= coordinator._budget_interval(now, 60) <= 300


# --- On-demand refresh and refresh days ---

WEDNESDAY = "2026-12-16 12:00:00"
SATURDAY = "2026-12-19 12:00:00"
VIC = {"origin": "ECR", "destination": "VIC"}
LBG = {"origin": "ECR", "destination": "LBG"}
VIC_KEY = RealtimeTrainsUpdateCoordinator._query_key(VIC)
LBG_KEY = RealtimeTrainsUpdateCoordinator._query_key(LBG)


def _on_demand_coordinator(queries=None, **kwargs):
    api = MagicMock()
    api.request_count = 0
    api.journey_request_count = 0
    api.rate_limits = {}

    async def fetch(*args, **kw):
        api.request_count += 1
        return {"services": []}

    api.fetch_location_services = AsyncMock(side_effect=fetch)
    kwargs.setdefault("peak_interval", 600)
    kwargs.setdefault("off_peak_interval", 600)
    coordinator = _make_coordinator(api, queries or [VIC, LBG], **kwargs)
    coordinator.async_update_listeners = MagicMock()
    coordinator.async_set_updated_data = MagicMock()
    return api, coordinator


def _fetched(api):
    return [call.args[1] for call in api.fetch_location_services.call_args_list]


@pytest.mark.asyncio
async def test_on_demand_refresh_fetches_only_that_query():
    api, coordinator = _on_demand_coordinator()
    with freeze_time(WEDNESDAY) as clock:
        coordinator.data = await coordinator._async_update_data()
        lbg_before = coordinator.data[LBG_KEY]
        interval = coordinator.current_polling_interval
        api.fetch_location_services.reset_mock()

        clock.tick(timedelta(minutes=4))
        assert await coordinator.async_refresh_query(VIC_KEY) == {"refreshed": True}

    assert _fetched(api) == ["VIC"]
    assert coordinator.data[LBG_KEY] is lbg_before
    assert "12:04" in coordinator.data[VIC_KEY]["last_successful_update"]
    coordinator.async_update_listeners.assert_called_once()
    # The timer isn't restarted, so the other queries' next poll isn't delayed
    coordinator.async_set_updated_data.assert_not_called()
    assert coordinator.current_polling_interval == interval


@pytest.mark.asyncio
async def test_on_demand_refresh_refusals():
    api, coordinator = _on_demand_coordinator(quiet_windows=[(time(23, 30), time(4, 0))])
    with freeze_time(WEDNESDAY) as clock:
        assert (await coordinator.async_refresh_query("nope"))["reason"] == "unknown_query"
        assert (await coordinator.async_refresh_query(VIC_KEY))["refreshed"] is True
        clock.tick(timedelta(seconds=59))
        assert (await coordinator.async_refresh_query(VIC_KEY))["reason"] == "too_soon"
        assert (await coordinator.async_refresh_query(LBG_KEY))["refreshed"] is True

        clock.tick(timedelta(seconds=1))
        api.rate_limits_updated_at = datetime.now(timezone.utc)
        api.rate_limits = {"hour": {"limit": 100, "remaining": 5}, "day": {"limit": 1000, "remaining": 900}}
        assert (await coordinator.async_refresh_query(VIC_KEY))["reason"] == "rate_budget"
        # The hour's budget comes back when the clock hour rolls over
        clock.move_to("2026-12-16 13:00:01")
        assert (await coordinator.async_refresh_query(VIC_KEY))["refreshed"] is True
        # ...but not when the day's is what ran out
        api.rate_limits["day"]["remaining"] = 50
        clock.move_to("2026-12-16 14:00:01")
        assert (await coordinator.async_refresh_query(VIC_KEY))["reason"] == "rate_budget"

        clock.move_to("2026-12-16 23:45:00")
        assert (await coordinator.async_refresh_query(VIC_KEY))["reason"] == "quiet_hours"
    assert _fetched(api) == ["VIC", "LBG", "VIC"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RealtimeTrainsApiAuthError("x"), "auth_failed"),
        (RealtimeTrainsApiRateLimitError("x"), "rate_limited"),
        (RealtimeTrainsApiError("x"), "api_error"),
        (TimeoutError(), "api_error"),
    ],
)
async def test_on_demand_refresh_failure_keeps_last_data(error, reason):
    api, coordinator = _on_demand_coordinator()
    api.async_get_access_token = AsyncMock()
    with freeze_time(WEDNESDAY) as clock:
        coordinator.data = await coordinator._async_update_data()
        clock.tick(timedelta(minutes=5))
        api.fetch_location_services.side_effect = error
        assert await coordinator.async_refresh_query(VIC_KEY) == {"refreshed": False, "reason": reason}
    assert coordinator.data[VIC_KEY]["data_stale"] is True
    assert coordinator.data[LBG_KEY]["data_stale"] is False


@pytest.mark.asyncio
async def test_timer_poll_leaves_out_a_query_just_refreshed():
    api, coordinator = _on_demand_coordinator()
    with freeze_time(WEDNESDAY) as clock:
        coordinator.data = await coordinator._async_update_data()
        clock.tick(timedelta(minutes=8))
        await coordinator.async_refresh_query(VIC_KEY)
        vic = coordinator.data[VIC_KEY]
        api.fetch_location_services.reset_mock()

        clock.tick(timedelta(minutes=2))
        coordinator.data = await coordinator._async_update_data()
        assert _fetched(api) == ["LBG"]
        assert coordinator.data[VIC_KEY] is vic

        # No longer fresh at the next one
        api.fetch_location_services.reset_mock()
        clock.tick(timedelta(minutes=10))
        coordinator.data = await coordinator._async_update_data()
        assert _fetched(api) == ["VIC", "LBG"]


@pytest.mark.asyncio
async def test_on_demand_calls_do_not_inflate_the_measured_poll_cost():
    api, coordinator = _on_demand_coordinator()
    with freeze_time(WEDNESDAY) as clock:
        for _ in range(3):
            coordinator.data = await coordinator._async_update_data()
            for _ in range(4):
                clock.tick(timedelta(minutes=2))
                await coordinator.async_refresh_query(VIC_KEY)
            clock.tick(timedelta(minutes=5))
        await coordinator._async_update_data()
    assert coordinator.estimated_calls_per_poll == 2


@pytest.mark.asyncio
async def test_refresh_days():
    weekday = {**VIC, "refresh_days": "weekdays"}
    weekend = {**LBG, "refresh_days": "weekends"}
    api, coordinator = _on_demand_coordinator([weekday, weekend])
    with freeze_time(WEDNESDAY):
        coordinator.data = await coordinator._async_update_data()
    assert list(coordinator.data) == [VIC_KEY]
    assert coordinator._max_calls_per_poll() == 1

    with freeze_time(SATURDAY) as clock:
        # Wednesday's trains aren't kept on the board
        coordinator.data = await coordinator._async_update_data()
        assert list(coordinator.data) == [LBG_KEY]

        # An off-day query can still be refreshed on demand, and is kept a while
        assert (await coordinator.async_refresh_query(VIC_KEY))["refreshed"] is True
        clock.tick(timedelta(minutes=10))
        coordinator.data = await coordinator._async_update_data()
        assert set(coordinator.data) == {VIC_KEY, LBG_KEY}
        clock.tick(timedelta(minutes=20))
        coordinator.data = await coordinator._async_update_data()
        assert list(coordinator.data) == [LBG_KEY]
    assert _fetched(api) == ["VIC", "LBG", "VIC", "LBG", "LBG"]


@pytest.mark.asyncio
async def test_no_scheduled_queries_does_not_trigger_the_no_trains_backoff():
    api, coordinator = _on_demand_coordinator(
        [{**LBG, "refresh_days": "weekends"}], auto_adjust_scans=True
    )
    with freeze_time(WEDNESDAY):
        assert await coordinator._async_update_data() == {}
    api.fetch_location_services.assert_not_called()
    assert coordinator.current_polling_interval == 600


@pytest.mark.asyncio
@pytest.mark.parametrize("days", [("weekdays", "weekends"), ("weekends", "weekdays")])
async def test_same_route_with_different_days_shares_the_fresh_result(days):
    queries = [{**VIC, "refresh_days": day} for day in days]
    api, coordinator = _on_demand_coordinator(queries)
    with freeze_time(WEDNESDAY) as clock:
        coordinator.data = await coordinator._async_update_data()
        clock.tick(timedelta(minutes=10))
        coordinator.data = await coordinator._async_update_data()
        assert coordinator.is_off_day(VIC_KEY) is False
    assert _fetched(api) == ["VIC", "VIC"]
    assert "12:10" in coordinator.data[VIC_KEY]["last_successful_update"]


@pytest.mark.asyncio
async def test_failure_after_token_refresh_does_not_empty_the_board():
    api, coordinator = _on_demand_coordinator()
    api.async_get_access_token = AsyncMock()
    with freeze_time(WEDNESDAY) as clock:
        coordinator.data = await coordinator._async_update_data()
        clock.tick(timedelta(minutes=5))
        api.fetch_location_services.side_effect = [
            RealtimeTrainsApiAuthError("expired"),
            RealtimeTrainsApiRateLimitError("x"),
        ]
        response = await coordinator.async_refresh_query(VIC_KEY)
    assert response == {"refreshed": False, "reason": "rate_limited"}
    assert coordinator.data[VIC_KEY]["data_stale"] is True
