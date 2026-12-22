"""Thermal calibration of a zone: samples, status, repair issues, accuracy."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.helpers import issue_registry as ir

from .building_model import BuildingConfig
from .calibration import (
    MODE_APPLY,
    MODE_OBSERVE,
    MODE_OFF,
    RESULT_ELAPSED_GAP,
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
    WINDOW_OPEN_TOLERANCE,
    Sample,
    effective_energy_label,
    residual_diagnosis,
)
from .const import (
    CONF_CEILING_HEIGHT,
    CONF_DELTA_T_CORRECTION,
    CONF_ENERGY_LABEL,
    CONF_INDOOR_TEMPERATURE_SENSOR,
    CONF_POWER_CONSUMPTION,
    CONF_VENTILATION_TYPE,
    DEFAULT_CEILING_HEIGHT,
    DEFAULT_DELTA_T_CORRECTION,
    DEFAULT_VENTILATION_TYPE,
    DOMAIN,
)
from .energy_signature import MIN_DAYS as SIGNATURE_MIN_DAYS
from .heatpump_model import HeatPumpConfig
from .helpers import (
    heat_is_measured,
)
from .mass_model import (
    COP_RATIO_PLAUSIBLE,
)
from .optimization_learning import ModelLearning
from .thermal_optimizer import (
    ThermalOptimizationResult,
)

# Model accuracy match tolerance and window (not user-configurable).
ACCURACY_MATCH_TOLERANCE = timedelta(minutes=30)
ACCURACY_WINDOW = timedelta(hours=24)


class CalibrationRecorder(ModelLearning):
    """Records calibration windows and reports on calibration and accuracy."""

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
