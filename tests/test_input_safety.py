"""Behaviour on missing, stale or implausible weather and sensor data."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.heating_curve_optimizer import (
    async_remove_config_entry_device,
)
from custom_components.heating_curve_optimizer.calibration import (
    CalibrationSettings,
    CopFit,
    Sample,
    ThermalCalibrationState,
)
from custom_components.heating_curve_optimizer.const import DOMAIN
from custom_components.heating_curve_optimizer.coordinator_weather import (
    WeatherDataCoordinator,
    weather_now,
)
from custom_components.heating_curve_optimizer.gas_boiler_coordinator import (
    GasBoilerCoordinator,
)
from custom_components.heating_curve_optimizer.helpers import (
    read_energy_kwh,
    read_flow_l_per_min,
    read_power_kw,
)
from custom_components.heating_curve_optimizer.solar import _solar_position

from .conftest import (
    INDOOR_SENSOR,
    OPEN_METEO_URL,
    PRICE_SENSOR,
    make_entry,
    open_meteo_payload,
    setup_entry,
)

NOW = datetime(2026, 1, 15, 10, 20, tzinfo=UTC)


# --- weather -----------------------------------------------------------------


async def _fetch(
    hass: HomeAssistant, aioclient_mock: Any, payload: Any
) -> dict[str, Any]:
    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, json=payload)
    return await WeatherDataCoordinator(hass, make_entry())._async_update_data()


async def test_missing_weather_values_are_not_read_as_zero(
    hass: HomeAssistant, aioclient_mock, freezer
) -> None:
    freezer.move_to(NOW)
    payload = open_meteo_payload(outdoor=12.0)
    payload["hourly"]["temperature_2m"][10] = None  # the current hour
    payload["hourly"]["temperature_2m"][14] = None
    payload["hourly"]["relative_humidity_2m"][12] = None
    data = await _fetch(hass, aioclient_mock, payload)
    assert data["temperature_forecast"] == [12.0] * 48
    assert data["humidity_forecast"] == [85.0] * 48


@pytest.mark.parametrize(
    "change",
    [
        lambda p: p["hourly"].update(temperature_2m=[None] * 72),
        lambda p: p["hourly"].update(temperature_2m=[]),
        lambda p: p.update(hourly=None),
        # Yesterday's series: none of it describes this hour.
        lambda p: p["hourly"].update(
            time=[f"2026-01-14T{h:02d}:00" for h in range(24)],
        ),
        # Starts tomorrow.
        lambda p: p["hourly"].update(
            time=[f"2026-01-16T{h:02d}:00" for h in range(24)],
        ),
    ],
)
async def test_unusable_forecast_fails_the_update(
    hass: HomeAssistant, aioclient_mock, freezer, change
) -> None:
    freezer.move_to(NOW)
    payload = open_meteo_payload()
    change(payload)
    with pytest.raises(UpdateFailed):
        await _fetch(hass, aioclient_mock, payload)


def test_weather_now_during_an_outage() -> None:
    data = {
        "current_temperature": 9.0,
        "temperature_forecast": [8.0, 7.0, 6.0, 5.0],
        "humidity_forecast": [80.0, 81.0, 82.0, 83.0],
        "forecast_start_utc": NOW.replace(minute=0),
        "timestamp": NOW,
    }
    assert weather_now(None, NOW) is None
    fresh = weather_now(data, NOW + timedelta(minutes=30))
    assert fresh is not None and fresh.outdoor == 9.0
    later = weather_now(data, NOW + timedelta(hours=3))
    assert later is not None
    assert (later.outdoor, later.humidity, later.hour) == (5.0, 83.0, 3)
    assert weather_now(data, NOW + timedelta(hours=4)) is None


async def test_heat_demand_follows_the_forecast_during_an_outage(
    hass: HomeAssistant, aioclient_mock, freezer, price_state
) -> None:
    freezer.move_to(NOW)
    payload = open_meteo_payload(outdoor=10.0)
    payload["hourly"]["temperature_2m"][13:] = [0.0] * 59
    aioclient_mock.get(OPEN_METEO_URL, json=payload)
    entry = make_entry()
    await setup_entry(hass, entry)
    heat = entry.runtime_data.heat_coordinator
    solar = heat.data["solar_gain_forecast"]
    assert heat.data["outdoor_temperature"] == 10.0

    aioclient_mock.clear_requests()
    aioclient_mock.get(OPEN_METEO_URL, status=500)
    freezer.move_to(NOW + timedelta(hours=4))
    await entry.runtime_data.weather_coordinator.async_refresh()
    await heat.async_refresh()
    assert heat.data["outdoor_temperature"] == 0.0
    assert heat.data["solar_gain"] == pytest.approx(solar[4], abs=1e-3)

    freezer.move_to(NOW + timedelta(hours=49))
    await heat.async_refresh()
    assert not heat.last_update_success


async def test_weather_keeps_updating_without_weather_entities(
    hass: HomeAssistant, mock_open_meteo, price_state
) -> None:
    """The heat coordinator listens, so polling does not depend on entities."""
    entry = make_entry()
    await setup_entry(hass, entry)
    weather = entry.runtime_data.weather_coordinator
    listeners = [update for update, _context in weather._listeners.values()]
    assert entry.runtime_data.heat_coordinator._handle_weather_update in listeners


async def test_solar_gain_uses_the_hours_it_was_computed_for(
    hass: HomeAssistant, aioclient_mock, price_state, freezer
) -> None:
    """Weather can be an hour newer than the heat data built from it."""
    freezer.move_to(NOW)
    aioclient_mock.get(OPEN_METEO_URL, json=open_meteo_payload())
    hass.states.async_set(PRICE_SENSOR, "0.2")
    entry = make_entry()
    await setup_entry(hass, entry)
    optimization = entry.runtime_data.optimization_coordinator
    heat = entry.runtime_data.heat_coordinator
    seen: list[list[float]] = []
    original = optimization._optimize

    def _spy(config, indoor, outdoor, prices, solar, *args):
        seen.append(solar)
        return original(config, indoor, outdoor, prices, solar, *args)

    optimization._optimize = _spy
    await optimization.async_refresh()
    old_start = heat.data["forecast_start_utc"]
    heat.data = {**heat.data, "forecast_start_utc": old_start - timedelta(hours=1)}
    await optimization.async_refresh()
    assert seen[1][:5] == pytest.approx(seen[0][1:6])


# --- indoor temperature --------------------------------------------------------


@pytest.mark.parametrize("value", ["nan", "inf", "85.0", "-127", "0", "unknown"])
async def test_implausible_indoor_reading_falls_back_to_the_target(
    hass: HomeAssistant, mock_open_meteo, price_state, value: str
) -> None:
    hass.states.async_set(INDOOR_SENSOR, value, {"unit_of_measurement": "°C"})
    entry = make_entry()
    await setup_entry(hass, entry)
    runtime = entry.runtime_data
    assert runtime.heat_coordinator.data["indoor_temperature"] == 20.0
    assert runtime.heat_coordinator.data["indoor_temperature_source"] == (
        "target_fallback"
    )
    assert runtime.optimization_coordinator.last_update_success
    issues = ir.async_get(hass).issues
    assert (DOMAIN, f"indoor_sensor_unavailable_{entry.entry_id}") in issues


async def test_indoor_sensor_in_fahrenheit(
    hass: HomeAssistant, mock_open_meteo, price_state
) -> None:
    hass.states.async_set(INDOOR_SENSOR, "68", {"unit_of_measurement": "°F"})
    entry = make_entry()
    await setup_entry(hass, entry)
    data = entry.runtime_data.heat_coordinator.data
    assert data["indoor_temperature"] == pytest.approx(20.0)
    assert data["indoor_temperature_source"] == "sensor"


async def test_silent_indoor_sensor_is_not_trusted(
    hass: HomeAssistant, mock_open_meteo, price_state, freezer
) -> None:
    hass.states.async_set(INDOOR_SENSOR, "17.0", {"unit_of_measurement": "°C"})
    entry = make_entry()
    await setup_entry(hass, entry)
    heat = entry.runtime_data.heat_coordinator
    assert heat.data["indoor_temperature"] == 17.0

    freezer.tick(timedelta(hours=11))
    await heat.async_refresh()
    assert heat.data["indoor_temperature_source"] == "sensor"

    freezer.tick(timedelta(hours=2))
    await heat.async_refresh()
    assert heat.data["indoor_temperature_source"] == "target_fallback"

    # Reporting the same value again is enough.
    hass.states.async_set(INDOOR_SENSOR, "17.0", {"unit_of_measurement": "°C"})
    await heat.async_refresh()
    assert heat.data["indoor_temperature_source"] == "sensor"


# --- other sensors ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["nan", "inf"])
def test_meters_reject_values_that_are_not_finite(value: str) -> None:
    hass = MagicMock()
    for reader, unit in (
        (read_power_kw, "W"),
        (read_flow_l_per_min, "L/min"),
        (read_energy_kwh, "kWh"),
    ):
        hass.states.get.return_value = MagicMock(
            state=value, attributes={"unit_of_measurement": unit}
        )
        assert reader(hass, "sensor.x") is None


async def test_nan_price_does_not_block_price_triggers(
    hass: HomeAssistant, mock_open_meteo, price_state
) -> None:
    entry = make_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.optimization_coordinator
    hass.states.async_set(PRICE_SENSOR, "0.11", {"unit_of_measurement": "EUR/kWh"})
    await hass.async_block_till_done()
    hass.states.async_set(PRICE_SENSOR, "nan", {"unit_of_measurement": "EUR/kWh"})
    await hass.async_block_till_done()
    assert coordinator._last_price == 0.11


def _gas(hass: HomeAssistant) -> GasBoilerCoordinator:
    heat = MagicMock(has_real_indoor_sensor=False)
    heat.data = {"outdoor_temperature": 2.0}
    optimization = MagicMock()
    optimization.data = {"supply_temps": [35.0], "cop": [4.0]}
    config = {
        "gas_price_sensor": "sensor.gas",
        "consumption_price_sensor": "sensor.power_price",
        "gas_boiler_efficiency": 0.9,
        "gas_calorific_value_kwh_per_m3": 10.0,
    }
    return GasBoilerCoordinator(hass, None, heat, optimization, config, "entry")


async def test_gas_comparison_converts_a_price_per_mwh(hass: HomeAssistant) -> None:
    hass.states.async_set("sensor.gas", "1.2", {"unit_of_measurement": "€/m³"})
    hass.states.async_set("sensor.power_price", "200", {"unit_of_measurement": "€/MWh"})
    data = await _gas(hass)._async_update_data()
    assert data["electricity_price_eur_per_kwh"] == pytest.approx(0.2)
    assert data["heat_pump_cheaper"] is True


@pytest.mark.parametrize(
    ("price", "unit", "expected"),
    [
        ("1.2", "€/m³", 1.2),
        ("1.2", None, 1.2),
        ("120", "ct/m³", 1.2),
        ("0.12", "EUR/kWh", 1.2),
        ("120", "€/MWh", 1.2),
    ],
)
async def test_gas_price_units(
    hass: HomeAssistant, price: str, unit: str | None, expected: float
) -> None:
    attributes = {"unit_of_measurement": unit} if unit else {}
    hass.states.async_set("sensor.gas", price, attributes)
    assert _gas(hass)._read_gas_price_eur_per_m3() == pytest.approx(expected)


@pytest.mark.parametrize("sensor", ["sensor.gas", "sensor.power_price"])
async def test_nan_prices_give_no_gas_advice(hass: HomeAssistant, sensor: str) -> None:
    hass.states.async_set("sensor.gas", "1.2")
    hass.states.async_set("sensor.power_price", "0.2")
    hass.states.async_set(sensor, "nan")
    with pytest.raises(UpdateFailed):
        await _gas(hass)._async_update_data()


@pytest.mark.parametrize("longitude", [-150.0, 5.0, 175.0])
def test_sun_rises_in_the_east_everywhere(longitude: float) -> None:
    noon_utc = datetime(2026, 3, 21, 12, 0, tzinfo=UTC) - timedelta(
        hours=longitude / 15
    )
    _, morning = _solar_position(noon_utc - timedelta(hours=3), 45.0, longitude)
    _, afternoon = _solar_position(noon_utc + timedelta(hours=3), 45.0, longitude)
    assert 90 < morning < 180
    assert 180 < afternoon < 270


# --- calibration settings, devices, storage ----------------------------------------


def test_calibration_window_applies_before_anything_is_stored() -> None:
    state = ThermalCalibrationState(
        store=MagicMock(), settings=CalibrationSettings(calibration_window=5)
    )
    for i in range(8):
        state.samples.append(Sample(float(i), 1.0, 0.0, 0.1))
    assert [s.delta_t for s in state.samples] == [3.0, 4.0, 5.0, 6.0, 7.0]


async def test_expert_calibration_settings_are_honoured(
    hass: HomeAssistant, mock_open_meteo, price_state
) -> None:
    entry = make_entry(min_samples_to_apply=50, min_cop_samples=5)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.optimization_coordinator
    calibration = coordinator.thermal_calibration
    calibration.cop_fit = CopFit(
        base_cop=4.0,
        outdoor_coefficient=0.08,
        k_factor=0.1,
        sample_count=8,
        r_squared=0.9,
        mean_abs_error=0.1,
    )
    summary = coordinator.calibration_summary(coordinator.config)
    assert summary["samples_needed"] == 50
    assert summary["cop_usable"] is True


async def test_the_heat_pump_device_cannot_be_removed(
    hass: HomeAssistant, mock_open_meteo, price_state
) -> None:
    entry = make_entry()
    await setup_entry(hass, entry)
    registry = dr.async_get(hass)
    (device,) = (
        device
        for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
        if (DOMAIN, f"{entry.entry_id}_heat_pump") in device.identifiers
    )
    assert not await async_remove_config_entry_device(hass, entry, device)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{entry.entry_id}_deleted_zone")},
    )
    assert await async_remove_config_entry_device(hass, entry, stale)


async def test_learned_gas_output_is_written_on_unload(
    hass: HomeAssistant, mock_open_meteo, price_state, hass_storage
) -> None:
    entry = make_entry(gas=True)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.optimization_coordinator
    coordinator.config["gas_boiler_heating_sensor"] = "binary_sensor.boiler"
    coordinator.config["gas_meter_sensor"] = "sensor.gas_meter"
    coordinator._gas_output.tick = MagicMock(return_value=True)
    coordinator._learn_gas_output(dt_util.utcnow())
    assert await hass.config_entries.async_unload(entry.entry_id)
    key = f"{DOMAIN}_{entry.entry_id}_gas_output"
    assert key in hass_storage
    # Nothing of the old coordinator is left to write later.
    hass_storage.pop(key)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_removing_the_entry_deletes_what_it_learned(
    hass: HomeAssistant, mock_open_meteo, price_state, hass_storage
) -> None:
    entry = make_entry(zones=2)
    await setup_entry(hass, entry)
    second = list(entry.subentries)[1]
    zones = (entry.entry_id, f"{entry.entry_id}_{second}")
    names = ("thermal_calibration", "mass_model", "gas_output", "energy_signature")
    keys = [f"{DOMAIN}_{zone}_{name}" for zone in zones for name in names]
    for key in keys:
        hass_storage[key] = {"version": 1, "key": key, "data": {}}
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not [key for key in hass_storage if entry.entry_id in key]
