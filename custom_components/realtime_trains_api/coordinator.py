import asyncio
from collections import deque
from datetime import datetime, timedelta, timezone
import logging
import math
import re
from typing import Any, cast
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_START,
    CONF_END,
    CONF_JOURNEYDATA,
    CONF_MAXTRAINS,
    CONF_TIMEOFFSET,
    CONF_PLATFORMS_OF_INTEREST,
    CONF_LOOKBACK,
    CONF_PINNED_DEPARTURE,
    CONF_REFRESH_DAYS,
    CONF_SENSORNAME,
    DEFAULT_LOOKBACK_MINUTES,
    DEFAULT_MAX_TRAINS,
    NO_TRAINS_BACKOFF_SECONDS,
    KB_STATUS_NOT_CONFIGURED,
    REFRESH_DAYS_WEEKDAYS,
    REFRESH_DAYS_WEEKENDS,
)
from .sensor_helpers import (
    build_query_key,
    retry_with_auth_refresh,
    parse_rtt_datetime,
    find_last_report,
    subsequent_stop_start_index,
    calculate_service_status,
    build_calling_points,
    _primary_short_code,
)
from .normalization import coerce_refresh_days, coerce_time_offset, split_csv
from .rtt_api import (
    RealtimeTrainsApiAuthError,
    RealtimeTrainsApiClient,
    RealtimeTrainsApiError,
    RealtimeTrainsApiRateLimitError,
    RealtimeTrainsApiNotFoundError,
)
from .disruption import DisruptionManager, compute_service_status

_LOGGER = logging.getLogger(__name__)
TIMEZONE = ZoneInfo('Europe/London')

# How many journey-detail requests may be in flight at once. Kept low so a
# board with journey data for several trains stays well inside the RTT
# per-minute rate budget.
JOURNEY_DATA_CONCURRENCY = 2

# Journey details are cached per service. A calling pattern doesn't change
# during the day, so each train is looked up once when it first appears; only
# the next departure is looked up again (at most this often, and only when it
# leaves soon) to keep its live position and arrival forecast current.
JOURNEY_DATA_REFRESH_SECONDS = 600
JOURNEY_DATA_REFRESH_WINDOW_MINUTES = 30
# Cached entries for trains that are long gone are dropped after this long.
JOURNEY_DATA_CACHE_MAX_AGE = timedelta(hours=4)

# Share of each hourly/daily rate-limit budget held back for restarts and
# manual refreshes when pacing polls.
RATE_LIMIT_RESERVE_FRACTION = 0.05
# Journey-detail calls are budgeted as a rate measured over recent polls
JOURNEY_CALL_RATE_WINDOW = timedelta(hours=2)
JOURNEY_CALL_RATE_MIN_SPAN = timedelta(minutes=15)

# A single query can't be refreshed on demand more often than this.
ON_DEMAND_MIN_GAP_SECONDS = 60
# A timer poll leaves out queries refreshed on demand this recently (or within
# half the polling interval, if that is shorter).
ON_DEMAND_FRESH_SECONDS = 120
# On a day the timer doesn't cover, data fetched on demand is kept this long;
# after that the sensor is emptied rather than listing departed trains.
OFF_DAY_DATA_MAX_AGE = timedelta(minutes=30)

def _delta_seconds(hhmm_datetime_a: datetime, hhmm_datetime_b: datetime) -> float:
    a_trunc = hhmm_datetime_a.replace(second=0, microsecond=0)
    b_trunc = hhmm_datetime_b.replace(second=0, microsecond=0)
    return (a_trunc - b_trunc).total_seconds()

class RealtimeTrainsUpdateCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Class to manage fetching Realtime Trains data."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta,
        api: RealtimeTrainsApiClient,
        queries: list[dict[str, Any]],
        peak_interval: int = 60,
        off_peak_interval: int = 300,
        peak_windows: list = None,
        auto_adjust_scans: bool = False,
        disruption_manager: DisruptionManager | None = None,
        quiet_windows: list | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(
            hass=hass,
            logger=logger,
            name=name,
            update_interval=update_interval,
        )
        self.api = api
        self.queries = queries
        self.peak_interval = peak_interval
        self.off_peak_interval = off_peak_interval
        self.peak_windows = peak_windows or []
        self.quiet_windows = quiet_windows or []
        self.auto_adjust_scans = auto_adjust_scans
        self.disruption_manager = disruption_manager or DisruptionManager()
        self.current_polling_interval = None
        self.last_update_time = None
        self.last_successful_update: datetime | None = None
        self.data_stale = False
        self._station_name_cache: dict[str, str] = {}
        self._journey_cache: dict[tuple[str, str], tuple[datetime, dict[str, Any]]] = {}

        self._calls_per_poll: float | None = None
        self._request_count_at_last_poll: int | None = None
        self._journey_count_at_last_poll: int | None = None
        self._last_poll_started: datetime | None = None
        # (poll start, journey-detail calls that poll made) for recent polls
        self._journey_call_log: deque[tuple[datetime, int]] = deque()
        self.budget_limited = False

        # Timer polls and on-demand refreshes take turns, so their API calls
        # can be told apart and neither overwrites the other's results
        self._fetch_lock = asyncio.Lock()
        self._fetched_at: dict[str, datetime] = {}
        self._on_demand_at: dict[str, datetime] = {}

    async def _async_refresh_token(self) -> bool:
        """Refresh the access token."""
        try:
            await self.api.async_get_access_token()
            return True
        except RealtimeTrainsApiAuthError as err:
            _LOGGER.error("Failed to refresh RTT access token: %s", err)
            return False

    def _cached_journey_data(
        self, cache_key: tuple[str, str], now: datetime, may_refresh: bool
    ) -> tuple[dict[str, Any] | None, bool]:
        """Return (cached service details, whether they are due a refresh)."""
        cached = self._journey_cache.get(cache_key)
        if cached is None:
            return None, True
        fetched_at, data = cached
        due = (
            may_refresh
            and (now - fetched_at).total_seconds() >= JOURNEY_DATA_REFRESH_SECONDS
        )
        return data, due

    def _prune_journey_cache(self, now: datetime) -> None:
        """Forget service details fetched too long ago to still be on a board."""
        expired = [
            key
            for key, (fetched_at, _) in self._journey_cache.items()
            if now - fetched_at > JOURNEY_DATA_CACHE_MAX_AGE
        ]
        for key in expired:
            del self._journey_cache[key]

    async def _add_journey_data(
        self,
        train,
        scheduled_departure,
        estimated_departure,
        journey_start,
        journey_end,
        now: datetime | None = None,
        may_refresh: bool = True,
    ):
        """Populate journey data using (cached) service details."""
        if now is None:
            now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)
        cache_key = (train['service_uid'], scheduled_departure.date().isoformat())
        data, due = self._cached_journey_data(cache_key, now, may_refresh)

        refresh_failed = False
        if due:
            try:
                fetched = await retry_with_auth_refresh(
                    lambda: self.api.fetch_service_details(
                        train['service_uid'],
                        scheduled_departure,
                    ),
                    self._async_refresh_token,
                    lambda err: _LOGGER.debug("Could not populate arrival times after retry: %s", err),
                )
            except RealtimeTrainsApiAuthError:
                if data is None:
                    return "Credentials invalid"
                refresh_failed = True
            except RealtimeTrainsApiRateLimitError as err:
                _LOGGER.debug("Rate limit hit or preemptively skipped for journey data: %s", err)
                if data is None:
                    return "Rate Limited"
                refresh_failed = True
            except RealtimeTrainsApiNotFoundError:
                _LOGGER.debug("Could not find %s in stops for service %s.", journey_end, train['service_uid'])
                if data is None:
                    return None
                refresh_failed = True
            except RealtimeTrainsApiError as err:
                _LOGGER.debug("Could not populate arrival times: %s", err)
                if data is None:
                    return None
                refresh_failed = True
            else:
                if fetched is not None:
                    self._journey_cache[cache_key] = (now, fetched)
                    data = fetched

        if data is None:
            return None

        # Arrival and position come from cached service details, so say how
        # old they are, and flag them when a refresh that was due failed.
        fetched_at = self._journey_cache[cache_key][0]
        train["journey_data_updated_at"] = fetched_at.isoformat()
        train["journey_data_stale"] = refresh_failed

        service = data.get("service", {})
        locations = service.get("locations", [])

        reasons = service.get("reasons", [])
        disruption_reason = reasons[0].get("shortText") if reasons else None
        if disruption_reason:
            train["disruption_reason"] = str(disruption_reason)

        last_report_idx, last_report_type, last_report_station, last_report_time = find_last_report(
            locations,
            TIMEZONE,
        )
        just_departed_idx = subsequent_stop_start_index(last_report_idx, last_report_type)

        calling_points = build_calling_points(
            locations,
            just_departed_idx,
            last_report_station,
            last_report_type,
            last_report_time,
            TIMEZONE,
        )
        train["calling_points"] = calling_points

        found_dest = False
        found_start = False
        stopCount = -1

        for i, stop in enumerate(locations):
            stop_location = stop.get("location", {})
            crs = _primary_short_code(stop_location)
            temporal = stop.get("temporalData", {})
            display_as = temporal.get("displayAs") or ""

            if crs == journey_start:
                found_start = True

            if crs == journey_end and found_start:
                if display_as != 'ORIGIN':
                    arr_data = temporal.get("arrival", {})
                    sch_arr_str = arr_data.get("scheduleAdvertised") or arr_data.get("scheduleInternal")
                    est_arr_str = arr_data.get("realtimeActual") or arr_data.get("realtimeForecast") or arr_data.get("realtimeEstimate")

                    if sch_arr_str:
                        sch_arr_dt = parse_rtt_datetime(sch_arr_str, TIMEZONE)
                        est_arr_dt = parse_rtt_datetime(est_arr_str, TIMEZONE) if est_arr_str else sch_arr_dt

                        display_as_clean = str(display_as).lower()
                        status_clean = str(temporal.get("status") or arr_data.get("status") or "").lower()
                        is_arr_cancelled = bool(
                            "cancel" in display_as_clean
                            or "cancel" in status_clean
                            or arr_data.get("isCancelled")
                            or temporal.get("isCancelled")
                        )

                        if is_arr_cancelled:
                            dest_status = "cancelled"
                            dest_delay_mins = None
                        else:
                            dest_delay_mins = int(round((est_arr_dt - sch_arr_dt).total_seconds() / 60.0))
                            if abs(dest_delay_mins) <= 1:
                                dest_status = "on_time"
                            elif dest_delay_mins < 0:
                                dest_status = "early"
                            else:
                                dest_status = "delayed"

                        duration_mins = int(_delta_seconds(est_arr_dt, estimated_departure) // 60)

                        train.update({
                            "destination_arrival_scheduled": sch_arr_dt.isoformat(),
                            "destination_arrival_estimated": est_arr_dt.isoformat() if (est_arr_str and not is_arr_cancelled) else None,
                            "destination_arrival_time": est_arr_dt.strftime("%H:%M") if not is_arr_cancelled else None,
                            "destination_status": dest_status,
                            "destination_delay_minutes": dest_delay_mins,
                            "journey_duration_minutes": duration_mins,
                            "stops_count": stopCount,
                        })
                        found_dest = True

            stopCount += 1

        if journey_end and not found_dest:
            _LOGGER.debug("Could not find %s in stops for service %s.", journey_end, train['service_uid'])

        if not journey_end:
            train["stops_count"] = stopCount

        if last_report_station is not None:
            train["last_report_station"] = str(last_report_station)
            train["last_report_type"] = str(last_report_type) if last_report_type else None
            train["last_report_time"] = last_report_time.isoformat() if last_report_time else None
            train["last_report_time_label"] = last_report_time.strftime("%H:%M") if last_report_time else None
        return None

    def _is_peak(self, now: datetime) -> bool:
        """Return True when now falls inside a peak window (or none are set)."""
        if not self.peak_windows:
            return True
        current_time = now.time()
        return any(start <= current_time <= end for start, end in self.peak_windows)

    def _quiet_window_end(self, now: datetime) -> datetime | None:
        """Return when the current quiet window ends, or None outside quiet hours."""
        current = now.time().replace(tzinfo=None)
        for start, end in self.quiet_windows:
            if start < end:
                inside = start <= current < end
            else:  # wraps past midnight
                inside = current >= start or current < end
            if inside:
                end_dt = now.replace(
                    hour=end.hour, minute=end.minute, second=0, microsecond=0
                )
                if end_dt <= now:
                    end_dt += timedelta(days=1)
                return end_dt
        return None

    @property
    def estimated_calls_per_poll(self) -> float | None:
        """Measured average API calls per poll, once known."""
        return round(self._calls_per_poll, 1) if self._calls_per_poll is not None else None

    def _estimate_calls_per_poll(self, now: datetime | None = None) -> float:
        """Update and return the average number of API calls a poll makes.

        With `now`, also logs how many of the previous poll's calls were
        journey-detail lookups, for `_journey_call_rate`.
        """
        count = getattr(self.api, "request_count", None)
        journey = getattr(self.api, "journey_request_count", None)
        if not isinstance(journey, int) or isinstance(journey, bool):
            journey = None
        if isinstance(count, int) and not isinstance(count, bool):
            if self._request_count_at_last_poll is not None:
                made = count - self._request_count_at_last_poll
                if now is not None and self._last_poll_started is not None and made >= 0:
                    if journey is not None and self._journey_count_at_last_poll is not None:
                        # Counted at the API, so auth retries of a location
                        # lookup aren't mistaken for journey lookups
                        journey_made = max(0, journey - self._journey_count_at_last_poll)
                    else:
                        journey_made = max(0, made - len(self._scheduled_queries(now)))
                    self._journey_call_log.append((self._last_poll_started, journey_made))
                if made > 0:
                    # Rise straight to a bigger poll, decay slowly from one,
                    # so a burst of new trains isn't averaged away
                    self._calls_per_poll = (
                        float(made)
                        if self._calls_per_poll is None or made > self._calls_per_poll
                        else (self._calls_per_poll + made) / 2
                    )
            self._request_count_at_last_poll = count
            self._journey_count_at_last_poll = journey

        if now is not None:
            self._last_poll_started = now
            while self._journey_call_log and now - self._journey_call_log[0][0] > JOURNEY_CALL_RATE_WINDOW:
                self._journey_call_log.popleft()

        if self._calls_per_poll is not None:
            return self._calls_per_poll
        # Nothing measured yet: assume the worst case of every lookup
        return float(self._max_calls_per_poll())

    def _journey_call_rate(self, now: datetime) -> float | None:
        """Journey-detail calls per second over recent polls, once measurable.

        Journey details are cached, so they are fetched when a new train
        joins the list or the next departure is due a refresh. That depends
        on time passing, not on how often we poll, so it is budgeted as a
        rate rather than as a cost of every poll.
        """
        if not self._journey_call_log:
            return None
        span = (now - self._journey_call_log[0][0]).total_seconds()
        if span < JOURNEY_CALL_RATE_MIN_SPAN.total_seconds():
            return None
        return sum(calls for _, calls in self._journey_call_log) / span

    def _max_calls_per_poll(self) -> int:
        """Most calls one poll can make: every location lookup plus every
        enrichment missing the journey cache at once."""
        return sum(self._max_query_calls(query) for query in self._scheduled_queries()) or 1

    @staticmethod
    def _max_query_calls(query: dict[str, Any]) -> int:
        """Most calls one query can make: its lookup plus every enrichment."""
        return 1 + (query.get(CONF_JOURNEYDATA, 0) or 0)

    @staticmethod
    def _is_scheduled(query: dict[str, Any], now: datetime) -> bool:
        """Return True when the polling timer covers this query today."""
        days = coerce_refresh_days(query.get(CONF_REFRESH_DAYS))
        weekend = now.weekday() >= 5
        if days == REFRESH_DAYS_WEEKDAYS:
            return not weekend
        if days == REFRESH_DAYS_WEEKENDS:
            return weekend
        return True

    def is_off_day(self, query_key: str) -> bool:
        """Return True when the timer covers no query with this key today."""
        now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)
        matching = [query for query in self.queries if self._query_key(query) == query_key]
        return bool(matching) and not any(self._is_scheduled(query, now) for query in matching)

    def _scheduled_queries(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Return the queries the polling timer covers today."""
        if now is None:
            now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)
        return [query for query in self.queries if self._is_scheduled(query, now)]

    def _planned_polls(self, now: datetime, until: datetime) -> float:
        """Polls the configured schedule would make before `until` (none in quiet hours)."""
        return self._planned_schedule(now, until)[0]

    def _planned_schedule(self, now: datetime, until: datetime) -> tuple[float, float]:
        """Return (planned polls, seconds of active polling) before `until`."""
        polls = 0.0
        active_seconds = 0.0
        step = timedelta(minutes=1)
        moment = now
        while moment < until:
            if self._quiet_window_end(moment) is not None:
                moment += step
                continue
            interval = self.peak_interval if self._is_peak(moment) else self.off_peak_interval
            polls += 60 / max(interval, 1)
            active_seconds += 60
            moment += step
        return polls, active_seconds

    @staticmethod
    def _budget_windows(now_utc: datetime) -> dict[str, tuple[datetime, timedelta]]:
        """Return the (start, length) of the current hour and day windows."""
        return {
            "hour": (now_utc.replace(minute=0, second=0, microsecond=0), timedelta(hours=1)),
            "day": (now_utc.replace(hour=0, minute=0, second=0, microsecond=0), timedelta(days=1)),
        }

    def _window_budget(self, name: str, window_start: datetime) -> tuple[int, int] | None:
        """Return (limit, remaining) calls for a window, or None if unknown."""
        rate_limits = getattr(self.api, "rate_limits", None)
        updated_at = getattr(self.api, "rate_limits_updated_at", None)
        if not isinstance(rate_limits, dict) or not isinstance(updated_at, datetime):
            return None
        counts = rate_limits.get(name) or {}
        limit = counts.get("limit")
        remaining = counts.get("remaining")
        if not isinstance(limit, int) or not isinstance(remaining, int) or limit <= 0:
            return None
        if updated_at < window_start:
            remaining = limit  # the window has reset since we last heard
        return limit, remaining

    def _budget_interval(self, now: datetime, target_interval: int) -> int:
        """Return a polling interval that keeps the hourly and daily budgets.

        Reads the X-RateLimit-* values from the last response. If the
        configured schedule would spend more than what's left before a
        window resets, every interval is stretched by the same factor so
        peak polling stays proportionally faster than off-peak. The hour
        window resets on the clock hour and the day window at 00:00 UTC
        (as observed from the API's counters).
        """
        calls_per_poll = self._estimate_calls_per_poll(now)
        journey_rate = self._journey_call_rate(now)
        rate_limits = getattr(self.api, "rate_limits", None)
        updated_at = getattr(self.api, "rate_limits_updated_at", None)
        if not isinstance(rate_limits, dict) or not isinstance(updated_at, datetime):
            self.budget_limited = False
            return target_interval

        now_utc = now.astimezone(timezone.utc)
        interval = float(target_interval)
        # Hold back enough for one worst-case poll on top of the average, so
        # a poll where every enriched train misses the cache still fits
        worst_case = max(self._max_calls_per_poll(), math.ceil(calls_per_poll))

        for name, (window_start, length) in self._budget_windows(now_utc).items():
            budget = self._window_budget(name, window_start)
            if budget is None:
                continue
            limit, remaining = budget
            reset_at = window_start + length
            seconds_left = (reset_at - now_utc).total_seconds()
            reserve = max(math.ceil(limit * RATE_LIMIT_RESERVE_FRACTION), worst_case)
            usable = remaining - reserve

            if usable < calls_per_poll:
                interval = max(interval, seconds_left + 1)
                continue

            planned, active_seconds = self._planned_schedule(
                now, reset_at.astimezone(now.tzinfo or TIMEZONE)
            )
            # Price every poll at the average it has been costing
            stretch = planned * calls_per_poll / usable
            if journey_rate is not None:
                # Or: location lookups scale with polls, journey lookups with
                # time. Both are upper bounds, so the cheaper one is enough.
                # Relying on this one alone would let a short burst of lookups
                # (such as refilling the cache after a restart), projected over
                # the rest of the day, leave next to nothing for polls and
                # stretch the interval to hours.
                per_poll = float(len(self._scheduled_queries(now)) or 1)
                for_polls = usable - journey_rate * active_seconds
                if for_polls >= per_poll:
                    stretch = min(stretch, planned * per_poll / for_polls)
            if stretch > 1:
                interval = max(interval, min(target_interval * stretch, seconds_left + 1))

        self.budget_limited = interval > target_interval
        if self.budget_limited:
            _LOGGER.debug(
                "Pacing polls to the RTT rate limit: %s s instead of %s s (~%.1f calls per poll)",
                int(interval),
                target_interval,
                calls_per_poll,
            )
        return max(target_interval, int(math.ceil(interval)))

    def _set_polling_interval(self, seconds: int) -> None:
        if self.current_polling_interval != seconds:
            self.current_polling_interval = seconds
            self.update_interval = timedelta(seconds=seconds)
            _LOGGER.debug("Adjusted polling interval to %s seconds", seconds)

    @staticmethod
    def _parse_departure_times(
        departure: dict[str, Any], now: datetime
    ) -> tuple[datetime, datetime] | None:
        """Extract (scheduled, estimated) timestamps from a service, or None."""
        temporal_data = departure.get("temporalData", {}).get("departure", {})
        scheduled_str = temporal_data.get("scheduleAdvertised") or temporal_data.get("scheduleInternal")
        estimated_str = temporal_data.get("realtimeActual") or temporal_data.get("realtimeForecast") or temporal_data.get("realtimeEstimate")

        if not scheduled_str:
            return None

        try:
            scheduledTs = parse_rtt_datetime(scheduled_str, TIMEZONE)
        except ValueError:
            return None

        estimatedTs = scheduledTs
        if estimated_str:
            try:
                estimatedTs = parse_rtt_datetime(estimated_str, TIMEZONE)
            except ValueError:
                estimatedTs = scheduledTs

        return scheduledTs, estimatedTs

    @staticmethod
    def _build_train(
        departure: dict[str, Any],
        scheduledTs: datetime,
        estimatedTs: datetime,
        now: datetime,
        platform: Any,
    ) -> dict[str, Any]:
        """Assemble the next_trains entry for a single service."""
        schedule_metadata = departure.get("scheduleMetadata") or {}
        loc_metadata = departure.get("locationMetadata") or {}
        temporal_container = departure.get("temporalData") or {}
        temporal_data = temporal_container.get("departure") or {}

        origins = departure.get("origin") or []
        origin_name = str(origins[0].get("location", {}).get("description") or "") if origins else ""

        destinations = departure.get("destination") or []
        destination_name = str(destinations[0].get("location", {}).get("description") or "") if destinations else ""

        display_as = str(temporal_data.get("displayAs") or temporal_container.get("displayAs") or "").lower()
        status_str = str(temporal_data.get("status") or temporal_container.get("status") or "").lower()
        is_cancelled = bool(
            temporal_data.get("isCancelled")
            or temporal_container.get("isCancelled")
            or schedule_metadata.get("isCancelled")
            or "cancel" in display_as
            or "cancel" in status_str
        )

        service_uid = str(schedule_metadata.get("identity") or "")
        headcode = str(schedule_metadata.get("trainReportingIdentity") or "")
        mode_type = str(schedule_metadata.get("modeType") or "")
        operator_name = str(schedule_metadata.get("operator", {}).get("name") or "")

        platform_str = str(platform).strip() if platform is not None and str(platform).strip() else None

        stock_raw = loc_metadata.get("stockBranding")
        stock_str = str(stock_raw).strip() if stock_raw is not None and str(stock_raw).strip() else None

        length_raw = loc_metadata.get("numberOfVehicles")
        try:
            length = int(length_raw) if length_raw is not None else None
        except (TypeError, ValueError):
            length = None

        lateness_raw = temporal_data.get("realtimeAdvertisedLateness")
        try:
            lateness = int(lateness_raw) if lateness_raw is not None else None
        except (TypeError, ValueError):
            lateness = None

        scheduled_iso = scheduledTs.isoformat()
        estimated_iso = estimatedTs.isoformat() if (estimatedTs is not None and not is_cancelled) else None
        scheduled_time = scheduledTs.strftime("%H:%M")
        estimated_time = estimatedTs.strftime("%H:%M") if (estimatedTs is not None and not is_cancelled) else None

        delay_mins, status, status_class, status_label, offset_label = calculate_service_status(
            scheduledTs, estimatedTs, is_cancelled
        )

        effective_departure = estimatedTs if estimatedTs is not None else scheduledTs

        # The location line-up already carries delay/cancellation reasons, so
        # every train gets one for free; journey enrichment may refine it.
        reasons = departure.get("reasons") or []
        first_reason = reasons[0] if reasons and isinstance(reasons[0], dict) else {}
        disruption_reason = first_reason.get("shortText")

        return {
            "origin_name": origin_name,
            "destination_name": destination_name,
            "service_uid": service_uid,
            "headcode": headcode,
            "type": mode_type,
            "operator_name": operator_name,
            "scheduled": scheduled_iso,
            "estimated": estimated_iso,
            "scheduled_time": scheduled_time,
            "estimated_time": estimated_time,
            "minutes": _delta_seconds(effective_departure, now) // 60,
            "delay_minutes": delay_mins,
            "status": status,
            "status_class": status_class,
            "status_label": status_label,
            "offset_label": offset_label,
            "lateness": lateness,
            "is_cancelled": is_cancelled,
            "platform": platform_str,
            "length": length,
            "stock": stock_str,
            "calling_points": [],
            "destination_arrival_scheduled": None,
            "destination_arrival_estimated": None,
            "destination_arrival_time": None,
            "destination_status": None,
            "destination_delay_minutes": None,
            "journey_duration_minutes": None,
            "stops_count": None,
            "disruption_reason": str(disruption_reason) if disruption_reason else None,
            "last_report_station": None,
            "last_report_type": None,
            "last_report_time": None,
            "last_report_time_label": None,
        }

    @staticmethod
    def _query_key(query: dict[str, Any]) -> str:
        """Return the coordinator data key the sensors use for a query."""
        platforms = query.get(CONF_PLATFORMS_OF_INTEREST, [])
        if isinstance(platforms, str):
            platforms = split_csv(platforms)
        time_offset = coerce_time_offset(query.get(CONF_TIMEOFFSET, timedelta()), timedelta())
        return build_query_key(
            query.get(CONF_START), query.get(CONF_END), set(platforms), time_offset
        )

    async def _fetch_one_query(
        self, query: dict[str, Any], now: datetime
    ) -> tuple[str, dict[str, Any]]:
        """Fetch, filter and enrich the departures for a single configured query."""
        origin = query.get(CONF_START)
        destination = query.get(CONF_END)
        platforms = query.get(CONF_PLATFORMS_OF_INTEREST, [])
        time_offset = coerce_time_offset(query.get(CONF_TIMEOFFSET, timedelta()), timedelta())
        journey_data_count = query.get(CONF_JOURNEYDATA, 0) or 0
        lookback_mins = query.get(CONF_LOOKBACK, DEFAULT_LOOKBACK_MINUTES)
        query_dt = now - timedelta(minutes=lookback_mins)

        # Backwards compatibility: before max_trains existed, the board length
        # was (buggily) capped at journey_data_count, so keep that as the
        # default when journey data is requested.
        max_trains = query.get(CONF_MAXTRAINS) or (
            journey_data_count if journey_data_count > 0 else DEFAULT_MAX_TRAINS
        )

        if isinstance(platforms, str):
            platforms = split_csv(platforms)
        platforms_of_interest = set(platforms)

        query_key = self._query_key(query)

        _LOGGER.debug(
            "Fetching location services for %s to %s at %s",
            origin,
            destination,
            now.strftime("%H%M"),
        )

        data = await retry_with_auth_refresh(
            lambda: self.api.fetch_location_services(
                origin,
                destination,
                query_dt.date(),
                query_dt.strftime("%H%M"),
                time_window=lookback_mins + 120,
            ),
            self._async_refresh_token,
        )

        services = data.get("services") if data and isinstance(data, dict) else None
        departures = services or []

        next_trains: list[dict[str, Any]] = []
        enrichment: list[tuple[dict[str, Any], datetime, datetime]] = []
        nextDepartureEstimatedTs = None

        for departure in departures:
            schedule_metadata = departure.get("scheduleMetadata", {})
            if not schedule_metadata.get("inPassengerService", False):
                continue

            loc_metadata = departure.get("locationMetadata", {})
            platform_dict = loc_metadata.get("platform", {})
            platform = platform_dict.get("actual") or platform_dict.get("planned")
            platform_key = platform.strip() if isinstance(platform, str) else platform
            if platforms_of_interest and platform_key not in platforms_of_interest:
                continue

            if not schedule_metadata.get("departureDate"):
                continue

            times = self._parse_departure_times(departure, now)
            if times is None:
                continue
            scheduledTs, estimatedTs = times

            effective_departure = estimatedTs if estimatedTs is not None else scheduledTs
            if _delta_seconds(effective_departure, now) < time_offset.total_seconds():
                continue

            if nextDepartureEstimatedTs is None:
                nextDepartureEstimatedTs = effective_departure
            else:
                nextDepartureEstimatedTs = min(nextDepartureEstimatedTs, effective_departure)

            train = self._build_train(departure, scheduledTs, estimatedTs, now, platform)
            next_trains.append(train)
            if len(next_trains) <= journey_data_count:
                enrichment.append((train, scheduledTs, estimatedTs))
            if len(next_trains) >= max_trains:
                break

        # Enrichment failures no longer replace the numeric state; they are
        # surfaced separately so the sensor stays usable in automations.
        error = await self._enrich_journey_data(enrichment, origin, destination, now)

        state = None
        if nextDepartureEstimatedTs is not None:
            state = _delta_seconds(nextDepartureEstimatedTs, now) // 60

        pinned_train = None
        pinned_time = query.get(CONF_PINNED_DEPARTURE)
        if pinned_time:
            for train in next_trains:
                if (
                    train.get("scheduled_time") == pinned_time
                    or (train.get("scheduled") and train["scheduled"].endswith(f" {pinned_time}"))
                    or (train.get("scheduled") and f"T{pinned_time}:" in str(train["scheduled"]))
                ):
                    train["is_pinned"] = True
                    pinned_train = train
                    break

        origin_station_name = None
        destination_station_name = None
        if isinstance(data, dict):
            loc_data = data.get("location")
            if isinstance(loc_data, dict):
                origin_station_name = loc_data.get("name") or loc_data.get("description")
            filter_data = data.get("filter")
            if isinstance(filter_data, dict):
                dest_data = filter_data.get("destination")
                if isinstance(dest_data, dict):
                    destination_station_name = dest_data.get("name") or dest_data.get("description")

        # Fallback to configured sensor/query name if available (e.g. "Blackheath Station" -> "Blackheath")
        if not origin_station_name:
            cfg_name = query.get(CONF_SENSORNAME) or query.get("name")
            if cfg_name and isinstance(cfg_name, str):
                cleaned_cfg = re.sub(r"[\s_]+(?:Railway\s+|Rail\s+)?Station$", "", cfg_name.strip(), flags=re.IGNORECASE).strip()
                cleaned_cfg = cleaned_cfg.replace("_", " ").strip()
                if cleaned_cfg:
                    origin_station_name = cleaned_cfg

        if origin and origin_station_name:
            self._station_name_cache[origin] = origin_station_name
        elif origin and origin in self._station_name_cache:
            origin_station_name = self._station_name_cache[origin]

        if destination and destination_station_name:
            self._station_name_cache[destination] = destination_station_name
        elif destination and destination in self._station_name_cache:
            destination_station_name = self._station_name_cache[destination]

        try:
            disruption_res = await self.disruption_manager.get_disruptions_for_query(
                origin,
                destination,
                next_trains,
                now,
                origin_station_name=origin_station_name,
                destination_station_name=destination_station_name,
            )
            service_status, station_messages, disruptions = (
                disruption_res[0],
                disruption_res[1],
                disruption_res[2],
            )
            kb_snapshot_count = getattr(disruption_res, "kb_snapshot_incident_count", None)
            kb_active_count = getattr(disruption_res, "kb_active_incident_count", None)
            kb_mention_count = getattr(disruption_res, "kb_station_mention_count", None)
            kb_snapshot_mention_count = getattr(disruption_res, "kb_snapshot_mention_count", None)
        except Exception as err:
            _LOGGER.debug("Disruption fetch failed for %s: %s", origin, type(err).__name__)
            service_status = compute_service_status(next_trains, [], [])
            station_messages = []
            disruptions = []
            kb_snapshot_count = None
            kb_active_count = None
            kb_mention_count = None
            kb_snapshot_mention_count = None

        kb_status = getattr(self.disruption_manager, "kb_connection_status", KB_STATUS_NOT_CONFIGURED)
        if not isinstance(kb_status, str):
            kb_status = KB_STATUS_NOT_CONFIGURED
        kb_last_check = getattr(self.disruption_manager, "kb_last_successful_check", None)
        kb_last_check_str = (
            kb_last_check.isoformat() if isinstance(kb_last_check, datetime) else None
        )

        return query_key, {
            "state": state,
            "error": error,
            "next_trains": next_trains,
            "pinned_train": pinned_train,
            "journey_start": origin,
            "journey_end": destination,
            "platforms_of_interest": platforms_of_interest,
            "service_status": service_status,
            "station_messages": station_messages,
            "disruptions": disruptions,
            "kb_connection_status": kb_status,
            "kb_last_successful_check": kb_last_check_str,
            "kb_snapshot_incident_count": kb_snapshot_count,
            "kb_active_incident_count": kb_active_count,
            "kb_station_mention_count": kb_mention_count,
            "kb_snapshot_mention_count": kb_snapshot_mention_count,
        }

    async def _enrich_journey_data(
        self,
        trains: list[tuple[dict[str, Any], datetime, datetime]],
        origin: str,
        destination: str | None,
        now: datetime | None = None,
    ) -> str | None:
        """Fetch journey details for the given trains with bounded concurrency.

        Details come from the per-service cache where possible: a train is
        looked up when first seen, and only the next departure, once it
        leaves within JOURNEY_DATA_REFRESH_WINDOW_MINUTES, is looked up again
        after JOURNEY_DATA_REFRESH_SECONDS.

        Returns the first error state encountered, if any. _add_journey_data
        swallows API errors into these state strings, so gather cannot raise
        anything except auth failures surfaced by the last retry.
        """
        if not trains:
            return None
        if now is None:
            now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)

        semaphore = asyncio.Semaphore(JOURNEY_DATA_CONCURRENCY)
        refresh_window = timedelta(minutes=JOURNEY_DATA_REFRESH_WINDOW_MINUTES)

        async def enrich(index, train, scheduledTs, estimatedTs):
            may_refresh = index == 0 and estimatedTs - now <= refresh_window
            async with semaphore:
                return await self._add_journey_data(
                    train, scheduledTs, estimatedTs, origin, destination, now, may_refresh
                )

        results = await asyncio.gather(
            *(
                enrich(index, train, sched, est)
                for index, (train, sched, est) in enumerate(trains)
            )
        )
        return next((err for err in results if err), None)

    def _on_demand_refusal(self, query: dict[str, Any], now: datetime) -> str | None:
        """Return why this query can't be refreshed on demand now, or None."""
        if self._quiet_window_end(now) is not None:
            return "quiet_hours"
        fetched_at = self._fetched_at.get(self._query_key(query))
        if (
            fetched_at is not None
            and (now - fetched_at).total_seconds() < ON_DEMAND_MIN_GAP_SECONDS
        ):
            return "too_soon"
        cost = self._max_query_calls(query)
        for name, (window_start, _) in self._budget_windows(now.astimezone(timezone.utc)).items():
            budget = self._window_budget(name, window_start)
            if budget is None:
                continue
            limit, remaining = budget
            if remaining - cost < math.ceil(limit * RATE_LIMIT_RESERVE_FRACTION):
                return "rate_budget"
        return None

    async def async_refresh_query(self, query_key: str) -> dict[str, Any]:
        """Refresh one query now, leaving the others and the timer alone.

        Returns whether it was refreshed and, if not, the reason. Refusals
        and API errors don't raise, so an automation that refreshes often
        isn't aborted by one; a rejected token starts reauthentication at the
        next timer poll.
        """
        query = next((q for q in self.queries if self._query_key(q) == query_key), None)
        if query is None:
            return {"refreshed": False, "reason": "unknown_query"}

        async with self._fetch_lock:
            now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)
            reason = self._on_demand_refusal(query, now)
            if reason is not None:
                _LOGGER.debug("Not refreshing %s on demand: %s", query_key, reason)
                return {"refreshed": False, "reason": reason}

            counts_before = self._request_counts()
            try:
                _, result = await self._fetch_one_query(query, now)
            except Exception as err:  # connection errors arrive unwrapped
                if isinstance(err, RealtimeTrainsApiAuthError):
                    reason = "auth_failed"
                elif isinstance(err, RealtimeTrainsApiRateLimitError):
                    reason = "rate_limited"
                else:
                    reason = "api_error"
                _LOGGER.debug("On-demand refresh of %s failed: %s", query_key, err)
                known = getattr(self, "data", None) or {}
                if query_key in known:
                    self.data = {**known, query_key: {**known[query_key], "data_stale": True}}
                    self.async_update_listeners()
                return {"refreshed": False, "reason": reason}
            finally:
                self._exclude_requests_since(counts_before)

            result["data_stale"] = False
            result["last_successful_update"] = now.isoformat()
            self._fetched_at[query_key] = now
            self._on_demand_at[query_key] = now
            # Not async_set_updated_data: that restarts the polling timer, so
            # refreshing one query often would keep postponing the others
            self.data = {**(getattr(self, "data", None) or {}), query_key: result}
            self.last_update_success = True
            self.async_update_listeners()
            return {"refreshed": True}

    def _request_counts(self) -> tuple[Any, Any]:
        """Return the API client's (total, journey) request counters."""
        return (
            getattr(self.api, "request_count", None),
            getattr(self.api, "journey_request_count", None),
        )

    def _exclude_requests_since(self, before: tuple[Any, Any]) -> None:
        """Keep calls made since `before` out of the timer polls' measured cost."""
        total, journey = self._request_counts()
        if self._request_count_at_last_poll is not None and isinstance(total, int):
            self._request_count_at_last_poll += total - before[0]
        if self._journey_count_at_last_poll is not None and isinstance(journey, int):
            self._journey_count_at_last_poll += journey - before[1]

    def _reusable_result(
        self,
        query: dict[str, Any],
        previous: dict[str, Any],
        now: datetime,
        target_interval: int,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Return (whether a timer poll skips this query, the data it keeps)."""
        query_key = self._query_key(query)
        known = previous.get(query_key)
        if not self._is_scheduled(query, now):
            fetched_at = self._fetched_at.get(query_key)
            recent = fetched_at is not None and now - fetched_at < OFF_DAY_DATA_MAX_AGE
            return True, known if recent else None
        on_demand_at = self._on_demand_at.get(query_key)
        fresh_for = min(ON_DEMAND_FRESH_SECONDS, target_interval / 2)
        if (
            known is not None
            and not known.get("data_stale")
            and on_demand_at is not None
            and (now - on_demand_at).total_seconds() <= fresh_for
        ):
            return True, known
        return False, None

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API endpoint."""
        async with self._fetch_lock:
            return await self._async_poll()

    async def _async_poll(self) -> dict[str, Any]:
        """Fetch every query that is due; the caller holds the fetch lock."""
        now = cast(datetime, dt_util.now()).astimezone(TIMEZONE)

        # During quiet hours the API isn't called and sensors keep their last
        # values. The one exception is a start or reload with no data yet:
        # that single fetch still runs, so sensors aren't unavailable for the
        # rest of the window. Either way the next poll lands when it ends.
        quiet_end = self._quiet_window_end(now)
        last_known = getattr(self, "data", None)
        if quiet_end is not None:
            quiet_interval = max(60, int((quiet_end - now).total_seconds()) + 1)
            if last_known:
                self._set_polling_interval(quiet_interval)
                self.last_update_time = now
                _LOGGER.debug("Quiet hours: skipping RTT poll until %s", quiet_end.isoformat())
                return last_known
            _LOGGER.debug("Quiet hours: fetching once because there is no data yet")
            target_interval = quiet_interval
        else:
            target_interval = self.peak_interval if self._is_peak(now) else self.off_peak_interval
        configured_interval = target_interval
        target_interval = self._budget_interval(now, target_interval)
        self._set_polling_interval(target_interval)

        self.last_update_time = now
        self._prune_journey_cache(now)

        # Each query is fetched and kept on its own: one failed call (often a
        # rate limit hit part-way through a poll) must not throw away the
        # fresh results of the queries that did succeed.
        previous = getattr(self, "data", None) or {}
        result_data: dict[str, Any] = {}
        failures: list[RealtimeTrainsApiError] = []
        rate_limit_err: RealtimeTrainsApiRateLimitError | None = None

        for query in self.queries:
            query_key = self._query_key(query)
            skip, kept = self._reusable_result(query, previous, now, configured_interval)
            if skip:
                # Another query for the same route may already have fetched it
                if kept is not None:
                    result_data.setdefault(query_key, kept)
                continue
            try:
                query_key, query_result = await self._fetch_one_query(query, now)
            except RealtimeTrainsApiAuthError as err:
                raise ConfigEntryAuthFailed(err) from err
            except RealtimeTrainsApiError as err:
                failures.append(err)
                if isinstance(err, RealtimeTrainsApiRateLimitError) and rate_limit_err is None:
                    rate_limit_err = err
                last_known = previous.get(query_key)
                if last_known is not None:
                    result_data[query_key] = {**last_known, "data_stale": True}
                continue
            except Exception as err:
                raise UpdateFailed(f"Unexpected error: {err}") from err

            query_result["data_stale"] = False
            query_result["last_successful_update"] = now.isoformat()
            result_data[query_key] = query_result
            self._fetched_at[query_key] = now

        if rate_limit_err is not None:
            backoff = (
                rate_limit_err.retry_after
                if (rate_limit_err.retry_after is not None and rate_limit_err.retry_after > 0)
                else 60
            )
            self._set_polling_interval(max(self.current_polling_interval, backoff))

        if failures:
            reason = (
                f"Rate limit hit: {rate_limit_err}"
                if rate_limit_err is not None
                else f"Error communicating with API: {failures[0]}"
            )
            if not result_data:
                raise UpdateFailed(reason) from failures[0]
            self.data_stale = True
            _LOGGER.warning(
                "%s of %s queries could not be refreshed; serving last-known data for them: %s",
                len(failures),
                len(self.queries),
                reason,
            )
            return result_data

        self.data_stale = False
        self.last_successful_update = now

        if (
            self.auto_adjust_scans
            and result_data
            and all(not result["next_trains"] for result in result_data.values())
        ):
            self._set_polling_interval(max(NO_TRAINS_BACKOFF_SECONDS, target_interval))

        return result_data
