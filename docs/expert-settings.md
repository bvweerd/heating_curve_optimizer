# Expert settings

These settings are in the *Expert* sections of the main form (**Configure**
on the integration page), except the last table. The defaults suit most Dutch
homes with a heat pump.

!!! warning "Proceed with care"
    A wrong value can make the plan inefficient or let it miss the comfort
    band. Run on the defaults for a few weeks, and change one setting at a
    time, for a reason. **Download diagnostics** lists every setting that
    differs from its default.

## Optimizer

| Setting | Default | Meaning, and when to change it |
|---|---|---|
| `comfort_penalty_weight` | 50 €/K²/h | Cost of leaving the comfort band: 0.5 K below it costs 12.50 € per hour, more than usual price spreads. Lower it to follow prices more aggressively and accept larger swings. |
| `cycling_penalty_weight` | 0.01 €/K² | Cost of changing the offset, per step. Raise it for a slow heat pump control or hydraulic system; 0 removes the smoothing. |
| `hard_floor_penalty` | 1000 € | Extra cost below comfort floor − 1.5 K. Only matters when the heat pump cannot keep up. |
| `feed_in_price_fallback` | 0.07 €/kWh | Value of PV electricity without a feed-in price sensor, so that heating on PV is never free. Set it to your feed-in tariff. |
| `house_base_load_w` | 300 W | Household consumption besides the heat pump, taken off the PV forecast. Too low plans heating on electricity the house itself uses; too high ignores real surplus. |
| `offset_min`, `offset_max` | −4, +4 K | Range of the offset. Never wider than the heat pump accepts, or the plan counts on temperatures it cannot reach. |
| `heatpump_headroom` | 1.3 | Heating capacity relative to the emitters at the design temperature. Ignored when *Maximum thermal power* is set, which is better. |

## Calibration

See [Calibration](calibration.md) for what these do together.

| Setting | Default | Meaning, and when to change it |
|---|---|---|
| `calibration_window` | 300 | Samples kept. Lower follows changes to the house faster, higher is more stable. |
| `min_samples_to_apply` | 30 | Samples before the building fit may be used. |
| `min_r_squared` | 0.5 | Minimum R² of the building and emitter fits. |
| `min_share_each_direction` | 0.15 | Minimum share of heating and of cooling windows. Heat loss and thermal mass cannot be told apart without both. |
| `min_indoor_temp_delta` | 0.3 K | Temperature change that closes a window. Keep it above the sensor's resolution. |
| `prior_strength` | 3 | Pull towards the energy label, in equivalent samples. |
| `ratio_bounds_lower`, `_upper` | 0.3, 3 | Plausible heat loss and thermal mass, relative to the label. |
| `solar_factor_bounds_upper` | 2.5 | Plausible solar factor. |
| `internal_gain_max_w_per_m2` | 12 W/m² | Plausible internal gains. |
| `min_cop_samples`, `min_emitter_samples` | 20, 20 | Samples before the COP and emitter curves may be used. |
| `cop_scale_bounds_lower`, `_upper` | 0.5, 1.5 | Plausible COP scale (gas meter method). |
| `emitter_exponent_bounds_lower`, `_upper` | 0.9, 1.6 | Plausible emitter exponent. |
| `calibration_min_hours`, `_max_hours` | 0.25, 6 h | Shortest window, and the age at which one that did not close is dropped. |
| `calibration_max_jump_c` | 1 K | Jump between two runs that discards the window (sensor moved, window opened). |
| `gas_min_window_hours` | 2 h | Shortest window with a gas meter, which often updates once an hour. |
| `min_residual_samples` | 48 | Prediction errors needed for the two-mass diagnosis. |
| `two_mass_autocorrelation` | 0.6 | Correlation of those errors above which a second thermal mass is suspected. |

## Climate and detection

| Setting | Default | Meaning, and when to change it |
|---|---|---|
| `ground_albedo` | 0.2 | Reflection of the ground, for solar gain and PV. Snow: 0.5–0.7. |
| `defrost_free_threshold` | 6 °C | No defrost loss at or above this outdoor temperature. |
| `defrost_cold_threshold` | −10 °C | No defrost loss at or below this temperature: the air is too dry. |
| `defrost_base_penalty` | 0.25 | Largest COP loss by defrosting, reached at 0 °C and at least 80 % humidity. |
| `defrost_min_cop_multiplier` | 0.6 | Floor of the defrost factor. |
| `min_cop` | 0.5 | Floor of the COP model. |
| `mwh_magnitude_threshold` | 5 | Only for price sensors without a unit: values above this are read as €/MWh. |
| `idle_power_threshold_kw` | 0.15 kW | At or below this the heat pump counts as off. Raise it above the standby consumption. |
| `min_running_power_kw` | 0.3 kW | Minimum power for COP and emitter samples. Lower it for a small heat pump that runs at low power. |
| `price_change_rel`, `price_change_min_abs` | 10 %, 0.01 €/kWh | A price change beyond both triggers a new plan at once; every price boundary does so anyway. |
| `accuracy_horizon_hours` | 1 h | Look-ahead of the *Model accuracy* sensor. |
| `delta_t_correction` | 0 K | Added to supply − return when heat is computed from flow. 0 uses the [learned offset](calibration.md#supply-return-sensor-offset). Set it when you measured the offset, e.g. with both sensors in a bucket of water. |
| `pump_min_flow` | 6 l/min | Flow from which the circulation pump counts as running. Set it above the placeholder flow some heat pumps report while the pump is off. |

## In the zone and gas boiler forms

| Setting | Default | Meaning, and when to change it |
|---|---|---|
| Window SHGC override (zone) | from the U-value | Solar heat gain coefficient from the glazing datasheet. Derived values: triple (U 0.8) 0.50, coated double (1.2) 0.62, plain double (2.8) 0.75. Solar-control glass: 0.2–0.4. |
| Comfort lookahead (gas boiler) | 3 h | If the plan is still below the comfort band after this time, gas is advised as backup. |
| Comfort tolerance (gas boiler) | 0.1 K | How far below the band counts as a breach. |
