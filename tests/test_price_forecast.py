"""Price forecasts: gaps, stale data, units and period grids."""

from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest
from homeassistant.core import State
from homeassistant.util import dt as dt_util

from custom_components.heating_curve_optimizer.price_forecast import (
    extract_price_forecast_with_timestamps,
    price_unit_scale,
)

NOW = datetime(2026, 1, 15, 10, 20, tzinfo=UTC)
HOUR = NOW.replace(minute=0)


@pytest.fixture(autouse=True)
async def _clock(hass, freezer):
    """10:20 UTC, 11:20 in Amsterdam."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to(NOW)


def _state(value: str = "0.5", **attributes: Any) -> State:
    return State("sensor.price", value, attributes)


def _entries(start: datetime, values: list[Any], minutes: int = 60) -> list[Any]:
    return [
        {"start": (start + timedelta(minutes=i * minutes)).isoformat(), "value": v}
        for i, v in enumerate(values)
    ]


def _assert_grid(starts: list[datetime], minutes: int) -> None:
    """The coordinator only uses the first start and the interval."""
    assert starts[0] <= NOW < starts[0] + timedelta(minutes=minutes)
    for a, b in pairwise(starts):
        assert b - a == timedelta(minutes=minutes)


def test_zero_price_is_kept() -> None:
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(raw_today=_entries(HOUR, [0.1, 0, 0.3]))
    )
    assert prices == [0.1, 0.0, 0.3]
    _assert_grid(starts, interval)


def test_gap_does_not_shift_later_prices() -> None:
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(raw_today=_entries(HOUR, [0.1, None, 0.3, 0.4]))
    )
    assert prices == [0.1, 0.1, 0.3, 0.4]
    _assert_grid(starts, interval)


def test_gap_in_a_list_without_timestamps_does_not_shift() -> None:
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(forecast_prices=[0.1, "invalid", 0.3])
    )
    assert prices == [0.1, 0.1, 0.3]
    _assert_grid(starts, interval)


def test_missing_period_is_not_read_as_a_longer_interval() -> None:
    entries = _entries(HOUR, [0.1, 0.2, 0.3, 0.4, 0.5, 0.6], minutes=15)
    del entries[1]
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(raw_today=entries)
    )
    assert interval == 15
    # 10:20 falls in the missing 10:15 period: the price before it.
    assert prices == [0.1, 0.3, 0.4, 0.5, 0.6]
    _assert_grid(starts, interval)


def test_unsorted_and_duplicate_entries() -> None:
    entries = _entries(HOUR, [0.1, 0.2, 0.3])
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(raw_today=[entries[2], entries[0], entries[1], entries[1]])
    )
    assert prices == [0.1, 0.2, 0.3]
    _assert_grid(starts, interval)


@pytest.mark.parametrize("attribute", ["forecast", "forecast_prices"])
def test_elapsed_forecast_is_not_replayed_as_the_future(attribute: str) -> None:
    old = _entries(HOUR - timedelta(days=2), [9.0, 8.0, 7.0])
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state("0.5", **{attribute: old}, unit_of_measurement="EUR/kWh")
    )
    assert prices == [0.5]
    _assert_grid(starts, interval)


def test_only_tomorrow_known_keeps_its_place() -> None:
    """Prices of tomorrow without timestamps must not be applied to today."""
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state("0.5", today=[], tomorrow=[0.1] * 24)
    )
    _assert_grid(starts, interval)
    by_start = dict(zip(starts, prices, strict=True))
    midnight = datetime(2026, 1, 15, 23, 0, tzinfo=UTC)
    assert by_start[midnight] == 0.1
    assert by_start[midnight - timedelta(hours=1)] == 0.5


def test_forecast_starting_later_begins_with_the_current_price() -> None:
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state("0.5", raw_today=_entries(HOUR + timedelta(hours=2), [0.1, 0.2]))
    )
    assert prices == [0.5, 0.5, 0.1, 0.2]
    _assert_grid(starts, interval)


def test_quarter_hour_list_without_timestamps() -> None:
    """96 values cover one day of quarters, not four days of hours."""
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(today=[i / 1000 for i in range(96)])
    )
    assert interval == 15
    # 11:15 local is quarter 45.
    assert prices[0] == pytest.approx(0.045)
    assert len(prices) == 51
    _assert_grid(starts, interval)


def test_hourly_today_and_quarter_hourly_tomorrow() -> None:
    today = _entries(HOUR, [0.1, 0.2])
    tomorrow = _entries(HOUR + timedelta(hours=2), [0.3, 0.4], minutes=15)
    prices, starts, interval = extract_price_forecast_with_timestamps(
        _state(raw_today=today, raw_tomorrow=tomorrow)
    )
    assert interval == 15
    _assert_grid(starts, interval)
    by_start = dict(zip(starts, prices, strict=True))
    assert by_start[HOUR + timedelta(minutes=30)] == 0.1
    assert by_start[HOUR + timedelta(minutes=105)] == 0.2
    assert by_start[HOUR + timedelta(minutes=120)] == 0.3


def test_list_without_timestamps_on_a_23_hour_day(freezer) -> None:
    """29 March 2026: the 24th value of a 23-hour day must not push tomorrow."""
    freezer.move_to(datetime(2026, 3, 29, 10, 0, tzinfo=UTC))
    prices, starts, _interval = extract_price_forecast_with_timestamps(
        _state(today=[0.1] * 23, tomorrow=[0.2] * 24)
    )
    by_start = dict(zip(starts, prices, strict=True))
    midnight = dt_util.as_utc(
        datetime(2026, 3, 30, 0, 0, tzinfo=dt_util.get_default_time_zone())
    )
    assert by_start[midnight] == 0.2
    assert by_start[midnight - timedelta(hours=1)] == 0.1


@pytest.mark.parametrize("value", ["nan", "inf", "unknown"])
def test_state_without_a_finite_price_gives_nothing(value: str) -> None:
    assert extract_price_forecast_with_timestamps(_state(value))[0] == []


@pytest.mark.parametrize(
    ("unit", "scale"),
    [
        ("EUR/kWh", 1.0),
        ("€/MWh", 0.001),
        ("ct/kWh", 0.01),
        ("Cent/kWh", 0.01),
        ("c€/kWh", 0.01),
        ("¢/kWh", 0.01),
        ("öre/kWh", 0.01),
        ("SEK/kWh", 1.0),
    ],
)
def test_price_units(unit: str, scale: float) -> None:
    assert price_unit_scale(_state(unit_of_measurement=unit)) == scale
