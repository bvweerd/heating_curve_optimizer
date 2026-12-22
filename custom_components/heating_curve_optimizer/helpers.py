"""Helper functions for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import datetime, time, timedelta
from itertools import pairwise
from typing import Any

from homeassistant.const import UnitOfTemperature
from homeassistant.core import State
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    CONF_DELTA_T_CORRECTION,
    CONF_FLOW_SENSOR,
    CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR,
    CONF_HEAT_PUMP_THERMAL_POWER_SENSOR,
    CONF_IDLE_POWER_THRESHOLD_KW,
    CONF_POWER_CONSUMPTION,
    CONF_RETURN_TEMPERATURE_SENSOR,
    CONF_SUPPLY_TEMPERATURE_SENSOR,
    DEFAULT_DELTA_T_CORRECTION,
    DEFAULT_IDLE_POWER_THRESHOLD_KW,
)

_LOGGER = logging.getLogger(__name__)

# The two state strings Home Assistant uses for "this entity has no reading".
UNAVAILABLE_STATES = ("unknown", "unavailable")


def state_has_value(state: State | None) -> bool:
    """Return whether a state object exists and carries a real reading."""
    return state is not None and state.state not in UNAVAILABLE_STATES


def usable_state(hass: Any, entity_id: str | None) -> State | None:
    """Look up an entity, returning None unless it carries a real reading."""
    if not entity_id:
        return None
    state = hass.states.get(entity_id)
    return state if state_has_value(state) else None


def _finite(value: Any) -> float | None:
    """`value` as a finite float, or None (also for NaN and infinity)."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _normalize_price_value(value: Any) -> float | None:
    """Normalize a raw price (a number, or a dict holding one) to a float."""
    if isinstance(value, dict):
        # Not `or`: a price of exactly 0 is a price.
        raw = value.get("value")
        value = raw if raw is not None else value.get("price")
    return _finite(value)


# A per-kWh price never reaches 5 EUR and a per-MWh price practically always
# passes it, so the magnitude settles the unit whenever the sensor does not.
MWH_MAGNITUDE_THRESHOLD = 5.0  # DEFAULT_MWH_MAGNITUDE_THRESHOLD

# Currency parts of a unit that mean a hundredth of the main currency.
_CENT_UNITS = frozenset(
    {"ct", "cts", "cent", "cents", "c", "¢", "c€", "ct€", "€ct", "€cent", "eurocent"}
    | {"p", "øre", "öre"}
)


def price_unit_scale(
    state: State | None,
    samples: Sequence[float] | None = None,
    mwh_magnitude_threshold: float = MWH_MAGNITUDE_THRESHOLD,
) -> float:
    """Return the factor converting a sensor's prices to EUR/kWh.

    The sensor's ``unit_of_measurement`` decides whenever it has one: per-MWh
    units (e.g. the OMIE integration's €/MWh) yield 0.001, cents per kWh
    0.01, anything else 1.0.
    Sensors publishing no unit at all — templates, and any sensor read before
    its attributes exist — are judged on the magnitude of ``samples`` instead.
    """
    unit = ""
    if state is not None:
        unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    if unit:
        cents = 0.01 if unit.split("/")[0].strip() in _CENT_UNITS else 1.0
        return cents * 0.001 if "mwh" in unit else cents
    if samples and any(abs(value) > mwh_magnitude_threshold for value in samples):
        return 0.001
    return 1.0


def _parse_start(value: Any) -> datetime | None:
    """A period start (datetime or ISO string) in UTC, or None."""
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    return dt_util.as_utc(value) if isinstance(value, datetime) else None


def _entry_start(entry: Any) -> datetime | None:
    """The start timestamp of a price entry, if it carries one."""
    if not isinstance(entry, dict):
        return None
    return _parse_start(entry.get("start") or entry.get("from") or entry.get("time"))


def _interval_minutes(starts: Iterable[datetime]) -> int:
    """Period length (15, 30 or 60 minutes) of a series of period starts.

    The smallest distance decides: a missing entry only ever makes a
    distance longer. 60 when there is nothing to compare.
    """
    ordered = sorted(set(starts))
    if len(ordered) < 2:
        return 60
    smallest = min((b - a).total_seconds() / 60 for a, b in pairwise(ordered))
    return next((m for m in (60, 30, 15) if smallest >= m), 15)


def _daily_interval_minutes(entries: list[Any]) -> int:
    """Period length of a list that covers one local day without timestamps."""
    if len(entries) >= 92:  # 23 h of quarters
        return 15
    if len(entries) >= 46:
        return 30
    return 60


def _timestamped_prices(*lists: Any) -> dict[datetime, float]:
    """Prices by UTC start from lists whose entries carry timestamps.

    An entry without a timestamp is placed by its position relative to the
    first entry in its list that has one. Empty without any timestamp.
    """
    result: dict[datetime, float] = {}
    for entries in lists:
        if not isinstance(entries, (list, tuple)):
            continue
        starts = [_entry_start(entry) for entry in entries]
        anchor = next(((i, ts) for i, ts in enumerate(starts) if ts is not None), None)
        if anchor is None:
            continue
        period = timedelta(minutes=_interval_minutes(ts for ts in starts if ts))
        for i, (entry, ts) in enumerate(zip(entries, starts, strict=True)):
            price = _normalize_price_value(entry)
            if price is not None:
                result[ts or anchor[1] + (i - anchor[0]) * period] = price
    return result


def _hour_keyed_prices(state: State) -> dict[datetime, float]:
    """Prices from OMIE-style ``today_hours``/``tomorrow_hours`` attributes.

    Dicts mapping period starts to prices; ``tomorrow_hours`` is None before
    publication and values are None while provisional. Timestamps without a
    time zone are UTC.
    """
    result: dict[datetime, float] = {}
    for key in ("today_hours", "tomorrow_hours"):
        hours = state.attributes.get(key)
        if not isinstance(hours, dict):
            continue
        for raw_ts, raw_price in hours.items():
            ts = dt_util.parse_datetime(raw_ts) if isinstance(raw_ts, str) else raw_ts
            price = _normalize_price_value(raw_price)
            if price is None or not isinstance(ts, datetime):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt_util.UTC)
            result[dt_util.as_utc(ts)] = price
    return result


def _daily_list_prices(today: Any, tomorrow: Any) -> dict[datetime, float]:
    """Prices from per-day lists without timestamps.

    Entry ``i`` starts ``i`` periods after that day's local midnight, in
    elapsed time, so a 23- or 25-hour day keeps every entry in place.
    """
    result: dict[datetime, float] = {}
    midnight = dt_util.start_of_local_day()
    next_midnight = dt_util.start_of_local_day(midnight.date() + timedelta(days=1))
    for entries, day_start in ((today, midnight), (tomorrow, next_midnight)):
        if not isinstance(entries, list):
            continue
        period = timedelta(minutes=_daily_interval_minutes(entries))
        for i, entry in enumerate(entries):
            price = _normalize_price_value(entry)
            if price is not None:
                result[dt_util.as_utc(day_start) + i * period] = price
    return result


def _list_from_now(entries: Any, now: datetime) -> dict[datetime, float]:
    """Hourly prices without timestamps, the first for the current hour."""
    if not isinstance(entries, (list, tuple)):
        return {}
    hour = now.replace(minute=0, second=0, microsecond=0)
    return {
        hour + timedelta(hours=i): price
        for i, entry in enumerate(entries)
        if (price := _normalize_price_value(entry)) is not None
    }


def _price_sources(state: State, now: datetime) -> Iterator[dict[datetime, float]]:
    """The supported price formats of a sensor, most reliable first.

    1. net_prices_today/tomorrow and 2. raw_today/raw_tomorrow, with
       timestamps
    3. today_hours/tomorrow_hours (OMIE)
    4. forecast_prices and 5. forecast, with timestamps or from now
    6. raw_today/raw_tomorrow and 7. today/tomorrow, by position in the day
    """
    attrs = state.attributes
    raw = (attrs.get("raw_today"), attrs.get("raw_tomorrow"))
    yield _timestamped_prices(
        attrs.get("net_prices_today"), attrs.get("net_prices_tomorrow")
    )
    yield _timestamped_prices(*raw)
    yield _hour_keyed_prices(state)
    for key in ("forecast_prices", "forecast"):
        # Timestamps that have all passed mean an outdated forecast, not one
        # that starts now.
        timestamped = _timestamped_prices(attrs.get(key))
        yield timestamped or _list_from_now(attrs.get(key), now)
    if not _timestamped_prices(*raw):
        yield _daily_list_prices(*raw)
    yield _daily_list_prices(attrs.get("today"), attrs.get("tomorrow"))


def _on_price_grid(
    prices: dict[datetime, float], current: float | None, now: datetime
) -> tuple[list[float], list[datetime], int]:
    """Prices on consecutive periods, the first one containing `now`.

    The optimizer only uses the first start and the interval, so a hole in
    the source would silently move every later price forward. A hole gets
    the price before it; periods before the first known price get the
    sensor's current value, unless a price of less than an hour ago (an
    hourly entry on a quarter-hour grid) is still running.
    """
    interval = _interval_minutes(prices)
    period = timedelta(minutes=interval)
    starts = sorted(prices)
    upcoming = [ts for ts in starts if ts + period > now]
    if not upcoming:
        return [], [], interval
    first = upcoming[0]
    if first > now:
        first -= math.ceil((first - now) / period) * period

    earlier = [ts for ts in starts if ts < upcoming[0]]
    if earlier and (current is None or first - earlier[-1] < timedelta(hours=1)):
        price = prices[earlier[-1]]
    else:
        price = current if current is not None else prices[upcoming[0]]
    values: list[float] = []
    grid: list[datetime] = []
    index = 0
    while first + len(grid) * period <= upcoming[-1]:
        slot = first + len(grid) * period
        while index < len(upcoming) and upcoming[index] <= slot:
            price = prices[upcoming[index]]
            index += 1
        grid.append(slot)
        values.append(price)
    return values, grid, interval


def extract_price_forecast_with_timestamps(
    state: State,
    *,
    mwh_magnitude_threshold: float = MWH_MAGNITUDE_THRESHOLD,
) -> tuple[list[float], list[datetime], int]:
    """Price forecast of a sensor in EUR/kWh, on consecutive periods.

    The first period contains now. The first format (see `_price_sources`)
    with a price that still applies is used, else the current state.

    Returns:
        Tuple of (prices in EUR/kWh, start_times_utc, interval_minutes);
        empty lists when the sensor has no usable price.
    """
    now = dt_util.utcnow()
    current = _finite(state.state)
    prices: list[float] = []
    starts: list[datetime] = []
    interval = 60
    for source in _price_sources(state, now):
        if source:
            prices, starts, interval = _on_price_grid(source, current, now)
        if prices:
            break
    else:
        if current is None:
            return [], [], 60
        prices, interval = [current], 60
        starts = [now.replace(minute=0, second=0, microsecond=0)]

    scale = price_unit_scale(state, prices, mwh_magnitude_threshold)
    if scale != 1.0:
        prices = [price * scale for price in prices]
    return prices, starts, interval


def resample_to_steps(
    values: list[float],
    source_start: datetime,
    source_interval_minutes: float,
    step_starts: list[datetime],
    step_durations_hours: list[float],
) -> list[float]:
    """Project a time-anchored series onto the optimizer's actual step windows.

    ``resample_forecast`` converts between interval lengths but assumes both
    series begin at the same instant. They do not: the forecast pipeline emits
    quarter-hourly values anchored to the current quarter, while DP step k is
    anchored to a price-period boundary and step 0 is the (shortened) remainder
    of the current period. With quarter-hourly prices the two anchors coincide,
    but with hourly prices a run starting at HH:30 shifted the whole PV and
    consumption series 30 minutes late — every step got the production of the
    following half hour, which matters most around the dawn/dusk ramps and the
    midday peak.

    Each step takes the duration-weighted average of the source intervals it
    overlaps, so the result is mean-preserving for powers and a proper
    time-average for prices. Steps beyond the end of the source series are not
    produced: the returned list stops at the last step with any overlap, and
    the caller pads the remainder with whatever its own fallback is (zero for
    PV, the last value for consumption).

    Args:
        values: Source series, one value per source interval.
        source_start: UTC start of ``values[0]``.
        source_interval_minutes: Length of each source interval in minutes.
        step_starts: UTC start of each target step.
        step_durations_hours: Length of each target step in hours.

    Returns:
        One value per covered step, in step order.
    """
    if not values or not step_starts or source_interval_minutes <= 0:
        return []

    source_s = float(source_interval_minutes) * 60.0
    # Work in seconds relative to source_start so the arithmetic stays exact
    # for the sub-minute offsets that step 0 can have.
    result: list[float] = []
    total_source_s = len(values) * source_s

    for i, step_start in enumerate(step_starts):
        duration_h = (
            step_durations_hours[i]
            if i < len(step_durations_hours)
            else (step_durations_hours[-1] if step_durations_hours else 0.25)
        )
        window_start = (step_start - source_start).total_seconds()
        window_end = window_start + duration_h * 3600.0
        # Clip to the source range; a step reaching past the end is still
        # produced from the part that is covered.
        clipped_start = max(0.0, window_start)
        clipped_end = min(total_source_s, window_end)
        if clipped_end <= clipped_start:
            break

        first = int(clipped_start // source_s)
        last = min(len(values) - 1, int((clipped_end - 1e-9) // source_s))
        weighted_sum = 0.0
        total_weight = 0.0
        for j in range(first, last + 1):
            overlap = min(clipped_end, (j + 1) * source_s) - max(
                clipped_start, j * source_s
            )
            if overlap > 0:
                weighted_sum += values[j] * overlap
                total_weight += overlap
        if total_weight <= 0:
            break
        result.append(weighted_sum / total_weight)

    return result


def get_sensor_value(
    hass: Any,
    entity_id: str | None,
    default: float | None = 0.0,
) -> float | None:
    """Numeric state of an entity, or ``default`` when missing/invalid."""
    state = usable_state(hass, entity_id)
    value = _finite(state.state) if state is not None else None
    return default if value is None else value


# Plausible ranges in °C (exclusive). They reject the readings of a broken
# or disconnected sensor: 0, 85 and -127 are what common probes report then.
INDOOR_TEMPERATURE_RANGE = (0.0, 50.0)
WATER_TEMPERATURE_RANGE = (0.0, 100.0)


def read_temperature_c(
    hass: Any, entity_id: str | None, valid_range: tuple[float, float]
) -> float | None:
    """A temperature sensor in °C, honouring its unit (°C without one).

    None when unavailable, not a number, or outside `valid_range`.
    """
    state = usable_state(hass, entity_id)
    value = _finite(state.state) if state is not None else None
    if state is None or value is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in (UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN):
        value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
    low, high = valid_range
    return value if low < value < high else None


def gas_price_eur_per_m3(
    state: State | None, calorific_value_kwh_per_m3: float
) -> float | None:
    """A gas price sensor in EUR/m³, honouring its unit.

    Prices per kWh or MWh are converted with the calorific value; a unit in
    cents is scaled. Without a unit the price is taken per m³.
    """
    price = _finite(state.state) if state is not None else None
    if state is None or price is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    price *= price_unit_scale(state)
    return price * calorific_value_kwh_per_m3 if "wh" in unit else price


def read_power_kw(
    hass: Any, entity_id: str | None, *, default_unit: str | None = None
) -> float | None:
    """Read a power sensor in kW, honouring its W/kW unit.

    A sensor without a unit is interpreted as ``default_unit``; with neither
    a recognised unit nor a default the reading is rejected rather than
    guessed, since a factor-1000 error is worse than no reading.
    """
    state = usable_state(hass, entity_id)
    value = _finite(state.state) if state is not None else None
    if state is None or value is None:
        return None
    unit = state.attributes.get("unit_of_measurement") or default_unit
    if unit == "kW":
        return value
    if unit == "W":
        return value / 1000.0
    return None


_WEEKDAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def _schedule_time(value: Any) -> time | None:
    """A `schedule.get_schedule` boundary as a time (24:00 -> time.max)."""
    if isinstance(value, time):
        return value
    if isinstance(value, str):
        if value.startswith("24:00"):
            return time.max
        try:
            return time.fromisoformat(value)
        except ValueError:
            return None
    return None


def schedule_is_on(week: dict[str, Any], when: datetime) -> bool:
    """Whether a weekly schedule (the `schedule.get_schedule` response for
    one entity) is on at `when`, in Home Assistant's local time.

    Same rule as the schedule entity: `from` inclusive, `to` exclusive, a
    `to` of 24:00 runs to midnight.
    """
    local = dt_util.as_local(when)
    now = local.time().replace(tzinfo=None)
    for block in week.get(_WEEKDAYS[local.weekday()]) or []:
        start = _schedule_time(block.get("from"))
        end = _schedule_time(block.get("to"))
        if start is None or end is None:
            continue
        if start <= now and (now < end or end == time.max):
            return True
    return False


# Volumetric heat capacity of water around 30 °C: 4.18 kJ/(kg·K) x 0.996 kg/L.
WATER_KJ_PER_L_K = 4.163

_FLOW_TO_L_PER_MIN = {
    "L/min": 1.0,
    "l/min": 1.0,
    "L/h": 1.0 / 60.0,
    "l/h": 1.0 / 60.0,
    "L/s": 60.0,
    "l/s": 60.0,
    "mL/s": 0.06,
    "m³/h": 1000.0 / 60.0,
    "m3/h": 1000.0 / 60.0,
}


def read_flow_l_per_min(hass: Any, entity_id: str | None) -> float | None:
    """Read a volume flow sensor in L/min, honouring its unit.

    A reading without a recognised unit is rejected rather than guessed,
    like read_power_kw: a factor-60 error is worse than no reading.
    """
    state = usable_state(hass, entity_id)
    value = _finite(state.state) if state is not None else None
    if state is None or value is None:
        return None
    factor = _FLOW_TO_L_PER_MIN.get(str(state.attributes.get("unit_of_measurement")))
    return value * factor if factor is not None else None


def read_energy_kwh(hass: Any, entity_id: str | None) -> float | None:
    """Read a cumulative energy sensor in kWh (Wh and MWh converted)."""
    state = usable_state(hass, entity_id)
    value = _finite(state.state) if state is not None else None
    if state is None or value is None:
        return None
    factor = {"kWh": 1.0, "Wh": 0.001, "MWh": 1000.0}.get(
        str(state.attributes.get("unit_of_measurement"))
    )
    return value * factor if factor is not None else None


class EnergyCounterRate:
    """Average power (kW) from a cumulative energy counter (kWh).

    Counters step in coarse increments, so the rate is taken over the
    readings of the last `window` (default 10 minutes): heat delivered in
    that window divided by its length. A counter that goes backwards (a
    reset or a replaced meter) starts over.
    """

    def __init__(self, window: timedelta = timedelta(minutes=10)) -> None:
        """Initialize an empty reading window."""
        self._window = window
        self._readings: deque[tuple[datetime, float]] = deque()

    def update(self, now: datetime, kwh: float | None) -> float | None:
        """Add a reading; the average kW over the window, None until known."""
        if kwh is None:
            return None
        if self._readings and kwh < self._readings[-1][1]:
            self._readings.clear()
        self._readings.append((now, kwh))
        while len(self._readings) > 2 and now - self._readings[1][0] >= self._window:
            self._readings.popleft()
        first_time, first_kwh = self._readings[0]
        hours = (now - first_time).total_seconds() / 3600
        if hours < 2 / 60:
            return None
        return (kwh - first_kwh) / hours


def heat_is_measured(config: dict[str, Any]) -> bool:
    """Whether delivered heat is measured: a thermal power sensor, a heat
    meter (energy counter), or flow with supply and return temperature."""
    return (
        bool(config.get(CONF_HEAT_PUMP_THERMAL_POWER_SENSOR))
        or bool(config.get(CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR))
        or all(
            config.get(key)
            for key in (
                CONF_FLOW_SENSOR,
                CONF_SUPPLY_TEMPERATURE_SENSOR,
                CONF_RETURN_TEMPERATURE_SENSOR,
            )
        )
    )


def measured_heat_kw(
    hass: Any,
    config: dict[str, Any],
    counter: EnergyCounterRate | None = None,
    now: datetime | None = None,
    learned_correction: Callable[[float], float] | None = None,
) -> float | None:
    """Delivered heat in kW, by precedence: thermal power sensor; heat meter
    (energy counter, rate via `counter`); flow x (supply - return) x water
    heat capacity. None when not measured or unavailable.

    The flow-based spread is corrected for a sensor offset
    (`delta_t_correction_k`): with a 4 K spread, 0.4 K offset is 10 % heat.

    Heat from the meter or the flow is zero while the heat pump draws no
    more than its standby power: some heat pumps report a placeholder flow
    when stopped, and the supply and return water then still differ by a
    few tenths.
    """
    if config.get(CONF_HEAT_PUMP_THERMAL_POWER_SENSOR):
        return read_power_kw(hass, config.get(CONF_HEAT_PUMP_THERMAL_POWER_SENSOR))
    power_kw = read_power_kw(hass, config.get(CONF_POWER_CONSUMPTION))
    idle_kw = float(
        config.get(CONF_IDLE_POWER_THRESHOLD_KW, DEFAULT_IDLE_POWER_THRESHOLD_KW)
    )
    idle = power_kw is not None and power_kw <= idle_kw
    if config.get(CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR):
        if counter is None:
            return None
        rate = counter.update(
            now or dt_util.utcnow(),
            read_energy_kwh(hass, config.get(CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR)),
        )
        return 0.0 if idle else rate
    if idle:
        return 0.0
    flow = read_flow_l_per_min(hass, config.get(CONF_FLOW_SENSOR))
    supply = read_temperature_c(
        hass, config.get(CONF_SUPPLY_TEMPERATURE_SENSOR), WATER_TEMPERATURE_RANGE
    )
    return_temp = read_temperature_c(
        hass, config.get(CONF_RETURN_TEMPERATURE_SENSOR), WATER_TEMPERATURE_RANGE
    )
    if flow is None or supply is None or return_temp is None:
        return None
    spread = (
        supply
        - return_temp
        + delta_t_correction_k(config, (supply + return_temp) / 2, learned_correction)
    )
    return flow / 60.0 * WATER_KJ_PER_L_K * spread


def delta_t_correction_k(
    config: dict[str, Any],
    water_temp: float,
    learned_correction: Callable[[float], float] | None = None,
) -> float:
    """K added to a measured supply-return spread: the configured
    correction, else the learned one (when given), else 0."""
    configured = float(
        config.get(CONF_DELTA_T_CORRECTION, DEFAULT_DELTA_T_CORRECTION) or 0.0
    )
    if configured:
        return configured
    if learned_correction is not None:
        return learned_correction(water_temp)
    return 0.0


def calculate_supply_temperature(
    outdoor_temp: float,
    *,
    water_min: float,
    water_max: float,
    outdoor_min: float,
    outdoor_max: float,
) -> float:
    """Return supply temperature for a given outdoor temperature."""
    if outdoor_temp <= outdoor_min:
        return water_max
    if outdoor_temp >= outdoor_max:
        return water_min
    ratio = (outdoor_temp - outdoor_min) / (outdoor_max - outdoor_min)
    return water_max + (water_min - water_max) * ratio


def offset_ramp(step_minutes: int, offset_delta_t: int) -> tuple[int, int]:
    """(K per change, periods between changes) for the offset ramp limit.

    `offset_delta_t` is the number of minutes per 1 K of offset change.
    A period at least that long may change by
    `step_minutes // offset_delta_t` K every period; a shorter one by 1 K
    every `ceil(offset_delta_t / step_minutes)` periods. Both round
    towards the slower ramp, so the limit is never exceeded: 15-minute
    periods at 30 min/K change 1 K every second period (2 K per hour),
    hourly periods at 45 min/K 1 K per hour.
    """
    step = max(1, step_minutes)
    delta = max(1, offset_delta_t)
    if step >= delta:
        return step // delta, 1
    return 1, math.ceil(delta / step)


def _solar_position(
    dt_utc: datetime, latitude: float, longitude: float
) -> tuple[float, float]:
    """Return (elevation_deg, azimuth_deg from North clockwise) for the sun.

    Uses Spencer (1971) declination and a simplified equation of time.
    Accuracy: ~0.5° for latitudes 30–70°N, sufficient for hourly PV modelling.
    """
    day_of_year = dt_utc.timetuple().tm_yday
    hour_utc = dt_utc.hour + dt_utc.minute / 60.0

    # Solar declination (degrees)
    declination = 23.45 * math.sin(math.radians(360.0 / 365.0 * (day_of_year - 81)))

    # Equation of time (minutes)
    b_rad = math.radians(360.0 / 365.0 * (day_of_year - 81))
    eot_min = (
        9.87 * math.sin(2 * b_rad) - 7.53 * math.cos(b_rad) - 1.5 * math.sin(b_rad)
    )

    # Solar time and hour angle
    solar_time = hour_utc + longitude / 15.0 + eot_min / 60.0
    # Degrees in [-180, 180); negative = morning. Far from Greenwich the UTC
    # hour puts the raw angle a full turn off, which swapped east and west.
    hour_angle = ((solar_time - 12.0) * 15.0 + 180.0) % 360.0 - 180.0

    lat_rad = math.radians(latitude)
    dec_rad = math.radians(declination)
    ha_rad = math.radians(hour_angle)

    sin_elev = math.sin(lat_rad) * math.sin(dec_rad) + math.cos(lat_rad) * math.cos(
        dec_rad
    ) * math.cos(ha_rad)
    elevation_deg = math.degrees(math.asin(max(-1.0, min(1.0, sin_elev))))

    cos_elev = math.cos(math.radians(elevation_deg))
    if cos_elev < 1e-6:
        return elevation_deg, 180.0  # sun at zenith — azimuth undefined

    cos_az = (
        math.sin(dec_rad) - math.sin(math.radians(elevation_deg)) * math.sin(lat_rad)
    ) / (cos_elev * math.cos(lat_rad))
    azimuth_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_az))))
    if hour_angle > 0:  # afternoon: sun is in the west
        azimuth_deg = 360.0 - azimuth_deg

    return elevation_deg, azimuth_deg


def _poa_irradiance(
    ghi: float,
    dni: float,
    diffuse: float,
    sun_elevation_deg: float,
    sun_azimuth_deg: float,
    tilt_deg: float,
    panel_azimuth_deg: float,
    albedo: float = 0.2,  # DEFAULT_GROUND_ALBEDO
) -> float:
    """Compute Plane of Array (POA) irradiance using the isotropic diffuse model.

    POA = beam_direct + isotropic_diffuse + ground_reflected

    Args:
        ghi: Global Horizontal Irradiance (W/m²)
        dni: Direct Normal Irradiance (W/m²)
        diffuse: Diffuse Horizontal Irradiance (W/m²)
        sun_elevation_deg: Solar elevation above horizon (degrees)
        sun_azimuth_deg: Solar azimuth from North, clockwise (degrees)
        tilt_deg: Panel tilt from horizontal (degrees)
        panel_azimuth_deg: Panel azimuth from North, clockwise (degrees; 180 = south)
        albedo: Ground reflectance (default 0.2 for grass/concrete)

    Returns:
        POA irradiance in W/m²
    """
    if sun_elevation_deg <= 0:
        return 0.0

    tilt_rad = math.radians(tilt_deg)
    zenith_rad = math.radians(90.0 - sun_elevation_deg)
    delta_az_rad = math.radians(sun_azimuth_deg - panel_azimuth_deg)

    # Angle of incidence on the tilted surface
    cos_aoi = max(
        0.0,
        math.cos(zenith_rad) * math.cos(tilt_rad)
        + math.sin(zenith_rad) * math.sin(tilt_rad) * math.cos(delta_az_rad),
    )

    beam_poa = dni * cos_aoi
    diffuse_poa = diffuse * (1.0 + math.cos(tilt_rad)) / 2.0
    reflected_poa = ghi * albedo * (1.0 - math.cos(tilt_rad)) / 2.0

    return max(0.0, beam_poa + diffuse_poa + reflected_poa)


def calculate_pv_forecast(
    solar_radiation_wm2: list[float],
    peak_power_kwp: float,
    orientation_deg: float = 180,  # 180 = south
    tilt_deg: float = 35,
    efficiency_factor: float = 0.85,
    dni_forecast: list[float] | None = None,
    diffuse_forecast: list[float] | None = None,
    timestamps_utc: list[datetime] | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    ground_albedo: float = 0.2,
) -> list[float]:
    """Calculate PV production forecast from solar radiation.

    When dni_forecast, diffuse_forecast, timestamps_utc, latitude, and longitude
    are all provided, uses a proper Plane-of-Array (POA) transposition model with
    real solar geometry. This correctly accounts for the panel tilt and orientation
    relative to the sun's position, which can increase estimated yield by 30–50%
    compared to using Global Horizontal Irradiance (GHI) alone in winter/spring.

    Falls back to a simplified GHI-based model when any of the above are missing.

    Args:
        solar_radiation_wm2: GHI forecast in W/m²
        peak_power_kwp: PV system peak power in kWp
        orientation_deg: Panel azimuth from North, clockwise (180 = south)
        tilt_deg: Panel tilt from horizontal (degrees)
        efficiency_factor: System efficiency (inverter, wiring, soiling, etc.)
        dni_forecast: Direct Normal Irradiance forecast in W/m² (optional)
        diffuse_forecast: Diffuse Horizontal Irradiance in W/m² (optional)
        timestamps_utc: UTC datetime for each forecast hour (optional)
        latitude: Site latitude in degrees (optional)
        longitude: Site longitude in degrees (optional)

    Returns:
        PV production forecast in kW
    """
    if peak_power_kwp <= 0:
        return [0.0] * len(solar_radiation_wm2)

    use_poa = (
        dni_forecast is not None
        and diffuse_forecast is not None
        and timestamps_utc is not None
        and latitude is not None
        and longitude is not None
    )

    if use_poa:
        assert dni_forecast is not None
        assert diffuse_forecast is not None
        assert timestamps_utc is not None
        assert latitude is not None
        assert longitude is not None
        forecast = []
        for i, ghi in enumerate(solar_radiation_wm2):
            if (
                i >= len(timestamps_utc)
                or i >= len(dni_forecast)
                or i >= len(diffuse_forecast)
            ):
                forecast.append(0.0)
                continue
            # Use midpoint of the hour for representative solar position
            dt_mid = timestamps_utc[i].replace(minute=30, second=0, microsecond=0)
            elev, azim = _solar_position(dt_mid, latitude, longitude)
            poa = _poa_irradiance(
                ghi,
                dni_forecast[i],
                diffuse_forecast[i],
                elev,
                azim,
                tilt_deg,
                orientation_deg,
                albedo=ground_albedo,
            )
            power_kw = poa / 1000.0 * peak_power_kwp * efficiency_factor
            forecast.append(max(0.0, power_kw))
        return forecast

    # Fallback: simplified GHI-based model
    orientation_factor = 1.0
    if orientation_deg < 135 or orientation_deg > 225:
        deviation = min(abs(orientation_deg - 180), abs(orientation_deg - 180 + 360))
        orientation_factor = max(0.5, 1.0 - deviation / 180)

    # Clamped: the linear penalty goes negative past 135° of tilt, which would
    # turn the fallback estimate into negative production. The UI cannot reach
    # that, but this function is public and also serves the diagnostics path.
    tilt_factor = max(0.1, 1.0 - abs(tilt_deg - 35) * 0.01)

    forecast = []
    for radiation in solar_radiation_wm2:
        power_kw = (
            radiation
            / 1000
            * peak_power_kwp
            * orientation_factor
            * tilt_factor
            * efficiency_factor
        )
        forecast.append(max(0.0, power_kw))

    return forecast


def calculate_defrost_factor(
    outdoor_temp: float,
    humidity: float = 80.0,
    *,
    defrost_free_threshold: float = 6.0,
    defrost_cold_threshold: float = -10.0,
    defrost_base_penalty: float = 0.25,
    defrost_min_cop_multiplier: float = 0.60,
) -> float:
    """Calculate COP degradation due to defrost cycles for air-source heat pumps.

    Based on research for air-source heat pumps in humid climates (like Netherlands).
    Frosting occurs when outdoor temperature is between ``defrost_cold_threshold``
    and ``defrost_free_threshold`` with sufficient humidity.
    The worst frosting occurs around 0-3°C with high humidity (70-90%).

    Args:
        outdoor_temp: Outdoor temperature in °C
        humidity: Relative humidity in % (default 80% for Dutch maritime climate)
        defrost_free_threshold: Temperature above which no frosting occurs (°C)
        defrost_cold_threshold: Temperature below which air is too dry to frost (°C)
        defrost_base_penalty: Maximum COP penalty fraction in worst conditions
        defrost_min_cop_multiplier: Minimum COP multiplier (floor)

    Returns:
        Multiplier (defrost_min_cop_multiplier-1.0) to apply to base COP
        accounting for defrost losses

    Research references:
    - Frosting occurs at 100% RH below 3.1°C, at 70% RH below 5.3°C
    - COP degradation: typical 10-15%, worst case up to 40%
    - Most critical range: 0-7°C in humid climates
    """
    # No frosting above threshold - heat pump operates at full efficiency
    if outdoor_temp >= defrost_free_threshold:
        return 1.0

    # No frosting below cold threshold (air too dry, insufficient moisture to freeze)
    if outdoor_temp <= defrost_cold_threshold:
        return 1.0

    # Calculate humidity-dependent frosting threshold
    # At 100% RH: frosting starts at 3.1°C
    # At 70% RH: frosting starts at 5.3°C
    # Linear interpolation for other humidity levels
    frosting_threshold = 3.1 + (humidity - 100) * (5.3 - 3.1) / (70 - 100)
    frosting_threshold = max(
        min(frosting_threshold, defrost_free_threshold), defrost_cold_threshold
    )

    # No frosting if temperature is above the humidity-dependent threshold
    if outdoor_temp >= frosting_threshold:
        return 1.0

    # Frosting zone: calculate defrost penalty
    if outdoor_temp >= 0:
        # Worst frosting zone: 0-3°C
        # COP loss increases as we approach 0-2°C
        if outdoor_temp <= 3:
            # Maximum penalty at 0-2°C: 15-40% depending on humidity
            base_penalty = defrost_base_penalty
            temp_factor = (
                1.0 - (outdoor_temp / 3.0) * 0.4
            )  # Reduces penalty as temp increases
        else:
            # Moderate frosting zone: 3-6°C
            # Linear reduction in penalty from 3°C to frosting threshold
            base_penalty = defrost_base_penalty * 0.6  # 60% of worst-case
            temp_factor = (frosting_threshold - outdoor_temp) / (
                frosting_threshold - 3.0
            )
    else:
        # Below freezing: cold_threshold to 0°C. Colder air holds less
        # absolute moisture even at the same relative humidity, so frosting
        # tapers off toward cold_threshold - but it must start from the
        # SAME penalty the 0-3°C branch above gives at outdoor_temp=0,
        # or the two branches disagree at their shared boundary and
        # cop_multiplier jumps discontinuously right at the freezing point.
        base_penalty = defrost_base_penalty
        temp_factor = (outdoor_temp - defrost_cold_threshold) / (
            0.0 - defrost_cold_threshold
        )

    # Adjust for humidity (Dutch climate typically 75-90% RH in winter)
    # Higher humidity = more frost formation = worse COP degradation
    humidity_factor = min(1.0, max(0.5, humidity / 80.0))  # Normalized to 80% baseline

    # Calculate final defrost penalty
    defrost_penalty = base_penalty * temp_factor * humidity_factor

    # Return COP multiplier (1.0 = no loss, floor at defrost_min_cop_multiplier)
    cop_multiplier = 1.0 - defrost_penalty

    return max(defrost_min_cop_multiplier, cop_multiplier)


# Window orientations as azimuth from North, clockwise.
WINDOW_AZIMUTH_DEG = {"east": 90.0, "south": 180.0, "west": 270.0}


def window_shgc(glass_u_value: float) -> float:
    """Solar heat gain coefficient estimated from the glazing U-value.

    Better-insulating glazing (more panes, coatings) lets through less
    solar heat: ~0.7 for double glazing down to ~0.5 for triple glazing.
    """
    return max(0.3, min(0.8, 0.7 - (glass_u_value - 0.8) * 0.2))


def calculate_window_solar_gain(
    ghi_forecast: list[float],
    glass_m2: dict[str, float],
    glass_u_value: float,
    *,
    dni_forecast: list[float] | None = None,
    diffuse_forecast: list[float] | None = None,
    timestamps_utc: list[datetime] | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    shgc_override: float | None = None,
    ground_albedo: float = 0.2,
) -> list[float]:
    """Solar heat gain through vertical windows, in kW per forecast hour.

    Uses the same plane-of-array transposition as the PV forecast (windows
    are 90° tilted surfaces) when DNI/diffuse and solar geometry are
    available, so low winter sun on a south façade is not underestimated.
    Falls back to fixed orientation factors on the horizontal irradiance.
    """
    shgc = shgc_override if shgc_override is not None else window_shgc(glass_u_value)
    areas = {k: max(0.0, float(v)) for k, v in glass_m2.items()}
    if not ghi_forecast or sum(areas.values()) <= 0:
        return [0.0] * len(ghi_forecast)

    use_poa = (
        dni_forecast is not None
        and diffuse_forecast is not None
        and timestamps_utc is not None
        and latitude is not None
        and longitude is not None
    )
    fallback_factor = {"east": 0.6, "south": 1.0, "west": 0.6}

    result: list[float] = []
    for i, ghi in enumerate(ghi_forecast):
        gain_w = 0.0
        if (
            use_poa
            and dni_forecast is not None
            and diffuse_forecast is not None
            and timestamps_utc is not None
            and latitude is not None
            and longitude is not None
            and i < len(dni_forecast)
            and i < len(diffuse_forecast)
            and i < len(timestamps_utc)
        ):
            dt_mid = timestamps_utc[i].replace(minute=30, second=0, microsecond=0)
            elevation, azimuth = _solar_position(dt_mid, latitude, longitude)
            for side, area in areas.items():
                poa = _poa_irradiance(
                    ghi,
                    dni_forecast[i],
                    diffuse_forecast[i],
                    elevation,
                    azimuth,
                    90.0,
                    WINDOW_AZIMUTH_DEG.get(side, 180.0),
                    albedo=ground_albedo,
                )
                gain_w += area * poa * shgc
        else:
            for side, area in areas.items():
                gain_w += area * ghi * fallback_factor.get(side, 0.6) * shgc
        result.append(max(0.0, gain_w / 1000.0))
    return result
