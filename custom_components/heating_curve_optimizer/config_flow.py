"""Config flow for the Heating Curve Optimizer integration.

The main entry holds what is shared by the whole installation: price
sensors, heat pump parameters, the heating curve and optional real-time
sensors. Heating zones, PV arrays and the optional gas boiler are config
subentries, added from the integration page after setup.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import aiohttp
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from homeassistant.helpers.translation import async_get_translations

from .companion_integrations import (
    DetectedPvArray,
    DetectedSensor,
    detect_gas_price_sensor,
    detect_main_flow_sensors,
    detect_pv_arrays,
)
from .config_schemas import (
    FIELD_USE_DETECTED,
    MAIN_DEFAULTS,
    build_gas_boiler_schema,
    build_main_schema,
    build_pv_array_schema,
    build_zone_schema,
    flatten_main_input,
    normalize_gas_boiler_input,
    normalize_pv_array_input,
    pv_array_title,
    validate_main_config,
    validate_zone_input,
)
from .const import (
    CONF_AREA_M2,
    CONF_GAS_PRICE_SENSOR,
    CONF_PV_DC_COUPLED,
    CONF_PV_EFFICIENCY_FACTOR,
    CONF_PV_ORIENTATION,
    CONF_PV_PEAK_POWER_KWP,
    CONF_PV_TILT,
    CONF_SMALL_AREA_CONFIRMED,
    DOMAIN,
    ENTITY_MANAGED_OPTIONS,
    GAS_SUBENTRY_TYPE,
    PV_SUBENTRY_TYPE,
    SMALL_AREA_M2,
    ZONE_SUBENTRY_TYPE,
)

if TYPE_CHECKING:
    # Home Assistant 2026.10+ validates with probatio and aliases voluptuous to it
    # at runtime, so Core's signatures expect probatio types. Older releases still
    # ship voluptuous, which is why the runtime import stays as it is.
    import probatio as vol
else:
    import voluptuous as vol

# --- selector helpers -------------------------------------------------------


async def _test_api_connection(hass: HomeAssistant) -> str | None:
    """Check that open-meteo.com is reachable; return an error key or None."""
    session = async_get_clientsession(hass)
    url = "https://api.open-meteo.com/v1/forecast?" + urlencode(
        {
            "latitude": hass.config.latitude,
            "longitude": hass.config.longitude,
            "hourly": "temperature_2m",
            "forecast_days": "1",
        }
    )
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return "cannot_connect"
    except (aiohttp.ClientError, TimeoutError):
        return "cannot_connect"
    return None


# --- main entry ---------------------------------------------------------------


class HeatingCurveOptimizerConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._defaults: dict[str, Any] = dict(MAIN_DEFAULTS)
        self._detected: dict[str, DetectedSensor] = {}

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Heating zones, PV arrays and the gas boiler are subentries."""
        return {
            ZONE_SUBENTRY_TYPE: HeatingZoneSubentryFlow,
            PV_SUBENTRY_TYPE: HeatingPvArraySubentryFlow,
            GAS_SUBENTRY_TYPE: HeatingGasBoilerSubentryFlow,
        }

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return HeatingCurveOptimizerOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the main form (after offering companion-integration prefill)."""
        # A form left open in a closed browser tab must not block a new attempt.
        await self.async_set_unique_id(DOMAIN, raise_on_progress=False)
        self._abort_if_unique_id_configured()

        if user_input is None and not self._detected:
            self._detected = detect_main_flow_sensors(self.hass)
            if self._detected:
                return await self.async_step_detected_integrations()

        errors: dict[str, str] = {}
        if user_input is not None:
            flat = flatten_main_input(user_input)
            errors = validate_main_config(flat)
            if not errors and (
                connection_error := await _test_api_connection(self.hass)
            ):
                errors["base"] = connection_error
            if not errors:
                return self.async_create_entry(
                    title="Heating Curve Optimizer", data=flat
                )
            self._defaults.update({k: v for k, v in flat.items() if v is not None})

        return self.async_show_form(
            step_id="user", data_schema=build_main_schema(self._defaults), errors=errors
        )

    async def async_step_detected_integrations(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Offer to prefill sensors found in Battery Controller / DECC.

        One multi-select list (all selected by default) instead of a
        checkbox per sensor: each line names the setting, the entity and
        the integration it was found in.
        """
        if user_input is not None:
            for field in user_input.get(FIELD_USE_DETECTED, []):
                if field in self._detected:
                    self._defaults[field] = self._detected[field].entity_id
            return await self.async_step_user()

        translations = await async_get_translations(
            self.hass, self.hass.config.language, "selector", {DOMAIN}
        )
        prefix = f"component.{DOMAIN}.selector.{FIELD_USE_DETECTED}.options."
        options = [
            SelectOptionDict(
                value=field,
                label=f"{translations.get(prefix + field, field)}: "
                f"{detected.label} ({detected.source})",
            )
            for field, detected in self._detected.items()
        ]
        schema = vol.Schema(
            {
                vol.Optional(
                    FIELD_USE_DETECTED, default=list(self._detected)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=options, multiple=True, mode=SelectSelectorMode.LIST
                    )
                )
            }
        )
        return self.async_show_form(step_id="detected_integrations", data_schema=schema)


class HeatingCurveOptimizerOptionsFlow(OptionsFlow):
    """Edit the main entry's settings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the same form as the initial setup."""
        current = {**self.config_entry.data, **self.config_entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            flat = flatten_main_input(user_input)
            errors = validate_main_config(flat)
            if not errors:
                # Keep the setpoints the number/climate entities manage.
                managed = {
                    k: v
                    for k, v in self.config_entry.options.items()
                    if k in ENTITY_MANAGED_OPTIONS
                }
                return self.async_create_entry(data={**flat, **managed})
            current.update(flat)

        return self.async_show_form(
            step_id="init",
            data_schema=build_main_schema({**MAIN_DEFAULTS, **current}),
            errors=errors,
        )


# --- heating zone subentry --------------------------------------------------------


class HeatingZoneSubentryFlow(ConfigSubentryFlow):
    """Add or edit a heating zone."""

    _questioned_area: float | None = None

    def _small_area_error(self, data: dict[str, Any]) -> str | None:
        """Ask once whether a very small floor area is right.

        Submitting the same area again confirms it.
        """
        area = data[CONF_AREA_M2]
        if area >= SMALL_AREA_M2:
            return None
        if area != self._questioned_area:
            self._questioned_area = area
            return "area_small"
        data[CONF_SMALL_AREA_CONFIRMED] = True
        return None

    def _live_setpoints(self, subentry_id: str | None) -> dict[str, Any]:
        """Setpoints that the number and climate entities keep in the entry's
        options, when they belong to this zone: the first one, or the one
        about to become the first. They override the zone's own settings."""
        entry = self._get_entry()
        first = next(
            (
                key
                for key, subentry in entry.subentries.items()
                if subentry.subentry_type == ZONE_SUBENTRY_TYPE
            ),
            None,
        )
        if first != subentry_id:
            return {}
        return {
            key: value
            for key, value in entry.options.items()
            if key in ENTITY_MANAGED_OPTIONS and value is not None
        }

    def _drop_live_setpoints(self, subentry_id: str | None) -> None:
        """Make the setpoints entered in the form the ones in use."""
        if live := self._live_setpoints(subentry_id):
            entry = self._get_entry()
            self.hass.config_entries.async_update_entry(
                entry, options={k: v for k, v in entry.options.items() if k not in live}
            )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a heating zone."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data, error = validate_zone_input(user_input)
            if (error := error or self._small_area_error(data)) is None:
                self._drop_live_setpoints(None)
                return self.async_create_entry(title=data["name"], data=data)
            errors["base"] = error
        return self.async_show_form(
            step_id="user",
            data_schema=build_zone_schema(user_input or {}),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a heating zone."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data, error = validate_zone_input(user_input)
            if (error := error or self._small_area_error(data)) is None:
                self._drop_live_setpoints(subentry.subentry_id)
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=data["name"], data=data
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=build_zone_schema(
                user_input
                or {**subentry.data, **self._live_setpoints(subentry.subentry_id)}
            ),
            errors=errors,
        )


# --- PV array subentry -------------------------------------------------------------

_PV_IMPORT_CHOICE_MANUAL = "manual"


def _detected_pv_defaults(array: DetectedPvArray) -> dict[str, Any]:
    """Prefill the PV form from a Battery Controller array, name included."""
    defaults: dict[str, Any] = {"name": array.name} if array.name else {}
    return defaults | {
        CONF_PV_PEAK_POWER_KWP: array.peak_power_kwp,
        CONF_PV_ORIENTATION: array.orientation,
        CONF_PV_TILT: array.tilt,
        CONF_PV_EFFICIENCY_FACTOR: array.efficiency_factor,
        CONF_PV_DC_COUPLED: array.dc_coupled,
    }


class HeatingPvArraySubentryFlow(ConfigSubentryFlow):
    """Add or edit a PV array (optionally imported from Battery Controller)."""

    def __init__(self) -> None:
        """Initialize the flow."""
        self._defaults: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Offer an import from Battery Controller when it has arrays."""
        detected = detect_pv_arrays(self.hass)
        if not detected:
            return await self.async_step_configure()
        if user_input is not None:
            choice = user_input.get("import_choice", _PV_IMPORT_CHOICE_MANUAL)
            if choice != _PV_IMPORT_CHOICE_MANUAL:
                self._defaults = _detected_pv_defaults(detected[int(choice)])
            return await self.async_step_configure()

        options: list[SelectOptionDict] = [
            SelectOptionDict(value=_PV_IMPORT_CHOICE_MANUAL, label="—")
        ] + [
            SelectOptionDict(
                value=str(i),
                label=f"{array.name or f'Array {i + 1}'} "
                f"({array.peak_power_kwp:g} kWp, {array.source})",
            )
            for i, array in enumerate(detected)
        ]
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "import_choice", default=_PV_IMPORT_CHOICE_MANUAL
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=options, mode=SelectSelectorMode.LIST
                        )
                    )
                }
            ),
        )

    async def async_step_configure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Enter the array's parameters."""
        if user_input is not None:
            data = normalize_pv_array_input(user_input)
            return self.async_create_entry(title=pv_array_title(data), data=data)
        return self.async_show_form(
            step_id="configure", data_schema=build_pv_array_schema(self._defaults)
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a PV array."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            data = normalize_pv_array_input(user_input)
            return self.async_update_and_abort(
                self._get_entry(), subentry, title=pv_array_title(data), data=data
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=build_pv_array_schema(dict(subentry.data)),
        )


# --- gas boiler subentry -----------------------------------------------------------


class HeatingGasBoilerSubentryFlow(ConfigSubentryFlow):
    """Add or edit the (single) hybrid gas boiler."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add the gas boiler."""
        entry = self._get_entry()
        if any(
            sub.subentry_type == GAS_SUBENTRY_TYPE for sub in entry.subentries.values()
        ):
            return self.async_abort(reason="single_instance_allowed")
        if user_input is not None:
            return self.async_create_entry(
                title="Gas Boiler", data=normalize_gas_boiler_input(user_input)
            )
        defaults: dict[str, Any] = {}
        if (detected := detect_gas_price_sensor(self.hass)) is not None:
            defaults[CONF_GAS_PRICE_SENSOR] = detected.entity_id
        return self.async_show_form(
            step_id="user", data_schema=build_gas_boiler_schema(defaults)
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit the gas boiler."""
        subentry = self._get_reconfigure_subentry()
        if user_input is not None:
            return self.async_update_and_abort(
                self._get_entry(),
                subentry,
                title="Gas Boiler",
                data=normalize_gas_boiler_input(user_input),
            )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=build_gas_boiler_schema(dict(subentry.data)),
        )
