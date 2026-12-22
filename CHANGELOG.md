# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.0.0] - unreleased

First release of the redesigned integration. There are no earlier
deployments to migrate from.

### Input data safety
- Prices: a price of 0 is kept, a missing period no longer shifts all later
  prices, an outdated forecast is ignored, tomorrow's prices are not applied
  to today, day lists of 92+ values are read as quarters, cent units are
  converted.
- Weather: missing values are filled from the hour before instead of read as
  0 °C, a series without the current hour is rejected, and during an outage
  the forecast for the hour replaces the last "current" temperature.
- Indoor sensor: readings outside 0-50 °C, not a number, or older than
  12 hours count as unavailable. °F and K sensors are converted.
- Gas comparison: electricity prices per MWh and gas prices per kWh or MWh
  are converted.
- Setup offers Battery Controller's grid power sensors as grid sensors; its
  grid import meter was offered as the heat pump's power sensor.
- Expert calibration settings are used everywhere they apply.
- Window solar gain: the heat gain coefficient derived from the glazing
  U-value was upside down (plain double glazing 0.30, triple 0.70). It is now
  0.75 and 0.50; the default (U 1.2) stays 0.62.
- Editing a zone shows the target and comfort band in use, and saving it
  replaces the values set with the number or climate entities; those used to
  win silently, also over a newly added zone.
- Deleting the integration also deletes what it learned from `.storage`.

### Building model
- Ventilation: one *natural* type instead of basic/standard/leaky, one
  heat-recovery type instead of 50/70/90 %, with average winter air
  changes (natural 0.3, mechanical 0.4) plus envelope leakage from the
  energy label (A+++ 0.10 … G 0.85 ACH). Natural standard used 1.0 ACH,
  which made ventilation more than half of the label heat loss: a 159 m²
  A+ house went from 226 to 159 W/K, in line with its measured 150-175 W/K.
  Unknown (older) ventilation keys fall back to natural.
- Energy label table follows the NTA 8800 classes: A++++ added, D/E/F/G
  at their class midpoints (270/312/358/420 instead of 275/340/420/500
  kWh/m², which used wrong class bounds). A++++/A+++/A++ keep the upper
  bound of their class: a low EP2 there reflects solar panels and the heat
  pump, and the midpoint would undercut the loss of the glazing alone.
- Mass + air searches coupling, solar factor and UA scale on the full grid;
  searched one or two at a time it stopped a grid step short when the
  label UA was off.

### Measurement and accounting
- COP samples sum heat and electricity over windows of compressor
  operation (start to stop, at most an hour), including start-up and
  defrost, instead of instantaneous heat / power ratios that were noisy,
  missed defrosts and gave implausible fits. Samples stored in the old
  layout are dropped.
- Supply-return sensor offset: learned from pump runs without compressor
  (applied with calibration *Applied*) or set as `delta_t_correction`;
  corrects flow-based heat everywhere. New expert setting `pump_min_flow`.
- *Total cost savings* books the plan's savings only for the share of
  time the heat pump followed the plan; what it would have saved is an
  attribute (`savings_if_followed_eur`).
- Mass + air learns a scale on the label-based heat loss `UA` together
  with the coupling and solar factor.
- *Model accuracy* reports the persistence error and the skill against it.
- *Heat loss*, *Window solar gain* and *Net heat demand* use the building
  model the optimizer uses (learned `UA`, internal gains, solar factor)
  instead of the energy-label model.
- Defrost heat counts negative (net) in the mass history, the building
  calibration samples and the *Thermal power*/*Thermal energy* sensors
  (state class `total`): about 0.4 kWh per defrost, 3-10 % of the heat in
  frosty weather, was counted as delivered and absorbed by the learned
  heat loss.
- *Gas boiler cheaper* / *Heat pump cheaper* (and the price part of the
  gas advice) switch with a dead band (5 %, at least €0.005/kWh) and a
  one-hour hold, and wait after a restart until the plan starts from the
  measured indoor temperature; near break-even they flipped on every
  quarter-hour price and on every reload.
- The plan is re-optimized at every price boundary, and a gas comparison
  switch held back by the one-hour hold is made as soon as the hour has
  passed; before, both waited for the next 15-minute poll or a large price
  change, so the advice lagged the price periods by minutes.
- *Active supply temperature* (with grid sensors): the heating curve now at
  the active offset, i.e. including the PV-surplus adjustment, in whole
  degrees. *Planned supply temperature* stays the plan's own.
- Gas advice: the cheaper source makes the heat the plan needs now. Gas is
  advised whenever the plan heats now (also to hold the bottom of the band)
  and gas is cheaper than that heat, not only when comfort is at risk;
  before, a house held at the floor by the heat pump at an evening price
  never got gas, however much cheaper. New attribute `heat_needed_now`.
- The heat pump's *Cost per kWh* shows the cost of heat made now
  (electricity price / COP); the shadow price and the plan's marginal cost
  are attributes.
- *Gas boiler cheaper* / *Heat pump cheaper* compare heat made now; the
  gas advice keeps comparing with the plan's marginal heat
  (`gas_cheaper_than_plan`). Dutch name *Voordeliger* → *Goedkoper*.
- Energy signature: daily heat balances (heat pump + gas boiler heat,
  indoor-outdoor difference, solar, indoor change) give UA, internal gains
  and the solar factor. Once 10 clean days pass the quality gates it
  replaces them in the building model (with *Mass + air* the mass model
  then keeps UA fixed and learns only the dynamics) and the calibration is
  *applied*. The short-window fit could not get there with floor heating
  (R² ~0.1). New `signature_*` calibration attributes.
- Calibration windows take the gas boiler's heat from the heating signal
  (or power sensor) when one is set, not from the gas meter: tap water and
  cooking no longer count as space heating.
- Climate entity uses the `native_*` temperature names of Home Assistant
  2026.11 (the old ones stop working in 2027.11); older releases still get
  the old names.
- The energy signature and the mass model's history are written every 15
  and 30 minutes. They were only written on a clean stop, because every
  update postponed the pending write; a crash lost everything since.
- The building fit no longer scales measured heat away: with a few windows
  of (tap water) gas it could pick a heat scale near 0, with an R² of 0.99.
- Underfloor heating and *Mass + air* no longer use the short calibration
  windows; status and progress follow the energy signature.
- The energy signature leaves out the hours of a fireplace or open window
  (and two hours after) instead of the whole day.
- `cop_reason` shows why the learned COP curve is not used.
- The outdoor temperature coefficient can be set up to 0.3 (was 0.2), the
  same limit as for the learned COP curve.
- Resetting the calibration also clears the energy signature and the mass
  model's history.
- Brief door and window openings no longer discard calibration windows:
  a window is only dropped once its contacts were open for 10 minutes in
  total, and the mass model and energy signature only count a contact
  that has been open for 5 minutes. With a frequently used door almost no
  window survived before (#239).
- Exclusion sensors (open window, fireplace, tap water) now also keep
  their periods out of the mass model's learning (coupling, solar factor,
  UA scale) and the measured COP ratio; the observer still follows the
  air through them. Before, a fireplace evening taught the model that the
  house warms up without heat. History rows get an `excluded` column;
  stored history without it still loads.
- Hybrid advice per source: new *Heat pump advised* (heat needed now and
  gas not advised), the counterpart of *Gas boiler advised*. *Heat pump
  plan active* is renamed *Planned heat demand* and moves to the main
  device: it says heat is needed, not which source makes it (unique id
  and entity id unchanged).
- Gas boiler heat in the building model (mass observer, buffer, learned
  heat loss; calibration windows without a gas meter). From a boiler heat
  power sensor, or a *boiler heats the house* signal (binary sensor,
  switch or climate `hvac_action`) times the boiler output, learned from
  the gas meter (gas heat / heating hours per meter step, steps with tap
  water skipped) or configured (default 6 kW). Before, a gas run warmed
  the house with no heat in the model, so the thermal buffer went negative
  right after heating on gas and the learned heat loss came out low.
- *Gas boiler cheaper* / *Heat pump cheaper* are both off within the dead
  band (new attribute `close_call`; `gas_cheaper_since` → `price_verdict_since`)
  instead of holding their last state. On a tie, "gas cheaper" stuck on
  from an earlier peak while the advice's own flag stuck on "heat pump",
  with identical prices. The hysteresis and one-hour hold now apply only
  to the gas advice.
- Optional local outdoor temperature sensor: replaces the weather service
  for the current temperature and corrects the forecast, fading out over
  6 hours (at most 5 K).

### Optimizer
- Algorithm review fixes:
  - The offset ramp limit holds in real time: 15-minute prices at
    30 min/K now allow 1 °C per half hour (was 1 °C per quarter); the DP
    state counts periods since the last change, also across runs.
  - Ramp and run/pause minimums count only full price periods; the short
    first step no longer shortens a minimum run or pause.
  - Steps are integrated in substeps of at most 15 minutes; *Own
    thermostat* is modelled as holding target + 0.15 °C with the curve's
    full output below it (was a taper that limited pre-heating in cold
    weather and made hourly plans zigzag).
  - PV for heating is the forecast minus the house base load (new expert
    setting, 300 W), shared over the zones.
  - The horizon ends with the last known price (minimum 6 h); the
    terminal value uses the horizon's mean price and accounts for leakage.
  - Weather temperature and humidity are hourly means, not on-the-hour
    readings; heat pump capacity falls 2 %/K in colder air.
  - Mass + air learns the solar factor together with the coupling and
    uses the fit whenever it beats one node (falls back to one node, no
    longer to the 55 W/K·m² default, when it does not).
  - With *Follows plan* the PV-surplus layer no longer raises the offset
    while the plan keeps the heat pump off (the published offset flapped
    0/+1 every quarter); diagnostics log every published offset change.
  - Mass + air: the emitter heats the mass, the measured air offset is the
    plan's start (fading over 3 h), and the one-node building fit is not
    applied.
  - The PV-surplus layer raises only when stored heat is worth more than
    exporting (shadow price > feed-in price / COP); the gas comparison
    uses the plan's own, calibrated COP.
  - The savings forecast reports comfort deficits of plan and baseline.
- Opt-in *Mass + air* building model per zone: the heat pump heats the
  thermal mass, sun and internal gains warm the air directly; the DP runs
  on the mass temperature (observer on measured air), the mass-air
  coupling is learned from 14 days of 5-minute history. The heat buffer
  is the heat in the mass above what holds the air at the comfort floor.
- Diagnostics carry a validation section (5-minute history, on/off advice
  changes, PV adjustment changes); `scripts/validate_diagnostics.py`
  replays it. A repair issue flags a COP model more than 0.7–1.4× off
  the measured COP.
- Heat meter (cumulative kWh, e.g. the heat pump's own heat counter) as
  heat source, preferred over flow × spread: a slightly low return sensor
  inflated flow-based heat 1.7× on the reference install.
- The supply and return temperature fields, like flow and heat meter,
  list sensors without a device class (Modbus, ESPHome, templates).
- Optional water flow sensor: with supply and return temperature it
  measures the delivered heat (flow × spread × 4.16 kJ/(L·K)), used like
  a heat meter for calibration, the COP fit and the thermal power sensor
  (which now also shows measured heat and the measured COP).
- Heat pump *Switching* setting. *Own thermostat* (default): the model
  stops the heat pump at the target like its room thermostat does, and the
  plan only sets the offset. *Follows the plan*: the plan also switches the
  pump off, with a minimum run time and pause (default 60 minutes each)
  carried in the DP state; the *Plan active* advice holds for those
  minimums.
- Away periods: an optional home schedule (schedule helper) per zone lowers
  the comfort floor by the away setback while nobody is home. The plan
  knows the return time and reheats in the cheapest hours before it; gas
  advice treats the planned dip as intended.
- With *Follows the plan*, pre-heating can use the whole comfort band (no
  thermostat cut-off at target + 0.3 °C), and the plan can switch the heat
  pump off just below the band: the comfort penalty decides, so a room
  0.05 °C too cold is no longer heated at the day's peak price just before
  the sun comes in. The baseline keeps a room thermostat at the target, so
  savings are not inflated.
- `pump_on` is the plan's on/off command with *Follows the plan*, and
  "the thermostat lets it deliver heat" with *Own thermostat*.
- The PV-surplus adjustment steps back down while the heat pump is idle
  and nothing is exported, instead of waiting for the next start.
- The PV-surplus adjustment no longer flaps: each change holds for 15
  minutes, and the surplus is judged without the heat pump's own draw, so
  the import caused by running on the surplus does not undo the increase.
- Home battery power sensors (any number, positive = charging, offered
  from Battery Controller during setup): battery discharge counts as grid
  import for the PV-surplus layer, so a zero-grid battery powering the heat
  pump is not mistaken for surplus. The battery gets the surplus first.
- The plan can switch the heat pump off anywhere inside the comfort band
  (was: only at or above target), so it coasts through expensive hours
  instead of staying on all day. Run advice compares the plan's
  electrical power with the idle threshold.
- The plan is re-optimized every 15 minutes again when grid sensors are
  configured: the 60 s PV-surplus loop kept pushing the scheduled run
  back, so the plan (and the heat buffer) froze until a large price or
  indoor temperature change.
- Backward-induction DP over indoor temperature with a linearly
  interpolated value function and a continuous-state forward pass (slow
  temperature drift is no longer rounded away).
- DP steps follow the price periods (15 or 60 min), the first step ending
  at the next price boundary; weather, solar and PV forecasts are aligned
  onto the same grid. The planning horizon (default 24 h) is honoured.
- Internal heat gains, humidity-dependent defrost losses, configurable
  heat pump capacity.
- Baseline (plain curve) simulated with the same physics; savings are
  corrected for the value of heat left in the building.

### Integration
- The fallback indoor temperature is the target temperature (was a fixed
  21 °C that made the optimizer believe the house was always too warm); an
  unavailable indoor sensor raises a repair issue.
- Target temperature and comfort band changes reach the optimizer
  immediately, without a reload.
- Re-optimization on price changes works for zero and negative prices.
- Radiation forecast aligned with the hour it describes; window solar gain
  uses sun position and plane-of-array irradiance.
- Thermal calibration integrates heat input over a whole observation window.
- Real-time PV-surplus layer only raises the offset above the plan.
- Hybrid gas boiler: heat pump first, gas as comfort backup. The boiler is
  recommended when the heat pump cannot restore comfort within 3 hours
  (regardless of price; setting "Gas as comfort backup", default on), or
  when comfort is at risk and gas is cheaper.
- One COP implementation everywhere; total savings also books losses.
- New sensors: planned indoor temperature, planned COP, value of stored
  heat, real-time offset, heat pump thermal energy.
- Entity names are translated (English, Dutch).
- Config flow with entity/number selectors, range and curve validation;
  unused settings (energy source sensors, curve offset, time base) removed.
- Diagnostics redact sensor IDs in the runtime config as well.
- A *Heat pump* device groups plan-active advice, expected COP, cost per
  kWh, a "cheaper" flag and the measured thermal sensors. The gas boiler
  gets separate run advice (*Advised*) and price comparison (*Cheaper*)
  binary sensors. Both devices have translated names. Savings and expected indoor
  temperature sensors are disabled diagnostics by default.
- After a restart the first plan and gas comparison wait until Home
  Assistant has started and their source sensors (prices, indoor
  temperature) report, instead of logging errors and raising repair issues
  for sensors that are still loading. An indoor change of 0.5 K or more
  re-optimizes right away.

### Calibration
- Learns heat loss, thermal mass, solar factor and internal gains; the COP
  curve (heat meter) or COP level (gas meter windows); and the emitter
  curve. Ridge-regularised towards the label estimates, with quality gates.
- Optional thermal power, tap-water and window/door sensors; excluded
  windows are counted and shown.
- Modes off / observe / apply per zone; a repair notification asks before
  a ready fit is used.
- Calibration sensor with readable results (effective energy label, time
  constant, cooling rate) and a model-accuracy sensor comparing the learned
  and label models, including a two-mass diagnosis.

### Removed
- The legacy optimizer, buffer model, history-based calibration sensor and
  related settings, sensors and documentation.
