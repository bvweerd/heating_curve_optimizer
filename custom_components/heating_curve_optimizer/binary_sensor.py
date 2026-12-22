"""Binary sensors for the Heating Curve Optimizer integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

# Entities are updated via their coordinator, never by per-entity I/O,
# so there is no reason to serialize updates against each other.
PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class HcoBinarySensorEntityDescription(BinarySensorEntityDescription):
    """Describes a coordinator-backed binary sensor."""

    value_fn: Callable[[dict[str, Any]], bool | None]
    available_fn: Callable[[dict[str, Any]], bool]
    attrs_fn: Callable[[dict[str, Any]], dict[str, Any]]


def _comparison_available(data: dict[str, Any]) -> bool:
    """Whether the gas comparison could be made."""
    return bool(data.get("available", False))


def _heat_pump_advised(data: dict[str, Any]) -> bool:
    """Heat is needed now (or comfort is at risk) and gas is not advised."""
    needed = data.get("heat_needed_now") or data.get("comfort_at_risk")
    return bool(needed) and not data.get("prefer_gas_boiler", False)


def _price_comparison(data: dict[str, Any]) -> dict[str, Any]:
    """The cost per kWh of heat made now, behind both "cheaper" flags."""
    return {
        key: data.get(key)
        for key in (
            "heat_pump_cost_now_eur_per_kwh",
            "gas_cost_eur_per_kwh",
            "savings_eur_per_kwh",
            "savings_pct",
            "close_call",
            "price_verdict_since",
        )
    }


# Does the plan call for heat right now, whichever source makes it? Computed
# over the whole horizon, so it switches well ahead of a sunny spell or a
# cold snap.
PLAN_ACTIVE = HcoBinarySensorEntityDescription(
    key="heat_pump_plan_active",
    translation_key="heat_pump_plan_active",
    device_class=BinarySensorDeviceClass.RUNNING,
    value_fn=lambda d: d.get("heat_pump_plan_on"),
    available_fn=lambda d: d.get("heat_pump_plan_on") is not None,
    attrs_fn=lambda d: {
        "offset": d.get("offset"),
        "planned_supply_temperature": next(iter(d.get("supply_temps") or []), None),
        "buffer_kwh": d.get("buffer_kwh"),
        "changes_at": d.get("heat_pump_plan_change_at"),
        "changes_in_minutes": d.get("heat_pump_plan_change_minutes"),
        "hold_until": d.get("heat_pump_plan_hold_until"),
    },
)

# Run advice for the gas boiler: the heat pump cannot restore the comfort
# band, or heat is needed now and gas is the cheaper source for it.
GAS_BOILER_ADVISED = HcoBinarySensorEntityDescription(
    key="gas_boiler_preferred",
    translation_key="gas_boiler_preferred",
    value_fn=lambda d: bool(d.get("prefer_gas_boiler", False)),
    available_fn=_comparison_available,
    attrs_fn=lambda d: {
        "heat_needed_now": d.get("heat_needed_now"),
        "comfort_at_risk": d.get("comfort_at_risk"),
        "comfort_reason": d.get("comfort_reason"),
        "gas_cheaper_than_plan": d.get("gas_cheaper_than_plan"),
        "comfort_backup": d.get("comfort_backup"),
        "lowest_planned_indoor_temp": d.get("lowest_planned_indoor_temp"),
        "heat_pump_plan_cost_eur_per_kwh": d.get("heat_pump_cost_eur_per_kwh"),
        "gas_cost_eur_per_kwh": d.get("gas_cost_eur_per_kwh"),
        "plan_savings_eur_per_kwh": d.get("plan_savings_eur_per_kwh"),
    },
)

# Its counterpart for the heat pump; never both on, so the two sources are
# not run in parallel.
HEAT_PUMP_ADVISED = HcoBinarySensorEntityDescription(
    key="heat_pump_advised",
    translation_key="heat_pump_advised",
    device_class=BinarySensorDeviceClass.RUNNING,
    value_fn=_heat_pump_advised,
    available_fn=_comparison_available,
    attrs_fn=lambda d: {
        "heat_needed_now": d.get("heat_needed_now"),
        "comfort_at_risk": d.get("comfort_at_risk"),
        "gas_boiler_advised": d.get("prefer_gas_boiler"),
        "heat_pump_plan_cost_eur_per_kwh": d.get("heat_pump_cost_eur_per_kwh"),
        "gas_cost_eur_per_kwh": d.get("gas_cost_eur_per_kwh"),
    },
)

# Pure price comparison for heat made now. It ignores comfort and the plan: a
# pre-heated house can coast through a peak on heat bought earlier, so gas can
# be cheaper now while the advice still says heat pump. Within the dead band
# (`close_call`) both are off.
GAS_BOILER_CHEAPER = HcoBinarySensorEntityDescription(
    key="gas_boiler_cheaper",
    translation_key="gas_boiler_cheaper",
    value_fn=lambda d: bool(d.get("gas_cheaper", False)),
    available_fn=_comparison_available,
    attrs_fn=_price_comparison,
)
HEAT_PUMP_CHEAPER = HcoBinarySensorEntityDescription(
    key="heat_pump_cheaper",
    translation_key="heat_pump_cheaper",
    value_fn=lambda d: bool(d.get("heat_pump_cheaper", False)),
    available_fn=_comparison_available,
    attrs_fn=_price_comparison,
)


class HcoBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Advice read from a coordinator; the integration never switches anything."""

    entity_description: HcoBinarySensorEntityDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: Any,
        zone_id: str,
        device: DeviceInfo,
        description: HcoBinarySensorEntityDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{zone_id}_{description.key}"
        self._attr_device_info = device

    @property
    def is_on(self) -> bool | None:
        """Return the advice; unknown without data."""
        data = self.coordinator.data
        return self.entity_description.value_fn(data) if data else None

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self.entity_description.available_fn(self.coordinator.data)
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return what the advice is based on."""
        data = self.coordinator.data
        return self.entity_description.attrs_fn(data) if data else {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the binary sensors for a config entry."""
    runtime_data = getattr(entry, "runtime_data", None)
    if runtime_data is None or runtime_data.heat_coordinator is None:
        return

    if runtime_data.optimization_coordinator is not None:
        # On the main device: with a gas boiler either source may make the heat.
        async_add_entities(
            [
                HcoBinarySensor(
                    runtime_data.optimization_coordinator,
                    entry.entry_id,
                    runtime_data.device,
                    PLAN_ACTIVE,
                )
            ]
        )

    for subentry_id, zone_data in runtime_data.zones.items():
        async_add_entities(
            [
                HcoBinarySensor(
                    zone_data["optimization_coordinator"],
                    f"{entry.entry_id}_{subentry_id}",
                    zone_data["device"],
                    PLAN_ACTIVE,
                )
            ],
            config_subentry_id=subentry_id,
        )

    gas = runtime_data.gas_boiler_coordinator
    if gas is not None:
        async_add_entities(
            [
                HcoBinarySensor(
                    gas, entry.entry_id, runtime_data.gas_boiler_device, description
                )
                for description in (GAS_BOILER_ADVISED, GAS_BOILER_CHEAPER)
            ],
            config_subentry_id=runtime_data.gas_boiler_subentry_id,
        )
        # The heat pump's flags live on the heat pump device, even though
        # their data comes from the (optional) gas comparison.
        async_add_entities(
            [
                HcoBinarySensor(
                    gas, entry.entry_id, runtime_data.heatpump_device, description
                )
                for description in (HEAT_PUMP_CHEAPER, HEAT_PUMP_ADVISED)
            ]
        )
