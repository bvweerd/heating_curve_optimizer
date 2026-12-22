"""Heat calculation coordinator for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .building_model import BuildingConfig
from .const import (
    CONF_GLASS_EAST_M2,
    CONF_GLASS_SOUTH_M2,
    CONF_GLASS_U_VALUE,
    CONF_GLASS_WEST_M2,
    CONF_GROUND_ALBEDO,
    CONF_INDOOR_TEMP_HYSTERESIS_LOWER,
    CONF_INDOOR_TEMP_HYSTERESIS_UPPER,
    CONF_INDOOR_TEMPERATURE_SENSOR,
    CONF_PV_EFFICIENCY_FACTOR,
    CONF_PV_ORIENTATION,
    CONF_PV_PEAK_POWER_KWP,
    CONF_PV_TILT,
    CONF_TARGET_INDOOR_TEMP,
    CONF_WINDOW_SHGC,
    DEFAULT_GLASS_U_VALUE,
    DEFAULT_GROUND_ALBEDO,
    DEFAULT_INDOOR_TEMP_HYSTERESIS_LOWER,
    DEFAULT_INDOOR_TEMP_HYSTERESIS_UPPER,
    DEFAULT_PV_EFFICIENCY_FACTOR,
    DEFAULT_PV_ORIENTATION_DEG,
    DEFAULT_PV_TILT,
    DEFAULT_TARGET_INDOOR_TEMP,
    DOMAIN,
    ENTITY_MANAGED_OPTIONS,
)
from .coordinator_weather import (
    WeatherDataCoordinator,
    _update_failed,
    weather_now,
)
from .helpers import (
    INDOOR_TEMPERATURE_RANGE,
    calculate_pv_forecast,
    calculate_window_solar_gain,
    read_temperature_c,
)

_LOGGER = logging.getLogger(__name__)

INDOOR_SOURCE_SENSOR = "sensor"
INDOOR_SOURCE_TARGET = "target_fallback"
# A thermometer that has not reported for this long is taken as dead: Home
# Assistant keeps showing its last value, and planning on a frozen value
# would heat (or not heat) without end.
INDOOR_SENSOR_MAX_AGE = timedelta(hours=12)


class HeatCalculationCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Heat loss, solar gain, internal gains and PV production for one zone.

    ``live_options`` is True for the primary zone only: its target
    temperature and hysteresis are adjusted at runtime through the number/
    climate entities, which persist them in ``entry.options``. Additional
    zones take those values from their own subentry data.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        weather_coordinator: WeatherDataCoordinator,
        config: dict[str, Any],
        zone_id: str,
        *,
        live_options: bool = False,
    ) -> None:
        """Initialize the heat calculation coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"Heat Calculations ({zone_id})",
            update_interval=timedelta(minutes=5),
        )
        self.weather_coordinator = weather_coordinator
        self.config = config
        self.zone_id = zone_id
        self._live_options = live_options
        self._indoor_temp_sensor: str | None = config.get(
            CONF_INDOOR_TEMPERATURE_SENSOR
        )
        self._unsub: Any = None
        self._unsub_weather: Any = None
        # The last indoor reading a refresh was requested or made for.
        self._seen_indoor: float | None = None
        # The building model the optimizer uses (learned UA, gains, solar
        # factor), set once the optimization coordinator exists; until then
        # the label-based model.
        self.building_provider: Callable[[dict[str, Any]], BuildingConfig] | None = None

    @property
    def has_real_indoor_sensor(self) -> bool:
        """Whether a real indoor-temperature sensor is configured."""
        return bool(self._indoor_temp_sensor)

    def effective_config(self) -> dict[str, Any]:
        """Zone config with the live comfort settings merged in."""
        config = dict(self.config)
        if self._live_options and self.config_entry is not None:
            for key in ENTITY_MANAGED_OPTIONS:
                value = self.config_entry.options.get(key)
                if value is not None:
                    config[key] = value
        return config

    async def async_setup(self) -> None:
        """Track the weather and the indoor temperature sensor."""
        # Also keeps the weather polling when its own sensors are disabled:
        # a coordinator without listeners stops updating.
        self._unsub_weather = self.weather_coordinator.async_add_listener(
            self._handle_weather_update
        )
        if self._indoor_temp_sensor:
            self._unsub = async_track_state_change_event(
                self.hass,
                [self._indoor_temp_sensor],
                self._handle_indoor_temp_change,
            )

    @callback
    def _handle_weather_update(self) -> None:
        """Recalculate on new weather, so both cover the same hours."""
        if self.weather_coordinator.last_update_success:
            self.hass.async_create_task(self.async_request_refresh())

    async def _handle_indoor_temp_change(
        self, event: Event[EventStateChangedData]
    ) -> None:
        """Refresh on a significant change, or when the sensor drops out or recovers."""
        old_value = self._seen_indoor
        new_value = self._measured_indoor()
        if (old_value is None) != (new_value is None) or (
            old_value is not None
            and new_value is not None
            and abs(new_value - old_value) >= 0.5
        ):
            self._seen_indoor = new_value
            await self.async_request_refresh()

    async def async_shutdown(self) -> None:
        """Clean up event tracking."""
        for unsub in (self._unsub, self._unsub_weather):
            if unsub:
                unsub()
        self._unsub = None
        self._unsub_weather = None
        await super().async_shutdown()

    def _measured_indoor(self) -> float | None:
        """The indoor sensor in °C; None when it cannot be trusted.

        That is: unavailable, not a plausible room temperature, or silent
        for `INDOOR_SENSOR_MAX_AGE`.
        """
        if not self._indoor_temp_sensor:
            return None
        state = self.hass.states.get(self._indoor_temp_sensor)
        if (
            state is None
            or dt_util.utcnow() - state.last_reported > INDOOR_SENSOR_MAX_AGE
        ):
            return None
        return read_temperature_c(
            self.hass, self._indoor_temp_sensor, INDOOR_TEMPERATURE_RANGE
        )

    def _read_indoor_temperature(self, target_temp: float) -> tuple[float, str]:
        """Measured indoor temperature, or the target temperature as fallback.

        The fallback is the target rather than a fixed constant: assuming
        the house sits exactly at its setpoint keeps the optimizer neutral,
        where a fixed value above the comfort band would make it believe
        the house is permanently too warm.
        """
        issue_id = f"indoor_sensor_unavailable_{self.zone_id}"
        if not self._indoor_temp_sensor:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return target_temp, INDOOR_SOURCE_TARGET
        value = self._seen_indoor = self._measured_indoor()
        if value is not None:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return value, INDOOR_SOURCE_SENSOR
        # During startup the sensor's integration may not be loaded yet;
        # the issue is raised on the first refresh after Home Assistant runs.
        if not self.hass.is_running:
            return target_temp, INDOOR_SOURCE_TARGET
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="indoor_sensor_unavailable",
            translation_placeholders={"sensor": self._indoor_temp_sensor},
        )
        return target_temp, INDOOR_SOURCE_TARGET

    async def _async_update_data(self) -> dict[str, Any]:
        """Calculate heat loss, gains and PV production."""
        weather_data = self.weather_coordinator.data
        weather = weather_now(weather_data, dt_util.utcnow())
        if weather is None:
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                "weather_data_unavailable",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="weather_data_unavailable",
            )
            raise _update_failed("no_weather_data")
        ir.async_delete_issue(self.hass, DOMAIN, "weather_data_unavailable")

        config = self.effective_config()
        label_building = BuildingConfig.from_config(config)
        if label_building.area_m2 <= 0:
            raise _update_failed("missing_building_config")
        # Heat loss and gains as the optimizer models them, so the sensors
        # show the demand the plan is based on, not the energy-label guess.
        building = (
            self.building_provider(config)
            if self.building_provider is not None
            else label_building
        )

        target_temp = float(
            config.get(CONF_TARGET_INDOOR_TEMP, DEFAULT_TARGET_INDOOR_TEMP)
        )
        hysteresis_lower = float(
            config.get(
                CONF_INDOOR_TEMP_HYSTERESIS_LOWER, DEFAULT_INDOOR_TEMP_HYSTERESIS_LOWER
            )
        )
        hysteresis_upper = float(
            config.get(
                CONF_INDOOR_TEMP_HYSTERESIS_UPPER, DEFAULT_INDOOR_TEMP_HYSTERESIS_UPPER
            )
        )
        indoor_temp, indoor_source = self._read_indoor_temperature(target_temp)

        lower_bound = target_temp - hysteresis_lower
        upper_bound = target_temp + hysteresis_upper
        if indoor_temp <= lower_bound:
            heat_demand_factor = 1.0 + (lower_bound - indoor_temp) * 0.5
        elif indoor_temp >= upper_bound:
            heat_demand_factor = 0.0
        else:
            heat_demand_factor = (upper_bound - indoor_temp) / (
                hysteresis_lower + hysteresis_upper
            )

        outdoor_temp = weather.outdoor
        temp_forecast: list[float] = weather_data["temperature_forecast"]
        heat_loss = building.heat_loss_kw(indoor_temp, outdoor_temp)
        heat_loss_forecast = [
            building.heat_loss_kw(target_temp, t) for t in temp_forecast
        ]

        timestamps = [
            weather_data["forecast_start_utc"] + timedelta(hours=i)
            for i in range(len(weather_data["radiation_forecast"]))
        ]
        solar_forecast = await self.hass.async_add_executor_job(
            self._calculate_solar_gain, weather_data, timestamps
        )
        pv_forecast = await self.hass.async_add_executor_job(
            self._calculate_pv_production, weather_data, timestamps
        )
        solar_gain = (
            solar_forecast[weather.hour] if weather.hour < len(solar_forecast) else 0.0
        )
        internal_gain = building.internal_gain_kw
        # `solar_gain` stays the window model's raw gain (the optimizer and
        # the calibration apply the solar factor themselves); the effective
        # gain is what reaches the house.
        solar_factor = building.solar_factor
        effective_forecast = [v * solar_factor for v in solar_forecast]
        effective_solar = solar_gain * solar_factor

        net_heat_loss = heat_loss - effective_solar - internal_gain
        net_forecast = [
            loss
            - (effective_forecast[i] if i < len(effective_forecast) else 0.0)
            - internal_gain
            for i, loss in enumerate(heat_loss_forecast)
        ]

        return {
            "heat_loss": round(heat_loss, 3),
            "heat_loss_forecast": [round(v, 3) for v in heat_loss_forecast],
            "solar_gain": round(solar_gain, 3),
            "solar_gain_forecast": [round(v, 3) for v in solar_forecast],
            "solar_factor": round(solar_factor, 3),
            "effective_solar_gain": round(effective_solar, 3),
            "effective_solar_gain_forecast": [round(v, 3) for v in effective_forecast],
            "internal_gain": round(internal_gain, 3),
            "pv_production_forecast": [round(v, 3) for v in pv_forecast],
            "net_heat_loss": round(net_heat_loss, 3),
            "net_heat_loss_forecast": [round(v, 3) for v in net_forecast],
            # Start of every hourly forecast in this data.
            "forecast_start_utc": weather_data["forecast_start_utc"],
            "outdoor_temperature": outdoor_temp,
            "indoor_temperature": indoor_temp,
            "indoor_temperature_source": indoor_source,
            "target_temperature": target_temp,
            "hysteresis_lower": hysteresis_lower,
            "hysteresis_upper": hysteresis_upper,
            "lower_bound": round(lower_bound, 2),
            "heat_pump_on": indoor_temp <= target_temp and heat_demand_factor > 0.0,
            "htc_w_per_k": round(building.ua_w_per_k, 1),
            "label_htc_w_per_k": round(label_building.ua_w_per_k, 1),
            "building_model_source": (
                "optimizer" if self.building_provider is not None else "label"
            ),
            "timestamp": dt_util.utcnow(),
        }

    def _calculate_solar_gain(
        self, weather_data: dict[str, Any], timestamps: list[Any]
    ) -> list[float]:
        """Solar gain through the zone's windows (blocking call)."""
        shgc_raw = self.config.get(CONF_WINDOW_SHGC)
        shgc_override = float(shgc_raw) if shgc_raw is not None else None
        return calculate_window_solar_gain(
            weather_data["radiation_forecast"],
            {
                "east": float(self.config.get(CONF_GLASS_EAST_M2, 0.0)),
                "south": float(self.config.get(CONF_GLASS_SOUTH_M2, 0.0)),
                "west": float(self.config.get(CONF_GLASS_WEST_M2, 0.0)),
            },
            float(self.config.get(CONF_GLASS_U_VALUE, DEFAULT_GLASS_U_VALUE)),
            dni_forecast=weather_data.get("dni_forecast") or None,
            diffuse_forecast=weather_data.get("diffuse_forecast") or None,
            timestamps_utc=timestamps,
            latitude=self.weather_coordinator.latitude,
            longitude=self.weather_coordinator.longitude,
            shgc_override=shgc_override,
            ground_albedo=float(
                self.config.get(CONF_GROUND_ALBEDO, DEFAULT_GROUND_ALBEDO)
            ),
        )

    def _calculate_pv_production(
        self, weather_data: dict[str, Any], timestamps: list[Any]
    ) -> list[float]:
        """Combined PV production forecast of all configured arrays (blocking)."""
        radiation: list[float] = weather_data["radiation_forecast"]
        combined = [0.0] * len(radiation)
        for array in self.config.get("pv_arrays") or []:
            peak_power_kwp = float(array.get(CONF_PV_PEAK_POWER_KWP, 0))
            if peak_power_kwp <= 0:
                continue
            array_forecast = calculate_pv_forecast(
                radiation,
                peak_power_kwp=peak_power_kwp,
                orientation_deg=float(
                    array.get(CONF_PV_ORIENTATION, DEFAULT_PV_ORIENTATION_DEG)
                ),
                tilt_deg=float(array.get(CONF_PV_TILT, DEFAULT_PV_TILT)),
                efficiency_factor=float(
                    array.get(CONF_PV_EFFICIENCY_FACTOR, DEFAULT_PV_EFFICIENCY_FACTOR)
                ),
                dni_forecast=weather_data.get("dni_forecast") or None,
                diffuse_forecast=weather_data.get("diffuse_forecast") or None,
                timestamps_utc=timestamps,
                latitude=self.weather_coordinator.latitude,
                longitude=self.weather_coordinator.longitude,
                ground_albedo=float(
                    self.config.get(CONF_GROUND_ALBEDO, DEFAULT_GROUND_ALBEDO)
                ),
            )
            for i, value in enumerate(array_forecast):
                combined[i] += value
        return combined
