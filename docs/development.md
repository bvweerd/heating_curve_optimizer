# Development

```bash
python3.13 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt pre-commit mypy
pre-commit install

pre-commit run --all-files   # pyupgrade, codespell, ruff, mypy (strict)
pytest                       # includes the coverage floor
mkdocs build --strict        # docs; pip install -r requirements-docs.txt
```

CI runs the same on Python 3.13 and 3.14 against the latest Home Assistant,
plus hassfest and HACS validation. If `pip` picks library versions that the
installed Home Assistant does not accept, install once more with its own
constraints, as the *Test* job in `.github/workflows/ci.yml` does.

## Layout

Everything is in `custom_components/heating_curve_optimizer/`.

| Module | Responsibility |
|---|---|
| `building_model.py`, `heatpump_model.py`, `gas_boiler_model.py` | Physics: building and emitters, the single COP implementation, gas cost. Pure Python. |
| `thermal_optimizer.py` | DP optimizer and baseline. Pure Python. |
| `mass_model.py`, `energy_signature.py`, `calibration.py`, `gas_boiler_heat.py` | Learning from measurements; `linear_solver.py` solves the fits. |
| `coordinator_weather.py` → `coordinator_heat.py` → `coordinator_optimization.py` → `gas_boiler_coordinator.py` | The data pipeline. |
| `optimization_state.py` → `optimization_model.py` → `optimization_learning.py` → `optimization_calibration.py` | Base classes of the optimization coordinator: settings and readings, the zone's model, feeding the learners, calibration and accuracy. |
| `realtime_controller.py` | PV-surplus layer. |
| `price_forecast.py`, `solar.py`, `helpers.py` | Price formats, sun and PV, sensor readings and time alignment. |
| `sensor.py`, `binary_sensor.py`, `number.py`, `climate.py` | Entities, mostly descriptions over coordinator data. |
| `config_flow.py`, `config_schemas.py` | Flows, and their forms and validation. |
| `companion_integrations.py`, `repairs.py`, `diagnostics.py` | Sensor detection, the calibration fix flow, diagnostics. |

## Tests

`tests/conftest.py` has `make_entry()` and `setup_entry()` for a full setup
against a mocked open-meteo and price sensor. `test_thermal_optimizer.py`
checks energy conservation, comfort and slow drift, and compares the
optimizer with brute force; `test_price_forecast.py` and
`test_input_safety.py` cover missing, stale and implausible input.
