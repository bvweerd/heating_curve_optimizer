"""Electricity and gas price sensors: units and price forecasts."""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

from homeassistant.core import State
from homeassistant.util import dt as dt_util

from .helpers import finite_float


def _normalize_price_value(value: Any) -> float | None:
    """Normalize a raw price (a number, or a dict holding one) to a float."""
    if isinstance(value, dict):
        # Not `or`: a price of exactly 0 is a price.
        raw = value.get("value")
        value = raw if raw is not None else value.get("price")
    return finite_float(value)


# A per-kWh price never reaches 5 EUR and a per-MWh price practically always
# passes it, so the magnitude settles the unit whenever the sensor does not.
MWH_MAGNITUDE_THRESHOLD = 5.0  # DEFAULT_MWH_MAGNITUDE_THRESHOLD


# Currency parts of a unit that mean a hundredth of the main currency.
_CENT_UNITS = frozenset(
    {"ct", "cts", "cent", "cents", "c", "¢", "c€", "ct€", "€ct", "€cent", "eurocent"}
    | {"p", "øre", "öre"}
)


def price_unit_scale(
    state: State | None,
    samples: Sequence[float] | None = None,
    mwh_magnitude_threshold: float = MWH_MAGNITUDE_THRESHOLD,
) -> float:
    """Return the factor converting a sensor's prices to EUR/kWh.

    The sensor's ``unit_of_measurement`` decides whenever it has one: per-MWh
    units (e.g. the OMIE integration's €/MWh) yield 0.001, cents per kWh
    0.01, anything else 1.0.
    Sensors publishing no unit at all — templates, and any sensor read before
    its attributes exist — are judged on the magnitude of ``samples`` instead.
    """
    unit = ""
    if state is not None:
        unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    if unit:
        cents = 0.01 if unit.split("/")[0].strip() in _CENT_UNITS else 1.0
        return cents * 0.001 if "mwh" in unit else cents
    if samples and any(abs(value) > mwh_magnitude_threshold for value in samples):
        return 0.001
    return 1.0


def _parse_start(value: Any) -> datetime | None:
    """A period start (datetime or ISO string) in UTC, or None."""
    if isinstance(value, str):
        value = dt_util.parse_datetime(value)
    return dt_util.as_utc(value) if isinstance(value, datetime) else None


def _entry_start(entry: Any) -> datetime | None:
    """The start timestamp of a price entry, if it carries one."""
    if not isinstance(entry, dict):
        return None
    return _parse_start(entry.get("start") or entry.get("from") or entry.get("time"))


def _interval_minutes(starts: Iterable[datetime]) -> int:
    """Period length (15, 30 or 60 minutes) of a series of period starts.

    The smallest distance decides: a missing entry only ever makes a
    distance longer. 60 when there is nothing to compare.
    """
    ordered = sorted(set(starts))
    if len(ordered) < 2:
        return 60
    smallest = min((b - a).total_seconds() / 60 for a, b in pairwise(ordered))
    return next((m for m in (60, 30, 15) if smallest >= m), 15)


def _daily_interval_minutes(entries: list[Any]) -> int:
    """Period length of a list that covers one local day without timestamps."""
    if len(entries) >= 92:  # 23 h of quarters
        return 15
    if len(entries) >= 46:
        return 30
    return 60


def _timestamped_prices(*lists: Any) -> dict[datetime, float]:
    """Prices by UTC start from lists whose entries carry timestamps.

    An entry without a timestamp is placed by its position relative to the
    first entry in its list that has one. Empty without any timestamp.
    """
    result: dict[datetime, float] = {}
    for entries in lists:
        if not isinstance(entries, (list, tuple)):
            continue
        starts = [_entry_start(entry) for entry in entries]
        anchor = next(((i, ts) for i, ts in enumerate(starts) if ts is not None), None)
        if anchor is None:
            continue
        period = timedelta(minutes=_interval_minutes(ts for ts in starts if ts))
        for i, (entry, ts) in enumerate(zip(entries, starts, strict=True)):
            price = _normalize_price_value(entry)
            if price is not None:
                result[ts or anchor[1] + (i - anchor[0]) * period] = price
    return result


def _hour_keyed_prices(state: State) -> dict[datetime, float]:
    """Prices from OMIE-style ``today_hours``/``tomorrow_hours`` attributes.

    Dicts mapping period starts to prices; ``tomorrow_hours`` is None before
    publication and values are None while provisional. Timestamps without a
    time zone are UTC.
    """
    result: dict[datetime, float] = {}
    for key in ("today_hours", "tomorrow_hours"):
        hours = state.attributes.get(key)
        if not isinstance(hours, dict):
            continue
        for raw_ts, raw_price in hours.items():
            ts = dt_util.parse_datetime(raw_ts) if isinstance(raw_ts, str) else raw_ts
            price = _normalize_price_value(raw_price)
            if price is None or not isinstance(ts, datetime):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt_util.UTC)
            result[dt_util.as_utc(ts)] = price
    return result


def _daily_list_prices(today: Any, tomorrow: Any) -> dict[datetime, float]:
    """Prices from per-day lists without timestamps.

    Entry ``i`` starts ``i`` periods after that day's local midnight, in
    elapsed time, so a 23- or 25-hour day keeps every entry in place.
    """
    result: dict[datetime, float] = {}
    midnight = dt_util.start_of_local_day()
    next_midnight = dt_util.start_of_local_day(midnight.date() + timedelta(days=1))
    for entries, day_start in ((today, midnight), (tomorrow, next_midnight)):
        if not isinstance(entries, list):
            continue
        period = timedelta(minutes=_daily_interval_minutes(entries))
        for i, entry in enumerate(entries):
            price = _normalize_price_value(entry)
            if price is not None:
                result[dt_util.as_utc(day_start) + i * period] = price
    return result


def _list_from_now(entries: Any, now: datetime) -> dict[datetime, float]:
    """Hourly prices without timestamps, the first for the current hour."""
    if not isinstance(entries, (list, tuple)):
        return {}
    hour = now.replace(minute=0, second=0, microsecond=0)
    return {
        hour + timedelta(hours=i): price
        for i, entry in enumerate(entries)
        if (price := _normalize_price_value(entry)) is not None
    }


def _price_sources(state: State, now: datetime) -> Iterator[dict[datetime, float]]:
    """The supported price formats of a sensor, most reliable first.

    1. net_prices_today/tomorrow and 2. raw_today/raw_tomorrow, with
       timestamps
    3. today_hours/tomorrow_hours (OMIE)
    4. forecast_prices and 5. forecast, with timestamps or from now
    6. raw_today/raw_tomorrow and 7. today/tomorrow, by position in the day
    """
    attrs = state.attributes
    raw = (attrs.get("raw_today"), attrs.get("raw_tomorrow"))
    yield _timestamped_prices(
        attrs.get("net_prices_today"), attrs.get("net_prices_tomorrow")
    )
    yield _timestamped_prices(*raw)
    yield _hour_keyed_prices(state)
    for key in ("forecast_prices", "forecast"):
        # Timestamps that have all passed mean an outdated forecast, not one
        # that starts now.
        timestamped = _timestamped_prices(attrs.get(key))
        yield timestamped or _list_from_now(attrs.get(key), now)
    if not _timestamped_prices(*raw):
        yield _daily_list_prices(*raw)
    yield _daily_list_prices(attrs.get("today"), attrs.get("tomorrow"))


def _on_price_grid(
    prices: dict[datetime, float], current: float | None, now: datetime
) -> tuple[list[float], list[datetime], int]:
    """Prices on consecutive periods, the first one containing `now`.

    The optimizer only uses the first start and the interval, so a hole in
    the source would silently move every later price forward. A hole gets
    the price before it; periods before the first known price get the
    sensor's current value, unless a price of less than an hour ago (an
    hourly entry on a quarter-hour grid) is still running.
    """
    interval = _interval_minutes(prices)
    period = timedelta(minutes=interval)
    starts = sorted(prices)
    upcoming = [ts for ts in starts if ts + period > now]
    if not upcoming:
        return [], [], interval
    first = upcoming[0]
    if first > now:
        first -= math.ceil((first - now) / period) * period

    earlier = [ts for ts in starts if ts < upcoming[0]]
    if earlier and (current is None or first - earlier[-1] < timedelta(hours=1)):
        price = prices[earlier[-1]]
    else:
        price = current if current is not None else prices[upcoming[0]]
    values: list[float] = []
    grid: list[datetime] = []
    index = 0
    while first + len(grid) * period <= upcoming[-1]:
        slot = first + len(grid) * period
        while index < len(upcoming) and upcoming[index] <= slot:
            price = prices[upcoming[index]]
            index += 1
        grid.append(slot)
        values.append(price)
    return values, grid, interval


def extract_price_forecast_with_timestamps(
    state: State,
    *,
    mwh_magnitude_threshold: float = MWH_MAGNITUDE_THRESHOLD,
) -> tuple[list[float], list[datetime], int]:
    """Price forecast of a sensor in EUR/kWh, on consecutive periods.

    The first period contains now. The first format (see `_price_sources`)
    with a price that still applies is used, else the current state.

    Returns:
        Tuple of (prices in EUR/kWh, start_times_utc, interval_minutes);
        empty lists when the sensor has no usable price.
    """
    now = dt_util.utcnow()
    current = finite_float(state.state)
    prices: list[float] = []
    starts: list[datetime] = []
    interval = 60
    for source in _price_sources(state, now):
        if source:
            prices, starts, interval = _on_price_grid(source, current, now)
        if prices:
            break
    else:
        if current is None:
            return [], [], 60
        prices, interval = [current], 60
        starts = [now.replace(minute=0, second=0, microsecond=0)]

    scale = price_unit_scale(state, prices, mwh_magnitude_threshold)
    if scale != 1.0:
        prices = [price * scale for price in prices]
    return prices, starts, interval


def gas_price_eur_per_m3(
    state: State | None, calorific_value_kwh_per_m3: float
) -> float | None:
    """A gas price sensor in EUR/m³, honouring its unit.

    Prices per kWh or MWh are converted with the calorific value; a unit in
    cents is scaled. Without a unit the price is taken per m³.
    """
    price = finite_float(state.state) if state is not None else None
    if state is None or price is None:
        return None
    unit = str(state.attributes.get("unit_of_measurement") or "").lower()
    price *= price_unit_scale(state)
    return price * calorific_value_kwh_per_m3 if "wh" in unit else price
