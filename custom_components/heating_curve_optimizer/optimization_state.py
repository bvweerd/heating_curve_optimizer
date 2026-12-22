"""State shared by the layers of the optimization coordinator."""

from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import storage
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .calibration import (
    RESULT_EXCLUDED_DHW,
    RESULT_EXCLUDED_WINDOW,
    WINDOW_OPEN_GRACE,
    CalibrationSettings,
    CopWindow,
    DeltaTOffsetLearner,
    OpenTime,
    ThermalCalibrationState,
)
from .const import (
    CONF_ACCURACY_HORIZON_HOURS,
    CONF_CALIBRATION_MAX_HOURS,
    CONF_CALIBRATION_MAX_JUMP_C,
    CONF_CALIBRATION_MIN_HOURS,
    CONF_CALIBRATION_MODE,
    CONF_CONSUMPTION_PRICE_SENSOR,
    CONF_DHW_ACTIVE_SENSOR,
    CONF_GAS_MIN_WINDOW_HOURS,
    CONF_HEAT_CURVE_MAX,
    CONF_HEAT_CURVE_MAX_OUTDOOR,
    CONF_HEAT_CURVE_MIN,
    CONF_HEAT_CURVE_MIN_OUTDOOR,
    CONF_HEAT_PUMP_CONTROL,
    CONF_HEATPUMP_HEADROOM,
    CONF_IDLE_POWER_THRESHOLD_KW,
    CONF_MIN_OFF_MINUTES,
    CONF_MIN_RUN_MINUTES,
    CONF_MIN_RUNNING_POWER_KW,
    CONF_MWH_MAGNITUDE_THRESHOLD,
    CONF_OFFSET_DELTA_T,
    CONF_OFFSET_MAX,
    CONF_OFFSET_MIN,
    CONF_PRICE_CHANGE_MIN_ABS,
    CONF_PRICE_CHANGE_REL,
    CONF_PUMP_MIN_FLOW,
    CONF_RETURN_TEMPERATURE_SENSOR,
    CONF_SUPPLY_TEMPERATURE_SENSOR,
    CONF_WINDOW_SENSORS,
    DEFAULT_ACCURACY_HORIZON_HOURS,
    DEFAULT_CALIBRATION_MAX_HOURS,
    DEFAULT_CALIBRATION_MAX_JUMP_C,
    DEFAULT_CALIBRATION_MIN_HOURS,
    DEFAULT_CALIBRATION_MODE,
    DEFAULT_GAS_MIN_WINDOW_HOURS,
    DEFAULT_HEAT_CURVE_MAX,
    DEFAULT_HEAT_CURVE_MAX_OUTDOOR,
    DEFAULT_HEAT_CURVE_MIN,
    DEFAULT_HEAT_CURVE_MIN_OUTDOOR,
    DEFAULT_HEAT_PUMP_CONTROL,
    DEFAULT_HEATPUMP_HEADROOM,
    DEFAULT_IDLE_POWER_THRESHOLD_KW,
    DEFAULT_MIN_OFF_MINUTES,
    DEFAULT_MIN_RUN_MINUTES,
    DEFAULT_MIN_RUNNING_POWER_KW,
    DEFAULT_MWH_MAGNITUDE_THRESHOLD,
    DEFAULT_OFFSET_DELTA_T,
    DEFAULT_OFFSET_MAX,
    DEFAULT_OFFSET_MIN,
    DEFAULT_PRICE_CHANGE_MIN_ABS,
    DEFAULT_PRICE_CHANGE_REL,
    DEFAULT_PUMP_MIN_FLOW,
    HEAT_PUMP_CONTROL_FOLLOWS_PLAN,
)
from .coordinator_heat import HeatCalculationCoordinator
from .delayed_save import PeriodicSave
from .energy_signature import EnergySignature
from .gas_boiler_heat import (
    GasBoilerOutputLearner,
)
from .helpers import (
    WATER_TEMPERATURE_RANGE,
    EnergyCounterRate,
    read_temperature_c,
)
from .mass_model import (
    MassModelState,
)
from .realtime_controller import RealtimeController

_LOGGER = logging.getLogger(__name__)


_LOGGER = logging.getLogger(__name__)


class OptimizationState(DataUpdateCoordinator[dict[str, Any]]):
    """Settings, state and plain sensor readings of one zone's optimizer."""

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

    def calibration_mode(self) -> str:
        """The zone's calibration mode (off / observe / apply)."""
        return str(self.config.get(CONF_CALIBRATION_MODE, DEFAULT_CALIBRATION_MODE))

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

    def _exclusion_sensors(self) -> dict[str, str]:
        """Binary sensors whose "on" state invalidates a calibration window."""
        sensors: dict[str, str] = {}
        if dhw := self.config.get(CONF_DHW_ACTIVE_SENSOR):
            sensors[dhw] = RESULT_EXCLUDED_DHW
        for window in self.config.get(CONF_WINDOW_SENSORS) or []:
            sensors[window] = RESULT_EXCLUDED_WINDOW
        return sensors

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

    def _dhw_active(self) -> bool:
        sensor = self.config.get(CONF_DHW_ACTIVE_SENSOR)
        state = self.hass.states.get(sensor) if sensor else None
        return state is not None and state.state == "on"
