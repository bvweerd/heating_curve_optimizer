# Changelog

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- A blueprint that applies the offset to the heat pump, with an optional safe
  offset when there is no plan. It works in every language; the example
  automation only worked with English entity IDs.
- The floor area of a new zone starts empty instead of at 5 m² and is
  required. An area below 20 m² has to be confirmed; for existing zones a
  repair issue asks to check it.

### Safety on bad input
- Prices: a price of 0 is kept, a missing period no longer shifts all later
  prices, an outdated forecast is ignored, tomorrow's prices are not applied
  to today, day lists of 92 or more values are quarters, cent units are
  converted.
- Weather: missing values are filled from the hour before instead of read as
  0 °C, a series without the current hour is rejected, and during an outage
  the forecast for the hour replaces the last known temperature.
- Indoor sensor: readings outside 0–50 °C, not a number, or older than 12
  hours count as unavailable; the target temperature is assumed and a repair
  issue raised. °F and K are converted.
- Gas comparison: electricity prices per MWh and gas prices per kWh or MWh
  are converted.

### Changed
- The solar heat gain coefficient derived from the glazing U-value was upside
  down: plain double glazing (2.8) goes from 0.30 to 0.75, triple (0.8) from
  0.70 to 0.50. The default (1.2) stays 0.62.
- Ventilation: four recognisable systems with their average winter air change,
  plus leakage by energy label. A 159 m² A+ house went from 226 to 159 W/K, in
  line with its measured 150–175 W/K. Older ventilation keys fall back to
  natural.
- Energy labels follow the NTA 8800 classes; A++++ added.
- *Mass + air* searches coupling, solar factor and heat loss scale together.
- The outdoor temperature coefficient can be set up to 0.3.
- Setup offers Battery Controller's grid power sensors as grid sensors; its
  grid import meter was offered as the heat pump's power sensor.

### Fixed
- The zone form shows the target and comfort band in use, and saving it wins
  over the values set with the number or climate entities.
- Expert calibration settings are used everywhere they apply.
- Deleting the integration also deletes what it learned.

## [1.2.2] - 2026-11-24

The redesigned integration, first released as 1.1.9 on 2026-11-16. The
[documentation](docs/index.md) describes how it works.

### Building model
- Sun position and plane-of-array irradiance for windows and PV; internal
  gains.
- Opt-in *Mass + air* model per zone for heavy houses with underfloor heating.
- Heat of a hybrid gas boiler is part of the model.
- Optional local outdoor temperature sensor that also corrects the forecast.

### Optimizer
- Dynamic programming with an interpolated value function and a continuous
  forward pass, on steps that follow the price periods (15 or 60 minutes).
- *Switching* setting: the heat pump keeps its own thermostat, or follows the
  plan with minimum run and pause times.
- Ramp and run/pause limits hold in real time, also across runs.
- Away periods from a schedule helper; the plan reheats before you return.
- PV for heating is the forecast minus the house base load. The PV-surplus
  layer only raises the offset, puts home batteries first, and holds each
  change for 15 minutes.
- Savings correct for heat left in the building and are booked only for the
  time the heat pump followed the plan.
- Plans are renewed at every price boundary and setpoint change; after a
  restart the first plan waits for its source sensors.

### Calibration
- Learns heat loss, thermal mass, solar factor, internal gains, the COP curve
  (measured heat) or level (gas meter), the emitter curve and the
  supply-return sensor offset, with quality checks. A daily energy signature
  covers slow buildings.
- Modes off, observe and apply; a repair notification asks before a fit is
  used. Tap water, open windows and fireplaces are left out.
- Heat sources: thermal power, heat meter, or flow × spread. Defrost heat
  counts as negative.
- A repair issue appears when the COP model is far off the measured COP.

### Hybrid gas boiler
- The cheaper source makes the heat needed now, gas as comfort backup.
  Separate *Advised* and *Cheaper* sensors for heat pump and gas boiler, with
  a dead band and a one-hour hold.

### Integration
- Zones, PV arrays and the gas boiler are subentries; setpoints are live
  number and climate entities.
- English and Dutch entity names; a separate *Heat pump* device.
- Setup offers the sensors of Battery Controller and Dynamic Energy Contract
  Calculator.
- Diagnostics redact sensor IDs and carry a validation history that
  `scripts/validate_diagnostics.py` replays.

### Removed
- The legacy optimizer, buffer model, history-based calibration sensor and
  their settings, sensors and documentation.
