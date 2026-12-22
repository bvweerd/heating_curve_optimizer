"""Learning from measurements: mass model, energy signature, COP, gas output."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.util import dt as dt_util

from .building_model import BuildingConfig
from .calibration import (
    MODE_OFF,
    CopSample,
    EmitterSample,
)
from .const import (
    CONF_DEFROST_BASE_PENALTY,
    CONF_DEFROST_COLD_THRESHOLD,
    CONF_DEFROST_FREE_THRESHOLD,
    CONF_DEFROST_MIN_COP_MULTIPLIER,
    CONF_FLOW_SENSOR,
    CONF_GAS_BOILER_HEAT_POWER_SENSOR,
    CONF_GAS_BOILER_HEATING_SENSOR,
    CONF_GAS_METER_SENSOR,
    CONF_POWER_CONSUMPTION,
    DEFAULT_DEFROST_BASE_PENALTY,
    DEFAULT_DEFROST_COLD_THRESHOLD,
    DEFAULT_DEFROST_FREE_THRESHOLD,
    DEFAULT_DEFROST_MIN_COP_MULTIPLIER,
    PLAN_SUPPLY_TOLERANCE_K,
)
from .coordinator_heat import INDOOR_SOURCE_SENSOR
from .coordinator_weather import weather_now
from .gas_boiler_heat import (
    heating_signal_on,
)
from .heatpump_model import HeatPumpConfig
from .helpers import (
    calculate_defrost_factor,
    heat_is_measured,
    read_flow_l_per_min,
    read_power_kw,
)
from .mass_model import (
    UA_SCALE_GRID,
    fit_air_coupling,
)
from .optimization_model import ZoneModel

# How often the mass-air coupling is relearned from the history.
MASS_LEARN_INTERVAL = timedelta(hours=6)


class ModelLearning(ZoneModel):
    """Feeds the learners from the sensors, every minute and every plan."""

    @callback
    def _handle_mass_tick(self, now: datetime) -> None:
        now = dt_util.utcnow()
        power_kw = read_power_kw(self.hass, self.config.get(CONF_POWER_CONSUMPTION))
        self._track_plan_adherence(now, power_kw)
        self._record_cop_window(now, power_kw)
        self._learn_gas_output(now)
        self._update_signature(now)
        self._update_mass(now)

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
