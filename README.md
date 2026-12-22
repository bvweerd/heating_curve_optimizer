# Heating Curve Optimizer

<!-- ha-marketplace:exclude-start -->
[![GitHub Release](https://img.shields.io/github/release/bvweerd/heating_curve_optimizer.svg?style=flat-square)](https://github.com/bvweerd/heating_curve_optimizer/releases)
[![License](https://img.shields.io/github/license/bvweerd/heating_curve_optimizer.svg?style=flat-square)](LICENSE)
[![Marketplace](https://img.shields.io/badge/Marketplace-Custom-orange.svg?style=flat-square)](https://www.home-assistant.io/blog/2026/11/04/release-202611/)
<!-- ha-marketplace:exclude-end -->

A Home Assistant integration that plans the **heating curve offset** of a
weather-compensated heat pump for the next 24 hours: heat when electricity
is cheap and the heat pump is efficient, coast when it is expensive, and
keep the indoor temperature inside the comfort band you choose.

> **Experimental.** The integration only publishes sensors; you apply the
> planned offset to your heat pump with your own automation. Watch your
> installation closely during the first weeks.

📖 **Documentation:** <https://bvweerd.github.io/heating_curve_optimizer/>

- Uses the weather forecast from [open-meteo.com](https://open-meteo.com) (no
  account needed) and the price forecast of your own sensor (Nord Pool,
  ENTSO-E, Dynamic Energy Contract Calculator, …), per 15 or 60 minutes.
- Models the house (heat loss, thermal mass, sun, emitters) and the heat pump
  (COP, defrost, capacity), and finds the cheapest offset sequence
  (−4 … +4 °C) that stays within the comfort band.
- Learns the real heat loss, COP and emitters from your measurements.
- Optional: PV arrays, a real-time PV-surplus layer, advice for a hybrid gas
  boiler, several heating zones.

<!-- ha-marketplace:exclude-start -->
## Installation

*Settings → Marketplace → Add from link* (Home Assistant 2026.11+) → enter
`https://github.com/bvweerd/heating_curve_optimizer` and install
**Heating Curve Optimizer**. On 2025.4 to 2026.10: HACS → Integrations → ⋮ →
*Custom repositories* → add this repository as *Integration*, install,
restart.

<!-- ha-marketplace:exclude-end -->

## Setup

1. *Settings → Devices & services → Add integration → Heating Curve
   Optimizer*: select your price sensor, enter the heat pump's COP data and
   its heating curve.
2. On the integration page, **Add heating zone**: floor area, energy label,
   construction, emitters, windows, setpoint and indoor temperature sensor.
3. Apply `sensor.heating_curve_optimizer_planned_offset` to your heat pump;
   the [quick start](https://bvweerd.github.io/heating_curve_optimizer/quick-start/)
   has an example automation.

## Development

See [docs/development.md](docs/development.md).

## License

GNU General Public License v3.0, see [LICENSE](LICENSE).
