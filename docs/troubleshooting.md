# Troubleshooting

Start with the *Status* sensor (per coordinator: has it data, and the last
error) and *Settings → Repairs*. Repair issues about missing sensors clear
themselves once the sensor reports again. **Download diagnostics** on the
integration page gives the full state with sensor IDs redacted, including
which expert settings differ from their defaults. For more detail:

```yaml
logger:
  logs:
    custom_components.heating_curve_optimizer: debug
```

## Entities are missing or unavailable

- **Only two sensors appear**: no heating zone has been added yet.
- **Price sensor unavailable**: the repair issue names the sensor. With only
  a current price, and no [supported forecast](installation.md#requirements),
  the plan assumes that price for the whole horizon.
- **No weather data**: open-meteo.com could not be reached. The last forecast
  is used for the hours it covers.

## The offset is not applied to the heat pump

Does the entity ID in your automation exist? It
[depends on your language](quick-start.md#writing-the-automation-yourself),
and a wrong ID gives no error. The [blueprint](quick-start.md#4-apply-the-offset)
avoids this.

## The offset is always low, or always high

- Without a usable indoor sensor the plan starts from the target temperature:
  see `indoor_temperature_source` on *Net heat demand*. A reading outside
  0–50 °C, or none for 12 hours, counts as unavailable.
- The heating curve settings must match the curve on the heat pump.
- `ua_w_per_k_in_use` on the *Calibration* sensor shows the heat loss in use.
  An energy label far from reality makes the house look leakier or tighter;
  calibration corrects this over time.

## Calibration does not progress

`last_result` and `excluded_windows` on the *Calibration* sensor tell why:

| Value | Meaning |
|---|---|
| `fitted` | Working. |
| `no_indoor_sensor` | No working indoor temperature sensor. |
| `no_power_reading` | No heat pump power sensor, or its unit is not W or kW. |
| `multi_zone` | Several zones share the heat pump; calibration is off. |
| `excluded_dhw`, `excluded_window_open` | Tap water run or open window. |
| `excluded_temperature_jump` | The indoor temperature jumped more than 1 °C between runs. |
| `elapsed_gap` | Data gap, or the temperature did not move 0.3 °C in 6 hours. |
| `implausible` | The fit is outside the plausible range and not used. |

*Provisional* with enough samples usually means too few cooling (or heating)
windows, or a low `r_squared`: the building needs some variation. Clear a
wrong fit with the action `heating_curve_optimizer.reset_thermal_calibration`.

## COP model does not match the measured COP

This repair issue appears when the measured COP over the stored history is
below 0.7× or above 1.4× the COP model at the same temperatures.

Check the heat measurement first. A heat meter, or the heat pump's own heat
counter, is the best source. Flow × supply-return spread is only as good as
the two temperature sensors: a return sensor that reads a little low inflates
the heat. A measured COP above about half the Carnot limit
`(T_supply + 273) / (T_supply − T_outdoor)` is implausible, and so is a
return temperature below the room temperature.

When the measurement is right, set the zone's calibration to *Apply* or
adjust the COP settings. Datasheets give lab values; cycling, defrost and the
circulation pump cost some efficiency (one LG Therma V ran at about 0.8× its
datasheet COP in mild weather, by its own heat counter).

## Gas boiler advice

- **Advised never turns on**: the plan coasts now, or the heat pump makes the
  heat more cheaply. See `heat_needed_now`, `gas_cheaper_than_plan` and
  `comfort_reason`.
- **Gas is cheaper, but not advised**: *Cheaper* compares heat made now. The
  advice compares with what the plan pays, and a house pre-heated in cheap
  hours coasts through the peak on heat already bought.

## Cumulative savings go down

Expected while pre-heating: the extra cost is booked when it is made, the
saving when the building coasts through the expensive hours.

## Validating the models after a few days

Run this on a diagnostics download, in the
[development environment](development.md):

```bash
python scripts/validate_diagnostics.py config_entry-heating_curve_optimizer-....json
```

It replays the stored 5-minute history and reports the 6-hour-ahead error of
the one-node model against *Mass + air*, the measured against the modelled
COP, run and pause durations, and how often the PV adjustment changed.
