# Installation

## Requirements

- Home Assistant **2025.4** or newer, with internet access to
  `api.open-meteo.com` (no account needed).
- An electricity price sensor with a **forecast** attribute. Supported, in
  order of preference:
    1. `net_prices_today` / `net_prices_tomorrow`
    2. `raw_today` / `raw_tomorrow` with `start`/`value` entries (Nord Pool,
       [Dynamic Energy Contract Calculator](https://github.com/bvweerd/dynamic_energy_contract_calculator))
    3. `today_hours` / `tomorrow_hours` (OMIE)
    4. `forecast_prices` or `forecast`
    5. `raw_today` or `today` (and `…tomorrow`) lists without timestamps,
       from midnight; 92 values or more are quarter-hour prices

    Prices per MWh and in cents are converted, from the sensor's unit.
- Strongly recommended: an indoor temperature sensor per heating zone.

## Install

**Home Assistant 2026.11 and newer:** *Settings → Marketplace → Add from
link* → `https://github.com/bvweerd/heating_curve_optimizer`. This needs a
GitHub connection (device sign-in, read-only, public data only). An
installation made through HACS is migrated automatically.

**2026.10 and older:** HACS → Integrations → ⋮ → *Custom repositories* → add
the same link as *Integration*, install, restart Home Assistant.

**Manual:** copy `custom_components/heating_curve_optimizer` into
`config/custom_components` and restart Home Assistant.

Then *Settings → Devices & services → Add integration → Heating Curve
Optimizer* and continue with the [quick start](quick-start.md).

## Removal

*Settings → Devices & services → Heating Curve Optimizer → ⋮ → Delete*, then
uninstall it where you installed it. Everything the integration learned is
deleted with it.
