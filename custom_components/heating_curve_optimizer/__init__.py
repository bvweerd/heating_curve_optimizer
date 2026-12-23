"""Heating Curve Optimizer integration."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import storage
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.start import async_at_started

from .const import (
    CONF_AREA_M2,
    CONF_GAS_BOILER_EFFICIENCY,
    CONF_GAS_BOILER_HEAT_OUTPUT_KW,
    CONF_GAS_BOILER_HEAT_POWER_SENSOR,
    CONF_GAS_BOILER_HEATING_SENSOR,
    CONF_GAS_CALORIFIC_VALUE,
    CONF_GAS_METER_SENSOR,
    CONF_SMALL_AREA_CONFIRMED,
    DOMAIN,
    ENTITY_MANAGED_OPTIONS,
    GAS_SUBENTRY_TYPE,
    PLATFORMS,
    PV_SUBENTRY_TYPE,
    SMALL_AREA_M2,
    ZONE_SUBENTRY_TYPE,
)
from .coordinator_heat import HeatCalculationCoordinator
from .coordinator_optimization import OptimizationCoordinator
from .coordinator_weather import WeatherDataCoordinator
from .gas_boiler_coordinator import GasBoilerCoordinator

if TYPE_CHECKING:
    # Home Assistant 2026.10+ validates with probatio and aliases voluptuous to it
    # at runtime, so Core's signatures expect probatio types. Older releases still
    # ship voluptuous, which is why the runtime import stays as it is.
    import probatio as vol
else:
    import voluptuous as vol

_LOGGER = logging.getLogger(__name__)

# A TypedDict before Home Assistant 2026.12, a dataclass from then on. Type
# checkers accept expanding a plain dict only for the latter.
_new_device_info = cast("Callable[..., DeviceInfo]", DeviceInfo)

# Stores of one zone, named <domain>_<zone id>_<name>.
LEARNED_DATA_STORES = (
    "thermal_calibration",
    "mass_model",
    "gas_output",
    "energy_signature",
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_MANIFEST: dict[str, Any] = json.loads(
    (Path(__file__).parent / "manifest.json").read_text(encoding="utf-8")
)

SERVICE_RESET_THERMAL_CALIBRATION = "reset_thermal_calibration"
SERVICE_ENTRY_ID = "entry_id"
_SERVICE_RESET_SCHEMA = vol.Schema({vol.Optional(SERVICE_ENTRY_ID): cv.string})

# Delay before the first optimization run, so entities exist before the
# (comparatively slow) DP result arrives.
FIRST_REFRESH_DELAY_S = 5
FIRST_REFRESH_TIMEOUT_S = 120
FIRST_REFRESH_POLL_S = 2


@dataclass
class HeatingCurveOptimizerData:
    """Runtime data stored on the config entry (`entry.runtime_data`)."""

    weather_coordinator: WeatherDataCoordinator
    # None until the first heating-zone subentry is added.
    heat_coordinator: HeatCalculationCoordinator | None
    optimization_coordinator: OptimizationCoordinator | None
    config: dict[str, Any]
    device: DeviceInfo
    # Device for everything that describes the heat pump itself (plan-active
    # advice, planned COP, cost per kWh, measured thermal sensors). The
    # heat-pump *settings* deliberately stay in the main entry options; this
    # is only the device grouping in the UI.
    heatpump_device: DeviceInfo
    # Additional (non-primary) zones keyed by subentry id: heat_coordinator,
    # optimization_coordinator, config, device, name.
    zones: dict[str, dict[str, Any]] = field(default_factory=dict)
    gas_boiler_coordinator: GasBoilerCoordinator | None = None
    gas_boiler_device: DeviceInfo | None = None
    gas_boiler_subentry_id: str | None = None
    # entry.options at setup, to tell structural changes from setpoint edits.
    options: dict[str, Any] = field(default_factory=dict)


async def _async_handle_reset_thermal_calibration(
    hass: HomeAssistant, call: ServiceCall
) -> None:
    """Reset thermal calibration for one or all entries (all zones)."""
    requested_entry_id = call.data.get(SERVICE_ENTRY_ID)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if requested_entry_id is not None and entry.entry_id != requested_entry_id:
            continue
        runtime_data: HeatingCurveOptimizerData | None = getattr(
            entry, "runtime_data", None
        )
        if runtime_data is None:
            continue
        coordinators = [runtime_data.optimization_coordinator] + [
            zone["optimization_coordinator"] for zone in runtime_data.zones.values()
        ]
        for coordinator in coordinators:
            if coordinator is not None:
                await coordinator.async_reset_thermal_calibration()


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once."""
    if hass.services.has_service(DOMAIN, SERVICE_RESET_THERMAL_CALIBRATION):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_RESET_THERMAL_CALIBRATION,
        partial(_async_handle_reset_thermal_calibration, hass),
        schema=_SERVICE_RESET_SCHEMA,
    )


def _zone_subentries(entry: ConfigEntry) -> list[tuple[str, Any]]:
    """Heating-zone subentries in creation order; the first is the primary zone."""
    return [
        (subentry_id, subentry)
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == ZONE_SUBENTRY_TYPE
    ]


def _child_device(
    identifier: str,
    name: str | None,
    model: str,
    sw_version: str,
    entry: ConfigEntry,
    parent_device_id: str,
    *,
    translation_key: str | None = None,
) -> DeviceInfo:
    """DeviceInfo for a subentry device, linked to the main device.

    Pass either a fixed ``name`` (a subentry title) or a ``translation_key``.
    Newer Home Assistant releases link by registry id (``via_device_id``);
    older ones only accept the parent's identifier tuple (``via_device``).
    """
    info: dict[str, Any] = {
        "identifiers": {(DOMAIN, identifier)},
        "manufacturer": "Heating Curve Optimizer",
        "model": model,
        "sw_version": sw_version,
    }
    if translation_key is not None:
        info["translation_key"] = translation_key
    else:
        info["name"] = name
    if "via_device_id" in DeviceInfo.__annotations__:
        info["via_device_id"] = parent_device_id
    else:
        info["via_device"] = (DOMAIN, entry.entry_id)
    return _new_device_info(**info)


def _schedule_first_refresh(
    hass: HomeAssistant,
    entry: ConfigEntry,
    coordinator: Any,
    *,
    ready: Callable[[], bool] | None = None,
) -> None:
    """Run a coordinator's first refresh off the setup path, once its inputs exist.

    After a restart the source sensors (prices, indoor temperature) usually
    belong to integrations that are still loading. Refreshing right away
    logs an error, raises a repair issue and - for the plan - starts from
    the target-temperature fallback. So wait until Home Assistant has
    started, then until ``ready()`` holds (bounded by
    ``FIRST_REFRESH_TIMEOUT_S``, so a broken sensor still surfaces).
    """

    async def _refresh() -> None:
        await _async_wait_started(hass)
        await asyncio.sleep(FIRST_REFRESH_DELAY_S)
        if ready is not None:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + FIRST_REFRESH_TIMEOUT_S
            while not ready() and loop.time() < deadline:
                await asyncio.sleep(FIRST_REFRESH_POLL_S)
        await coordinator.async_request_refresh()

    entry.async_create_background_task(
        hass, _refresh(), f"{DOMAIN}_first_refresh_{coordinator.name}"
    )


async def _async_wait_started(hass: HomeAssistant) -> None:
    """Return once Home Assistant has started (immediately when it has)."""
    started = asyncio.Event()

    @callback
    def _set(_hass: HomeAssistant) -> None:
        started.set()

    unsub = async_at_started(hass, _set)
    try:
        await started.wait()
    finally:
        unsub()


async def _async_setup_zone(
    hass: HomeAssistant,
    entry: ConfigEntry,
    weather_coordinator: WeatherDataCoordinator,
    zone_config: dict[str, Any],
    zone_id: str,
    *,
    primary: bool,
    subentry_id: str,
    calibration_allowed: bool,
    zone_count: int,
) -> tuple[HeatCalculationCoordinator, OptimizationCoordinator]:
    """Create and start the coordinator pair of one heating zone."""
    heat_coordinator = HeatCalculationCoordinator(
        hass,
        entry,
        weather_coordinator,
        zone_config,
        zone_id,
        live_options=primary,
    )
    await heat_coordinator.async_setup()
    await heat_coordinator.async_refresh()

    optimization_coordinator = OptimizationCoordinator(
        hass,
        entry,
        heat_coordinator,
        zone_config,
        zone_id,
        subentry_id=subentry_id,
        calibration_allowed=calibration_allowed,
        zone_count=zone_count,
    )
    # The heat sensors show the building model the optimizer uses.
    heat_coordinator.building_provider = optimization_coordinator.building_config
    await optimization_coordinator.async_setup()
    _schedule_first_refresh(
        hass,
        entry,
        optimization_coordinator,
        ready=optimization_coordinator.inputs_ready,
    )
    return heat_coordinator, optimization_coordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry."""
    _async_register_services(hass)

    config = {**entry.data, **entry.options}
    config["pv_arrays"] = [
        dict(subentry.data)
        for subentry in entry.subentries.values()
        if subentry.subentry_type == PV_SUBENTRY_TYPE
    ]
    # The gas boiler's meter (calibration) and its heating sensor (heat into
    # the building model) are inputs for every zone.
    for subentry in entry.subentries.values():
        if subentry.subentry_type == GAS_SUBENTRY_TYPE:
            config |= {
                key: subentry.data[key]
                for key in (
                    CONF_GAS_METER_SENSOR,
                    CONF_GAS_BOILER_EFFICIENCY,
                    CONF_GAS_CALORIFIC_VALUE,
                    CONF_GAS_BOILER_HEAT_POWER_SENSOR,
                    CONF_GAS_BOILER_HEATING_SENSOR,
                    CONF_GAS_BOILER_HEAT_OUTPUT_KW,
                )
                if subentry.data.get(key) is not None
            }

    # A temporary open-meteo outage must not block setup: entities show
    # unavailable until the next poll succeeds.
    weather_coordinator = WeatherDataCoordinator(hass, entry)
    await weather_coordinator.async_refresh()

    sw_version = _MANIFEST.get("version", "unknown")
    device_fields: dict[str, Any] = {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "Heating Curve Optimizer",
        "manufacturer": "Heating Curve Optimizer",
        "model": "Heat pump optimizer",
        "sw_version": sw_version,
    }
    device = _new_device_info(**device_fields)
    dev_reg = dr.async_get(hass)
    parent = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, **device_fields
    )

    zone_subentries = _zone_subentries(entry)
    _async_check_floor_areas(hass, entry)
    heat_coordinator: HeatCalculationCoordinator | None = None
    optimization_coordinator: OptimizationCoordinator | None = None
    zones: dict[str, dict[str, Any]] = {}

    for index, (subentry_id, subentry) in enumerate(zone_subentries):
        zone_config = {**config, **subentry.data}
        if index == 0:
            # The primary zone keeps the entry's own identity (unique_ids,
            # calibration storage) and its setpoints are live-adjustable.
            heat_coordinator, optimization_coordinator = await _async_setup_zone(
                hass,
                entry,
                weather_coordinator,
                zone_config,
                entry.entry_id,
                primary=True,
                subentry_id=subentry_id,
                calibration_allowed=len(zone_subentries) == 1,
                zone_count=len(zone_subentries),
            )
            continue
        zone_id = f"{entry.entry_id}_{subentry_id}"
        # With several zones the heat pump's power cannot be attributed to
        # one of them, so calibration is disabled.
        zone_heat, zone_optimization = await _async_setup_zone(
            hass,
            entry,
            weather_coordinator,
            zone_config,
            zone_id,
            primary=False,
            subentry_id=subentry_id,
            calibration_allowed=False,
            zone_count=len(zone_subentries),
        )
        zones[subentry_id] = {
            "heat_coordinator": zone_heat,
            "optimization_coordinator": zone_optimization,
            "config": zone_config,
            "device": _child_device(
                zone_id, subentry.title, "Heating zone", sw_version, entry, parent.id
            ),
            "name": subentry.title,
        }

    gas_boiler_coordinator: GasBoilerCoordinator | None = None
    gas_boiler_device: DeviceInfo | None = None
    gas_boiler_subentry_id: str | None = None
    gas_subentries = [
        (subentry_id, subentry)
        for subentry_id, subentry in entry.subentries.items()
        if subentry.subentry_type == GAS_SUBENTRY_TYPE
    ]
    if gas_subentries and heat_coordinator and optimization_coordinator:
        gas_boiler_subentry_id, gas_subentry = gas_subentries[0]
        gas_boiler_coordinator = GasBoilerCoordinator(
            hass,
            entry,
            heat_coordinator,
            optimization_coordinator,
            {**config, **gas_subentry.data},
            entry.entry_id,
        )
        await gas_boiler_coordinator.async_setup()
        _schedule_first_refresh(
            hass,
            entry,
            gas_boiler_coordinator,
            ready=gas_boiler_coordinator.inputs_ready,
        )
        # Translated device name (the single gas subentry has a fixed title),
        # so the short entity names read "Gas boiler Advised" / "Gasketel
        # Inzetten" instead of doubling the device name.
        gas_boiler_device = _child_device(
            f"{entry.entry_id}_gas_boiler",
            None,
            "Hybrid gas boiler",
            sw_version,
            entry,
            parent.id,
            translation_key="gas_boiler",
        )

    # The heat pump always gets its own child device: its advice, planned COP
    # and cost live there, so the short entity names never land on the main
    # device. The name is translated (``device.heat_pump`` in strings.json).
    heatpump_device = _child_device(
        f"{entry.entry_id}_heat_pump",
        None,
        "Heat pump",
        sw_version,
        entry,
        parent.id,
        translation_key="heat_pump",
    )

    entry.runtime_data = HeatingCurveOptimizerData(
        weather_coordinator=weather_coordinator,
        heat_coordinator=heat_coordinator,
        optimization_coordinator=optimization_coordinator,
        config=config,
        device=device,
        zones=zones,
        gas_boiler_coordinator=gas_boiler_coordinator,
        gas_boiler_device=gas_boiler_device,
        gas_boiler_subentry_id=gas_boiler_subentry_id,
        heatpump_device=heatpump_device,
        options=dict(entry.options),
    )
    _LOGGER.debug(
        "Set up entry %s (device %s) with %d zone(s)",
        entry.entry_id,
        parent.id,
        len(zone_subentries),
    )

    entry.async_on_unload(entry.add_update_listener(_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload on structural changes; re-optimize on setpoint changes.

    The number/climate entities store the primary zone's target temperature
    and hysteresis in ``entry.options``. Such an edit needs no reload - the
    heat coordinator reads those options live - but it must reach the
    optimizer right away, so the primary zone is refreshed in dependency
    order instead.
    """
    runtime_data: HeatingCurveOptimizerData | None = getattr(
        entry, "runtime_data", None
    )
    if runtime_data is None:
        return

    old_options = runtime_data.options
    new_options = dict(entry.options)
    changed = {
        key
        for key in set(old_options) | set(new_options)
        if old_options.get(key) != new_options.get(key)
    }
    if changed and changed <= ENTITY_MANAGED_OPTIONS:
        runtime_data.options = new_options
        if runtime_data.heat_coordinator is not None:
            await runtime_data.heat_coordinator.async_refresh()
        if runtime_data.optimization_coordinator is not None:
            await runtime_data.optimization_coordinator.async_request_refresh()
        return

    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, config_entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing devices left behind by deleted subentries."""
    active = {config_entry.entry_id, f"{config_entry.entry_id}_heat_pump"}
    for subentry_id, subentry in config_entry.subentries.items():
        if subentry.subentry_type == ZONE_SUBENTRY_TYPE:
            active.add(f"{config_entry.entry_id}_{subentry_id}")
        elif subentry.subentry_type == GAS_SUBENTRY_TYPE:
            active.add(f"{config_entry.entry_id}_gas_boiler")
    return not any(
        domain == DOMAIN and identifier in active
        for domain, identifier in device_entry.identifiers
    )


def _async_check_floor_areas(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Point out zones whose floor area looks like the form's old default."""
    for subentry_id, subentry in _zone_subentries(entry):
        area = float(subentry.data.get(CONF_AREA_M2) or 0.0)
        if area < SMALL_AREA_M2 and not subentry.data.get(CONF_SMALL_AREA_CONFIRMED):
            ir.async_create_issue(
                hass,
                DOMAIN,
                f"small_area_{entry.entry_id}_{subentry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="small_area",
                translation_placeholders={
                    "zone": subentry.title,
                    "area": f"{area:g}",
                },
            )


def _async_delete_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove this entry's repair issues.

    They are raised again on the next setup if the cause persists; without
    this, issues of a removed zone or gas boiler, or of an unloaded entry,
    would stay behind forever.
    """
    registry = ir.async_get(hass)
    others = [
        other
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    for domain, issue_id in list(registry.issues):
        if domain != DOMAIN:
            continue
        if entry.entry_id in issue_id or not others:
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what the zones of a removed entry have learned."""
    zone_ids = [entry.entry_id] + [
        f"{entry.entry_id}_{subentry_id}" for subentry_id, _ in _zone_subentries(entry)
    ]
    for zone_id in zone_ids:
        for name in LEARNED_DATA_STORES:
            await storage.Store[dict[str, Any]](
                hass, 1, f"{DOMAIN}_{zone_id}_{name}"
            ).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry (coordinators shut down with the entry)."""
    unload_ok = bool(await hass.config_entries.async_unload_platforms(entry, PLATFORMS))
    if unload_ok:
        _async_delete_issues(hass, entry)
    if unload_ok and not [
        other
        for other in hass.config_entries.async_loaded_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]:
        hass.services.async_remove(DOMAIN, SERVICE_RESET_THERMAL_CALIBRATION)
    return unload_ok
