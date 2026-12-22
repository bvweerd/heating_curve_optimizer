# Calibration

The optimizer starts from estimates: heat loss from the energy label, thermal
mass from the construction, solar gain from the window areas, the COP curve
from your datasheet and emitters sized for the design temperature.
Calibration replaces them with values learned from your own measurements.

## What you need

| Sensor | Needed for |
|---|---|
| Indoor temperature | Everything |
| Heat pump electrical **or** thermal power | Building model |
| Heat meter, thermal power, or flow + supply + return | COP curve; makes all results independent of the COP model |
| Supply temperature (and return, else a 5 K spread is assumed) | Emitter curve |
| Gas meter of a hybrid boiler | COP level without a heat meter |
| Tap water active, window and door contacts | Leaving those periods out |

Calibration works with **one** heating zone only: with more, the heat pump's
output cannot be attributed to one of them.

## Modes

Set per zone (*Calibration*):

| Mode | Behaviour |
|---|---|
| Off | Nothing is learned. |
| Observe (default) | Learns and shows results. When a fit passes the quality checks, a repair notification asks whether to use it; confirming switches to *Apply*. |
| Apply | Learned models are used as soon as they pass the quality checks. |

The action `heating_curve_optimizer.reset_thermal_calibration` discards
everything learned. Use it after changing how heat is measured.

## What is learned

### Building

An observation window runs until the indoor temperature has moved 0.3 °C (at
least 15 minutes, at most 6 hours). It gives the mean heat input `Q_heat`,
solar gain and indoor–outdoor difference `ΔT`, and the rate of change. A
regularised least-squares fit of

```
C · rate + UA · ΔT − s · Q_solar − g = Q_heat (+ Q_gas)
```

gives the heat loss `UA`, thermal mass `C`, a solar factor `s` and internal
gains `g`. It is pulled towards the energy label while there are few samples.

It is used when there are at least 30 samples, at least 15 % each of heating
and cooling windows, R² ≥ 0.5, and plausible values: `UA` and `C` 0.3–3× the
label, solar factor 0–2.5, internal gains 0–12 W/m², COP scale 0.5–1.5.

With underfloor heating or *Mass + air* these short windows are shown but not
used: most of a window's heat goes into the screed and reaches the air hours
later. The energy signature takes over.

### Energy signature

Over a whole day, what the mass stores is small next to what flows through
it. So every day the integration also adds up

```
Q_heat = UA · ΔT · 24 h − g · 24 h − s · Q_solar + C · Δ(indoor)
```

including [gas boiler heat](configuration.md#gas-boiler-hybrid), with `C`
from the label. Days with different weather give `UA`, `g` and `s`.

Hours with an open window, fireplace or tap water are left out, plus the next
two hours after half an hour or more. A day counts with 22 hours recorded and
12 left. The signature is used once it has **10 days**, a spread of the daily
indoor–outdoor difference of at least 1.5 K, R² ≥ 0.5 and plausible values;
`signature_reason` says what is missing. It then replaces `UA`, `g` and `s`;
with *Mass + air* the mass model keeps that `UA` and learns the rest.

### COP

**With measured heat**, heat and electricity are summed over windows of
compressor operation: start to stop, or an hour of continuous running.
Start-up and defrost are included (a defrost counts as negative heat), so a
sample is the COP really delivered. Windows under 15 minutes or 0.15 kWh,
with a gap, or with an exclusion are dropped. The fit

```
COP / defrost factor = base + a · T_outdoor − k · (T_supply − 35)
```

is used from 20 samples with a plausible result; `cop_reason` says why not.
A COP that rises more than 0.3 per °C outdoors points at the heat
measurement. Momentary heat / power ratios are not used: on one installation
they ranged from 2.5 to 13.6 (median 4.2) while the hourly COP was 3.7.

**With a gas meter**, a window heated by the boiler contains an absolute
measurement: volume × calorific value × efficiency. From five such windows
(at least 2 hours each) the fit also learns a scale on the COP model. The
meter also counts tap water and cooking, so give the integration a *Boiler
heats the house* signal unless the boiler only heats the house.

### Supply-return sensor offset

With heat from flow × (supply − return), a 0.4 K difference between the
sensors on a 4 K spread is a 10 % error. The offset is learned from runs of
the circulation pump without the compressor: from 15 minutes after a stop and
50 seconds into a pump run, both sensors see the same water. After 20 runs
the medians are fitted, as a line over the water temperature when they span
at least 6 K, else as a constant.

It is used in *Apply* mode, everywhere heat is measured. The expert setting
`delta_t_correction` always wins.

### Emitter curve

With a measured supply temperature, each run gives heat output against the
mean water temperature minus the room (EN 442). A spread above 20 K, or zero
or less, is taken for a lagging sensor and replaced by 5 K. A log-linear fit
gives the nominal output and exponent, which determine how much heat one
degree of offset really adds. Used from 20 samples, with R² ≥ 0.5 and an
exponent of 0.9–1.6.

### One or two thermal masses

If the prediction errors are strongly correlated from hour to hour
(`two_mass_suspected` on *Model accuracy*), the house has a fast and a slow
part that one mass cannot describe, typically underfloor heating in a heavy
screed. The remedy is [*Mass + air*](algorithm.md#mass-air-opt-in-per-zone).
It learns its own coupling, solar factor and `UA` scale; the building fit is
then shown but not used (`building_fit_used: false`).

## Following the results

The **Calibration** sensor is *Off*, *Not possible*, *Collecting
measurements*, *Provisional* (enough samples, quality checks not passed),
*Ready, waiting for confirmation* or *Applied*.

| Attribute | Meaning |
|---|---|
| `progress_pct`, `sample_count`, `samples_needed` | How far along it is. |
| `last_result`, `excluded_windows` | Why the last window did or did not count ([list](troubleshooting.md#calibration-does-not-progress)). |
| `heat_source` | `measured` or `cop_model`. |
| `effective_energy_label`, `heat_loss_vs_label_pct` | "Your house behaves like label B, with 18 % less heat loss than label C suggests." |
| `time_constant_hours`, `cooling_rate_at_5c_k_per_h` | How fast the house cools without heating. |
| `learned_solar_factor`, `learned_internal_gain_w` | Window and internal gains. |
| `learned_cop_at_a0_w35`, `cop_vs_configured_pct`, `learned_k_factor`, `cop_reason` | COP curve from measured heat. |
| `learned_cop_scale`, `gas_windows` | COP level from the gas meter. |
| `learned_emitter_power_kw`, `assumed_emitter_power_kw`, `learned_emitter_exponent`, `learned_water_delta_t` | Emitter curve. |
| `delta_t_offset_runs`, `learned_delta_t_correction_k`, `delta_t_correction_source` | Supply-return offset. |
| `signature_*` | Days, result and status of the energy signature. |
| `r_squared`, `plausible` | Quality of the building fit. |
| `*_in_use` | What the optimizer uses right now. |

The **Model accuracy** sensor is the mean absolute error of the indoor
temperature predicted one hour ahead, over 24 hours, assuming the planned
offset was applied. Indoor temperature changes slowly, so compare it:
`mae_label_model_k` is the error of the energy-label model, and
`skill_vs_persistence` the share of the error removed against assuming that
nothing changes (0: no better).
