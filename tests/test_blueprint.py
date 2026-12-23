"""The blueprint that applies the offset, run by Home Assistant."""

import shutil
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

BLUEPRINT = Path(__file__).parents[1] / "blueprints/automation/apply_offset.yaml"
# What a Dutch Home Assistant names it: the blueprint must not care.
OFFSET = "sensor.heating_curve_optimizer_geplande_offset"
HEAT_PUMP = "number.heat_pump_offset"


@pytest.fixture
async def heat_pump(hass, tmp_path):
    """Automation from the blueprint; returns a builder for its command log."""
    hass.config.config_dir = str(tmp_path)
    folder = tmp_path / "blueprints/automation/bvweerd"
    folder.mkdir(parents=True)
    shutil.copy(BLUEPRINT, folder)
    calls = async_mock_service(hass, "number", "set_value")

    def _pump(value) -> None:
        hass.states.async_set(HEAT_PUMP, str(value), {"min": -5, "max": 5})

    async def _build(**inputs):
        _pump(0)
        inputs = {"offset_sensor": OFFSET, "heat_pump_offset": HEAT_PUMP, **inputs}
        blueprint = {"path": "bvweerd/apply_offset.yaml", "input": inputs}
        config = {"automation": {"use_blueprint": blueprint}}
        assert await async_setup_component(hass, "automation", config)
        await hass.async_block_till_done()
        assert hass.states.get("automation.automation_0").state == "on"

        def _written() -> list[float]:
            values = [call.data["value"] for call in calls]
            assert all(call.data["entity_id"] == [HEAT_PUMP] for call in calls)
            calls.clear()
            if values:
                _pump(values[-1])
            return values

        async def _advise(value) -> list[float]:
            hass.states.async_set(OFFSET, str(value))
            await hass.async_block_till_done()
            return _written()

        async def _wait(hours: int) -> list[float]:
            later = dt_util.utcnow() + timedelta(hours=hours, seconds=1)
            async_fire_time_changed(hass, later)
            await hass.async_block_till_done()
            return _written()

        async def _set_pump(value) -> list[float]:
            _pump(value)
            await hass.async_block_till_done()
            return _written()

        return _advise, _wait, _set_pump

    return _build


async def test_the_advice_reaches_the_heat_pump(heat_pump):
    advise, _, _ = await heat_pump()
    assert await advise(2) == [2]
    assert await advise(-3) == [-3]
    assert await advise(9) == [5]  # the highest the heat pump accepts
    assert await advise(6) == []  # still 5


@pytest.mark.parametrize("missing", ["unavailable", "unknown"])
async def test_without_an_advice_nothing_is_written(heat_pump, missing):
    advise, wait, _ = await heat_pump()
    await advise(3)
    assert await advise(missing) == []
    assert await wait(48) == []


async def test_the_safe_offset_is_used_after_the_chosen_time(heat_pump):
    advise, wait, _ = await heat_pump(use_safe_offset=True, missing_hours=4)
    await advise(3)
    assert await advise("unavailable") == []
    assert await wait(3) == []
    assert await wait(4) == [0]
    assert await advise(2) == [2]


async def test_an_advice_missed_by_the_heat_pump_is_sent_when_it_returns(heat_pump):
    advise, _, set_pump = await heat_pump()
    await set_pump("unavailable")
    assert await advise(2) == []
    assert await set_pump(0) == [2]
