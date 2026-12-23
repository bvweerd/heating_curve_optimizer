# Entities

Entity IDs assume English names and the default device names; in another
language they differ, see [how to find yours](quick-start.md#writing-the-automation-yourself). The unique ID
is the entry (or zone) ID plus the key in the last column.

## Main device

`…` stands for `heating_curve_optimizer`. Entities marked ◦ are disabled by
default.

| Entity | Unit | Description | Key attributes | Key |
|---|---|---|---|---|
| `sensor.…_planned_offset` | °C | **The offset to apply now.** | `offsets`, `prices`, `outdoor_forecast`, `step_start_times`, `step_minutes` | `heating_curve_offset` |
| `sensor.…_planned_supply_temperature` | °C | Planned supply temperature now. | `supply_temps`, `baseline_supply_temps` | `optimized_supply_temperature` |
| `sensor.…_active_offset` | °C | Only with grid sensors: plan + PV-surplus adjustment. | `planned_offset`, `adjustment`, `current_grid_w` | `realtime_offset` |
| `sensor.…_active_supply_temperature` | °C | Only with grid sensors: the heating curve now at the active offset, in whole degrees. | `effective_supply_temp`, `planned_supply_temp`, `effective_offset` | `active_supply_temperature` |
| `binary_sensor.…_planned_heat_demand` | | On while the plan calls for heat now, whichever source makes it ([run advice](algorithm.md#run-advice)). | `changes_at`, `changes_in_minutes`, `hold_until`, `buffer_kwh` | `heat_pump_plan_active` |
| `sensor.…_expected_indoor_temperature` ◦ | °C | Expected indoor temperature at the end of the current step. | `indoor_temps`, `baseline_indoor_temps`, `comfort_min`, `comfort_max` | `planned_indoor_temperature` |
| `sensor.…_forecast_savings` ◦ | EUR | Expected savings over the horizon against the plain curve. | `optimized_cost_eur`, `baseline_cost_eur`, `comfort_deficit_kh`, `baseline_comfort_deficit_kh` | `cost_savings_forecast` |
| `sensor.…_cumulative_savings` ◦ | EUR | Running total of the modelled savings, booked for the share of time the heat pump followed the plan. Can go down. | `savings_if_followed_eur`, `plan_followed_share` | `total_cost_savings` |
| `sensor.…_thermal_reserve` | kWh | Heat stored above the comfort floor. | `forecast` | `heat_buffer` |
| `sensor.…_outdoor_temperature` | °C | Outdoor temperature now. | `forecast`, `humidity_forecast` | `outdoor_temperature` |
| `sensor.…_base_supply_temperature` | °C | Supply temperature of the plain heating curve now. | | `calculated_supply_temperature` |
| `sensor.…_heat_loss` | kW | Heat loss at the current indoor temperature, with the building model in use. | `forecast` (at target), `htc_w_per_k`, `building_model_source` | `heat_loss` |
| `sensor.…_window_solar_gain` | kW | Solar gain through the windows this hour. | `forecast`, `solar_factor` | `window_solar_gain` |
| `sensor.…_net_heat_demand` | kW | Heat loss minus solar and internal gains. | `forecast`, `indoor_temperature_source` | `net_heat_loss` |
| `sensor.…_pv_production_forecast` | kW | Only with PV arrays. | `forecast` | `pv_production_forecast` |
| `sensor.…_calibration` | | Status and results of [calibration](calibration.md#following-the-results). | | `calibration` |
| `sensor.…_model_accuracy` | K | Mean absolute error of the 1-hour-ahead indoor prediction, last 24 h. | `skill_vs_persistence`, `mae_label_model_k` | `model_accuracy` |
| `sensor.…_value_of_stored_heat` | EUR/kWh | Diagnostic: what one extra kWh of stored heat is worth to the plan. | | `shadow_price` |
| `sensor.…_status` | | Diagnostic: `ok`, `partial`, `initializing` or `error`, per coordinator. | | `diagnostics` |
| `number.…_target_indoor_temperature` | °C | Setpoint of the primary zone (15–25). | | `target_indoor_temp` |
| `number.…_comfort_band_below_target`, `…_above_target` | °C | Comfort band (0.1–2). | | `indoor_temp_hysteresis_lower`, `…_upper` |
| `climate.…_heating` ◦ | | The same setpoint as a thermostat card. | | `climate` |

## Heat pump device

| Entity | Unit | Description |
|---|---|---|
| `sensor.heat_pump_expected_cop` | | COP of the planned operating point now. |
| `sensor.heat_pump_thermal_power` | kW | Only with a power or heat sensor: measured heat, else electrical power × COP. Negative during a measured defrost. |
| `sensor.heat_pump_thermal_energy` | kWh | The same, added up. A defrost steps it back (state class `total`). |
| `sensor.heat_pump_cost_per_kwh` | EUR/kWh | Only with a gas boiler: electricity price / planned COP. Attributes `shadow_price_eur_per_kwh` and `heat_pump_plan_cost_eur_per_kwh` show the cost the advice uses. |
| `binary_sensor.heat_pump_advised` | | Only with a gas boiler: heat is needed now and gas is not advised. Never on together with *Gas boiler advised*. |
| `binary_sensor.heat_pump_cheaper` | | Only with a gas boiler: heat made now is clearly cheaper than on gas. |

## Gas boiler device

| Entity | Unit | Description |
|---|---|---|
| `sensor.gas_boiler_cost_per_kwh` | EUR/kWh | Gas price / calorific value / efficiency. |
| `sensor.gas_boiler_savings_per_kwh` | EUR/kWh | Heat pump cost − gas cost (positive: gas is cheaper). |
| `binary_sensor.gas_boiler_advised` | | The gas boiler should heat now, see [hybrid gas boiler](algorithm.md#hybrid-gas-boiler). |
| `binary_sensor.gas_boiler_cheaper` | | Price comparison for heat made now; ignores the plan. Off within the dead band of 5 % (at least €0.005/kWh), when *Heat pump cheaper* is off too and `close_call` is true. |

## Additional zones

Planned offset, planned supply temperature, net heat demand, planned heat
demand and, disabled by default, expected indoor temperature and forecast
savings.

## Action

`heating_curve_optimizer.reset_thermal_calibration` (optional `entry_id`)
discards everything learned: building, COP and emitter calibration, the
energy signature and the mass model's history.
