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

[![Import the blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fbvweerd%2Fheating_curve_optimizer%2Fblob%2Fdev%2Fblueprints%2Fautomation%2Fapply_offset.yaml)

1. Import the blueprint and create an automation from it.
2. Pick the offset sensor: *Planned offset*, or with grid sensors configured
   *Active offset*, the plan raised while PV surplus is exported.
3. Pick the number entity of your heat pump that shifts its heating curve.
4. Decide what happens without a plan. When prices or weather are missing the
   sensor becomes `unavailable` and the heat pump keeps the last offset. Turn
   on the safe offset to go back to 0 after some hours.

### Writing the automation yourself

The entity ID depends on the language of Home Assistant: *Planned offset* is
`sensor.heating_curve_optimizer_planned_offset` in English and
`sensor.heating_curve_optimizer_geplande_offset` in Dutch. An automation with
an ID that does not exist does nothing and gives no error. To find yours, open
*Settings → Devices & services → Heating Curve Optimizer*, the device, the
sensor, and then the cogwheel.

```yaml
automation:
  - alias: Apply heating curve offset
    triggers:
      - trigger: state
        entity_id: sensor.heating_curve_optimizer_planned_offset # yours
        not_to: [unknown, unavailable]
    actions:
      - action: number.set_value
        target:
          entity_id: number.my_heat_pump_heating_curve_offset
        data:
          value: "{{ trigger.to_state.state | int }}"
```

This keeps the last offset when there is no plan.

## 5. Let it learn

With an indoor temperature sensor and a heat pump power sensor the
integration learns how your house really behaves. Follow the *Calibration*
sensor; after one to two weeks of heating a repair notification asks whether
to use the result. See [Calibration](calibration.md).
