# How it works

```
Weather (30 min, open-meteo)
  └─ Heat calculation, per zone (5 min): heat loss, solar and internal gains, PV
       └─ Optimization, per zone (15 min, price boundary, price or setpoint change)
            └─ Gas boiler comparison (optional)
```

All forecasts share one time grid: one step per price period, the first from
*now* to the next price boundary. The horizon is the planning window, but it
ends with the last known price; that price is held only to reach at least 6
hours. Hourly weather is averaged onto the grid. open-meteo gives temperature
and humidity *at* each hour and radiation over the *preceding* hour; both are
converted to means of the hour they are used for.

## Building model

### One node (default)

The zone is one thermal mass `C` (kWh/K) losing heat through `UA` (W/K):

```
C · dT_in/dt = Q_heat_pump + Q_solar + Q_internal − UA · (T_in − T_out)
```

`UA` comes from the energy label (transmission) plus ventilation and leakage,
`C` from floor area × construction, until [calibration](calibration.md)
replaces them. `Q_solar` is the irradiance on each window (sun position,
direct and diffuse radiation) × glass area × solar heat gain coefficient.

### Mass + air (opt-in per zone)

In a heavy house with underfloor heating, one node stores the afternoon sun
in the whole mass and predicts the afternoon too warm. With *Building model:
Mass + air* the heat pump heats the mass (floor, structure), and sun and
internal gains warm the air directly. The air is solved quasi-steadily:

```
T_air = (H · T_mass + UA · T_out + Q_solar + Q_internal) / (H + UA)
C · dT_mass/dt = Q_heat_pump − H · (T_mass − T_air)
```

- **State**: the optimizer runs on the mass temperature; comfort and the room
  thermostat see the air. Emitters deliver to the mass, so a loaded floor
  takes less heat.
- **Start**: no sensor measures the mass, so an observer integrates delivered
  heat against the measured air every minute. What the measured air differs
  from the modelled air (at most 2 K) is added to the plan and fades out with
  a time constant of 3 hours.
- **Learning**: every zone keeps 14 days of 5-minute history. Every 6 hours a
  grid search over the coupling `H`, a solar factor (0.3–1.2×) and a scale on
  the label's `UA` (0.5–1.5×) replays the observer and predicts the air 6
  hours ahead. All combinations are tried, because `H` trades off against
  both others.
- **Use**: from 3 days of history with some heating the best fit is used if it
  beats the one-node model with its own best solar factor; else the zone runs
  as one node. Before that `H` is 55 W/K per m² floor. A coupling set in the
  zone always wins. One-node zones learn too, so diagnostics show whether
  switching would pay off (`learned_accepted`: at least 15 % better).

Measured on one house (159 m², heavy, underfloor heating, two weeks of
October data, last three days held out): the 6-hour-ahead error went from
0.24 K with one node to 0.13–0.15 K, with `H` about 8 kW/K, whether the heat
came from the heat pump's own counter or from flow × spread. Its screed holds
a separate buffer, up to 5 K above the room and fading with a time constant
of about 1.7 hours, but a third node for it did not predict the room better,
so the model keeps two.

## Emitters and heat pump

The offset matters because it changes what the emitters can deliver:

```
Q = Q_nominal · ((T_supply − T_in) / ΔT_nominal) ^ n
```

with `n` 1.3 for radiators, 1.1 for underfloor heating and 1.0 for fan coils.
They are sized to deliver exactly the heat loss at the design outdoor
temperature and the cold-end supply temperature. The heat pump delivers what
the emitters take, up to its capacity, for `Q / COP` of electricity (see the
[COP model](configuration.md#heat-pump)). Capacity changes 2 % per K away
from its rating point, between 50 % and 125 %: 7 °C for a configured value,
the design temperature for the derived one.

Steps are integrated in substeps of at most 15 minutes, so an hourly price
period behaves like four quarters.

## Optimizer

Backward-induction dynamic programming over indoor temperature and previous
offset:

```
V_t(T, o_prev) = min over o of  cost_t(T, o) + comfort_t(T') + λ·(o − o_prev)² + V_t+1(T', o)
```

- **Offset**: −4 … +4, at most 1 °C per *Minutes per 1 °C offset change*.
  With 15-minute prices and 30 minutes that is 1 °C every half hour. The
  state carries the periods since the last change, also across runs.
- **Switching**, by the *Switching* setting:
    - *Own thermostat*: the heat pump runs on its room thermostat, modelled
      as holding target + 0.15 °C with the curve's full output below it. The
      plan only moves the offset.
    - *Follows the plan*: the plan also chooses *pump off*, at any
      temperature, and so coasts by letting the room drift down inside the
      band. Nothing forces heating below the band: the comfort penalty
      decides, so a shallow dip just before free sun can beat heating at a
      price peak. Runs and pauses last at least their configured minimum,
      starting from the advice last published.
- **Real time**: ramp and run/pause limits count full price periods only, not
  the remainder in the first step.
- **Value function**: on a 0.1 °C grid with linear interpolation and exact
  transitions. The temperature often moves less than half a cell per step,
  which a rounding optimizer would not see. The forward pass is continuous.
- **Energy**: grid electricity at the price, PV-covered electricity at the
  feed-in price. PV for heating is the forecast minus the house base load
  (300 W), shared over the zones.
- **Comfort**: 50 €/K²/h outside the band, on both sides, plus 1000 € below
  the floor − 1.5 °C. The floor is per step, lowered during
  [away periods](configuration.md#away-periods).
- **Heat at the end**: heat stored above the floor is worth what it saves
  later, at the mean price and the last step's COP. Because it leaks while it
  is used at net demand `Q`, an excess of `x` K saves `C · (x − UA · x² / 2Q)`
  kWh, and nothing without heat demand. A deficit costs `C · x`.

The **shadow price** is the value of one extra kWh stored now (−∂V/∂T / C).
The **thermal reserve** is `C · (T_mass − T_mass,floor)`, with the mass
temperature that holds the air at the comfort floor.

### Savings

The baseline runs offset 0 through the same model with a room thermostat.
*Forecast savings* is the difference in cost over the horizon, corrected for
the heat left in the building. It compares like with like only when both keep
the band: `comfort_deficit_kh` and `baseline_comfort_deficit_kh`
(degree-hours below it) show when the plain curve is cheaper only because it
heats too little.

*Cumulative savings* books, per step executed, baseline minus optimized cost
(negative while pre-heating) × the share of time the heat pump followed the
plan: on and off as planned, or, with its own thermostat, a supply within
1.5 K of the plan.

## Run advice

*Planned heat demand* is advice for your own automation.

With *Follows the plan* it is the plan's on/off decision, and it never changes
before the minimum run time or pause has passed (`hold_until`). After a
restart it starts from the measured heat pump state.

With *Own thermostat* it is on when the plan's electrical power now is above
the idle threshold. Since the plan covers the whole horizon, it switches well
before the sun or the cold arrives; `changes_in_minutes` gives the lead time.

## Real-time PV-surplus layer

With grid sensors, every minute:

- exporting more than 300 W while the shadow price is above the export value
  (feed-in price / COP) raises the offset one degree above the plan;
- it steps back down when the surplus is gone, judged on grid power *without*
  the heat pump, so import caused by running on surplus does not undo it.
  Without a heat pump power sensor, importing more than 300 W counts as no
  surplus;
- it also steps down when the heat pump is idle without export, or when
  exporting pays more than storing;
- every change holds for 15 minutes.

Home batteries come first. The heat pump gets only the export left over, and
battery discharge counts as import, so a battery holding the grid at zero is
not mistaken for surplus. That needs the battery power sensors; without them,
leave the grid sensors empty if you have a zero-grid battery.

The result, *Active offset*, is never below the plan and never beyond the
ramp limit or the offset range.

## Hybrid gas boiler

**The cheaper source makes the heat needed now, with gas as comfort backup.**
The plan itself is made for the heat pump alone; *Gas boiler advised* follows
from it:

| Situation | Gas boiler |
|---|---|
| The plan coasts, and the house is in the band | Off: there is no heat to replace. |
| The plan heats now, or the house is more than 0.1 °C below the band or will be within 3 hours | On only if gas is cheaper per kWh of heat. |
| The plan is still below the band after 3 hours | On at any price, unless *Gas as comfort backup* is off. |

A planned dip while you are away does not count as below the band.

Gas costs `gas price / calorific value / efficiency` per kWh of heat. For the
heat pump the advice uses the shadow price, capped at `electricity price /
COP`: what a kWh of gas heat really saves the plan. A pre-heated house at an
evening price peak therefore compares gas with the cheap heat already stored.
The *Cheaper* sensors compare heat made *now* instead.

The advice switches only when the other source is clearly cheaper (5 % of the
gas cost, at least €0.005/kWh), and at least an hour after the previous
switch. After a restart it waits until the plan starts from the measured
indoor temperature.
