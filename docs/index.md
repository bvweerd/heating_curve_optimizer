# Heating Curve Optimizer

A Home Assistant integration that plans the **heating curve offset** of a
weather-compensated heat pump for the next 24 hours: heat when electricity is
cheap and the heat pump is efficient, coast when it is not, and keep the
indoor temperature inside a comfort band you choose.

!!! warning "Experimental"
    The integration only publishes sensors. It never controls your heat
    pump by itself: you apply the planned offset with your own automation.
    Watch the behaviour of your installation closely in the first weeks.

Every 15 minutes, at each new price period, and when the price or a setpoint
changes, it

1. reads the weather forecast from [open-meteo.com](https://open-meteo.com)
   and your electricity price forecast;
2. models the house as a thermal mass that loses heat to the outside and
   gains it from the heat pump, the sun and internal gains;
3. searches for the sequence of offsets (−4 … +4 °C) with the lowest
   electricity cost that keeps the comfort band;
4. publishes the first offset, the planned supply temperature, the expected
   indoor temperature and the expected savings.

It typically pre-heats a few tenths of a degree in cheap hours, coasts
through expensive ones, and runs at lower supply temperatures (higher COP)
when the thermal mass allows it.

Optional: learning the building, COP and emitters from your own
measurements; PV arrays and a real-time PV-surplus layer; advice for a hybrid
gas boiler; several heating zones.

## Where to go next

- [Installation](installation.md) and [quick start](quick-start.md)
- [Configuration](configuration.md): every setting; [expert settings](expert-settings.md)
- [How it works](algorithm.md): the model and the optimizer
- [Calibration](calibration.md): learning from measurements
- [Entities](entities.md): every sensor and its attributes
- [Troubleshooting](troubleshooting.md)
