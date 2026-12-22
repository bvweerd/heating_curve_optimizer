"""Optimization coordinator for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .building_model import BuildingConfig, EmitterConfig
from .calibration import (
    MODE_APPLY,
    MODE_OBSERVE,
    MODE_OFF,
    RESULT_ELAPSED_GAP,
    RESULT_EXCLUDED_DHW,
    RESULT_EXCLUDED_JUMP,
    RESULT_EXCLUDED_WINDOW,
    RESULT_MISSING_BUILDING_CONFIG,
    RESULT_MULTI_ZONE,
    RESULT_NO_INDOOR_SENSOR,
    RESULT_NO_POWER_READING,
    STATUS_APPLIED,
    STATUS_COLLECTING,
    STATUS_OFF,
    STATUS_PROVISIONAL,
    STATUS_READY,
    STATUS_UNAVAILABLE,
    WINDOW_OPEN_GRACE,
    WINDOW_OPEN_TOLERANCE,
    CalibrationSettings,
    CopSample,
    CopWindow,
    DeltaTOffsetLearner,
    EmitterSample,
    OpenTime,
    Prior,
    Sample,
    ThermalCalibrationState,
    effective_energy_label,
    residual_diagnosis,
)
from .calibration import (
    STORAGE_VERSION as CALIBRATION_STORAGE_VERSION,
)
from .const import (
    BUILDING_MODEL_MASS_AIR,
    CONF_ACCURACY_HORIZON_HOURS,
    CONF_AIR_COUPLING,
    CONF_AWAY_SETBACK,
    CONF_BATTERY_POWER_SENSORS,
    CONF_BUILDING_MODEL,
    CONF_CALIBRATION_MAX_HOURS,
    CONF_CALIBRATION_MAX_JUMP_C,
    CONF_CALIBRATION_MIN_HOURS,
    CONF_CALIBRATION_MODE,
    CONF_CEILING_HEIGHT,
    CONF_COMFORT_PENALTY_WEIGHT,
    CONF_COMFORT_SCHEDULE,
    CONF_CONSUMPTION_PRICE_SENSOR,
    CONF_CYCLING_PENALTY_WEIGHT,
    CONF_DEFROST_BASE_PENALTY,
    CONF_DEFROST_COLD_THRESHOLD,
    CONF_DEFROST_FREE_THRESHOLD,
    CONF_DEFROST_MIN_COP_MULTIPLIER,
    CONF_DELTA_T_CORRECTION,
    CONF_DHW_ACTIVE_SENSOR,
    CONF_EMITTER_TYPE,
    CONF_ENERGY_LABEL,
    CONF_FEED_IN_PRICE_FALLBACK,
    CONF_FLOW_SENSOR,
    CONF_GAS_BOILER_EFFICIENCY,
    CONF_GAS_BOILER_HEAT_OUTPUT_KW,
    CONF_GAS_BOILER_HEAT_POWER_SENSOR,
    CONF_GAS_BOILER_HEATING_SENSOR,
    CONF_GAS_CALORIFIC_VALUE,
    CONF_GAS_METER_SENSOR,
    CONF_GAS_MIN_WINDOW_HOURS,
    CONF_GRID_EXPORT_SENSOR,
    CONF_GRID_IMPORT_SENSOR,
    CONF_HARD_FLOOR_PENALTY,
    CONF_HEAT_CURVE_MAX,
    CONF_HEAT_CURVE_MAX_OUTDOOR,
    CONF_HEAT_CURVE_MIN,
    CONF_HEAT_CURVE_MIN_OUTDOOR,
    CONF_HEAT_PUMP_CONTROL,
    CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR,
    CONF_HEAT_PUMP_THERMAL_POWER_SENSOR,
    CONF_HEATPUMP_HEADROOM,
    CONF_HOUSE_BASE_LOAD_W,
    CONF_IDLE_POWER_THRESHOLD_KW,
    CONF_INDOOR_TEMPERATURE_SENSOR,
    CONF_MIN_OFF_MINUTES,
    CONF_MIN_RUN_MINUTES,
    CONF_MIN_RUNNING_POWER_KW,
    CONF_MWH_MAGNITUDE_THRESHOLD,
    CONF_OFFSET_DELTA_T,
    CONF_OFFSET_MAX,
    CONF_OFFSET_MIN,
    CONF_PLANNING_WINDOW,
    CONF_POWER_CONSUMPTION,
    CONF_PRICE_CHANGE_MIN_ABS,
    CONF_PRICE_CHANGE_REL,
    CONF_PRODUCTION_PRICE_SENSOR,
    CONF_PUMP_MIN_FLOW,
    CONF_RETURN_TEMPERATURE_SENSOR,
    CONF_SUPPLY_TEMPERATURE_SENSOR,
    CONF_VENTILATION_TYPE,
    CONF_WINDOW_SENSORS,
    DEFAULT_ACCURACY_HORIZON_HOURS,
    DEFAULT_AWAY_SETBACK,
    DEFAULT_CALIBRATION_MAX_HOURS,
    DEFAULT_CALIBRATION_MAX_JUMP_C,
    DEFAULT_CALIBRATION_MIN_HOURS,
    DEFAULT_CALIBRATION_MODE,
    DEFAULT_CEILING_HEIGHT,
    DEFAULT_COMFORT_PENALTY_WEIGHT,
    DEFAULT_CYCLING_PENALTY_WEIGHT,
    DEFAULT_DEFROST_BASE_PENALTY,
    DEFAULT_DEFROST_COLD_THRESHOLD,
    DEFAULT_DEFROST_FREE_THRESHOLD,
    DEFAULT_DEFROST_MIN_COP_MULTIPLIER,
    DEFAULT_DELTA_T_CORRECTION,
    DEFAULT_EMITTER_TYPE,
    DEFAULT_FEED_IN_PRICE_FALLBACK,
    DEFAULT_GAS_BOILER_EFFICIENCY,
    DEFAULT_GAS_BOILER_HEAT_OUTPUT_KW,
    DEFAULT_GAS_CALORIFIC_VALUE_KWH_PER_M3,
    DEFAULT_GAS_MIN_WINDOW_HOURS,
    DEFAULT_HARD_FLOOR_PENALTY,
    DEFAULT_HEAT_CURVE_MAX,
    DEFAULT_HEAT_CURVE_MAX_OUTDOOR,
    DEFAULT_HEAT_CURVE_MIN,
    DEFAULT_HEAT_CURVE_MIN_OUTDOOR,
    DEFAULT_HEAT_PUMP_CONTROL,
    DEFAULT_HEATPUMP_HEADROOM,
    DEFAULT_HOUSE_BASE_LOAD_W,
    DEFAULT_IDLE_POWER_THRESHOLD_KW,
    DEFAULT_MIN_OFF_MINUTES,
    DEFAULT_MIN_RUN_MINUTES,
    DEFAULT_MIN_RUNNING_POWER_KW,
    DEFAULT_MWH_MAGNITUDE_THRESHOLD,
    DEFAULT_OFFSET_DELTA_T,
    DEFAULT_OFFSET_MAX,
    DEFAULT_OFFSET_MIN,
    DEFAULT_PLANNING_WINDOW,
    DEFAULT_PRICE_CHANGE_MIN_ABS,
    DEFAULT_PRICE_CHANGE_REL,
    DEFAULT_PUMP_MIN_FLOW,
    DEFAULT_REALTIME_INTERVAL_S,
    DEFAULT_VENTILATION_TYPE,
    DOMAIN,
    EMITTER_UNDERFLOOR,
    HEAT_PUMP_CONTROL_FOLLOWS_PLAN,
    PLAN_SUPPLY_TOLERANCE_K,
)
from .coordinator_heat import INDOOR_SOURCE_SENSOR, HeatCalculationCoordinator
from .coordinator_weather import _update_failed, weather_now
from .delayed_save import PeriodicSave
from .energy_signature import MIN_DAYS as SIGNATURE_MIN_DAYS
from .energy_signature import STORAGE_VERSION as SIGNATURE_STORAGE_VERSION
from .energy_signature import EnergySignature, SignaturePrior
from .gas_boiler_heat import (
    SOURCE_NONE,
    SOURCE_SENSOR,
    GasBoilerOutputLearner,
    gas_boiler_heat_kw,
    heating_signal_on,
)
from .gas_boiler_heat import STORAGE_VERSION as GAS_OUTPUT_STORAGE_VERSION
from .heatpump_model import HeatPumpConfig
from .helpers import (
    WATER_TEMPERATURE_RANGE,
    EnergyCounterRate,
    calculate_defrost_factor,
    delta_t_correction_k,
    get_sensor_value,
    heat_is_measured,
    measured_heat_kw,
    offset_ramp,
    read_flow_l_per_min,
    read_power_kw,
    read_temperature_c,
    resample_to_steps,
    schedule_is_on,
    usable_state,
)
from .mass_model import (
    COP_RATIO_PLAUSIBLE,
    DEFAULT_AIR_COUPLING_W_PER_M2_K,
    UA_SCALE_GRID,
    MassModelState,
    fit_air_coupling,
    measured_cop_ratio,
)
from .mass_model import STORAGE_VERSION as MASS_STORAGE_VERSION
from .price_forecast import extract_price_forecast_with_timestamps
from .realtime_controller import RealtimeController, create_realtime_controller
from .thermal_optimizer import (
    ThermalOptimizationResult,
    optimize_thermal_schedule,
)

_LOGGER = logging.getLogger(__name__)

SIGNATURE_SAVE_INTERVAL = 900  # s

# Model accuracy match tolerance and window (not user-configurable).
ACCURACY_MATCH_TOLERANCE = timedelta(minutes=30)
ACCURACY_WINDOW = timedelta(hours=24)
# How often the mass-air coupling is relearned from the history.
MASS_LEARN_INTERVAL = timedelta(hours=6)
# Shortest horizon worth planning: below it the last known price is held.
MIN_HORIZON = timedelta(hours=6)
# A larger supply-return spread means a lagging sensor, not a steady state.
MAX_WATER_DELTA_T = 20.0
# A measured-minus-modelled air difference beyond this is a broken sensor
# or a model far off, not something to plan around.
MAX_AIR_OFFSET_K = 2.0


def hourly_means(values: list[float]) -> list[float]:
    """Interval means of a series of on-the-hour (instantaneous) values.

    open-meteo reports temperature and humidity *at* each hour; the step
    grid treats every value as the mean of the hour that follows. The
    midpoint of two consecutive readings is that mean (to first order);
    the last value has no successor and is kept.
    """
    return [
        (value + values[i + 1]) / 2 if i + 1 < len(values) else value
        for i, value in enumerate(values)
    ]


def pv_surplus(
    production_kw: list[float], base_load_kw: float, zone_count: int
) -> list[float]:
    """PV available for heating: production minus the household base load,
    shared over the zones (they run on one heat pump)."""
    share = max(1, zone_count)
    return [max(0.0, kw - base_load_kw) / share for kw in production_kw]


def _plan_run_advice(
    electrical_power_kw: list[float],
    step_starts: list[datetime],
    idle_power_threshold_kw: float = DEFAULT_IDLE_POWER_THRESHOLD_KW,
) -> tuple[bool | None, datetime | None]:
    """Whether the optimized plan currently calls for heat, and when that
    next changes.

    Solar gain, internal gains and comfort margin are already priced into
    the DP trajectory over the whole horizon (comfort_penalty is symmetric
    around the band), so a sunny afternoon or a cold snap shows up here as
    soon as the plan accounts for it - not only once it happens.

    Compared on electrical power, like the measured idle detection: the
    threshold is a standby level, and a thermal trickle at a high COP would
    otherwise always read as "on".
    """
    if not electrical_power_kw:
        return None, None
    current_on = electrical_power_kw[0] > idle_power_threshold_kw
    for power, start in zip(electrical_power_kw[1:], step_starts[1:], strict=False):
        if (power > idle_power_threshold_kw) != current_on:
            return current_on, start
    return current_on, None


def price_change_is_significant(
    old: float | None,
    new: float,
    price_change_rel: float = DEFAULT_PRICE_CHANGE_REL,
    price_change_min_abs: float = DEFAULT_PRICE_CHANGE_MIN_ABS,
) -> bool:
    """Whether a price update warrants an immediate re-optimization."""
    if old is None:
        return False
    return abs(new - old) >= max(price_change_min_abs, price_change_rel * abs(old))


class OptimizationCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Runs the thermal DP optimizer for one heating zone."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        heat_coordinator: HeatCalculationCoordinator,
        config: dict[str, Any],
        zone_id: str,
        *,
        subentry_id: str | None = None,
        calibration_allowed: bool = True,
        zone_count: int = 1,
    ) -> None:
        """Initialize the optimization coordinator.

        ``calibration_allowed`` is False when several zones share one heat
        pump: its power cannot be attributed to a single zone.
        ``zone_count``: zones sharing the heat pump (and the PV surplus).
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"Heating Optimization ({zone_id})",
            update_interval=timedelta(minutes=15),
        )
        self.heat_coordinator = heat_coordinator
        self.config = config
        self.zone_id = zone_id
        self._price_sensor: str | None = config.get(CONF_CONSUMPTION_PRICE_SENSOR)
        self._unsub: Any = None
        self._unsub_realtime: Any = None
        self._unsub_heat: Any = None
        # Re-plan at the next price boundary: step 0 then ends and its COP,
        # supply temperature and shadow price belong to the old period.
        self._unsub_boundary: Any = None
        self._last_price: float | None = None
        self._last_heat_indoor: float | None = None
        self._last_heat_source: str | None = None
        self._current_offset = 0
        self._zone_count = zone_count
        # When the published offset last changed (ramp limit across runs).
        self._offset_changed_at: datetime | None = None
        # The published on/off advice and since when (plan-driven pump).
        self._plan_on: bool | None = None
        self._plan_on_since: datetime | None = None
        self._calibration_settings = CalibrationSettings.from_config(config)
        self._calibration: ThermalCalibrationState | None = None
        self._calibration_snapshot: dict[str, Any] | None = None
        self._calibration_allowed = calibration_allowed
        self._calibration_taint: str | None = None
        # Window/door open time within the current calibration window.
        self._open_time = OpenTime()
        self.subentry_id = subentry_id
        self._unsub_calibration: Any = None
        # (due, predicted, label-model prediction, indoor at prediction time)
        self._pending_predictions: list[tuple[datetime, float, float, float]] = []
        # (time, error, label-model error, persistence error) in K
        self._accuracy: deque[tuple[datetime, float, float, float]] = deque(maxlen=500)
        self._realtime_controller: RealtimeController | None = None
        # Changes of the published on/off advice and of the PV adjustment,
        # as (time, value) - for validation in diagnostics.
        self._advice_log: deque[tuple[str, bool | None]] = deque(maxlen=1000)
        self._realtime_log: deque[tuple[str, int, float]] = deque(maxlen=2000)
        # Published offset changes: (time, planned, effective).
        self._offset_log: deque[tuple[str, int, int]] = deque(maxlen=2000)
        # Rate of a configured heat meter (energy counter).
        self._heat_counter = EnergyCounterRate()
        # Mass-air building model (opt-in per zone): observer and learning.
        self._mass: MassModelState | None = None
        self._unsub_mass: Any = None
        self._mass_learning = False
        # Gas boiler output learned from the gas meter (gas_boiler_heat.py).
        self._gas_output = GasBoilerOutputLearner()
        self._gas_output_store: storage.Store[dict[str, Any]] | None = None
        self._gas_output_unsaved = False
        # Daily heat balances: UA, internal gains, solar (energy_signature.py).
        self._signature = EnergySignature()
        self._signature_save: PeriodicSave | None = None
        # Measured COP over windows of compressor operation (calibration).
        self._cop_window = CopWindow()
        # Supply-return sensor offset from pump runs without compressor.
        self._offset_learner = DeltaTOffsetLearner(
            float(config.get(CONF_PUMP_MIN_FLOW, DEFAULT_PUMP_MIN_FLOW))
        )
        self._unsub_offset: Any = None
        # Plan adherence since the last optimization run, in seconds:
        # followed, checked, and unverifiable (no supply sensor).
        self._plan_followed_s = 0.0
        self._plan_checked_s = 0.0
        self._plan_unverified_s = 0.0
        self._plan_tick: datetime | None = None

        # Config-driven thresholds (read once; updated on config reload).
        self._pump_follows_plan = (
            config.get(CONF_HEAT_PUMP_CONTROL, DEFAULT_HEAT_PUMP_CONTROL)
            == HEAT_PUMP_CONTROL_FOLLOWS_PLAN
        )
        self._min_run_minutes = float(
            config.get(CONF_MIN_RUN_MINUTES, DEFAULT_MIN_RUN_MINUTES)
        )
        self._min_off_minutes = float(
            config.get(CONF_MIN_OFF_MINUTES, DEFAULT_MIN_OFF_MINUTES)
        )
        self._idle_power_threshold_kw = float(
            config.get(CONF_IDLE_POWER_THRESHOLD_KW, DEFAULT_IDLE_POWER_THRESHOLD_KW)
        )
        self._price_change_rel = float(
            config.get(CONF_PRICE_CHANGE_REL, DEFAULT_PRICE_CHANGE_REL)
        )
        self._price_change_min_abs = float(
            config.get(CONF_PRICE_CHANGE_MIN_ABS, DEFAULT_PRICE_CHANGE_MIN_ABS)
        )
        self._calibration_min_hours = float(
            config.get(CONF_CALIBRATION_MIN_HOURS, DEFAULT_CALIBRATION_MIN_HOURS)
        )
        self._calibration_max_hours = float(
            config.get(CONF_CALIBRATION_MAX_HOURS, DEFAULT_CALIBRATION_MAX_HOURS)
        )
        self._calibration_max_jump_c = float(
            config.get(CONF_CALIBRATION_MAX_JUMP_C, DEFAULT_CALIBRATION_MAX_JUMP_C)
        )
        self._accuracy_horizon = timedelta(
            hours=float(
                config.get(CONF_ACCURACY_HORIZON_HOURS, DEFAULT_ACCURACY_HORIZON_HOURS)
            )
        )
        self._min_running_power_kw = float(
            config.get(CONF_MIN_RUNNING_POWER_KW, DEFAULT_MIN_RUNNING_POWER_KW)
        )
        self._heatpump_headroom = float(
            config.get(CONF_HEATPUMP_HEADROOM, DEFAULT_HEATPUMP_HEADROOM)
        )
        self._gas_min_window_hours = float(
            config.get(CONF_GAS_MIN_WINDOW_HOURS, DEFAULT_GAS_MIN_WINDOW_HOURS)
        )
        self._offset_min = int(config.get(CONF_OFFSET_MIN, DEFAULT_OFFSET_MIN))
        self._offset_max = int(config.get(CONF_OFFSET_MAX, DEFAULT_OFFSET_MAX))
        self._mwh_magnitude_threshold = float(
            config.get(CONF_MWH_MAGNITUDE_THRESHOLD, DEFAULT_MWH_MAGNITUDE_THRESHOLD)
        )

    @property
    def thermal_calibration(self) -> ThermalCalibrationState | None:
        """Return the thermal calibration state, if set up."""
        return self._calibration

    async def async_reset_thermal_calibration(self) -> None:
        """Reset thermal calibration to the label-based prior."""
        if self._calibration is None:
            return
        await self._calibration.async_reset()
        self._calibration_snapshot = None
        # The heat balance and the mass model learn from the same heat
        # measurement: a reset after changing it must clear them too.
        self._signature = EnergySignature()
        if self._signature_save is not None:
            await self._signature_save.flush(self._signature.as_dict())
        if self._mass is not None:
            await self._mass.async_reset()
        await self.async_request_refresh()

    async def async_setup(self) -> None:
        """Track the price sensor, load calibration, start the real-time loop."""
        if self._price_sensor:
            self._unsub = async_track_state_change_event(
                self.hass, [self._price_sensor], self._handle_price_change
            )
        # A new indoor reading (or the sensor recovering after a restart)
        # changes the plan's starting point - re-optimize instead of waiting
        # for the next 15-minute poll.
        self._unsub_heat = self.heat_coordinator.async_add_listener(
            self._handle_heat_update
        )

        self._calibration = ThermalCalibrationState(
            store=storage.Store(
                self.hass,
                CALIBRATION_STORAGE_VERSION,
                f"{DOMAIN}_{self.zone_id}_thermal_calibration",
            ),
            settings=self._calibration_settings,
            heat_measured=heat_is_measured(self.config),
        )
        await self._calibration.async_load()
        prior_emitter = self._prior_emitter(self.heat_coordinator.effective_config())
        self._calibration.refit(
            self.calibration_prior(),
            cop_prior=self.cop_prior(),
            emitter_prior=(
                prior_emitter.nominal_power_kw,
                prior_emitter.exponent,
                prior_emitter.nominal_delta_t,
            ),
        )

        watched = self._exclusion_sensors()
        for entity_id in self.config.get(CONF_WINDOW_SENSORS) or []:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state == "on":
                self._open_time.opened(entity_id, state.last_changed)
        if watched:
            self._unsub_calibration = async_track_state_change_event(
                self.hass, list(watched), self._handle_exclusion_sensor
            )

        if self._heat_from_flow():
            self._unsub_offset = async_track_state_change_event(
                self.hass,
                [
                    self.config[CONF_FLOW_SENSOR],
                    self.config[CONF_SUPPLY_TEMPERATURE_SENSOR],
                    self.config[CONF_RETURN_TEMPERATURE_SENSOR],
                    *(
                        [self.config[CONF_POWER_CONSUMPTION]]
                        if self.config.get(CONF_POWER_CONSUMPTION)
                        else []
                    ),
                ],
                self._handle_offset_reading,
            )

        # The history and learning run in every zone, so diagnostics can
        # show whether the mass-air model would fit before it is switched on.
        self._mass = MassModelState(
            storage.Store(
                self.hass,
                MASS_STORAGE_VERSION,
                f"{DOMAIN}_{self.zone_id}_mass_model",
            )
        )
        await self._mass.async_load()
        self._gas_output_store = storage.Store(
            self.hass, GAS_OUTPUT_STORAGE_VERSION, f"{DOMAIN}_{self.zone_id}_gas_output"
        )
        self._gas_output = GasBoilerOutputLearner.from_dict(
            await self._gas_output_store.async_load()
        )
        signature_store: storage.Store[dict[str, Any]] = storage.Store(
            self.hass,
            SIGNATURE_STORAGE_VERSION,
            f"{DOMAIN}_{self.zone_id}_energy_signature",
        )
        self._signature = EnergySignature.from_dict(await signature_store.async_load())
        self._signature_save = PeriodicSave(signature_store, SIGNATURE_SAVE_INTERVAL)
        self._signature.refit(self._signature_prior())
        self._unsub_mass = async_track_time_interval(
            self.hass, self._handle_mass_tick, timedelta(seconds=60)
        )

        if self.config.get(CONF_GRID_IMPORT_SENSOR) or self.config.get(
            CONF_GRID_EXPORT_SENSOR
        ):
            self._realtime_controller = create_realtime_controller(self.config)
            self._unsub_realtime = async_track_time_interval(
                self.hass,
                self._handle_realtime_update,
                timedelta(seconds=DEFAULT_REALTIME_INTERVAL_S),
            )

    async def async_shutdown(self) -> None:
        """Clean up event tracking."""
        for unsub in (
            self._unsub,
            self._unsub_realtime,
            self._unsub_calibration,
            self._unsub_heat,
            self._unsub_mass,
            self._unsub_offset,
            self._unsub_boundary,
        ):
            if unsub:
                unsub()
        self._unsub_boundary = None
        self._unsub = None
        self._unsub_realtime = None
        self._unsub_calibration = None
        self._unsub_heat = None
        self._unsub_mass = None
        self._unsub_offset = None
        # Write what is learned: a pending write of this (old) coordinator
        # would otherwise overwrite what its successor saves.
        if self._signature_save is not None:
            await self._signature_save.flush(self._signature_data())
        if self._mass is not None:
            await self._mass.async_flush()
        if self._gas_output_store is not None and self._gas_output_unsaved:
            await self._gas_output_store.async_save(self._gas_output.as_dict())
            self._gas_output_unsaved = False
        await super().async_shutdown()

    def inputs_ready(self) -> bool:
        """Whether the price sensor and a configured indoor sensor report.

        Used to hold back the first run after a restart until the source
        integrations have loaded.
        """
        if usable_state(self.hass, self._price_sensor) is None:
            return False
        if not self.heat_coordinator.has_real_indoor_sensor:
            return True
        heat_data = self.heat_coordinator.data
        return bool(
            heat_data
            and heat_data.get("indoor_temperature_source") == INDOOR_SOURCE_SENSOR
        )

    @callback
    def _handle_heat_update(self) -> None:
        """Re-optimize when the indoor reading recovers or changes ≥0.5 K.

        After a restart the first plan may be based on the target fallback
        because the indoor sensor was not available yet. Once the sensor
        reports, this listener refreshes the plan within seconds instead of
        leaving the stale "on" advice until the next 15-minute poll.
        """
        if not self.data:
            # The scheduled first refresh handles startup; heat updates
            # before that will be picked up by it.
            return
        heat_data = self.heat_coordinator.data
        if not heat_data:
            return
        indoor = heat_data.get("indoor_temperature")
        source = heat_data.get("indoor_temperature_source")
        if indoor is None:
            return
        if (
            self._last_heat_indoor is not None
            and source == self._last_heat_source
            and abs(float(indoor) - self._last_heat_indoor) < 0.5
        ):
            return
        self.hass.async_create_task(self.async_request_refresh())

    async def _handle_price_change(self, event: Event[EventStateChangedData]) -> None:
        """Re-optimize on a significant price change or when the sensor recovers."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if not new_state:
            return
        new_price = get_sensor_value(self.hass, new_state.entity_id, None)
        if new_price is None:
            return
        recovered = old_state is None or old_state.state in ("unknown", "unavailable")
        if self.data is None and not self.inputs_ready():
            # Startup: the scheduled first refresh waits for the inputs.
            self._last_price = new_price
            return
        if recovered or price_change_is_significant(
            self._last_price,
            new_price,
            price_change_rel=self._price_change_rel,
            price_change_min_abs=self._price_change_min_abs,
        ):
            await self.async_request_refresh()
        self._last_price = new_price

    def _schedule_boundary_refresh(self, boundary: datetime) -> None:
        """Re-optimize when the current price period ends.

        The price sensor may not change at the boundary (equal price) or
        change by less than the re-plan threshold, and the 15-minute poll
        is not aligned to the periods: without this the plan's first step
        (and the gas comparison built on it) would lag the new period.
        """
        if self._unsub_boundary:
            self._unsub_boundary()

        @callback
        def _at_boundary(_now: datetime) -> None:
            self._unsub_boundary = None
            self.hass.async_create_task(self.async_request_refresh())

        self._unsub_boundary = async_track_point_in_utc_time(
            self.hass, _at_boundary, boundary
        )

    def _exclusion_sensors(self) -> dict[str, str]:
        """Binary sensors whose "on" state invalidates a calibration window."""
        sensors: dict[str, str] = {}
        if dhw := self.config.get(CONF_DHW_ACTIVE_SENSOR):
            sensors[dhw] = RESULT_EXCLUDED_DHW
        for window in self.config.get(CONF_WINDOW_SENSORS) or []:
            sensors[window] = RESULT_EXCLUDED_WINDOW
        return sensors

    async def _handle_exclusion_sensor(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Remember tap water in this window; time window/door openings."""
        entity_id = event.data["entity_id"]
        new_state = event.data.get("new_state")
        is_on = new_state is not None and new_state.state == "on"
        if self._exclusion_sensors().get(entity_id) == RESULT_EXCLUDED_DHW:
            if is_on:
                self._calibration_taint = RESULT_EXCLUDED_DHW
            return
        if new_state is not None and is_on:
            self._open_time.opened(entity_id, new_state.last_changed)
        else:
            self._open_time.closed(entity_id, dt_util.utcnow())

    def _active_exclusion(self) -> str | None:
        """An exclusion reason that is active right now, if any.

        Tap water counts at once; a window or door only once it has been
        open for WINDOW_OPEN_GRACE, so a door opened for a moment does not
        disturb the learning.
        """
        now = dt_util.utcnow()
        for entity_id, reason in self._exclusion_sensors().items():
            state = self.hass.states.get(entity_id)
            if state is None or state.state != "on":
                continue
            if reason != RESULT_EXCLUDED_WINDOW:
                return reason
            if now - state.last_changed >= WINDOW_OPEN_GRACE:
                return reason
        return None

    # ------------------------------------------------------------------
    # Real-time PV-surplus layer
    # ------------------------------------------------------------------

    def _get_realtime_grid_w(self) -> float | None:
        """Current grid power in W: positive = import, negative = export."""
        import_sensor = self.config.get(CONF_GRID_IMPORT_SENSOR)
        export_sensor = self.config.get(CONF_GRID_EXPORT_SENSOR)
        import_kw = read_power_kw(self.hass, import_sensor, default_unit="W")
        export_kw = read_power_kw(self.hass, export_sensor, default_unit="W")
        if import_kw is None and export_kw is None:
            return None
        return ((import_kw or 0.0) - (export_kw or 0.0)) * 1000.0

    def _battery_discharge_w(self) -> float:
        """Total home-battery discharge in W (charging counts as zero).

        The battery comes first: what it charges is its surplus, what it
        discharges is covering a load. An unavailable sensor counts as
        idle.
        """
        total_kw = 0.0
        for entity_id in self.config.get(CONF_BATTERY_POWER_SENSORS) or []:
            power_kw = read_power_kw(self.hass, entity_id, default_unit="W")
            if power_kw is not None:
                total_kw += max(0.0, -power_kw)
        return total_kw * 1000.0

    def _realtime_action(self, data: dict[str, Any]) -> dict[str, Any] | None:
        """The PV-surplus adjustment on top of the plan in `data`, if enabled."""
        if self._realtime_controller is None:
            return None
        grid_w = self._get_realtime_grid_w()
        if grid_w is None:
            return None
        # A battery holding the grid at zero hides import: count its
        # discharge as the import it replaces.
        discharge_w = self._battery_discharge_w()
        offsets = data.get("offsets") or [0]
        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        cops = data.get("cop") or []
        # A plan-driven heat pump only runs while the plan says so: raising
        # the offset while it is off changes nothing, and the idle rule then
        # took it back a quarter later, so the published offset flapped.
        plan_off = self._pump_follows_plan and data.get("heat_pump_plan_on") is False
        feed_in = data.get("feed_in_prices") or []
        feed_in_now = (
            float(feed_in[0])
            if feed_in
            else float(
                self.config.get(
                    CONF_FEED_IN_PRICE_FALLBACK, DEFAULT_FEED_IN_PRICE_FALLBACK
                )
            )
        )
        action = self._realtime_controller.get_control_action(
            current_grid_w=grid_w + discharge_w,
            shadow_price_eur_per_kwh=data.get("shadow_price_eur_per_kwh", 0.0),
            export_value_eur_per_kwh=(
                feed_in_now / float(cops[0]) if cops and cops[0] > 0 else 0.0
            ),
            planned_offset=offsets[0],
            max_adjustment=(
                0
                if plan_off
                else offset_ramp(data.get("step_minutes", 60), self._offset_delta_t())[
                    0
                ]
            ),
            heat_pump_running=(
                power_kw > self._idle_power_threshold_kw
                if power_kw is not None
                else None
            ),
            heat_pump_power_w=power_kw * 1000.0 if power_kw is not None else None,
            now=dt_util.utcnow(),
            offset_min=self._offset_min,
            offset_max=self._offset_max,
        )
        action["battery_discharge_w"] = round(discharge_w, 1)
        action["effective_supply_temp"] = self._effective_supply_temp(
            data, int(action["effective_offset"])
        )
        if not self._realtime_log or self._realtime_log[-1][1] != action["adjustment"]:
            self._realtime_log.append(
                (
                    dt_util.utcnow().isoformat(),
                    int(action["adjustment"]),
                    round(grid_w + discharge_w, 1),
                )
            )
        return action

    def _effective_supply_temp(
        self, data: dict[str, Any], effective_offset: int
    ) -> float | None:
        """Supply temperature of the curve now at the active offset, bounded
        like the plan's (`ThermalModel.step`)."""
        baseline = data.get("baseline_supply_temps") or []
        if not baseline:
            return None
        water_min, water_max = self._curve()[:2]
        return round(
            min(water_max, max(water_min, float(baseline[0]) + effective_offset)), 2
        )

    def _log_offset(self, data: dict[str, Any]) -> None:
        """Record a change of the published (planned, effective) offset."""
        planned = int(data.get("offset") or 0)
        effective = int((data.get("realtime") or {}).get("effective_offset", planned))
        last = self._offset_log[-1] if self._offset_log else None
        if last is None or (last[1], last[2]) != (planned, effective):
            self._offset_log.append((dt_util.utcnow().isoformat(), planned, effective))

    async def _handle_realtime_update(self, now: datetime) -> None:
        """Adjust the planned offset around live grid power."""
        if not self.data:
            return
        action = self._realtime_action(self.data)
        if action is None:
            return
        # Not async_set_updated_data: that reschedules the 15-minute poll,
        # and with this 60 s loop the plan would never be re-optimized.
        self.data = {**self.data, "realtime": action}
        self._log_offset(self.data)
        self.async_update_listeners()

    # ------------------------------------------------------------------
    # Optimization cycle
    # ------------------------------------------------------------------

    def _offset_delta_t(self) -> int:
        return int(self.config.get(CONF_OFFSET_DELTA_T, DEFAULT_OFFSET_DELTA_T))

    def _curve(self) -> tuple[float, float, float, float]:
        """(min_supply, max_supply, min_outdoor, max_outdoor) of the heating curve."""
        return (
            float(self.config.get(CONF_HEAT_CURVE_MIN, DEFAULT_HEAT_CURVE_MIN)),
            float(self.config.get(CONF_HEAT_CURVE_MAX, DEFAULT_HEAT_CURVE_MAX)),
            float(
                self.config.get(
                    CONF_HEAT_CURVE_MIN_OUTDOOR, DEFAULT_HEAT_CURVE_MIN_OUTDOOR
                )
            ),
            float(
                self.config.get(
                    CONF_HEAT_CURVE_MAX_OUTDOOR, DEFAULT_HEAT_CURVE_MAX_OUTDOOR
                )
            ),
        )

    def _read_prices(
        self,
    ) -> tuple[list[float], list[datetime], int]:
        """Consumption price forecast with UTC period start times."""
        if not self._price_sensor:
            raise _update_failed("no_price_sensor")
        issue_id = f"price_sensor_unavailable_{self.zone_id}"
        state = self.hass.states.get(self._price_sensor)
        if not state or state.state in ("unknown", "unavailable"):
            # While Home Assistant starts, the source integration may simply
            # not be loaded yet: no repair issue for that.
            if self.hass.is_running:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    issue_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.WARNING,
                    translation_key="price_sensor_unavailable",
                    translation_placeholders={"sensor": self._price_sensor},
                )
            raise _update_failed(
                "price_sensor_unavailable",
                translation_placeholders={"sensor": self._price_sensor},
            )
        ir.async_delete_issue(self.hass, DOMAIN, issue_id)

        prices, starts, interval = extract_price_forecast_with_timestamps(
            state, mwh_magnitude_threshold=self._mwh_magnitude_threshold
        )
        if not prices:
            raise _update_failed(
                "price_data_extraction_failed",
                translation_placeholders={"sensor": self._price_sensor},
            )
        return prices, starts, interval

    def _read_feed_in_prices(self) -> tuple[list[float], list[datetime], int] | None:
        sensor = self.config.get(CONF_PRODUCTION_PRICE_SENSOR)
        if not sensor:
            return None
        state = self.hass.states.get(sensor)
        if not state or state.state in ("unknown", "unavailable"):
            return None
        prices, starts, interval = extract_price_forecast_with_timestamps(
            state, mwh_magnitude_threshold=self._mwh_magnitude_threshold
        )
        return (prices, starts, interval) if prices else None

    def _build_steps(
        self, starts: list[datetime], interval: int, now: datetime
    ) -> tuple[list[datetime], list[float]]:
        """DP step grid: one step per price period, the first starting now.

        The horizon covers the planning window, rounded up to whole periods,
        but ends with the last known price: beyond it a made-up flat price
        would only blunt the plan (the terminal value covers what follows).
        Only when fewer than `MIN_HORIZON` of prices are known (a sensor
        with just the current price, or late in the evening before
        tomorrow's prices) is the last price held to reach that minimum,
        or the planning window when it is shorter.
        """
        horizon_end = now + timedelta(
            hours=int(self.config.get(CONF_PLANNING_WINDOW, DEFAULT_PLANNING_WINDOW))
        )
        period = timedelta(minutes=interval)
        periods = list(starts)
        if len(periods) == 1:
            plan_end = horizon_end
        else:
            plan_end = min(horizon_end, now + MIN_HORIZON)
        while periods[-1] + period < plan_end:
            periods.append(periods[-1] + period)

        step_starts: list[datetime] = []
        durations: list[float] = []
        for start in periods:
            end = start + period
            step_start = max(start, now)
            if end <= step_start or step_start >= horizon_end:
                continue
            step_starts.append(step_start)
            durations.append((end - step_start).total_seconds() / 3600)
        return step_starts, durations

    async def _read_comfort_schedule(self, entity_id: str) -> dict[str, Any] | None:
        """The weekly configuration of a `schedule` helper, or None."""
        issue_id = f"comfort_schedule_unavailable_{self.zone_id}"
        week: Any = None
        try:
            response = await self.hass.services.async_call(
                "schedule",
                "get_schedule",
                target={"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
            week = (response or {}).get(entity_id)
        except HomeAssistantError as err:
            _LOGGER.debug("Reading schedule %s failed: %s", entity_id, err)
        if isinstance(week, dict):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return week
        # While Home Assistant starts, the schedule may not be loaded yet.
        if self.hass.is_running:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="comfort_schedule_unavailable",
                translation_placeholders={"entity": entity_id},
            )
        return None

    async def _comfort_floors(
        self,
        config: dict[str, Any],
        step_starts: list[datetime],
        durations: list[float],
    ) -> list[float] | None:
        """Comfort floor at the end of each step, lowered while away.

        None without a schedule (or when it cannot be read: then the plan
        keeps the full band, the safe side).
        """
        entity_id = config.get(CONF_COMFORT_SCHEDULE)
        if not entity_id:
            return None
        week = await self._read_comfort_schedule(str(entity_id))
        if week is None:
            return None
        home_floor = BuildingConfig.from_config(config).comfort_min
        away_floor = home_floor - float(
            config.get(CONF_AWAY_SETBACK, DEFAULT_AWAY_SETBACK)
        )
        # The penalty applies to the temperature at the end of a step, so
        # the room is back in the band when the schedule switches on.
        return [
            home_floor
            if schedule_is_on(week, start + timedelta(hours=hours))
            else away_floor
            for start, hours in zip(step_starts, durations, strict=True)
        ]

    def _ramp_steps(self, interval: int, now: datetime) -> int | None:
        """Whole price periods since the published offset last changed.

        None when it has not changed since startup: free to change now.
        """
        if self._offset_changed_at is None or interval <= 0:
            return None
        elapsed = (now - self._offset_changed_at).total_seconds() / 60
        return max(0, int(elapsed // interval))

    def _pump_cycle(self, interval: int, now: datetime) -> dict[str, Any]:
        """Optimizer arguments for the run/pause minimums.

        A plan-driven pump starts from the advice it was last given and how
        long that has held; after a restart from the measured heat pump,
        assumed to have been in that state long enough to switch.
        """
        if not self._pump_follows_plan:
            return {"pump_follows_plan": False}
        n_on = math.ceil(self._min_run_minutes / interval)
        n_off = math.ceil(self._min_off_minutes / interval)
        cycle: dict[str, Any] = {
            "pump_follows_plan": True,
            "min_on_steps": n_on,
            "min_off_steps": n_off,
        }
        if self._plan_on is None or self._plan_on_since is None:
            power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
            cycle["initial_pump_on"] = (
                power_kw is None or power_kw > self._idle_power_threshold_kw
            )
            return cycle
        minimum = self._min_run_minutes if self._plan_on else self._min_off_minutes
        elapsed = (now - self._plan_on_since).total_seconds() / 60
        remaining = math.ceil(max(0.0, minimum - elapsed) / interval)
        cycle["initial_pump_on"] = self._plan_on
        cycle["initial_mode_steps"] = max(
            0, (n_on if self._plan_on else n_off) - remaining
        )
        return cycle

    def _plan_on_advice(
        self, pump_on: list[bool], step_starts: list[datetime], now: datetime
    ) -> tuple[bool | None, datetime | None, datetime | None]:
        """(advice now, when the plan next changes it, held until).

        The published advice for a plan-driven pump never changes before
        the run or pause minimum has passed, even when a re-plan within a
        step (a first step shorter than a full period) would allow it.
        """
        if not pump_on:
            return None, None, None
        advice = pump_on[0]
        hold_until: datetime | None = None
        if self._plan_on is not None and self._plan_on_since is not None:
            minimum = self._min_run_minutes if self._plan_on else self._min_off_minutes
            until = self._plan_on_since + timedelta(minutes=minimum)
            if now < until:
                advice = self._plan_on
                hold_until = until
        if advice != self._plan_on:
            self._plan_on = advice
            self._plan_on_since = now
            minimum = self._min_run_minutes if advice else self._min_off_minutes
            hold_until = now + timedelta(minutes=minimum) if minimum > 0 else None
        change_at = next(
            (
                start
                for on, start in zip(pump_on[1:], step_starts[1:], strict=False)
                if on != advice
            ),
            None,
        )
        return advice, change_at, hold_until

    async def _async_update_data(self) -> dict[str, Any]:
        """Run one optimization cycle."""
        heat_data = self.heat_coordinator.data
        if not heat_data:
            raise _update_failed("no_heat_data")
        weather_data = self.heat_coordinator.weather_coordinator.data
        if not weather_data:
            raise _update_failed("no_weather_data_for_optimization")

        prices, price_starts, interval = self._read_prices()
        now = dt_util.utcnow()
        step_starts, durations = self._build_steps(price_starts, interval, now)
        if not step_starts:
            raise _update_failed(
                "price_data_extraction_failed",
                translation_placeholders={"sensor": str(self._price_sensor)},
            )
        self._schedule_boundary_refresh(
            step_starts[1]
            if len(step_starts) > 1
            else step_starts[0] + timedelta(hours=durations[0])
        )

        def align(values: list[float], start: datetime, minutes: float) -> list[float]:
            return resample_to_steps(values, start, minutes, step_starts, durations)

        # Prices: extend the last known price over any synthesized periods.
        price_series = align(prices, price_starts[0], interval)
        price_series += [prices[-1]] * (len(step_starts) - len(price_series))

        feed_in: list[float] | None = None
        feed_in_raw = self._read_feed_in_prices()
        if feed_in_raw is not None:
            fi_prices, fi_starts, fi_interval = feed_in_raw
            feed_in = align(fi_prices, fi_starts[0], fi_interval)

        forecast_start: datetime = weather_data["forecast_start_utc"]
        outdoor = align(
            hourly_means(weather_data["temperature_forecast"]), forecast_start, 60
        )
        humidity = align(
            hourly_means(weather_data.get("humidity_forecast") or []),
            forecast_start,
            60,
        )
        # The heat data may still describe the previous hour's forecast.
        heat_start: datetime = heat_data.get("forecast_start_utc", forecast_start)
        solar = align(heat_data.get("solar_gain_forecast") or [], heat_start, 60)
        config = self.heat_coordinator.effective_config()
        pv = pv_surplus(
            align(heat_data.get("pv_production_forecast") or [], heat_start, 60),
            float(config.get(CONF_HOUSE_BASE_LOAD_W, DEFAULT_HOUSE_BASE_LOAD_W))
            / 1000.0,
            self._zone_count,
        )
        weather = weather_now(weather_data, now)
        if not outdoor or weather is None:
            raise _update_failed("no_weather_data_for_optimization")

        indoor_temp = float(heat_data["indoor_temperature"])
        self._last_heat_indoor = indoor_temp
        self._last_heat_source = heat_data.get("indoor_temperature_source")
        floors = await self._comfort_floors(config, step_starts, durations)
        initial_mass: float | None = None
        if self._mass is not None:
            self._update_mass(now)
            initial_mass = self._mass.mass_temp
        indoor_is_measured = (
            heat_data.get("indoor_temperature_source") == INDOOR_SOURCE_SENSOR
        )
        result = await self.hass.async_add_executor_job(
            self._optimize,
            config,
            indoor_temp,
            outdoor,
            price_series,
            solar,
            pv,
            feed_in,
            humidity,
            durations,
            interval,
            floors,
            self._pump_cycle(interval, now),
            initial_mass,
            self._ramp_steps(interval, now),
            indoor_is_measured,
        )
        opt: ThermalOptimizationResult = result["result"]
        building: BuildingConfig = result["building"]

        new_offset = opt.offsets[0] if opt.offsets else 0
        if new_offset != self._current_offset:
            self._offset_changed_at = now
        self._current_offset = new_offset

        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        self._track_accuracy(
            now=now,
            indoor_temp=indoor_temp,
            indoor_is_measured=indoor_is_measured,
            opt=opt,
            durations=durations,
            outdoor=outdoor,
            solar=solar,
        )
        self._record_operating_point(
            indoor_temp=indoor_temp,
            indoor_is_measured=indoor_is_measured,
            outdoor_temp=weather.outdoor,
            humidity=weather.humidity,
            power_kw=power_kw,
        )
        await self._maybe_record_calibration_sample(
            indoor_temp=indoor_temp,
            indoor_is_measured=indoor_is_measured,
            outdoor_temp=weather.outdoor,
            solar_gain_kw=float(heat_data.get("solar_gain", 0.0)),
            supply_temp=self._measured_supply_temp()
            or (opt.supply_temps[0] if opt.supply_temps else None),
            power_kw=power_kw,
            now=now,
        )

        mass = building.thermal_mass_kwh_per_k
        solar_kw = [v * building.solar_factor for v in solar]

        def stored_kwh(mass_temp: float, i: int) -> float:
            """Heat in the mass above what holds the air at comfort_min."""
            floor = building.mass_temp_for_air(
                building.comfort_min,
                outdoor_temp=outdoor[min(i, len(outdoor) - 1)],
                solar_gain_kw=solar_kw[i] if i < len(solar_kw) else 0.0,
            )
            return round((mass_temp - floor) * mass, 3)

        if self._mass is not None and self._mass.mass_temp is not None:
            mass_now = self._mass.mass_temp
        else:
            mass_now = building.mass_temp_for_air(
                indoor_temp,
                outdoor_temp=outdoor[0],
                solar_gain_kw=solar_kw[0] if solar_kw else 0.0,
            )

        self._update_calibration_issue()
        self._update_cop_model_issue(self.measured_cop_ratio())
        hold_until: datetime | None = None
        if self._pump_follows_plan:
            plan_on, plan_change_at, hold_until = self._plan_on_advice(
                opt.pump_on, step_starts, now
            )
        else:
            plan_on, plan_change_at = _plan_run_advice(
                opt.electrical_power_kw, step_starts, self._idle_power_threshold_kw
            )
        if not self._advice_log or self._advice_log[-1][1] != plan_on:
            self._advice_log.append((now.isoformat(), plan_on))
        data: dict[str, Any] = {
            "offset": self._current_offset,
            "offsets": opt.offsets,
            "pump_on": opt.pump_on,
            "supply_temps": opt.supply_temps,
            "indoor_temps": opt.indoor_temps,
            "thermal_power_kw": opt.thermal_power_kw,
            "electrical_power_kw": opt.electrical_power_kw,
            "cop": opt.cop,
            "cost_eur": opt.cost_eur,
            "total_cost_eur": opt.total_cost_eur,
            "baseline_supply_temps": opt.baseline_supply_temps,
            "baseline_indoor_temps": opt.baseline_indoor_temps,
            "baseline_cop": opt.baseline_cop,
            "baseline_cost_eur": opt.baseline_cost_eur,
            "baseline_total_cost_eur": opt.baseline_total_cost_eur,
            "cost_savings_eur": opt.cost_savings_eur,
            "comfort_deficit_kh": opt.comfort_deficit_kh,
            "baseline_comfort_deficit_kh": opt.baseline_comfort_deficit_kh,
            "shadow_price_eur_per_kwh": opt.shadow_price_eur_per_kwh,
            "prices": [round(p, 5) for p in price_series],
            "feed_in_prices": (
                [round(p, 5) for p in feed_in[: len(opt.offsets)]] if feed_in else None
            ),
            "pv_surplus_kw": [round(v, 3) for v in pv[: len(opt.offsets)]],
            "outdoor_forecast": [round(t, 1) for t in outdoor],
            "step_start_times": [s.isoformat() for s in step_starts],
            "step_durations_hours": [round(d, 4) for d in durations],
            "step_minutes": interval,
            "initial_indoor_temp": indoor_temp,
            "comfort_min": building.comfort_min,
            "comfort_max": building.comfort_max,
            "comfort_mins": (
                floors[: len(opt.indoor_temps)]
                if floors
                else [building.comfort_min] * len(opt.indoor_temps)
            ),
            "buffer_kwh": stored_kwh(mass_now, 0),
            "buffer_forecast_kwh": [
                stored_kwh(t, i + 1) for i, t in enumerate(opt.mass_temps)
            ],
            "mass_temp": round(mass_now, 3),
            "mass_temps": opt.mass_temps,
            "mass_model": self.mass_model_summary(config),
            "building_ua_w_per_k": round(building.ua_w_per_k, 1),
            "building_thermal_mass_kwh_per_k": round(mass, 2),
            "building_time_constant_hours": round(building.time_constant_hours, 1),
            "internal_gain_kw": round(building.internal_gain_kw, 3),
            "emitter_nominal_power_kw": result["emitter_nominal_power_kw"],
            "heatpump_max_thermal_power_kw": result["heatpump_max_thermal_power_kw"],
            "solar_factor": round(building.solar_factor, 2),
            "calibration": self.calibration_summary(config),
            "model_accuracy": self.accuracy_summary(now),
            "heat_pump_power_kw": power_kw,
            "heat_pump_actively_running": (
                power_kw > self._idle_power_threshold_kw
                if power_kw is not None
                else None
            ),
            "heat_pump_plan_on": plan_on,
            "heat_pump_control_follows_plan": self._pump_follows_plan,
            **self._take_plan_adherence(),
            "heat_pump_plan_hold_until": (
                hold_until.isoformat() if hold_until else None
            ),
            "heat_pump_plan_change_at": (
                plan_change_at.isoformat() if plan_change_at else None
            ),
            "heat_pump_plan_change_minutes": (
                round((plan_change_at - now).total_seconds() / 60)
                if plan_change_at
                else None
            ),
            "timestamp": now,
        }
        # The surplus adjustment carries over to the new plan: resetting it
        # here dropped the real-time offset to the plan every 15 minutes.
        if (action := self._realtime_action(data)) is not None:
            data["realtime"] = action
        self._log_offset(data)
        return data

    def _measured_supply_temp(self) -> float | None:
        """Measured supply temperature, if a sensor is configured and valid."""
        return read_temperature_c(
            self.hass,
            self.config.get(CONF_SUPPLY_TEMPERATURE_SENSOR),
            WATER_TEMPERATURE_RANGE,
        )

    def _measured_return_temp(self) -> float | None:
        """Measured return temperature, if a sensor is configured and valid."""
        return read_temperature_c(
            self.hass,
            self.config.get(CONF_RETURN_TEMPERATURE_SENSOR),
            WATER_TEMPERATURE_RANGE,
        )

    def _measured_water_delta_t(self, supply: float) -> float | None:
        """Measured supply-return spread, if a return sensor gives a plausible one."""
        return_temp = self._measured_return_temp()
        if return_temp is None:
            return None
        spread = (
            supply
            - return_temp
            + delta_t_correction_k(
                self.config,
                (supply + return_temp) / 2,
                self.learned_delta_t_correction(),
            )
        )
        return spread if 0.0 < spread <= MAX_WATER_DELTA_T else None

    def building_config(self, config: dict[str, Any]) -> BuildingConfig:
        """The building model in use: one node or with the mass-air
        parameters (`mass_parameters`)."""
        building = self._one_node_building(config)
        if self._mass_model_enabled():
            coupling, _source, solar_factor = self.mass_parameters(config, building)
            building.air_coupling_kw_per_k = coupling
            if solar_factor is not None:
                building.solar_factor = solar_factor
            building.ua_w_per_k *= self.learned_ua_scale(config)
        return building

    def learned_ua_scale(self, config: dict[str, Any]) -> float:
        """Multiplier on the label-based UA learned by the mass model.

        Used with the learned coupling (as the solar factor is); 1.0 with a
        configured coupling, without a fit, or when one node predicts better.
        """
        fit = self._mass.fit if self._mass else None
        if (
            config.get(CONF_AIR_COUPLING)
            or self._signature_usable()
            or fit is None
            or fit.ua_scale is None
            or fit.mae_k >= fit.one_node_mae_k
        ):
            return 1.0
        return fit.ua_scale

    def _one_node_building(self, config: dict[str, Any]) -> BuildingConfig:
        """Label-based building model, replaced by the calibration when applied."""
        building = BuildingConfig.from_config(config)
        calibration = self._calibration
        if (
            self._building_fit_usable()
            and calibration is not None
            and calibration.fit is not None
        ):
            fit = calibration.fit
            building.ua_w_per_k = fit.ua_w_per_k
            building.thermal_mass_kwh_per_k = fit.thermal_mass_kwh_per_k
            building.internal_gain_kw = fit.internal_gain_kw
            building.solar_factor = fit.solar_factor
            building.time_constant_hours = fit.time_constant_hours
        signature = self._signature.fit
        if self._signature_usable() and signature is not None:
            building.ua_w_per_k = signature.ua_w_per_k
            building.internal_gain_kw = signature.internal_gain_kw
            building.solar_factor = signature.solar_factor
            building.time_constant_hours = building.thermal_mass_kwh_per_k / (
                signature.ua_w_per_k / 1000.0
            )
        return building

    # ------------------------------------------------------------------
    # Mass-air building model
    # ------------------------------------------------------------------

    def _building_fit_usable(self) -> bool:
        """Whether the applied building fit replaces the label model.

        Not with the mass-air model or underfloor heating, see
        `_short_windows_apply`. The COP scale and the emitter curve still apply.
        """
        calibration = self._calibration
        return (
            self.calibration_mode() == MODE_APPLY
            and self._calibration_allowed
            and calibration is not None
            and calibration.ready
            and calibration.fit is not None
            and self._short_windows_apply()
        )

    def _short_windows_apply(self) -> bool:
        """Whether short observation windows can describe the building.

        They model the room air as one node. With underfloor heating most of
        a window's heat goes into the screed, and the mass-air model heats
        the mass, not the air: there the energy signature carries the
        building model.
        """
        emitter = self.heat_coordinator.effective_config().get(
            CONF_EMITTER_TYPE, DEFAULT_EMITTER_TYPE
        )
        return not self._mass_model_enabled() and emitter != EMITTER_UNDERFLOOR

    def _mass_model_enabled(self) -> bool:
        return self.config.get(CONF_BUILDING_MODEL) == BUILDING_MODEL_MASS_AIR

    def mass_parameters(
        self, config: dict[str, Any], building: BuildingConfig
    ) -> tuple[float, str, float | None]:
        """(coupling kW/K, source, solar factor or None) of the mass model.

        A set coupling wins. Otherwise the learned fit, also when it is not
        clearly better than one node: then it is still the best evidence,
        and when one node predicts better the coupling is 0 - one node.
        Before any fit: 55 W/K per m² floor.
        """
        configured = config.get(CONF_AIR_COUPLING)
        if configured:
            return float(configured), "configured", None
        fit = self._mass.fit if self._mass else None
        if fit is not None:
            if fit.mae_k < fit.one_node_mae_k:
                return fit.coupling_kw_per_k, "learned", fit.solar_factor
            return 0.0, "learned_one_node", None
        return (
            building.area_m2 * DEFAULT_AIR_COUPLING_W_PER_M2_K / 1000.0,
            "default",
            None,
        )

    def _measured_heat_kw(self) -> float | None:
        """Measured heat now (thermal power, heat meter rate, or flow)."""
        return measured_heat_kw(
            self.hass,
            self.config,
            self._heat_counter,
            dt_util.utcnow(),
            self.learned_delta_t_correction(),
        )

    def _heat_from_flow(self) -> bool:
        """Heat is computed from flow and the supply-return spread."""
        return bool(
            not self.config.get(CONF_HEAT_PUMP_THERMAL_POWER_SENSOR)
            and not self.config.get(CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR)
            and self.config.get(CONF_FLOW_SENSOR)
            and self.config.get(CONF_SUPPLY_TEMPERATURE_SENSOR)
            and self.config.get(CONF_RETURN_TEMPERATURE_SENSOR)
        )

    def learned_delta_t_correction(self) -> Callable[[float], float] | None:
        """The learned supply-return correction, when calibration is applied."""
        calibration = self._calibration
        if (
            not self._calibration_applied()
            or calibration is None
            or calibration.offset_fit is None
        ):
            return None
        return calibration.offset_fit.correction

    @callback
    def _handle_offset_reading(self, event: Event[EventStateChangedData]) -> None:
        """Feed the sensor-offset learner on every flow/temperature reading."""
        calibration = self._calibration
        if (
            calibration is None
            or self.calibration_mode() == MODE_OFF
            or not self._calibration_allowed
        ):
            return
        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        run = self._offset_learner.update(
            dt_util.utcnow(),
            compressor_running=(
                None if power_kw is None else power_kw > self._idle_power_threshold_kw
            ),
            flow=read_flow_l_per_min(self.hass, self.config.get(CONF_FLOW_SENSOR)),
            supply=self._measured_supply_temp(),
            return_temp=self._measured_return_temp(),
        )
        if run is not None:
            calibration.record_offset_run(run)
            self.hass.async_create_task(calibration.async_save())

    def _current_heat_kw(self, outdoor_temp: float, supply: float | None) -> float:
        """Heat the heat pump delivers now: measured, else power x COP.

        Measured heat is negative during a defrost (heat drawn from the
        water) and kept so: about 0.4 kWh per defrost, 3-10 % of the heat in
        frosty weather, which the mass history would otherwise count as
        delivered and the learned heat loss would absorb.
        """
        heat = self._measured_heat_kw()
        if heat is not None:
            return heat
        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        if power_kw is None or power_kw <= self._idle_power_threshold_kw:
            return 0.0
        if supply is None:
            return 0.0
        cop = HeatPumpConfig.from_config(self.config).cop_at(
            supply_temp=supply, outdoor_temp=outdoor_temp
        )
        return power_kw * cop * self._modelled_heat_scale()

    @callback
    def _handle_mass_tick(self, now: datetime) -> None:
        now = dt_util.utcnow()
        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        self._track_plan_adherence(now, power_kw)
        self._record_cop_window(now, power_kw)
        self._learn_gas_output(now)
        self._update_signature(now)
        self._update_mass(now)

    def _track_plan_adherence(self, now: datetime, power_kw: float | None) -> None:
        """Count whether the heat pump does what the current plan says.

        Plan-driven pump: running exactly when the plan says on. Own
        thermostat: not running, or running at the planned supply (with the
        real-time adjustment) within `PLAN_SUPPLY_TOLERANCE_K`; without a
        supply sensor that cannot be checked and counts as unverified.
        """
        last, self._plan_tick = self._plan_tick, now
        data = self.data
        if last is None or not data or power_kw is None:
            return
        seconds = (now - last).total_seconds()
        if not 0 < seconds <= 300:
            return
        running = power_kw > self._idle_power_threshold_kw
        followed: bool | None
        if self._pump_follows_plan:
            plan_on = data.get("heat_pump_plan_on")
            followed = None if plan_on is None else running == bool(plan_on)
        elif not running:
            followed = True
        else:
            supply = self._measured_supply_temp()
            supplies = data.get("supply_temps") or []
            if supply is None or not supplies:
                followed = None
            else:
                planned = float(supplies[0])
                offset = int(data.get("offset") or 0)
                effective = int(
                    (data.get("realtime") or {}).get("effective_offset", offset)
                )
                low = min(planned, planned + effective - offset)
                high = max(planned, planned + effective - offset)
                followed = (
                    low - PLAN_SUPPLY_TOLERANCE_K
                    <= supply
                    <= high + PLAN_SUPPLY_TOLERANCE_K
                )
        if followed is None:
            self._plan_unverified_s += seconds
            return
        self._plan_checked_s += seconds
        if followed:
            self._plan_followed_s += seconds

    def _take_plan_adherence(self) -> dict[str, Any]:
        """Plan adherence since the previous run (for the savings total),
        then start counting afresh."""
        checked, followed, unverified = (
            self._plan_checked_s,
            self._plan_followed_s,
            self._plan_unverified_s,
        )
        self._plan_checked_s = self._plan_followed_s = self._plan_unverified_s = 0.0
        total = checked + unverified
        return {
            # None: nothing observed (no power reading) - nothing to book.
            "plan_followed_fraction": (
                round((followed + unverified) / total, 4) if total > 0 else None
            ),
            "plan_unverified_fraction": (
                round(unverified / total, 4) if total > 0 else None
            ),
        }

    def _record_cop_window(self, now: datetime, power_kw: float | None) -> None:
        """Feed the COP window; record a finished window as a COP sample."""
        calibration = self._calibration
        weather = weather_now(self.heat_coordinator.weather_coordinator.data, now)
        if (
            calibration is None
            or self.calibration_mode() == MODE_OFF
            or not self._calibration_allowed
            or weather is None
            or not heat_is_measured(self.config)
        ):
            return
        result = self._cop_window.update(
            now,
            running=power_kw is not None and power_kw >= self._min_running_power_kw,
            heat_kw=self._measured_heat_kw(),
            power_kw=power_kw,
            outdoor_temp=weather.outdoor,
            supply_temp=self._measured_supply_temp(),
            humidity=weather.humidity,
            excluded=self._active_exclusion() is not None,
        )
        if result is None:
            return
        outdoor_m, supply_m, humidity_m, cop, hours = result
        calibration.record_cop_sample(
            CopSample(
                outdoor_temp=outdoor_m,
                supply_temp=supply_m,
                defrost_factor=self._defrost_factor(outdoor_m, humidity_m),
                cop=cop,
                hours=hours,
            ),
            self.cop_prior(),
        )
        self.hass.async_create_task(calibration.async_save())

    def _defrost_factor(self, outdoor: float, humidity: float) -> float:
        """The configured defrost model's COP factor."""
        return calculate_defrost_factor(
            outdoor,
            humidity,
            defrost_free_threshold=float(
                self.config.get(
                    CONF_DEFROST_FREE_THRESHOLD, DEFAULT_DEFROST_FREE_THRESHOLD
                )
            ),
            defrost_cold_threshold=float(
                self.config.get(
                    CONF_DEFROST_COLD_THRESHOLD, DEFAULT_DEFROST_COLD_THRESHOLD
                )
            ),
            defrost_base_penalty=float(
                self.config.get(CONF_DEFROST_BASE_PENALTY, DEFAULT_DEFROST_BASE_PENALTY)
            ),
            defrost_min_cop_multiplier=float(
                self.config.get(
                    CONF_DEFROST_MIN_COP_MULTIPLIER,
                    DEFAULT_DEFROST_MIN_COP_MULTIPLIER,
                )
            ),
        )

    def _signature_prior(self) -> SignaturePrior:
        """The label model the energy signature is pulled towards."""
        building = BuildingConfig.from_config(self.heat_coordinator.effective_config())
        return SignaturePrior(
            ua_w_per_k=building.ua_w_per_k,
            internal_gain_kw=building.internal_gain_kw,
            solar_factor=building.solar_factor,
            thermal_mass_kwh_per_k=building.thermal_mass_kwh_per_k,
            area_m2=building.area_m2,
        )

    def _signature_usable(self) -> bool:
        """Whether the energy signature replaces UA, internal gains and the
        solar factor of the building model."""
        fit = self._signature.fit
        return (
            self.calibration_mode() == MODE_APPLY
            and self._calibration_allowed
            and fit is not None
            and fit.usable
        )

    def _signature_summary(self) -> dict[str, Any]:
        """The energy signature in the calibration attributes."""
        fit = self._signature.fit
        result: dict[str, Any] = {
            "signature_days": len(self._signature.days),
            "signature_days_needed": SIGNATURE_MIN_DAYS,
            "signature_rejected_days": dict(self._signature.rejected),
            "signature_used": self._signature_usable(),
        }
        if fit is not None:
            result |= {
                "signature_ua_w_per_k": round(fit.ua_w_per_k, 1),
                "signature_internal_gain_w": round(fit.internal_gain_kw * 1000.0),
                "signature_solar_factor": round(fit.solar_factor, 3),
                "signature_r_squared": round(fit.r_squared, 3),
                "signature_delta_t_spread_k": round(fit.delta_t_spread, 2),
                "signature_mean_abs_error_kwh": round(fit.mean_abs_error_kwh, 1),
                "signature_reason": fit.reason,
            }
        return result

    def _update_signature(self, now: datetime) -> None:
        """Add one minute to today's heat balance; refit at a day change."""
        heat_data = self.heat_coordinator.data
        weather = weather_now(self.heat_coordinator.weather_coordinator.data, now)
        if (
            not heat_data
            or weather is None
            or heat_data.get("indoor_temperature_source") != INDOOR_SOURCE_SENSOR
        ):
            return
        outdoor = weather.outdoor
        supply = self._measured_supply_temp()
        closed = self._signature.tick(
            now,
            dt_util.as_local(now).date(),
            heat_kw=self._current_heat_kw(outdoor, supply) + self._gas_boiler_heat_kw(),
            indoor=float(heat_data["indoor_temperature"]),
            outdoor=outdoor,
            solar_kw=float(heat_data.get("solar_gain", 0.0)),
            excluded=self._active_exclusion() is not None,
        )
        if closed is not None:
            self._signature.refit(self._signature_prior())
        if self._signature_save is not None:
            if closed is not None:
                self._signature_save.request_soon(now, self._signature_data)
            else:
                self._signature_save.request(now, self._signature_data)

    def _signature_data(self) -> dict[str, Any]:
        return self._signature.as_dict()

    def _update_mass(self, now: datetime) -> None:
        """Advance the mass observer on the measured air; learn when due."""
        mass = self._mass
        heat_data = self.heat_coordinator.data
        weather = weather_now(self.heat_coordinator.weather_coordinator.data, now)
        if (
            mass is None
            or not heat_data
            or weather is None
            or heat_data.get("indoor_temperature_source") != INDOOR_SOURCE_SENSOR
        ):
            return
        outdoor = weather.outdoor
        supply = self._measured_supply_temp()
        if supply is None and self.data and self.data.get("supply_temps"):
            supply = float(self.data["supply_temps"][0])
        config = self.heat_coordinator.effective_config()
        building = self.building_config(config)
        mass.update(
            now,
            building,
            air=float(heat_data["indoor_temperature"]),
            outdoor=outdoor,
            solar_kw=float(heat_data.get("solar_gain", 0.0)),
            heat_kw=self._current_heat_kw(outdoor, supply) + self._gas_boiler_heat_kw(),
            power_kw=read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION)),
            supply=self._measured_supply_temp(),
            # Open window, fireplace, tap water: the observer follows the
            # air through it, the coupling fit leaves it out.
            excluded=self._active_exclusion() is not None,
        )
        due = mass.fitted_at is None or now - mass.fitted_at >= MASS_LEARN_INTERVAL
        if due and not self._mass_learning:
            self._mass_learning = True
            # Learn against the one-node parameters, not the last fit.
            self.hass.async_create_task(
                self._learn_air_coupling(now, self._one_node_building(config))
            )

    def measured_cop_ratio(self) -> float | None:
        """Measured / modelled COP over the history (heat measured only)."""
        if self._mass is None or not heat_is_measured(self.config):
            return None
        return measured_cop_ratio(
            list(self._mass.history),
            HeatPumpConfig.from_config(self.config),
            self._min_running_power_kw,
        )

    def _update_cop_model_issue(self, ratio: float | None) -> None:
        """Point out a COP model far from the measured COP."""
        issue_id = f"cop_model_mismatch_{self.zone_id}"
        low, high = COP_RATIO_PLAUSIBLE
        if ratio is not None and not low <= ratio <= high:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="cop_model_mismatch",
                translation_placeholders={"ratio": f"{ratio:.2f}"},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    def mass_validation(self) -> dict[str, Any] | None:
        """History and logs to validate the models offline (diagnostics)."""
        if self._mass is None:
            return None
        return {
            "mass_temp": self._mass.mass_temp,
            "history_interval_minutes": 5,
            "history_columns": [
                "air",
                "outdoor",
                "solar_kw",
                "heat_kw",
                "power_kw",
                "supply",
                "excluded",
            ],
            "history_end": (
                self._mass.last_bucket_time.isoformat()
                if self._mass.last_bucket_time
                else None
            ),
            "history": self._mass.history_rows(),
            "plan_advice_changes": list(self._advice_log),
            "realtime_adjustments": list(self._realtime_log),
            "offset_changes": list(self._offset_log),
        }

    async def _learn_air_coupling(
        self, now: datetime, building: BuildingConfig
    ) -> None:
        mass = self._mass
        try:
            if mass is None:
                return
            building.air_coupling_kw_per_k = 0.0
            # With the energy signature applied the UA is known; the mass
            # model then only learns the dynamics.
            ua_scales = (1.0,) if self._signature_usable() else UA_SCALE_GRID
            fit = await self.hass.async_add_executor_job(
                fit_air_coupling, list(mass.history), building, ua_scales
            )
            mass.set_fit(now, fit)
        finally:
            self._mass_learning = False

    def mass_model_summary(self, config: dict[str, Any]) -> dict[str, Any] | None:
        """What the mass-air model uses and has learned.

        Learned in every zone, also while the one-node model is in use: the
        accepted fit then says the mass-air model would predict better.
        """
        if self._mass is None:
            return None
        enabled = self._mass_model_enabled()
        building = BuildingConfig.from_config(config)
        coupling, source, solar_factor = self.mass_parameters(config, building)
        fit = self._mass.fit
        return {
            "enabled": enabled,
            "air_coupling_kw_per_k": round(coupling, 2) if enabled else None,
            "source": source if enabled else None,
            "history_hours": round(len(self._mass.history) * 5 / 60, 1),
            "solar_factor": solar_factor if enabled else None,
            "learned_kw_per_k": fit.coupling_kw_per_k if fit else None,
            "learned_solar_factor": fit.solar_factor if fit else None,
            "learned_ua_scale": fit.ua_scale if fit else None,
            "ua_scale": self.learned_ua_scale(config) if enabled else None,
            "learned_mae_k": fit.mae_k if fit else None,
            "one_node_mae_k": fit.one_node_mae_k if fit else None,
            "learned_accepted": fit.accepted if fit else None,
            "learned_at": (
                self._mass.fitted_at.isoformat() if self._mass.fitted_at else None
            ),
            "measured_cop_ratio": (
                None
                if (ratio := self.measured_cop_ratio()) is None
                else round(ratio, 2)
            ),
        }

    def _calibration_applied(self) -> bool:
        return (
            self.calibration_mode() == MODE_APPLY
            and self._calibration_allowed
            and self._calibration is not None
        )

    def _prior_emitter(self, config: dict[str, Any]) -> EmitterConfig:
        """Emitter sized to the label-based building (the calibration prior)."""
        _min_supply, max_supply, min_outdoor, _max_outdoor = self._curve()
        return EmitterConfig.sized_to_building(
            BuildingConfig.from_config(config),
            design_outdoor_temp=min_outdoor,
            design_supply_temp=max_supply,
            emitter_type=str(config.get(CONF_EMITTER_TYPE, DEFAULT_EMITTER_TYPE)),
        )

    def emitter_config(
        self, config: dict[str, Any], building: BuildingConfig
    ) -> EmitterConfig:
        """Emitter curve: learned when applied and usable, else sized to the building."""
        calibration = self._calibration
        if (
            self._calibration_applied()
            and calibration is not None
            and calibration.emitter_fit is not None
            and calibration.emitter_fit.usable_with(self._calibration_settings)
        ):
            fit = calibration.emitter_fit
            scale = self._modelled_heat_scale()
            return EmitterConfig(
                exponent=fit.exponent,
                nominal_delta_t=fit.nominal_delta_t,
                nominal_power_kw=fit.nominal_power_kw * scale,
                water_delta_t=fit.water_delta_t,
            )
        _min_supply, max_supply, min_outdoor, _max_outdoor = self._curve()
        return EmitterConfig.sized_to_building(
            building,
            design_outdoor_temp=min_outdoor,
            design_supply_temp=max_supply,
            emitter_type=str(config.get(CONF_EMITTER_TYPE, DEFAULT_EMITTER_TYPE)),
        )

    def _modelled_heat_scale(self) -> float:
        """Factor from modelled (P x COP) heat to real heat, when known.

        1 when heat is measured by a thermal sensor. Otherwise the COP scale
        the building fit learned from gas-meter periods (1 without them).
        """
        calibration = self._calibration
        if heat_is_measured(self.config):
            return 1.0
        if (
            self._calibration_applied()
            and calibration is not None
            and calibration.ready
            and calibration.fit is not None
        ):
            return calibration.fit.cop_scale
        return 1.0

    def cop_prior(self) -> tuple[float, float, float]:
        """Configured COP curve with the compensation factor folded in."""
        hp = HeatPumpConfig.from_config(self.config)
        comp = hp.cop_compensation_factor
        return (
            hp.base_cop_at_35 * comp,
            hp.outdoor_temp_coefficient * comp,
            hp.k_factor * comp,
        )

    def heatpump_config(
        self, config: dict[str, Any], emitter: EmitterConfig
    ) -> HeatPumpConfig:
        """COP curve: measured fit, else configured x learned scale."""
        # The fallback capacity is derived from the emitter's design point,
        # so it holds at the curve's design outdoor temperature.
        heatpump = HeatPumpConfig.from_config(
            config,
            max_thermal_power_kw=emitter.nominal_power_kw * self._heatpump_headroom,
            fallback_rating_temp=self._curve()[2],
        )
        calibration = self._calibration
        if not self._calibration_applied() or calibration is None:
            return heatpump
        if calibration.cop_fit is not None and calibration.cop_fit.usable_with(
            self._calibration_settings
        ):
            heatpump.base_cop_at_35 = calibration.cop_fit.base_cop
            heatpump.outdoor_temp_coefficient = calibration.cop_fit.outdoor_coefficient
            heatpump.k_factor = calibration.cop_fit.k_factor
            heatpump.cop_compensation_factor = 1.0
        else:
            heatpump.cop_compensation_factor *= self._modelled_heat_scale()
        return heatpump

    def _gas_heat_from_meter(self) -> bool:
        """Whether calibration windows take the boiler's heat from the gas
        meter: only without a heat power sensor or heating signal.

        A gas meter also counts tap water and cooking; with a signal the
        window takes the boiler heat while the signal was on (signal x
        output, the output learned from the meter), so a shower in a window
        on the heat pump is not mistaken for space heating.
        """
        return bool(
            self.config.get(CONF_GAS_METER_SENSOR)
            and not self.config.get(CONF_GAS_BOILER_HEAT_POWER_SENSOR)
            and not self.config.get(CONF_GAS_BOILER_HEATING_SENSOR)
        )

    def _dhw_active(self) -> bool:
        sensor = self.config.get(CONF_DHW_ACTIVE_SENSOR)
        state = self.hass.states.get(sensor) if sensor else None
        return state is not None and state.state == "on"

    def _gas_boiler_output_kw(self) -> tuple[float, str]:
        """The boiler's heat output while it heats: learned from the gas
        meter once there is enough of it, else the configured value."""
        configured = float(
            self.config.get(
                CONF_GAS_BOILER_HEAT_OUTPUT_KW, DEFAULT_GAS_BOILER_HEAT_OUTPUT_KW
            )
        )
        return self._gas_output.output_kw(configured)

    def _gas_boiler_heat_kw(self) -> float:
        """Heat the gas boiler puts into the space heating now (kW).

        Without this a gas run warms the house with no heat in the model:
        the mass estimate lags (a negative buffer right after heating on
        gas) and the learned heat loss comes out too low.
        """
        return gas_boiler_heat_kw(
            self.hass,
            power_sensor=self.config.get(CONF_GAS_BOILER_HEAT_POWER_SENSOR),
            heating_sensor=self.config.get(CONF_GAS_BOILER_HEATING_SENSOR),
            dhw_on=self._dhw_active(),
            output_kw=self._gas_boiler_output_kw()[0],
        )

    def _learn_gas_output(self, now: datetime) -> None:
        """Learn the boiler output from gas meter steps and heating time
        (only with a heating signal, a gas meter and no power sensor)."""
        heating_sensor = self.config.get(CONF_GAS_BOILER_HEATING_SENSOR)
        if (
            not heating_sensor
            or not self.config.get(CONF_GAS_METER_SENSOR)
            or self.config.get(CONF_GAS_BOILER_HEAT_POWER_SENSOR)
        ):
            return
        dhw = self._dhw_active()
        changed = self._gas_output.tick(
            now,
            heating=heating_signal_on(self.hass, heating_sensor) and not dhw,
            dhw=dhw,
            counter_kwh=self._gas_heat_counter_kwh(),
        )
        if changed and self._gas_output_store is not None:
            self._gas_output_store.async_delay_save(self._gas_output.as_dict, 60)
            self._gas_output_unsaved = True

    def _gas_boiler_heat_summary(self) -> dict[str, Any]:
        """Where the gas boiler's heat in the building model comes from."""
        if self.config.get(CONF_GAS_BOILER_HEAT_POWER_SENSOR):
            return {"gas_boiler_heat_source": SOURCE_SENSOR}
        if not self.config.get(CONF_GAS_BOILER_HEATING_SENSOR):
            return {"gas_boiler_heat_source": SOURCE_NONE}
        output, source = self._gas_boiler_output_kw()
        return {
            "gas_boiler_heat_source": source,
            "gas_boiler_output_kw": round(output, 2),
            "gas_boiler_output_learned_hours": round(self._gas_output.learned_hours, 1),
        }

    def _gas_heat_counter_kwh(self) -> float | None:
        """Cumulative heat delivered by the gas boiler, from its gas meter."""
        sensor = self.config.get(CONF_GAS_METER_SENSOR)
        state = self.hass.states.get(sensor) if sensor else None
        value = get_sensor_value(self.hass, sensor, None)
        if state is None or value is None:
            return None
        efficiency = float(
            self.config.get(CONF_GAS_BOILER_EFFICIENCY, DEFAULT_GAS_BOILER_EFFICIENCY)
        )
        unit = str(state.attributes.get("unit_of_measurement", "m³"))
        if unit == "kWh":
            return value * efficiency
        calorific = float(
            self.config.get(
                CONF_GAS_CALORIFIC_VALUE, DEFAULT_GAS_CALORIFIC_VALUE_KWH_PER_M3
            )
        )
        return value * calorific * efficiency

    def _record_operating_point(
        self,
        *,
        indoor_temp: float,
        indoor_is_measured: bool,
        outdoor_temp: float,
        humidity: float,
        power_kw: float | None,
    ) -> None:
        """Emitter sample from the current steady operating point."""
        calibration = self._calibration
        if (
            calibration is None
            or self.calibration_mode() == MODE_OFF
            or not self._calibration_allowed
            or self._active_exclusion() is not None
        ):
            return
        # COP samples come from `_record_cop_window` (summed energy); this
        # instantaneous point only feeds the emitter curve.
        measured_heat = self._measured_heat_kw()
        supply = self._measured_supply_temp()
        if supply is None or not indoor_is_measured:
            return
        heat = measured_heat
        if heat is None and power_kw is not None:
            heat = power_kw * HeatPumpConfig.from_config(self.config).cop_at(
                supply_temp=supply, outdoor_temp=outdoor_temp, humidity=humidity
            )
        if heat is None or heat < self._min_running_power_kw:
            return
        prior = self._prior_emitter(self.heat_coordinator.effective_config())
        # EN 442: the emitter sees the mean water temperature, not the supply.
        water_delta_t = self._measured_water_delta_t(supply) or prior.water_delta_t
        calibration.record_emitter_sample(
            EmitterSample(
                delta_t=supply - water_delta_t / 2 - indoor_temp,
                heat_kw=heat,
                water_delta_t=water_delta_t,
            ),
            prior_nominal_kw=prior.nominal_power_kw,
            prior_exponent=prior.exponent,
            nominal_delta_t=prior.nominal_delta_t,
        )

    def _optimize(
        self,
        config: dict[str, Any],
        indoor_temp: float,
        outdoor: list[float],
        prices: list[float],
        solar: list[float],
        pv: list[float],
        feed_in: list[float] | None,
        humidity: list[float],
        durations: list[float],
        step_minutes: int,
        floors: list[float] | None = None,
        pump_cycle: dict[str, Any] | None = None,
        initial_mass: float | None = None,
        initial_ramp_steps: int | None = None,
        indoor_is_measured: bool = False,
    ) -> dict[str, Any]:
        """Build the models and run the DP (blocking, executor)."""
        building = self.building_config(config)
        if building.area_m2 <= 0:
            raise _update_failed("missing_building_config")
        # Mass-air: what the measured air differs from the air the mass
        # implies (sensor placement, a draught, model error). The plan
        # starts from the measurement and lets the difference fade.
        air_offset = 0.0
        if initial_mass is not None and indoor_is_measured and outdoor:
            modelled = building.air_temp(
                initial_mass,
                outdoor_temp=outdoor[0],
                solar_gain_kw=(solar[0] if solar else 0.0) * building.solar_factor,
            )
            air_offset = max(
                -MAX_AIR_OFFSET_K, min(MAX_AIR_OFFSET_K, indoor_temp - modelled)
            )
        min_supply, max_supply, min_outdoor, max_outdoor = self._curve()
        emitter = self.emitter_config(config, building)
        heatpump = self.heatpump_config(config, emitter)
        horizon = min(len(outdoor), len(prices))
        result = optimize_thermal_schedule(
            building=building,
            heatpump=heatpump,
            emitter=emitter,
            outdoor_temps=outdoor[:horizon],
            prices=prices[:horizon],
            initial_indoor_temp=indoor_temp,
            solar_gain_kw=solar[:horizon] or None,
            pv_surplus_kw=pv[:horizon] or None,
            feed_in_prices=feed_in[:horizon] if feed_in else None,
            feed_in_price_fallback=float(
                config.get(CONF_FEED_IN_PRICE_FALLBACK, DEFAULT_FEED_IN_PRICE_FALLBACK)
            ),
            humidity_forecast=humidity[:horizon] or None,
            step_durations_hours=durations[:horizon],
            time_base=step_minutes,
            offset_delta_t=self._offset_delta_t(),
            offset_min=self._offset_min,
            offset_max=self._offset_max,
            water_min=min_supply,
            water_max=max_supply,
            outdoor_min=min_outdoor,
            outdoor_max=max_outdoor,
            comfort_penalty_weight=float(
                config.get(CONF_COMFORT_PENALTY_WEIGHT, DEFAULT_COMFORT_PENALTY_WEIGHT)
            ),
            cycling_penalty_weight=float(
                config.get(CONF_CYCLING_PENALTY_WEIGHT, DEFAULT_CYCLING_PENALTY_WEIGHT)
            ),
            hard_floor_penalty=float(
                config.get(CONF_HARD_FLOOR_PENALTY, DEFAULT_HARD_FLOOR_PENALTY)
            ),
            current_offset=self._current_offset,
            initial_ramp_steps=initial_ramp_steps,
            comfort_min_per_step=floors[:horizon] if floors else None,
            **(pump_cycle or {}),
            initial_mass_temp=initial_mass,
            initial_air_offset=air_offset,
        )
        return {
            "result": result,
            "building": building,
            "emitter_nominal_power_kw": round(emitter.nominal_power_kw, 2),
            "heatpump_max_thermal_power_kw": round(heatpump.max_thermal_power_kw, 2),
        }

    # ------------------------------------------------------------------
    # Thermal calibration
    # ------------------------------------------------------------------

    def calibration_mode(self) -> str:
        """The zone's calibration mode (off / observe / apply)."""
        return str(self.config.get(CONF_CALIBRATION_MODE, DEFAULT_CALIBRATION_MODE))

    def calibration_prior(self) -> Prior:
        """Label-based model values the fit is regularised towards."""
        building = BuildingConfig.from_config(self.heat_coordinator.effective_config())
        return Prior(
            ua_w_per_k=building.ua_w_per_k,
            thermal_mass_kwh_per_k=building.thermal_mass_kwh_per_k,
            internal_gain_kw=building.internal_gain_kw,
            area_m2=building.area_m2,
        )

    def _calibration_inputs_available(self) -> bool:
        return bool(self.config.get(CONF_INDOOR_TEMPERATURE_SENSOR)) and bool(
            self.config.get(CONF_POWER_CONSUMPTION) or heat_is_measured(self.config)
        )

    def calibration_status(self) -> str:
        """User-facing calibration status."""
        calibration = self._calibration
        if self.calibration_mode() == MODE_OFF:
            return STATUS_OFF
        if (
            calibration is None
            or not self._calibration_allowed
            or not self._calibration_inputs_available()
        ):
            return STATUS_UNAVAILABLE
        signature = self._signature.fit
        if signature is not None and signature.usable:
            # The daily energy signature carries the building model.
            return (
                STATUS_APPLIED
                if self.calibration_mode() == MODE_APPLY
                else STATUS_READY
            )
        if not self._short_windows_apply():
            return (
                STATUS_COLLECTING
                if len(self._signature.days) < SIGNATURE_MIN_DAYS
                else STATUS_PROVISIONAL
            )
        if calibration.sample_count < calibration.settings.min_samples_to_apply:
            return STATUS_COLLECTING
        if not calibration.ready:
            return STATUS_PROVISIONAL
        return STATUS_APPLIED if self.calibration_mode() == MODE_APPLY else STATUS_READY

    def calibration_summary(self, config: dict[str, Any]) -> dict[str, Any]:
        """Calibration results in terms a user can relate to."""
        calibration = self._calibration
        prior = self.calibration_prior()
        fit = calibration.fit if calibration else None
        samples_needed = self._calibration_settings.min_samples_to_apply
        summary: dict[str, Any] = {
            "status": self.calibration_status(),
            "mode": self.calibration_mode(),
            "sample_count": calibration.sample_count if calibration else 0,
            "samples_needed": samples_needed,
            "short_windows_used": self._short_windows_apply(),
            "progress_pct": min(
                100,
                round(
                    100
                    * (calibration.sample_count if calibration else 0)
                    / max(1, samples_needed)
                    if self._short_windows_apply()
                    else 100 * len(self._signature.days) / SIGNATURE_MIN_DAYS
                ),
            ),
            "last_result": calibration.last_result if calibration else None,
            "excluded_windows": dict(calibration.exclusions) if calibration else {},
            "heat_source": (
                "measured" if heat_is_measured(self.config) else "cop_model"
            ),
            "configured_energy_label": config.get(CONF_ENERGY_LABEL),
            "label_ua_w_per_k": round(prior.ua_w_per_k, 1),
            "label_thermal_mass_kwh_per_k": round(prior.thermal_mass_kwh_per_k, 2),
        }
        if not self._calibration_allowed:
            summary["last_result"] = RESULT_MULTI_ZONE
        # With the mass-air model the building fit is shown, not used.
        summary["building_fit_used"] = self._building_fit_usable()
        summary |= self._signature_summary()
        summary |= self._cop_and_emitter_summary(config)
        if fit is None:
            return summary
        outdoor = 5.0
        target = float(config.get("target_indoor_temp", 20.0))
        cooling_rate = (
            fit.ua_w_per_k / 1000.0 * (target - outdoor) - fit.internal_gain_kw
        ) / fit.thermal_mass_kwh_per_k
        summary |= {
            "r_squared": round(fit.r_squared, 3),
            "heating_share": round(fit.heating_share, 2),
            "plausible": fit.plausible,
            "learned_ua_w_per_k": round(fit.ua_w_per_k, 1),
            "learned_thermal_mass_kwh_per_k": round(fit.thermal_mass_kwh_per_k, 2),
            "learned_solar_factor": round(fit.solar_factor, 2),
            "learned_internal_gain_w": round(fit.internal_gain_kw * 1000.0),
            "heat_loss_vs_label_pct": round(
                100.0 * (fit.ua_w_per_k / prior.ua_w_per_k - 1.0)
            ),
            "effective_energy_label": effective_energy_label(
                fit.ua_w_per_k,
                prior.area_m2,
                str(config.get(CONF_VENTILATION_TYPE, DEFAULT_VENTILATION_TYPE)),
                float(config.get(CONF_CEILING_HEIGHT, DEFAULT_CEILING_HEIGHT)),
            ),
            "time_constant_hours": round(fit.time_constant_hours, 1),
            "cooling_rate_at_5c_k_per_h": round(cooling_rate, 2),
            "gas_windows": sum(1 for s in calibration.samples if s.gas_kw > 0.1)
            if calibration
            else 0,
            "learned_cop_scale": round(fit.cop_scale, 3),
        }
        return summary

    def _cop_and_emitter_summary(self, config: dict[str, Any]) -> dict[str, Any]:
        """Phase 2/3 results next to the configured assumptions."""
        calibration = self._calibration
        result: dict[str, Any] = {}
        base = self.cop_prior()[0]
        result["configured_cop_at_a0_w35"] = round(base, 2)
        cop_fit = calibration.cop_fit if calibration else None
        if cop_fit is not None:
            result |= {
                "cop_samples": cop_fit.sample_count,
                "cop_usable": cop_fit.usable_with(self._calibration_settings),
                "cop_reason": cop_fit.unusable_reason(self._calibration_settings),
                "learned_cop_at_a0_w35": round(cop_fit.base_cop, 2),
                "learned_k_factor": round(cop_fit.k_factor, 3),
                "learned_outdoor_coefficient": round(cop_fit.outdoor_coefficient, 3),
                "cop_fit_mean_abs_error": round(cop_fit.mean_abs_error, 2),
                "cop_vs_configured_pct": round(100 * (cop_fit.base_cop / base - 1)),
            }
        result |= self._delta_t_offset_summary()
        result |= self._gas_boiler_heat_summary()
        prior_emitter = self._prior_emitter(config)
        result["assumed_emitter_power_kw"] = round(prior_emitter.nominal_power_kw, 1)
        emitter_fit = calibration.emitter_fit if calibration else None
        if emitter_fit is not None:
            result |= {
                "emitter_samples": emitter_fit.sample_count,
                "emitter_usable": emitter_fit.usable_with(self._calibration_settings),
                "learned_emitter_power_kw": round(emitter_fit.nominal_power_kw, 1),
                "learned_emitter_exponent": round(emitter_fit.exponent, 2),
                "learned_water_delta_t": round(emitter_fit.water_delta_t, 1),
                "emitter_fit_r_squared": round(emitter_fit.r_squared, 3),
            }
        return result

    def _delta_t_offset_summary(self) -> dict[str, Any]:
        """Supply-return sensor offset: configured, learned, and which applies."""
        if not self._heat_from_flow():
            return {}
        calibration = self._calibration
        configured = float(
            self.config.get(CONF_DELTA_T_CORRECTION, DEFAULT_DELTA_T_CORRECTION) or 0.0
        )
        offset_fit = calibration.offset_fit if calibration else None
        result: dict[str, Any] = {
            "configured_delta_t_correction_k": configured,
            "delta_t_offset_runs": len(calibration.offset_runs) if calibration else 0,
            "delta_t_correction_source": (
                "configured"
                if configured
                else "learned"
                if self.learned_delta_t_correction() is not None
                else "none"
            ),
        }
        if offset_fit is not None:
            result |= {
                "learned_delta_t_correction_k": round(
                    offset_fit.correction((offset_fit.t_min + offset_fit.t_max) / 2), 2
                ),
                "learned_delta_t_correction_slope_k_per_k": round(-offset_fit.slope, 3),
                "learned_delta_t_valid_range_c": [
                    round(offset_fit.t_min, 1),
                    round(offset_fit.t_max, 1),
                ],
            }
        return result

    def _update_calibration_issue(self) -> None:
        """Offer to start using a calibration that is ready (observe mode)."""
        issue_id = f"calibration_ready_{self.zone_id}"
        calibration = self._calibration
        # (UA W/K, time constant h, samples or days) of what would be used.
        ready: tuple[float, float, int] | None = None
        signature = self._signature.fit
        if signature is not None and signature.usable:
            mass = self.calibration_prior().thermal_mass_kwh_per_k
            ready = (
                signature.ua_w_per_k,
                mass / (signature.ua_w_per_k / 1000.0),
                signature.days,
            )
        elif (
            self._short_windows_apply()
            and calibration is not None
            and calibration.ready
            and calibration.fit is not None
        ):
            ready = (
                calibration.fit.ua_w_per_k,
                calibration.fit.time_constant_hours,
                calibration.sample_count,
            )
        if (
            self.calibration_mode() == MODE_OBSERVE
            and calibration is not None
            and ready is not None
            and self.config_entry is not None
            and self.subentry_id is not None
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="calibration_ready",
                translation_placeholders={
                    "zone": str(self.config.get("name", "")),
                    "ua": f"{ready[0]:.0f}",
                    "tau": f"{ready[1]:.0f}",
                    "samples": str(ready[2]),
                },
                data={
                    "entry_id": self.config_entry.entry_id,
                    "subentry_id": self.subentry_id,
                },
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def _maybe_record_calibration_sample(
        self,
        *,
        indoor_temp: float,
        indoor_is_measured: bool,
        outdoor_temp: float,
        solar_gain_kw: float,
        supply_temp: float | None,
        power_kw: float | None,
        now: datetime,
    ) -> None:
        """Accumulate one observation window and feed it to the fit.

        A window integrates delivered heat (thermal sensor, or electricity
        meter x COP - both independent of the building parameters being
        estimated), modelled solar gain and the indoor-outdoor difference,
        until the indoor temperature has moved far enough to rise above
        sensor quantization. Windows disturbed by tap water, an open window
        or an implausible temperature jump are discarded.
        """
        calibration = self._calibration
        if calibration is None or self.calibration_mode() == MODE_OFF:
            return
        if not self._calibration_allowed:
            calibration.last_result = RESULT_MULTI_ZONE
            return
        if not indoor_is_measured:
            calibration.last_result = RESULT_NO_INDOOR_SENSOR
            self._calibration_snapshot = None
            return
        prior = self.calibration_prior()
        if prior.area_m2 <= 0:
            calibration.last_result = RESULT_MISSING_BUILDING_CONFIG
            return

        heat_kw = self._measured_heat_kw()
        if heat_kw is None and power_kw is not None and supply_temp is not None:
            heat_kw = power_kw * HeatPumpConfig.from_config(self.config).cop_at(
                supply_temp=supply_temp, outdoor_temp=outdoor_temp
            )
        if heat_kw is None:
            calibration.last_result = RESULT_NO_POWER_READING
            self._calibration_snapshot = None
            return

        exclusion = self._active_exclusion() or self._calibration_taint
        self._calibration_taint = None
        snapshot = self._calibration_snapshot
        if (
            snapshot is not None
            and self._open_time.seconds(now) > WINDOW_OPEN_TOLERANCE.total_seconds()
        ):
            exclusion = exclusion or RESULT_EXCLUDED_WINDOW
        if (
            snapshot is not None
            and abs(indoor_temp - snapshot["last_indoor"])
            > self._calibration_max_jump_c
        ):
            exclusion = RESULT_EXCLUDED_JUMP
        if exclusion is not None:
            calibration.record_exclusion(exclusion)
            self._calibration_snapshot = None
            await calibration.async_save()
            return

        current = {
            "heat_kw": heat_kw,  # net: a defrost counts negative
            "solar_kw": max(0.0, solar_gain_kw),
            "delta_t": indoor_temp - outdoor_temp,
            # Gas boiler heat from its power sensor or heating signal; 0
            # without either (then the gas meter is used, see below).
            "gas_kw": self._gas_boiler_heat_kw(),
        }
        if snapshot is None:
            self._open_time.reset(now)
            self._calibration_snapshot = {
                "gas_start_kwh": self._gas_heat_counter_kwh(),
                "start": now,
                "last": now,
                "start_indoor": indoor_temp,
                "last_indoor": indoor_temp,
                "integrals": dict.fromkeys(current, 0.0),
                "last_values": current,
            }
            return

        step_h = (now - snapshot["last"]).total_seconds() / 3600.0
        if step_h <= 0 or step_h > 1.0:
            calibration.record_exclusion(RESULT_ELAPSED_GAP)
            self._calibration_snapshot = None
            return
        for key, value in snapshot["last_values"].items():
            snapshot["integrals"][key] += value * step_h
        snapshot["last"] = now
        snapshot["last_indoor"] = indoor_temp
        snapshot["last_values"] = current

        elapsed_h = (now - snapshot["start"]).total_seconds() / 3600.0
        moved = indoor_temp - snapshot["start_indoor"]
        # A gas meter reports in coarse steps; a longer window keeps one
        # step from dominating the window's gas heat.
        gas_from_meter = self._gas_heat_from_meter()
        min_hours = (
            self._gas_min_window_hours
            if gas_from_meter
            else self._calibration_min_hours
        )
        if (
            abs(moved) < self._calibration_settings.min_indoor_temp_delta_c
            or elapsed_h < min_hours
        ):
            if elapsed_h > self._calibration_max_hours:
                calibration.record_exclusion(RESULT_ELAPSED_GAP)
                self._calibration_snapshot = None
            return

        integrals = snapshot["integrals"]
        gas_kw = integrals["gas_kw"] / elapsed_h
        if gas_from_meter:
            gas_end = self._gas_heat_counter_kwh()
            gas_start = snapshot["gas_start_kwh"]
            if gas_start is None or gas_end is None or gas_end < gas_start:
                calibration.record_exclusion(RESULT_ELAPSED_GAP)
                self._calibration_snapshot = None
                return
            gas_kw = (gas_end - gas_start) / elapsed_h

        calibration.record_sample(
            Sample(
                delta_t=integrals["delta_t"] / elapsed_h,
                heat_kw=integrals["heat_kw"] / elapsed_h,
                solar_kw=integrals["solar_kw"] / elapsed_h,
                rate=moved / elapsed_h,
                gas_kw=gas_kw,
            ),
            prior,
        )
        await calibration.async_save()
        self._calibration_snapshot = None
        self._update_calibration_issue()

    # ------------------------------------------------------------------
    # Model accuracy
    # ------------------------------------------------------------------

    def _track_accuracy(
        self,
        *,
        now: datetime,
        indoor_temp: float,
        indoor_is_measured: bool,
        opt: ThermalOptimizationResult,
        durations: list[float],
        outdoor: list[float],
        solar: list[float],
    ) -> None:
        """Compare earlier 1-hour-ahead predictions with the measurement.

        Two predictions are kept per run: the model in use (possibly
        calibrated) and the energy-label model fed with the same planned
        heat. Their errors show whether calibration improves the model.
        A third reference is persistence (the temperature stays as it was):
        a model that does not beat it has no predictive skill.
        The comparison assumes the plan was carried out.
        """
        if indoor_is_measured:
            remaining = []
            for due, predicted, predicted_label, start in self._pending_predictions:
                if due > now:
                    remaining.append((due, predicted, predicted_label, start))
                elif now - due <= ACCURACY_MATCH_TOLERANCE:
                    self._accuracy.append(
                        (
                            now,
                            predicted - indoor_temp,
                            predicted_label - indoor_temp,
                            start - indoor_temp,
                        )
                    )
            self._pending_predictions = remaining
        else:
            self._pending_predictions = []
            return

        label_building = BuildingConfig.from_config(
            self.heat_coordinator.effective_config()
        )
        elapsed = 0.0
        predicted = label_temp = indoor_temp
        target_h = self._accuracy_horizon.total_seconds() / 3600.0
        for i, hours in enumerate(durations):
            if elapsed >= target_h or i >= len(opt.indoor_temps):
                break
            used = min(hours, target_h - elapsed)
            start_model = predicted
            predicted = start_model + (opt.indoor_temps[i] - start_model) * (
                used / hours
            )
            label_temp = label_building.next_indoor_temp(
                label_temp,
                outdoor_temp=outdoor[i],
                heat_input_kw=opt.thermal_power_kw[i],
                solar_gain_kw=solar[i] if i < len(solar) else 0.0,
                step_hours=used,
            )
            elapsed += used
        if elapsed >= target_h - 1e-6:
            self._pending_predictions.append(
                (now + self._accuracy_horizon, predicted, label_temp, indoor_temp)
            )

    def accuracy_summary(self, now: datetime) -> dict[str, Any]:
        """Mean absolute error and bias of 1-hour-ahead predictions (24 h)."""
        recent = [a for a in self._accuracy if now - a[0] <= ACCURACY_WINDOW]
        if not recent:
            return {"samples": 0}
        n = len(recent)
        mae = sum(abs(a[1]) for a in recent) / n
        persistence = sum(abs(a[3]) for a in recent) / n
        return {
            "samples": n,
            "mae_k": round(mae, 3),
            "bias_k": round(sum(a[1] for a in recent) / n, 3),
            "mae_label_model_k": round(sum(abs(a[2]) for a in recent) / n, 3),
            # Error of "the temperature stays as it is", and the share of it
            # the model removes (1 = perfect, 0 = no better, < 0 = worse).
            "mae_persistence_k": round(persistence, 3),
            "skill_vs_persistence": (
                round(1.0 - mae / persistence, 2) if persistence > 1e-6 else None
            ),
            "errors_k": [round(a[1], 2) for a in recent[-48:]],
        } | residual_diagnosis(
            [a[1] for a in self._accuracy], self._calibration_settings
        )
