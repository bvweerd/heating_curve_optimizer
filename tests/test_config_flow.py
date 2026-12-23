"""Tests for the config flow, options flow and subentry flows."""

from __future__ import annotations

from unittest.mock import patch

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.heating_curve_optimizer.config_schemas import (
    flatten_main_input,
    validate_main_config,
    validate_zone_input,
)
from custom_components.heating_curve_optimizer.const import (
    DOMAIN,
    GAS_SUBENTRY_TYPE,
    PV_SUBENTRY_TYPE,
    ZONE_SUBENTRY_TYPE,
)

from .conftest import PRICE_SENSOR, make_entry, setup_entry, zone_data

API_CHECK = "custom_components.heating_curve_optimizer.config_flow._test_api_connection"


def _sectioned(**overrides) -> dict:
    user_input = {
        "prices": {"consumption_price_sensor": PRICE_SENSOR},
        "sensors": {},
        "heat_pump": {
            "base_cop": 4.0,
            "k_factor": 0.1,
            "outdoor_temp_coefficient": 0.08,
            "cop_compensation_factor": 0.95,
            "heat_pump_control": "follows_plan",
            "min_run_minutes": 45,
            "min_off_minutes": 60,
        },
        "heating_curve": {
            "heat_curve_min": 25.0,
            "heat_curve_max": 45.0,
            "heat_curve_min_outdoor": -10.0,
            "heat_curve_max_outdoor": 15.0,
            "offset_delta_t": 30,
        },
        "advanced": {"planning_window": 24},
        "expert_optimizer": {
            "comfort_penalty_weight": 50.0,
            "cycling_penalty_weight": 0.01,
            "hard_floor_penalty": 1000.0,
            "feed_in_price_fallback": 0.07,
            "house_base_load_w": 300,
            "offset_min": -4,
            "offset_max": 4,
            "heatpump_headroom": 1.3,
        },
        "expert_calibration": {
            "calibration_window": 300,
            "min_samples_to_apply": 30,
            "min_r_squared": 0.5,
            "min_share_each_direction": 0.15,
            "min_indoor_temp_delta": 0.3,
            "prior_strength": 3.0,
            "ratio_bounds_lower": 0.3,
            "ratio_bounds_upper": 3.0,
            "solar_factor_bounds_upper": 2.5,
            "internal_gain_max_w_per_m2": 12.0,
            "min_cop_samples": 20,
            "cop_scale_bounds_lower": 0.5,
            "cop_scale_bounds_upper": 1.5,
            "min_emitter_samples": 20,
            "emitter_exponent_bounds_lower": 0.9,
            "emitter_exponent_bounds_upper": 1.6,
            "calibration_min_hours": 0.25,
            "calibration_max_hours": 6.0,
            "calibration_max_jump_c": 1.0,
            "gas_min_window_hours": 2.0,
            "min_residual_samples": 48,
            "two_mass_autocorrelation": 0.6,
        },
        "expert_climate": {
            "ground_albedo": 0.2,
            "defrost_free_threshold": 6.0,
            "defrost_cold_threshold": -10.0,
            "defrost_base_penalty": 0.25,
            "defrost_min_cop_multiplier": 0.6,
            "min_cop": 0.5,
            "mwh_magnitude_threshold": 5.0,
            "idle_power_threshold_kw": 0.1,
            "price_change_rel": 0.10,
            "price_change_min_abs": 0.01,
            "min_running_power_kw": 0.3,
            "accuracy_horizon_hours": 1.0,
            "delta_t_correction": 0.0,
            "pump_min_flow": 6.0,
        },
    }
    for section, values in overrides.items():
        user_input[section] = {**user_input.get(section, {}), **values}
    return user_input


def test_flatten_stores_cleared_optional_fields_as_none() -> None:
    flat = flatten_main_input(_sectioned())
    assert flat["consumption_price_sensor"] == PRICE_SENSOR
    assert flat["production_price_sensor"] is None
    assert flat["offset_delta_t"] == 30
    assert validate_main_config(flat) == {}


def test_validate_rejects_inverted_curve() -> None:
    flat = flatten_main_input(
        _sectioned(heating_curve={"heat_curve_min": 50.0, "heat_curve_max": 40.0})
    )
    assert validate_main_config(flat) == {"base": "curve_supply_range"}
    flat = flatten_main_input(
        _sectioned(heating_curve={"heat_curve_min_outdoor": 20.0})
    )
    assert validate_main_config(flat) == {"base": "curve_outdoor_range"}


async def test_user_flow_creates_entry(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    with patch(API_CHECK, return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _sectioned()
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["base_cop"] == 4.0
    assert result["data"]["planning_window"] == 24
    assert result["data"]["heat_pump_control"] == "follows_plan"
    assert result["data"]["min_run_minutes"] == 45


async def test_user_flow_reports_unreachable_api(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(API_CHECK, return_value="cannot_connect"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], _sectioned()
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_single_instance(hass: HomeAssistant) -> None:
    make_entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT


async def test_options_flow_keeps_entity_managed_setpoints(hass: HomeAssistant) -> None:
    entry = make_entry(options={"target_indoor_temp": 21.0})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    with patch(
        "custom_components.heating_curve_optimizer.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], _sectioned(advanced={"planning_window": 12})
        )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["planning_window"] == 12
    assert entry.options["target_indoor_temp"] == 21.0


def test_zone_validation() -> None:
    data, error = validate_zone_input(zone_data())
    assert error is None
    assert "heat_curve_min" not in data

    _, error = validate_zone_input(zone_data(heat_curve_min=30.0))
    assert error == "zone_curve_incomplete"

    data, error = validate_zone_input(
        zone_data(heat_curve_min=25.0, heat_curve_max=35.0)
    )
    assert error is None and data["heat_curve_max"] == 35.0

    _, error = validate_zone_input(zone_data(name="  "))
    assert error == "name_required"


def test_zone_validation_stores_the_home_schedule() -> None:
    data, error = validate_zone_input(
        zone_data(comfort_schedule="schedule.home", away_setback=1.5)
    )
    assert error is None
    assert data["comfort_schedule"] == "schedule.home"
    assert data["away_setback"] == 1.5

    data, _ = validate_zone_input(zone_data())
    assert "comfort_schedule" not in data


async def _start_subentry_flow(hass: HomeAssistant, entry, subentry_type: str):
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, subentry_type),
        context={"source": config_entries.SOURCE_USER},
    )


async def test_zone_subentry_flow(hass: HomeAssistant) -> None:
    entry = make_entry(zones=0)
    entry.add_to_hass(hass)
    result = await _start_subentry_flow(hass, entry, ZONE_SUBENTRY_TYPE)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], zone_data("Upstairs")
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Upstairs"


async def test_pv_subentry_flow(hass: HomeAssistant) -> None:
    entry = make_entry(zones=0)
    entry.add_to_hass(hass)
    result = await _start_subentry_flow(hass, entry, PV_SUBENTRY_TYPE)
    assert result["step_id"] == "configure"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "peak_power_kwp": 4.2,
            "orientation": 180,
            "tilt": 30,
            "efficiency_factor": 0.85,
            "dc_coupled": False,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "4.2 kWp"


async def test_gas_subentry_is_single_instance(hass: HomeAssistant) -> None:
    entry = make_entry(zones=0, gas=True)
    entry.add_to_hass(hass)
    result = await _start_subentry_flow(hass, entry, GAS_SUBENTRY_TYPE)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "single_instance_allowed"


async def test_detected_integrations_prefill_selected_only(hass: HomeAssistant) -> None:
    from custom_components.heating_curve_optimizer.companion_integrations import (
        DetectedSensor,
    )

    detected = {
        "consumption_price_sensor": DetectedSensor("sensor.decc_price", "DECC"),
        "grid_import_sensor": DetectedSensor(
            "sensor.grid_import", "Battery Controller"
        ),
    }
    with patch(
        "custom_components.heating_curve_optimizer.config_flow.detect_main_flow_sensors",
        return_value=detected,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
    assert result["step_id"] == "detected_integrations"
    options = result["data_schema"].schema["use_detected"].config["options"]
    assert options[0]["label"] == "Consumption price: sensor.decc_price (DECC)"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"use_detected": ["consumption_price_sensor"]}
    )
    assert result["step_id"] == "user"
    prices = result["data_schema"].schema["prices"].schema.schema
    suggested = {
        str(key): key.description.get("suggested_value")
        for key in prices
        if key.description
    }
    assert suggested["consumption_price_sensor"] == "sensor.decc_price"


async def test_pv_import_takes_over_battery_controller_name(
    hass: HomeAssistant,
) -> None:
    from custom_components.heating_curve_optimizer.companion_integrations import (
        DetectedPvArray,
    )

    detected = [
        DetectedPvArray(
            name="Garage roof",
            peak_power_kwp=3.6,
            orientation=135.0,
            tilt=20.0,
            efficiency_factor=0.9,
            dc_coupled=True,
            source="Battery Controller",
        )
    ]
    entry = make_entry(zones=0)
    entry.add_to_hass(hass)
    with patch(
        "custom_components.heating_curve_optimizer.config_flow.detect_pv_arrays",
        return_value=detected,
    ):
        result = await _start_subentry_flow(hass, entry, PV_SUBENTRY_TYPE)
        assert result["step_id"] == "user"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"import_choice": "0"}
        )
    assert result["step_id"] == "configure"
    fields = {str(key): key for key in result["data_schema"].schema}
    assert fields["name"].description["suggested_value"] == "Garage roof"
    assert fields["peak_power_kwp"].description["suggested_value"] == 3.6

    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        {
            "name": "Garage roof",
            "peak_power_kwp": 3.6,
            "orientation": 135,
            "tilt": 20,
            "efficiency_factor": 0.9,
            "dc_coupled": True,
        },
    )
    assert result["title"] == "Garage roof"


def test_gas_boiler_input_keeps_heating_sensor_and_output():
    from custom_components.heating_curve_optimizer.config_schemas import (
        normalize_gas_boiler_input,
    )

    base = {
        "gas_price_sensor": "sensor.gas_price",
        "gas_boiler_efficiency": 0.9,
        "gas_calorific_value_kwh_per_m3": 9.77,
    }
    data = normalize_gas_boiler_input(base)
    assert data["gas_boiler_heating_sensor"] is None
    assert data["gas_boiler_heat_output_kw"] == 6.0
    data = normalize_gas_boiler_input(
        base
        | {
            "gas_boiler_heating_sensor": "binary_sensor.cv_heating",
            "gas_boiler_heat_output_kw": 5.5,
        }
    )
    assert data["gas_boiler_heating_sensor"] == "binary_sensor.cv_heating"
    assert data["gas_boiler_heat_output_kw"] == 5.5


async def _submit_zone(hass, entry, target: float, subentry_id: str | None = None):
    context = {"source": "user"}
    if subentry_id is not None:
        context = {"source": "reconfigure", "subentry_id": subentry_id}
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "heating_zone"), context=context
    )
    schema = result["data_schema"].schema
    shown = {str(k): (k.description or {}).get("suggested_value") for k in schema}
    user_input = {k: v for k, v in shown.items() if v is not None}
    user_input |= {"name": "Zone", "area_m2": 150.0, "target_indoor_temp": target}
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], user_input=user_input
    )
    await hass.async_block_till_done()
    return shown


def _target_in_use(entry) -> float:
    config = entry.runtime_data.heat_coordinator.effective_config()
    return config["target_indoor_temp"]


async def test_zone_form_and_target_entity_do_not_contradict(
    hass, mock_open_meteo, price_state
):
    """The form shows the target set by the entity, and saving it wins."""
    entry = make_entry(options={"target_indoor_temp": 21.5})
    await setup_entry(hass, entry)
    assert _target_in_use(entry) == 21.5
    shown = await _submit_zone(hass, entry, 19.0, next(iter(entry.subentries)))
    assert shown["target_indoor_temp"] == 21.5
    assert _target_in_use(entry) == 19.0


async def test_a_new_first_zone_does_not_inherit_an_old_target(
    hass, mock_open_meteo, price_state
):
    """The target entity of a deleted zone leaves its value in the options."""
    entry = make_entry(zones=0, options={"target_indoor_temp": 16.0})
    await setup_entry(hass, entry)
    await _submit_zone(hass, entry, 20.5)
    assert _target_in_use(entry) == 20.5


async def test_a_second_zone_leaves_the_first_target_alone(
    hass, mock_open_meteo, price_state
):
    entry = make_entry(options={"target_indoor_temp": 21.5})
    await setup_entry(hass, entry)
    await _submit_zone(hass, entry, 18.0)
    assert _target_in_use(entry) == 21.5


async def _zone_form(hass, entry, subentry_id: str | None = None):
    """Open the zone form; returns its first step and a function to submit it."""
    context = {"source": "user"}
    if subentry_id is not None:
        context = {"source": "reconfigure", "subentry_id": subentry_id}
    form = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "heating_zone"), context=context
    )
    shown = {
        str(k): (k.description or {}).get("suggested_value")
        for k in form["data_schema"].schema
    }
    filled = {k: v for k, v in shown.items() if v is not None} | {"name": "Zone"}

    async def _submit(**changes):
        result = await hass.config_entries.subentries.async_configure(
            form["flow_id"], user_input=filled | changes
        )
        await hass.async_block_till_done()
        return result

    return form, _submit


async def test_the_floor_area_has_no_default_and_is_required(
    hass, mock_open_meteo, price_state
):
    """Home Assistant fills a required number with its minimum: a 5 m² house."""
    entry = make_entry(zones=0)
    await setup_entry(hass, entry)
    form, submit = await _zone_form(hass, entry)
    (area,) = (k for k in form["data_schema"].schema if k == "area_m2")
    assert not isinstance(area, vol.Required)
    assert (area.description or {}).get("suggested_value") is None
    assert (await submit())["errors"] == {"base": "area_required"}
    assert (await submit(area_m2=120))["type"] == "create_entry"


async def test_a_small_floor_area_has_to_be_confirmed(
    hass, mock_open_meteo, price_state
):
    entry = make_entry(zones=0)
    await setup_entry(hass, entry)
    _, submit = await _zone_form(hass, entry)
    assert (await submit(area_m2=5))["errors"] == {"base": "area_small"}
    # Another small area is a new question.
    assert (await submit(area_m2=12))["errors"] == {"base": "area_small"}
    assert (await submit(area_m2=12))["type"] == "create_entry"
    (zone,) = entry.subentries.values()
    assert zone.data["area_m2"] == 12
    assert not ir.async_get(hass).issues


async def test_an_existing_small_zone_keeps_working_and_is_pointed_out(
    hass, mock_open_meteo, price_state
):
    entry = make_entry(zone_overrides={"area_m2": 5.0})
    await setup_entry(hass, entry)
    (zone_id,) = entry.subentries
    issue_id = (DOMAIN, f"small_area_{entry.entry_id}_{zone_id}")
    assert entry.runtime_data.heat_coordinator.data["heat_loss"] > 0
    issue = ir.async_get(hass).issues[issue_id]
    assert issue.translation_placeholders == {"zone": "Zone 1", "area": "5"}

    _, submit = await _zone_form(hass, entry, zone_id)
    assert (await submit(area_m2=120))["type"] == "abort"
    assert issue_id not in ir.async_get(hass).issues


async def test_abandoned_setup_does_not_block_a_new_one(hass: HomeAssistant) -> None:
    """Closing the browser tab leaves a flow behind; setup must still open."""
    for _ in range(2):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}
        )
        assert result["type"] == "form"
