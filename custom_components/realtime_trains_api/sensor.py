"""Support for UK train data provided by api.rtt.io."""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from zoneinfo import ZoneInfo

import voluptuous as vol
from typing import Any, cast

from homeassistant.components.sensor import PLATFORM_SCHEMA, SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.helpers import entity_platform
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .const import (
    DOMAIN,
    CONF_API_TOKEN as RTT_CONF_API_TOKEN,
    CONF_REFRESH_TOKEN as RTT_CONF_REFRESH_TOKEN,
    CONF_AUTOADJUSTSCANS,
    CONF_END,
    CONF_JOURNEYDATA,
    CONF_PLATFORMS_OF_INTEREST,
    CONF_QUERIES,
    CONF_SENSORNAME,
    CONF_START,
    CONF_TIMEOFFSET,
    CRS_CODE_PATTERN,
    CONF_PEAK_INTERVAL,
    CONF_OFF_PEAK_INTERVAL,
    CONF_PEAK_WINDOWS,
    DEFAULT_PEAK_INTERVAL,
    DEFAULT_OFF_PEAK_INTERVAL,
    DEFAULT_PEAK_WINDOWS,
    CONF_LOOKBACK,
    CONF_MAXTRAINS,
    CONF_PINNED_DEPARTURE,
    CONF_REFRESH_DAYS,
    DEFAULT_REFRESH_DAYS,
    REFRESH_DAYS_OPTIONS,
    SERVICE_REFRESH,
    DEFAULT_LOOKBACK_MINUTES,
    HHMM_PATTERN,
    CONTRACT_VERSION,
    ATTR_CONTRACT_VERSION,
    ATTR_SERVICE_STATUS,
    ATTR_STATION_MESSAGES,
    ATTR_DISRUPTIONS,
    ATTR_KB_CONNECTION_STATUS,
    ATTR_KB_LAST_SUCCESSFUL_CHECK,
    ATTR_KB_SNAPSHOT_INCIDENT_COUNT,
    ATTR_KB_ACTIVE_INCIDENT_COUNT,
    ATTR_KB_STATION_MENTION_COUNT,
    ATTR_KB_SNAPSHOT_MENTION_COUNT,
    KB_STATUS_NOT_CONFIGURED,
    SERVICE_STATUS_NORMAL,
)
from .normalization import coerce_positive_int, coerce_time_offset, split_csv, parse_time_windows
from .sensor_helpers import (
    build_default_sensor_name,
    build_query_key,
)
from .rtt_api import RealtimeTrainsApiClient
from .coordinator import RealtimeTrainsUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOFFSET = timedelta(minutes=0)

ATTR_ATCOCODE = "atcocode"
ATTR_LOCALITY = "locality"
ATTR_REQUEST_TIME = "request_time"
ATTR_JOURNEY_START = "journey_start"
ATTR_JOURNEY_END = "journey_end"
ATTR_NEXT_TRAINS = "next_trains"
ATTR_PLATFORMS_OF_INTEREST = "platforms_of_interest"
ATTR_CURRENT_POLLING_INTERVAL = "current_polling_interval"
ATTR_NEXT_UPDATE_AT = "next_update_at"
ATTR_DATA_STALE = "data_stale"
ATTR_LAST_SUCCESSFUL_UPDATE = "last_successful_update"
ATTR_ERROR = "error"
ATTR_PINNED_TRAIN = "pinned_train"
ATTR_NOT_REFRESHED_TODAY = "not_refreshed_today"

TIMEZONE = ZoneInfo('Europe/London')

_QUERY_SCHEME = vol.Schema(
    {
        vol.Optional(CONF_SENSORNAME): cv.string,
        vol.Required(CONF_START): cv.string,
        vol.Optional(CONF_END): cv.string,
        vol.Optional(CONF_JOURNEYDATA, default=0): cv.positive_int,
        vol.Optional(CONF_TIMEOFFSET, default=DEFAULT_TIMEOFFSET):
            vol.All(cv.time_period, cv.positive_timedelta),
        vol.Optional(CONF_PLATFORMS_OF_INTEREST): [cv.string],
        vol.Optional(CONF_LOOKBACK, default=DEFAULT_LOOKBACK_MINUTES): cv.positive_int,
        vol.Optional(CONF_MAXTRAINS): cv.positive_int,
        vol.Optional(CONF_PINNED_DEPARTURE): cv.string,
        vol.Optional(CONF_REFRESH_DAYS, default=DEFAULT_REFRESH_DAYS): vol.In(REFRESH_DAYS_OPTIONS),
    }
)

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend(
    {
        vol.Optional(CONF_AUTOADJUSTSCANS, default=False): cv.boolean,
        vol.Optional(RTT_CONF_API_TOKEN): cv.string,
        vol.Optional(RTT_CONF_REFRESH_TOKEN): cv.string,
        vol.Required(CONF_QUERIES): [_QUERY_SCHEME],
    }
)


def _normalize_query(raw_query: Any) -> dict[str, Any]:
    if not isinstance(raw_query, dict):
        raise ValueError("Query configuration must be a mapping")

    if CONF_START not in raw_query:
        raise ValueError("Query must define origin station")

    sensor_name = raw_query.get(CONF_SENSORNAME)
    if isinstance(sensor_name, str):
        sensor_name = sensor_name.strip() or None
    elif sensor_name is not None:
        sensor_name = str(sensor_name).strip() or None

    origin = str(raw_query[CONF_START]).strip().upper()
    if not CRS_CODE_PATTERN.match(origin):
        raise ValueError(f"Invalid origin CRS code: {origin}")

    destination_raw = raw_query.get(CONF_END, "")
    destination = str(destination_raw).strip().upper() if destination_raw else None
    if destination and not CRS_CODE_PATTERN.match(destination):
        raise ValueError(f"Invalid destination CRS code: {destination}")

    journey_data = coerce_positive_int(raw_query.get(CONF_JOURNEYDATA, 0))
    time_offset = coerce_time_offset(raw_query.get(CONF_TIMEOFFSET, DEFAULT_TIMEOFFSET), DEFAULT_TIMEOFFSET)
    platforms = split_csv(raw_query.get(CONF_PLATFORMS_OF_INTEREST, []))
    lookback = coerce_positive_int(raw_query.get(CONF_LOOKBACK, DEFAULT_LOOKBACK_MINUTES))
    max_trains = coerce_positive_int(raw_query.get(CONF_MAXTRAINS, 0)) or None

    pinned_raw = raw_query.get(CONF_PINNED_DEPARTURE)
    pinned = str(pinned_raw).strip() if pinned_raw else None
    if pinned and not HHMM_PATTERN.match(pinned):
        raise ValueError(f"Invalid pinned departure time (expected HH:MM): {pinned}")

    return {
        CONF_SENSORNAME: sensor_name,
        CONF_START: origin,
        CONF_END: destination,
        CONF_JOURNEYDATA: journey_data,
        CONF_TIMEOFFSET: time_offset,
        CONF_PLATFORMS_OF_INTEREST: platforms,
        CONF_LOOKBACK: lookback,
        CONF_MAXTRAINS: max_trains,
        CONF_PINNED_DEPARTURE: pinned,
    }


def _register_refresh_service() -> None:
    """Register the action that refreshes a single query's sensor on demand."""
    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_REFRESH,
        {},
        "async_refresh_query",
        supports_response=SupportsResponse.OPTIONAL,
    )


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Get the realtime_train sensor."""
    interval = timedelta(seconds=DEFAULT_PEAK_INTERVAL)
    token = config.get(RTT_CONF_API_TOKEN)
    refresh_token = config.get(RTT_CONF_REFRESH_TOKEN)

    if not token and not refresh_token:
        _LOGGER.error("Realtime Trains API entry is missing credentials.")
        return

    queries = config[CONF_QUERIES]

    client = async_get_clientsession(hass)
    api_client = RealtimeTrainsApiClient(client, token, refresh_token)

    coordinator = RealtimeTrainsUpdateCoordinator(
        hass=hass,
        logger=_LOGGER,
        name="RTT YAML",
        update_interval=interval,
        api=api_client,
        queries=queries,
        peak_interval=DEFAULT_PEAK_INTERVAL,
        off_peak_interval=DEFAULT_OFF_PEAK_INTERVAL,
        peak_windows=parse_time_windows(DEFAULT_PEAK_WINDOWS),
        auto_adjust_scans=bool(config.get(CONF_AUTOADJUSTSCANS, False)),
    )

    await coordinator.async_refresh()

    sensors: list[SensorEntity] = []
    seen_names: set[str] = set()

    for idx, raw_query in enumerate(queries or []):
        try:
            query = _normalize_query(raw_query)
        except ValueError as err:
            _LOGGER.warning("Skipping RTT query configuration: %s", err)
            continue

        origin = query[CONF_START]
        destination = query[CONF_END]
        platforms = query[CONF_PLATFORMS_OF_INTEREST]
        time_offset = query[CONF_TIMEOFFSET]

        query_key = build_query_key(origin, destination, platforms, time_offset)

        sensor = RealtimeTrainLiveTrainTimeSensor(
            coordinator,
            query.get(CONF_SENSORNAME),
            query_key,
            origin,
            destination,
            time_offset,
            platforms,
            None,
            idx,
        )

        if sensor.name in seen_names:
            _LOGGER.warning("Duplicate sensor name '%s' - skipping duplicate entry", sensor.name)
            continue

        seen_names.add(sensor.name)
        sensors.append(sensor)

    sensors.append(RealtimeTrainRateLimitSensor(coordinator, None))

    _register_refresh_service()
    if sensors:
        async_add_entities(sensors)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensors from a config entry."""
    coordinator = hass.data[DOMAIN].get(entry.entry_id)
    if not coordinator:
        _LOGGER.error("Coordinator not found for entry %s", entry.entry_id)
        return

    queries = entry.options.get(CONF_QUERIES) or entry.data.get(CONF_QUERIES, [])

    if not queries:
        _LOGGER.warning("Realtime Trains API entry %s has no queries configured", entry.entry_id)
        return

    sensors: list[SensorEntity] = []
    seen_names: set[str] = set()
    seen_unique_ids: set[str] = set()

    for idx, raw_query in enumerate(queries):
        try:
            query = _normalize_query(raw_query)
        except ValueError as err:
            _LOGGER.warning("Skipping RTT query configuration: %s", err)
            continue

        origin = query[CONF_START]
        destination = query[CONF_END]
        platforms = query[CONF_PLATFORMS_OF_INTEREST]
        time_offset = query[CONF_TIMEOFFSET]

        query_key = build_query_key(origin, destination, platforms, time_offset)

        sensor = RealtimeTrainLiveTrainTimeSensor(
            coordinator,
            query.get(CONF_SENSORNAME),
            query_key,
            origin,
            destination,
            time_offset,
            platforms,
            entry.entry_id,
            idx,
        )

        if sensor.name in seen_names:
            _LOGGER.warning("Duplicate sensor name '%s' - skipping duplicate entry", sensor.name)
            continue

        if sensor.unique_id and sensor.unique_id in seen_unique_ids:
            _LOGGER.warning("Duplicate unique ID '%s' - skipping duplicate entry", sensor.unique_id)
            continue

        seen_names.add(sensor.name)
        if sensor.unique_id:
            seen_unique_ids.add(sensor.unique_id)
        sensors.append(sensor)

    sensors.append(RealtimeTrainRateLimitSensor(coordinator, entry.entry_id))

    _register_refresh_service()
    if sensors:
        async_add_entities(sensors)
    else:
        _LOGGER.warning(
            "Realtime Trains API entry %s produced no sensors after validation", entry.entry_id
        )


class RealtimeTrainLiveTrainTimeSensor(CoordinatorEntity, SensorEntity):
    """Sensor that reads the rtt API via coordinator.

    Attributes include:
    - kb_connection_status: Knowledgebase connection observability status:
        - "not_configured": KB credentials are not provided or incomplete.
        - "pending": KB credentials provided, initial attempt pending.
        - "connected": Successful KB authentication and incidents response parsed.
        - "authentication_failed": KB authentication rejected credentials.
        - "feed_error": KB static feed endpoint returned HTTP error.
        - "request_error": Network, timeout, or connection failure.
        - "invalid_response": Unparseable response or missing token.
    - kb_last_successful_check: ISO 8601 timestamp of last successful KB incidents check.
    - kb_snapshot_incident_count: Total parsed incidents in latest successful KB snapshot (None if unconfigured or failed).
    - kb_active_incident_count: Parsed KB incidents active at query time (None if unconfigured or failed).
    - kb_station_mention_count: Active KB incidents with bounded exact station name or CRS mention anywhere in title, summary, or routes (None if unconfigured or failed).
    - kb_snapshot_mention_count: Snapshot KB incidents with bounded exact station name or CRS mention anywhere in title, summary, or routes regardless of active status (None if unconfigured or failed).
    """

    _attr_icon = "mdi:train"
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _unrecorded_attributes = frozenset(
        {
            ATTR_NEXT_TRAINS,
            ATTR_PINNED_TRAIN,
            ATTR_NEXT_UPDATE_AT,
            ATTR_LAST_SUCCESSFUL_UPDATE,
            ATTR_STATION_MESSAGES,
            ATTR_DISRUPTIONS,
            ATTR_KB_LAST_SUCCESSFUL_CHECK,
        }
    )

    def __init__(
        self,
        coordinator: RealtimeTrainsUpdateCoordinator,
        sensor_name: str | None,
        query_key: str,
        journey_start: str,
        journey_end: str | None,
        timeoffset: timedelta,
        platforms_of_interest: list[str],
        entry_id: str | None = None,
        query_index: int = 0,
    ) -> None:
        """Construct a live train time sensor."""
        super().__init__(coordinator)

        default_sensor_name = build_default_sensor_name(
            journey_start,
            journey_end,
            timeoffset,
            platforms_of_interest,
        )

        self._query_key = query_key
        self._journey_start = journey_start
        self._journey_end = journey_end
        self._timeoffset = timeoffset
        self._platforms_of_interest = {
            platform.strip()
            for platform in platforms_of_interest
            if isinstance(platform, str) and platform.strip()
        }
        self._entry_id = entry_id

        self._attr_name = default_sensor_name if sensor_name is None else sensor_name
        
        if entry_id:
            platforms_str = "_".join(sorted(self._platforms_of_interest)) if self._platforms_of_interest else "all"
            dest_str = journey_end if journey_end else "all"
            offset_str = f"{int(timeoffset.total_seconds())}" if timeoffset.total_seconds() > 0 else "0"
            self._attr_unique_id = f"{entry_id}_{journey_start}_{dest_str}_{platforms_str}_{offset_str}_{query_index}"
        else:
            self._attr_unique_id = None

    async def async_refresh_query(self) -> dict[str, Any]:
        """Refresh only this sensor's query (the `refresh` action)."""
        return await self.coordinator.async_refresh_query(self._query_key)

    @property
    def available(self) -> bool:
        """Report unavailable while this query has never fetched successfully.

        Queries refresh independently, so another query's success can leave
        this one with no data at all; that must not read as an empty board.
        On a day the timer skips this query it stays available with an unknown
        state: Home Assistant doesn't run actions on unavailable entities, so
        the `refresh` action could never reach it otherwise.
        """
        if not getattr(super(), "available", True):
            return False
        if self._query_key in (getattr(self.coordinator, "data", None) or {}):
            return True
        return self.coordinator.is_off_day(self._query_key)

    @property
    def native_value(self):
        """Return the state of the sensor."""
        coord_data = getattr(self.coordinator, "data", None)
        if not coord_data or self._query_key not in coord_data:
            return None
        return coord_data[self._query_key].get("state")

    @property
    def extra_state_attributes(self):
        """Return other details about the sensor state."""
        attrs = {
            ATTR_CONTRACT_VERSION: CONTRACT_VERSION,
        }
        
        coord_data = getattr(self.coordinator, "data", None)
        if coord_data and self._query_key in coord_data:
            data = coord_data[self._query_key]
            attrs[ATTR_JOURNEY_START] = data.get("journey_start")
            if data.get("journey_end"):
                attrs[ATTR_JOURNEY_END] = data.get("journey_end")
                
            attrs[ATTR_NEXT_TRAINS] = data.get("next_trains", [])
                
            if data.get("platforms_of_interest"):
                attrs[ATTR_PLATFORMS_OF_INTEREST] = list(data["platforms_of_interest"])

            attrs[ATTR_ERROR] = data.get("error")
            if data.get("pinned_train") is not None:
                attrs[ATTR_PINNED_TRAIN] = data["pinned_train"]

            attrs[ATTR_SERVICE_STATUS] = data.get(ATTR_SERVICE_STATUS, SERVICE_STATUS_NORMAL)
            attrs[ATTR_STATION_MESSAGES] = data.get(ATTR_STATION_MESSAGES, [])
            attrs[ATTR_DISRUPTIONS] = data.get(ATTR_DISRUPTIONS, [])
            attrs[ATTR_KB_CONNECTION_STATUS] = data.get(
                ATTR_KB_CONNECTION_STATUS, KB_STATUS_NOT_CONFIGURED
            )
            attrs[ATTR_KB_LAST_SUCCESSFUL_CHECK] = data.get(ATTR_KB_LAST_SUCCESSFUL_CHECK)
            attrs[ATTR_KB_SNAPSHOT_INCIDENT_COUNT] = data.get(ATTR_KB_SNAPSHOT_INCIDENT_COUNT)
            attrs[ATTR_KB_ACTIVE_INCIDENT_COUNT] = data.get(ATTR_KB_ACTIVE_INCIDENT_COUNT)
            attrs[ATTR_KB_STATION_MENTION_COUNT] = data.get(ATTR_KB_STATION_MENTION_COUNT)
            attrs[ATTR_KB_SNAPSHOT_MENTION_COUNT] = data.get(ATTR_KB_SNAPSHOT_MENTION_COUNT)
        else:
            attrs[ATTR_JOURNEY_START] = self._journey_start
            if self._journey_end:
                attrs[ATTR_JOURNEY_END] = self._journey_end
            attrs[ATTR_NEXT_TRAINS] = []
            attrs[ATTR_NOT_REFRESHED_TODAY] = True
            disruption_mgr = getattr(self.coordinator, "disruption_manager", None)
            if disruption_mgr:
                attrs[ATTR_KB_CONNECTION_STATUS] = getattr(
                    disruption_mgr, "kb_connection_status", KB_STATUS_NOT_CONFIGURED
                )
                last_check = getattr(disruption_mgr, "kb_last_successful_check", None)
                attrs[ATTR_KB_LAST_SUCCESSFUL_CHECK] = (
                    last_check.isoformat() if isinstance(last_check, datetime) else None
                )
            else:
                attrs[ATTR_KB_CONNECTION_STATUS] = KB_STATUS_NOT_CONFIGURED
                attrs[ATTR_KB_LAST_SUCCESSFUL_CHECK] = None
            attrs[ATTR_KB_SNAPSHOT_INCIDENT_COUNT] = None
            attrs[ATTR_KB_ACTIVE_INCIDENT_COUNT] = None
            attrs[ATTR_KB_STATION_MENTION_COUNT] = None
            attrs[ATTR_KB_SNAPSHOT_MENTION_COUNT] = None
                
        attrs[ATTR_CURRENT_POLLING_INTERVAL] = self.coordinator.current_polling_interval
        if getattr(self.coordinator, "last_update_time", None):
            next_update = self.coordinator.last_update_time + self.coordinator.update_interval
            attrs[ATTR_NEXT_UPDATE_AT] = next_update.isoformat()

        attrs[ATTR_DATA_STALE] = bool(getattr(self.coordinator, "data_stale", False))
        if getattr(self.coordinator, "last_successful_update", None):
            attrs[ATTR_LAST_SUCCESSFUL_UPDATE] = self.coordinator.last_successful_update.isoformat()

        # Queries refresh independently, so prefer this query's own freshness
        query_data = (coord_data or {}).get(self._query_key) or {}
        if "data_stale" in query_data:
            attrs[ATTR_DATA_STALE] = bool(query_data["data_stale"])
        if query_data.get("last_successful_update"):
            attrs[ATTR_LAST_SUCCESSFUL_UPDATE] = query_data["last_successful_update"]

        return attrs


class RealtimeTrainRateLimitSensor(CoordinatorEntity, SensorEntity):
    """Sensor tracking API rate limits via coordinator."""

    _attr_icon = "mdi:speedometer"
    _attr_native_unit_of_measurement = "requests"

    def __init__(
        self,
        coordinator: RealtimeTrainsUpdateCoordinator,
        entry_id: str | None = None,
    ) -> None:
        """Initialize the rate limit sensor."""
        super().__init__(coordinator)
        self._entry_id = entry_id
        
        base_name = "Realtime Trains Rate Limit"
        self._attr_name = base_name
        
        if entry_id:
            self._attr_unique_id = f"{entry_id}_rate_limit"
        else:
            self._attr_unique_id = None

    async def async_refresh_query(self) -> dict[str, Any]:
        """Answer the `refresh` action: this sensor has no departures to fetch."""
        return {"refreshed": False, "reason": "not_a_departure_sensor"}

    @property
    def native_value(self):
        """Return the lowest remaining rate limit."""
        lowest = None
        for limits in self.coordinator.api.rate_limits.values():
            if limits["remaining"] is not None:
                if lowest is None or limits["remaining"] < lowest:
                    lowest = limits["remaining"]
        return lowest

    @property
    def extra_state_attributes(self):
        """Return rate limit attributes."""
        attrs = {}
        for dim, limits in self.coordinator.api.rate_limits.items():
            if limits["limit"] is not None:
                attrs[f"{dim}_limit"] = limits["limit"]
            if limits["remaining"] is not None:
                attrs[f"{dim}_remaining"] = limits["remaining"]
                
        # Also include polling interval in rate limit sensor for convenience
        attrs[ATTR_CURRENT_POLLING_INTERVAL] = self.coordinator.current_polling_interval
        if getattr(self.coordinator, "last_update_time", None):
            next_update = self.coordinator.last_update_time + self.coordinator.update_interval
            attrs[ATTR_NEXT_UPDATE_AT] = next_update.isoformat()
            
        return attrs
