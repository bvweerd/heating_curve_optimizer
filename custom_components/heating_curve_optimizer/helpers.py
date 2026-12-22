"""Helper functions for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Callable
from datetime import datetime, time, timedelta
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


def finite_float(value: Any) -> float | None:
    """`value` as a finite float, or None (also for NaN and infinity)."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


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
    value = finite_float(state.state) if state is not None else None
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
    value = finite_float(state.state) if state is not None else None
    if state is None or value is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit in (UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.KELVIN):
        value = TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)
    low, high = valid_range
    return value if low < value < high else None


def read_power_kw(
    hass: Any, entity_id: str | None, *, default_unit: str | None = None
) -> float | None:
    """Read a power sensor in kW, honouring its W/kW unit.

    A sensor without a unit is interpreted as ``default_unit``; with neither
    a recognised unit nor a default the reading is rejected rather than
    guessed, since a factor-1000 error is worse than no reading.
    """
    state = usable_state(hass, entity_id)
    value = finite_float(state.state) if state is not None else None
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
    value = finite_float(state.state) if state is not None else None
    if state is None or value is None:
        return None
    factor = _FLOW_TO_L_PER_MIN.get(str(state.attributes.get("unit_of_measurement")))
    return value * factor if factor is not None else None


def read_energy_kwh(hass: Any, entity_id: str | None) -> float | None:
    """Read a cumulative energy sensor in kWh (Wh and MWh converted)."""
    state = usable_state(hass, entity_id)
    value = finite_float(state.state) if state is not None else None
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
