"""Physical model of a zone: configured values plus what has been learned."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.util import dt as dt_util

from .building_model import BuildingConfig, EmitterConfig
from .calibration import (
    MODE_APPLY,
    Prior,
)
from .const import (
    BUILDING_MODEL_MASS_AIR,
    CONF_AIR_COUPLING,
    CONF_BUILDING_MODEL,
    CONF_EMITTER_TYPE,
    CONF_FLOW_SENSOR,
    CONF_GAS_BOILER_EFFICIENCY,
    CONF_GAS_BOILER_HEAT_OUTPUT_KW,
    CONF_GAS_BOILER_HEAT_POWER_SENSOR,
    CONF_GAS_BOILER_HEATING_SENSOR,
    CONF_GAS_CALORIFIC_VALUE,
    CONF_GAS_METER_SENSOR,
    CONF_HEAT_PUMP_THERMAL_ENERGY_SENSOR,
    CONF_HEAT_PUMP_THERMAL_POWER_SENSOR,
    CONF_POWER_CONSUMPTION,
    CONF_RETURN_TEMPERATURE_SENSOR,
    CONF_SUPPLY_TEMPERATURE_SENSOR,
    DEFAULT_EMITTER_TYPE,
    DEFAULT_GAS_BOILER_EFFICIENCY,
    DEFAULT_GAS_BOILER_HEAT_OUTPUT_KW,
    DEFAULT_GAS_CALORIFIC_VALUE_KWH_PER_M3,
    EMITTER_UNDERFLOOR,
)
from .energy_signature import MIN_DAYS as SIGNATURE_MIN_DAYS
from .energy_signature import SignaturePrior
from .gas_boiler_heat import (
    SOURCE_NONE,
    SOURCE_SENSOR,
    gas_boiler_heat_kw,
)
from .heatpump_model import HeatPumpConfig
from .helpers import (
    delta_t_correction_k,
    get_sensor_value,
    heat_is_measured,
    measured_heat_kw,
    read_power_kw,
)
from .mass_model import (
    DEFAULT_AIR_COUPLING_W_PER_M2_K,
    measured_cop_ratio,
)
from .optimization_state import OptimizationState

# A larger supply-return spread means a lagging sensor, not a steady state.
MAX_WATER_DELTA_T = 20.0


class ZoneModel(OptimizationState):
    """The building, emitter and heat pump as currently known for one zone."""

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

    def _measured_heat_kw(self) -> float | None:
        """Measured heat now (thermal power, heat meter rate, or flow)."""
        return measured_heat_kw(
            self.hass,
            self.config,
            self._heat_counter,
            dt_util.utcnow(),
            self.learned_delta_t_correction(),
        )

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

    def measured_cop_ratio(self) -> float | None:
        """Measured / modelled COP over the history (heat measured only)."""
        if self._mass is None or not heat_is_measured(self.config):
            return None
        return measured_cop_ratio(
            list(self._mass.history),
            HeatPumpConfig.from_config(self.config),
            self._min_running_power_kw,
        )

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

    def calibration_prior(self) -> Prior:
        """Label-based model values the fit is regularised towards."""
        building = BuildingConfig.from_config(self.heat_coordinator.effective_config())
        return Prior(
            ua_w_per_k=building.ua_w_per_k,
            thermal_mass_kwh_per_k=building.thermal_mass_kwh_per_k,
            internal_gain_kw=building.internal_gain_kw,
            area_m2=building.area_m2,
        )

    def cop_prior(self) -> tuple[float, float, float]:
        """Configured COP curve with the compensation factor folded in."""
        hp = HeatPumpConfig.from_config(self.config)
        comp = hp.cop_compensation_factor
        return (
            hp.base_cop_at_35 * comp,
            hp.outdoor_temp_coefficient * comp,
            hp.k_factor * comp,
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
