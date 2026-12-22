"""Optimization coordinator for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from .building_model import BuildingConfig
from .calibration import (
    RESULT_EXCLUDED_DHW,
    ThermalCalibrationState,
)
from .calibration import (
    STORAGE_VERSION as CALIBRATION_STORAGE_VERSION,
)
from .const import (
    CONF_AWAY_SETBACK,
    CONF_BATTERY_POWER_SENSORS,
    CONF_COMFORT_PENALTY_WEIGHT,
    CONF_COMFORT_SCHEDULE,
    CONF_CYCLING_PENALTY_WEIGHT,
    CONF_FEED_IN_PRICE_FALLBACK,
    CONF_FLOW_SENSOR,
    CONF_GRID_EXPORT_SENSOR,
    CONF_GRID_IMPORT_SENSOR,
    CONF_HARD_FLOOR_PENALTY,
    CONF_HOUSE_BASE_LOAD_W,
    CONF_PLANNING_WINDOW,
    CONF_POWER_CONSUMPTION,
    CONF_PRODUCTION_PRICE_SENSOR,
    CONF_RETURN_TEMPERATURE_SENSOR,
    CONF_SUPPLY_TEMPERATURE_SENSOR,
    CONF_WINDOW_SENSORS,
    DEFAULT_AWAY_SETBACK,
    DEFAULT_COMFORT_PENALTY_WEIGHT,
    DEFAULT_CYCLING_PENALTY_WEIGHT,
    DEFAULT_FEED_IN_PRICE_FALLBACK,
    DEFAULT_HARD_FLOOR_PENALTY,
    DEFAULT_HOUSE_BASE_LOAD_W,
    DEFAULT_IDLE_POWER_THRESHOLD_KW,
    DEFAULT_PLANNING_WINDOW,
    DEFAULT_PRICE_CHANGE_MIN_ABS,
    DEFAULT_PRICE_CHANGE_REL,
    DEFAULT_REALTIME_INTERVAL_S,
    DOMAIN,
)
from .coordinator_heat import INDOOR_SOURCE_SENSOR
from .coordinator_weather import _update_failed, weather_now
from .delayed_save import PeriodicSave
from .energy_signature import STORAGE_VERSION as SIGNATURE_STORAGE_VERSION
from .energy_signature import EnergySignature
from .gas_boiler_heat import STORAGE_VERSION as GAS_OUTPUT_STORAGE_VERSION
from .gas_boiler_heat import (
    GasBoilerOutputLearner,
)
from .helpers import (
    get_sensor_value,
    heat_is_measured,
    offset_ramp,
    read_power_kw,
    resample_to_steps,
    schedule_is_on,
    usable_state,
)
from .mass_model import STORAGE_VERSION as MASS_STORAGE_VERSION
from .mass_model import (
    MassModelState,
)
from .optimization_calibration import CalibrationRecorder
from .price_forecast import extract_price_forecast_with_timestamps
from .realtime_controller import create_realtime_controller
from .thermal_optimizer import (
    ThermalOptimizationResult,
    optimize_thermal_schedule,
)

_LOGGER = logging.getLogger(__name__)

SIGNATURE_SAVE_INTERVAL = 900  # s

# Shortest horizon worth planning: below it the last known price is held.
MIN_HORIZON = timedelta(hours=6)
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


class OptimizationCoordinator(CalibrationRecorder):
    """Runs the thermal DP optimizer for one heating zone."""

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

    # ------------------------------------------------------------------
    # Mass-air building model
    # ------------------------------------------------------------------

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
