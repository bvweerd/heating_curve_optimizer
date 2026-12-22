# Quick start

## 1. Main settings

Adding the integration asks for what the whole installation shares:

- **Electricity prices**: the consumption price sensor (required) and a
  feed-in price sensor.
- **Measurement sensors**, all optional: heat pump power, supply and return
  temperature, grid import and export power.
- **Heat pump**: COP data from the datasheet, optionally the rated capacity.
- **Heating curve**: the curve **as set on your heat pump**.
- **Advanced** and **Expert**: leave these at their defaults.

If Battery Controller or Dynamic Energy Contract Calculator is installed, the
form offers to fill in the sensors it finds there.
[Configuration](configuration.md) explains every value.

## 2. Add a heating zone

Open the integration page and choose **Add heating zone**: floor area, energy
label, ventilation, construction, emitters, windows, setpoint and an indoor
temperature sensor. Without a zone there is no plan.

The first zone is the **primary zone**: it gets all entities, and its target
and comfort band can be changed with number (or climate) entities. More zones
are for separate heating circuits.

## 3. Check the plan

After a minute, look at *Planned offset* (the whole plan is in its `offsets`
attribute) and *Planned supply temperature*. Two diagnostic sensors are
disabled by default and useful in the first weeks: *Expected indoor
temperature* and *Forecast savings*.

## 4. Apply the offset

Write the offset to your heat pump with an automation, for example:

```yaml
automation:
  - alias: Apply heating curve offset
    triggers:
      - trigger: state
        entity_id: sensor.heating_curve_optimizer_planned_offset
    conditions: "{{ trigger.to_state.state not in ['unknown', 'unavailable'] }}"
    actions:
      - action: number.set_value
        target:
          entity_id: number.my_heat_pump_heating_curve_offset
        data:
          value: "{{ trigger.to_state.state | int }}"
```

With grid sensors configured, use
`sensor.heating_curve_optimizer_active_offset` instead: the plan, raised
while PV surplus is exported.

!!! warning "Decide what happens without a plan"
    When prices or weather are missing the offset becomes `unavailable`, and
    with the condition above the heat pump keeps the last offset. Set it back
    to 0 yourself when the sensor stays unavailable for some hours.

## 5. Let it learn

With an indoor temperature sensor and a heat pump power sensor the
integration learns how your house really behaves. Follow the *Calibration*
sensor; after one to two weeks of heating a repair notification asks whether
to use the result. See [Calibration](calibration.md).
