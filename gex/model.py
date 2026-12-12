from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from functools import lru_cache
from zoneinfo import ZoneInfo
import math

from .i18n import LocalizedError, Message


NY = ZoneInfo("America/New_York")
ZERO = 1e-10
YEAR_SECONDS = 365 * 24 * 60 * 60


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def parse_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def quote_time(value, timezone=NY):
    if isinstance(value, (int, float)) and math.isfinite(value):
        try:
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone)
        except ValueError:
            return None
    return None


@lru_cache(maxsize=1)
def trading_calendar():
    import exchange_calendars as xc
    year = datetime.now(NY).year
    return xc.get_calendar("XNYS", start=f"{year - 10}-01-01", end=f"{year + 10}-12-31")


def market_session(day):
    calendar = trading_calendar()
    label = day.isoformat()
    if calendar.is_session(label):
        return calendar.session_open(label).to_pydatetime(), calendar.session_close(label).to_pydatetime()
    return None


@lru_cache(maxsize=400)
def expiry_close(day):
    session = market_session(day)
    return session[1] if session else datetime.combine(day, time(16), NY)


def black_scholes_gamma(spot, strike, sigma, years, rate, yield_rate=0.0):
    if min(spot, strike, sigma, years) <= 0:
        return None
    scale = sigma * math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate - yield_rate + sigma**2 / 2) * years) / scale
    density = math.exp(-.5 * d1**2) / math.sqrt(2 * math.pi)
    return math.exp(-yield_rate * years) * density / (spot * scale)


@dataclass(frozen=True)
class OptionContract:
    expiry: date
    strike: float
    side: str
    gamma: float
    open_interest: int
    multiplier: float = 100
    sigma: float | None = None  # implied volatility, kept so gamma can be recomputed at other prices


def contract(expiry, strike, side, gamma, oi, multiplier=100, sigma=None):
    strike, gamma, oi, multiplier, sigma = (number(val) for val in (strike, gamma, oi, multiplier, sigma))
    if (side not in {"C", "P"} or strike is None or strike <= 0 or gamma is None or gamma < 0
            or oi is None or oi < 0 or not oi.is_integer() or multiplier is None or multiplier <= 0):
        return None
    return OptionContract(expiry, strike, side, gamma, int(oi), multiplier, sigma if sigma and sigma > 0 else None)


@dataclass
class ChainSnapshot:
    symbol: str
    provider: str
    spot: float
    quote_at: datetime | None
    captured: datetime
    quote_label: str
    expirations: tuple[date, ...] = ()
    loaded: tuple[date, ...] = ()
    contracts: list[OptionContract] = field(default_factory=list)
    expected: Counter = field(default_factory=Counter)
    warnings: tuple[Message, ...] = ()
    change_pct: float | None = None
    activity: dict[tuple[date, str], tuple[int | None, int | None]] = field(default_factory=dict)

    def __post_init__(self):
        if number(self.spot) is None or self.spot <= 0:
            raise LocalizedError("error.price")

    def add_activity(self, expiry, side, open_interest, volume):
        key = (expiry, side)
        totals = list(self.activity.get(key, (None, None)))
        for index, raw in enumerate((open_interest, volume)):
            value = number(raw)
            if value is not None and value >= 0 and value.is_integer():
                totals[index] = (totals[index] or 0) + int(value)
        self.activity[key] = tuple(totals)


def put_call_activity(snapshot, expiry=None):
    """Put/call totals use reported sizes, independent of gamma coverage."""
    activity = {key: values for key, values in snapshot.activity.items() if expiry is None or key[0] == expiry}
    missing_oi = defaultdict(int)
    for contract in snapshot.contracts:
        key = contract.expiry, contract.side
        if (expiry is None or contract.expiry == expiry) and activity.get(key, (None, None))[0] is None:
            missing_oi[key] += contract.open_interest
    for key, oi in missing_oi.items():
        activity[key] = (oi, activity.get(key, (None, None))[1])

    rows = defaultdict(list)
    for (_, side), values in activity.items():
        rows[side].append(values)

    def ratio(column):
        calls = [row[column] for row in rows["C"] if row[column] is not None]
        puts = [row[column] for row in rows["P"] if row[column] is not None]
        denominator = sum(calls)
        return sum(puts) / denominator if puts and denominator > 0 else None

    return {"oi": ratio(0), "volume": ratio(1)}


@dataclass(frozen=True)
class Flip:
    low: float
    high: float
    estimate: float


def flip_nearby(levels, spot):
    points = sorted(levels.items())
    nonzero = [i for i, (_, value) in enumerate(points) if abs(value) > ZERO]
    crossings = []
    for left, right in zip(nonzero, nonzero[1:]):
        k1, v1 = points[left]
        k2, v2 = points[right]
        if v1 < 0 < v2:
            if right == left + 1:
                cut = k1 - v1 * (k2 - k1) / (v2 - v1)
            else:
                cut = (points[left + 1][0] + points[right - 1][0]) / 2
            crossings.append(Flip(k1, k2, cut))
    return min(crossings, key=lambda crossing: abs(crossing.estimate - spot), default=None)


def zero_gamma(snapshot, expiry=None, rate=0.0, yield_rate=0.0, reach=.15, steps=241):
    """The zero-gamma level: the price at which total dealer gamma would change sign.

    Total GEX is recomputed at hypothetical prices across spot +/- ``reach``, re-pricing every
    contract's Black-Scholes gamma from its own implied volatility, and the negative-to-positive
    crossing nearest the current price is returned (linearly interpolated). None when too few
    contracts carry an IV or total gamma never crosses zero in the range.
    """
    import numpy as np
    rows = [row for row in snapshot.contracts if expiry is None or row.expiry == expiry]
    priced = [row for row in rows if row.sigma]
    if not priced or len(priced) < .8 * len(rows):
        return None
    years = np.array([(expiry_close(row.expiry) - snapshot.captured).total_seconds() / YEAR_SECONDS
                      for row in priced])
    keep = years > 0
    if not keep.any():
        return None
    strike = np.array([row.strike for row in priced])[keep]
    sigma = np.array([row.sigma for row in priced])[keep]
    weight = np.array([(1 if row.side == "C" else -1) * row.open_interest * row.multiplier for row in priced])[keep]
    years = years[keep]
    prices = snapshot.spot * np.linspace(1 - reach, 1 + reach, steps)
    s = prices[:, None]
    scale = sigma * np.sqrt(years)
    d1 = (np.log(s / strike) + (rate - yield_rate + sigma**2 / 2) * years) / scale
    gamma = np.exp(-yield_rate * years) * np.exp(-.5 * d1**2) / (math.sqrt(2 * math.pi) * s * scale)
    total = (gamma * weight).sum(axis=1) * prices**2 * .01 / 1e6
    crossings = []
    for i in range(steps - 1):
        if total[i] < 0 <= total[i + 1]:
            cut = prices[i] - total[i] * (prices[i + 1] - prices[i]) / (total[i + 1] - total[i])
            crossings.append(float(cut))
    return min(crossings, key=lambda price: abs(price - snapshot.spot), default=None)


def panel_flip(panel, spot):
    """The flip of a chart panel: its zero-gamma level when one was computed, else the per-strike sign change."""
    levels = dict(panel["levels"])
    if panel.get("flip") is None:
        return flip_nearby(levels, spot)
    estimate = panel["flip"]
    below = max((k for k in levels if k <= estimate), default=estimate)
    above = min((k for k in levels if k >= estimate), default=estimate)
    return Flip(below, above, estimate)


def scope(snapshot, title_key, expiry=None, analysis=None):
    values = defaultdict(list)
    count = 0
    spot_factor = snapshot.spot ** 2 * .01 / 1e6
    for row in snapshot.contracts:
        if expiry is None or row.expiry == expiry:
            signed = 1 if row.side == "C" else -1
            values[row.strike].append(signed * row.gamma * row.open_interest * row.multiplier * spot_factor)
            count += 1
    return {"title_key": title_key, "expiry": expiry, "levels": [(k, math.fsum(values[k])) for k in sorted(values)],
            "valid": count, "expected": snapshot.expected[expiry] if expiry else sum(snapshot.expected.values()),
            "put_call": put_call_activity(snapshot, expiry),
            "flip": zero_gamma(snapshot, expiry, (analysis or {}).get("risk_free_rate", 0.0),
                               (analysis or {}).get("dividend_yield", 0.0))}
