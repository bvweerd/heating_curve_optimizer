"""Weather data coordinator for the Heating Curve Optimizer integration."""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any, NamedTuple

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
)
from homeassistant.util import dt as dt_util

from .const import CONF_OUTDOOR_TEMPERATURE_SENSOR, DOMAIN
from .helpers import read_temperature_c

_LOGGER = logging.getLogger(__name__)

FORECAST_HOURS = 48
# A local outdoor sensor corrects the forecast: the difference with the
# forecast now fades linearly to zero over these hours, and is bounded so a
# sensor in the sun cannot derail the plan.
LOCAL_CORRECTION_FADE_HOURS = 6
LOCAL_CORRECTION_MAX_K = 5.0
# Readings outside this range are a faulty sensor (°C).
LOCAL_TEMPERATURE_RANGE = (-40.0, 60.0)
# How long the "current" weather stays current when updates fail; after that
# the forecast for the hour is used.
CURRENT_WEATHER_MAX_AGE = timedelta(hours=1)
DEFAULT_HUMIDITY = 80.0


class WeatherNow(NamedTuple):
    """The weather that applies at one moment."""

    outdoor: float
    humidity: float
    # Index of the current hour in the hourly series.
    hour: int


def weather_now(data: dict[str, Any] | None, now: datetime) -> WeatherNow | None:
    """The weather at `now`, also when the last updates failed.

    The coordinator keeps its last data during an outage. The current
    temperature in it is only used while recent; later the forecast for this
    hour stands in, and None is returned once the forecast has run out.
    """
    if not data:
        return None
    temps = data["temperature_forecast"]
    hour = max(0, int((now - data["forecast_start_utc"]).total_seconds() // 3600))
    if now - data["timestamp"] <= CURRENT_WEATHER_MAX_AGE:
        outdoor = float(data["current_temperature"])
    elif hour < len(temps):
        outdoor = float(temps[hour])
    else:
        return None
    humidity = data.get("humidity_forecast") or []
    return WeatherNow(
        outdoor,
        float(humidity[hour]) if hour < len(humidity) else DEFAULT_HUMIDITY,
        hour,
    )


def _update_failed(
    translation_key: str, translation_placeholders: dict[str, str] | None = None
) -> UpdateFailed:
    """Build a translated UpdateFailed (messages live in strings.json)."""
    return UpdateFailed(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=translation_placeholders,
    )


def _parse_utc(timestamp: str) -> datetime | None:
    """Parse an open-meteo timestamp (requested with timezone=UTC)."""
    try:
        parsed = datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed


def _filled(values: list[float | None]) -> list[float]:
    """The series with each missing value replaced by the one before it (at
    the start: the first known one). Empty when nothing is known."""
    last = next((v for v in values if v is not None), None)
    if last is None:
        return []
    result: list[float] = []
    for value in values:
        last = value if value is not None else last
        result.append(last)
    return result


def _corrected_forecast(forecast: list[float], difference: float) -> list[float]:
    """The forecast with `difference` (K) added, fading out over the hours."""
    bounded = max(-LOCAL_CORRECTION_MAX_K, min(LOCAL_CORRECTION_MAX_K, difference))
    return [
        round(t + bounded * max(0.0, 1.0 - i / LOCAL_CORRECTION_FADE_HOURS), 2)
        for i, t in enumerate(forecast)
    ]


class WeatherDataCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinator for weather and radiation data from open-meteo.com.

    Every hourly series in ``data`` is aligned so that index ``i`` describes
    the hour ``[forecast_start_utc + i h, forecast_start_utc + (i+1) h)``,
    where ``forecast_start_utc`` is the start of the current hour.

    open-meteo reports temperature/humidity/wind as instantaneous values at
    the timestamp, but radiation as the *mean over the preceding hour*. The
    radiation series are therefore taken one slot later, so that both kinds
    of series describe the same hour.
    """

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the weather data coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Weather Data",
            update_interval=timedelta(minutes=30),
        )
        self.latitude = hass.config.latitude
        self.longitude = hass.config.longitude
        self.session = async_get_clientsession(hass)
        self._outdoor_sensor: str | None = (
            {**config_entry.data, **config_entry.options}.get(
                CONF_OUTDOOR_TEMPERATURE_SENSOR
            )
            if config_entry is not None
            else None
        )

    def _local_outdoor_temperature(self) -> float | None:
        """The configured outdoor sensor's reading, if it is plausible."""
        return read_temperature_c(
            self.hass, self._outdoor_sensor, LOCAL_TEMPERATURE_RANGE
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch weather and radiation data from open-meteo.com."""
        url = (
            "https://api.open-meteo.com/v1/forecast"
            f"?latitude={self.latitude}&longitude={self.longitude}"
            "&hourly=temperature_2m,relative_humidity_2m,shortwave_radiation"
            ",direct_normal_irradiance,diffuse_radiation"
            "&current=temperature_2m&timezone=UTC&forecast_days=3"
        )

        try:
            async with self.session.get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    raise _update_failed(
                        "api_error",
                        translation_placeholders={"status": str(resp.status)},
                    )
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise _update_failed(
                "connection_error",
                translation_placeholders={"error": str(err)},
            ) from err

        hourly = data.get("hourly") or {}
        times = hourly.get("time") or []
        hour_start = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
        # Only a series that contains this hour describes now.
        start_idx = next(
            (i for i, raw in enumerate(times) if _parse_utc(raw) == hour_start), None
        )
        if start_idx is None:
            raise _update_failed("no_forecast_data")

        def _raw_series(key: str, offset: int = 0) -> list[float | None]:
            first = start_idx + offset
            return [
                round(float(v), 2)
                if isinstance(v, (int, float)) and math.isfinite(v)
                else None
                for v in (hourly.get(key) or [])[first : first + FORECAST_HOURS]
            ]

        def _radiation(key: str) -> list[float]:
            # Radiation is a preceding-hour mean: slot i+1 covers hour i.
            return [v if v is not None else 0.0 for v in _raw_series(key, 1)]

        temp_forecast = _filled(_raw_series("temperature_2m"))
        if not temp_forecast:
            raise _update_failed("no_forecast_data")
        current_temp = (data.get("current") or {}).get("temperature_2m")
        if current_temp is None:
            current_temp = temp_forecast[0]

        forecast_now = round(float(current_temp), 2)
        local = self._local_outdoor_temperature()
        if local is not None:
            current_temp = local
            temp_forecast = _corrected_forecast(temp_forecast, local - forecast_now)

        result = {
            "current_temperature": round(float(current_temp), 2),
            # What the weather service says for now, and which one is used.
            "forecast_current_temperature": forecast_now,
            "outdoor_temperature_source": (
                "sensor" if local is not None else "forecast"
            ),
            "temperature_forecast": temp_forecast,
            "humidity_forecast": _filled(_raw_series("relative_humidity_2m")),
            "radiation_forecast": _radiation("shortwave_radiation"),
            "dni_forecast": _radiation("direct_normal_irradiance"),
            "diffuse_forecast": _radiation("diffuse_radiation"),
            "forecast_start_utc": hour_start,
            "timestamp": dt_util.utcnow(),
        }

        _LOGGER.debug(
            "Weather data updated: current=%.1f°C, %d forecast hours",
            result["current_temperature"],
            len(temp_forecast),
        )
        return result
