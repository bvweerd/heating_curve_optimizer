# CLAUDE.md

Home Assistant custom integration that plans the heating-curve offset of a
weather-compensated heat pump. **It publishes sensors only; it never actuates
hardware.** Users act on those sensors with a real heat pump, so missing,
stale or implausible input must lead to a safe plan or no plan, never to a
plan on made-up values.

Read instead of repeating here: [module layout](docs/development.md),
[model, optimizer, gas policy](docs/algorithm.md),
[calibration](docs/calibration.md), [entities](docs/entities.md).
Keep `docs/` in sync with behaviour changes (built with `--strict`).
Released versions are in use: entity and unique IDs, config entries and stored
data keep working or get a migration with a test. Obsolete internal code can go.

## Checks before pushing

```bash
pre-commit run --all-files   # includes mypy --strict (needs HA installed)
pytest                       # coverage floor 85 %
mkdocs build --strict        # when docs changed (requirements-docs.txt)
```

## Invariants

- **COP**: only `HeatPumpConfig.cop_at`. New COP-dependent code must call it.
- **Pure modules** (no Home Assistant imports): `building_model`,
  `heatpump_model`, `thermal_optimizer`, `gas_boiler_model`.
- **Time grid**: one DP step per price period, the first from now to the next
  price boundary. Every forecast goes through `resample_to_steps`; on-the-hour
  weather values first through `hourly_means`; open-meteo radiation is
  shifted one slot (preceding-hour mean). Ramp and run/pause counters advance
  on full periods only.
- **Input**: read "now" from weather through `weather_now()` (the forecast
  hour during an outage), temperatures through `read_temperature_c`, prices
  through `price_forecast.py`. Non-finite values are not readings. Without a
  usable indoor sensor the target temperature is assumed and repair issue
  `indoor_sensor_unavailable_*` raised.
- **Zones**: the first `heating_zone` subentry is the primary zone and uses
  `entry.entry_id` as its id; others `f"{entry_id}_{subentry_id}"`. Zone
  config = `{**main, **subentry.data}`. Calibration runs only with one zone.
- **Live setpoints**: number/climate entities write to `entry.options`
  (`ENTITY_MANAGED_OPTIONS`), which override the zone via
  `HeatCalculationCoordinator.effective_config()`. The update listener then
  refreshes the primary zone instead of reloading.
- **Switching** (`heat_pump_control`): `own_thermostat` (default) has no off
  action and holds target + 0.15; `follows_plan` has one, no thermostat, and
  minimum run/pause phases in the DP state.
- **Mass + air**: DP state is the mass temperature; comfort and thermostat on
  air, emitter on mass. The building calibration fit is not applied. History
  is kept in every zone; zone setting `air_coupling_kw_per_k` wins over the
  learned coupling.
- **PV-surplus layer** only raises the offset above the plan.
- **Hybrid**: the plan stays heat-pump-only; gas advice is derived from it.
- **Optimization data dict** (`coordinator_optimization.py`) is consumed by
  sensors, the gas coordinator and diagnostics: search all three before
  renaming a key.
- **Stored data**: a new store per zone also goes in `LEARNED_DATA_STORES`
  (`__init__.py`), so removing the entry deletes it.

## Conventions

- Python 3.13+. No `# type: ignore` for HA base classes.
- Entities use `has_entity_name` + `translation_key`; never set `_attr_name`.
  Icons in `icons.json`. Unique id: `f"{zone_id}_{key}"`.
- Coordinators take `config_entry` and raise `_update_failed(key)`, with the
  message in `strings.json` → `exceptions`.
- `strings.json` is the source: `translations/en.json` is an identical copy,
  `translations/nl.json` has the same keys, translated.
- Code, comments and docs are in English; only `translations/nl.json` is Dutch.
