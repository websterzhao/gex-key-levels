"""Watchlist monitor: flags strong GEX setups after each refresh and alerts only on fresh changes.

The monitor reads levels the app already loaded, so it needs no extra requests of its own. It uses
the all-expiry profile when a symbol has one (the worker refreshes it every few minutes for every
symbol) and the nearest expiry otherwise.

1. Bias, from two reads. Net gamma near the price, as a share of all gamma there: mostly positive
   (call) gamma leans up, mostly negative leans down. And the nearest expiry's put/call open
   interest: few puts per call leans up, many leans down. When the reads agree, or one is neutral,
   that direction is the bias; when they point opposite ways the bias is "mixed" and the monitor
   stays quiet. Only triggers in the bias direction alert.
2. Triggers come from the nearest expiry, as on the left chart. A flip whose two neighbouring
   strikes hold under min_flip_share of nearby gamma is noise and is ignored.
3. Each trigger fires only when price moves across the level between two refreshes:
   * flip_up / flip_down: price crosses the flip (reclaim = buy trigger, loss = sell trigger).
   * call_break: price breaks above the biggest positive-gamma strike nearby (the call wall).
   * put_break: in negative gamma, price breaks below the biggest negative-gamma strike nearby.
   Each symbol and rule then waits out a cooldown, so a setup that persists does not repeat.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import math

from . import model as g

# Strongest rule first: a wall break says more than a flip cross in the same refresh.
PRIORITY = ("put_break", "call_break", "flip_down", "flip_up")
DIRECTION = {"put_break": "down", "flip_down": "down", "call_break": "up", "flip_up": "up"}


@dataclass(frozen=True)
class Alert:
    symbol: str
    direction: str
    rule: str
    level: float
    spot: float
    at: datetime
    bias: str = "neutral"


@dataclass(frozen=True)
class Picture:
    bias: str
    lean: float
    flip: float | None
    put: float | None
    call: float | None


def side_of(spot, level, buffer, previous):
    """Which side of a level price is on, keeping the last side inside the buffer (hysteresis).

    A level that briefly drops out (too weak this refresh) also keeps the last side, so a dip below
    the flip is still remembered when the flip reappears and price reclaims it.
    """
    if level is None:
        return previous
    if spot >= level * (1 + buffer):
        return "above"
    if spot <= level * (1 - buffer):
        return "below"
    return previous


def profile(card):
    """All-expiry levels when loaded for this session, otherwise the nearest expiry."""
    whole = card.get("all")
    return whole["levels"] if whole and whole.get("levels") else card["front"]["levels"]


def combine_bias(by_gamma, by_contracts):
    """Gamma lean and nearest-expiry put/call open interest: opposite reads mean stay quiet."""
    if {by_gamma, by_contracts} == {"up", "down"}:
        return "mixed"
    return by_gamma if by_gamma != "neutral" else by_contracts


def read_picture(card, options):
    spot = card["spot"]
    window = lambda levels: [(k, v) for k, v in levels
                             if spot * (1 - card["near"]) <= k <= spot * (1 + card["near"])]
    whole = window(profile(card))
    total = math.fsum(abs(v) for _, v in whole)
    lean = math.fsum(v for _, v in whole) / total if total > g.ZERO else 0.0
    threshold = options["bias_threshold"]
    by_gamma = "up" if lean >= threshold else "down" if lean <= -threshold else "neutral"
    ratio = (card["front"].get("put_call") or {}).get("oi")
    by_contracts = ("neutral" if ratio is None else "up" if ratio <= options["put_call_up"]
                    else "down" if ratio >= options["put_call_down"] else "neutral")
    bias = combine_bias(by_gamma, by_contracts)
    # Triggers use the nearest expiry, the one that moves intraday and that the left chart shows.
    near = window(card["front"]["levels"])
    near_total = math.fsum(abs(v) for _, v in near)
    if near_total <= g.ZERO:
        return Picture(bias, lean, None, None, None)
    values = dict(card["front"]["levels"])
    flip = g.flip_nearby(values, spot)
    if flip and (abs(values[flip.low]) + abs(values[flip.high])) / near_total < options["min_flip_share"]:
        flip = None  # a sign change between two tiny strikes is noise, not a flip
    put = min(((k, v) for k, v in near if v < -g.ZERO), key=lambda item: item[1], default=None)
    call = max(((k, v) for k, v in near if v > g.ZERO), key=lambda item: item[1], default=None)
    strong = lambda item: item[0] if item and abs(item[1]) / near_total >= options["min_wall_share"] else None
    return Picture(bias, lean, flip.estimate if flip else None, strong(put), strong(call))


class Monitor:
    def __init__(self, options):
        self.options = options
        self.state = {}
        self.fired = {}

    def reset(self):
        self.state.clear()

    def forget(self, symbol):
        self.state.pop(symbol, None)

    def check(self, card, now: datetime):
        """Return the alerts this refreshed card triggers (at most one per direction)."""
        if not self.options["enabled"] or not card or not card["front"]["levels"] or not card["spot"]:
            return []
        symbol, spot = card["symbol"], card["spot"]
        buffer = self.options["buffer_pct"] / 100
        picture = read_picture(card, self.options)
        previous = self.state.get(symbol)
        if previous and (previous["session"], previous["provider"]) != (card["session"], card["provider"]):
            previous = None
        last = previous or {}
        current = {"session": card["session"], "provider": card["provider"], "spot": spot,
                   "flip": side_of(spot, picture.flip, buffer, last.get("flip")),
                   "put": side_of(spot, picture.put, buffer, last.get("put")),
                   "call": side_of(spot, picture.call, buffer, last.get("call"))}
        self.state[symbol] = current
        if previous is None:
            return []  # First look at this symbol today: remember where price is, do not alert.

        moved = spot - previous["spot"]
        crossed = lambda name, before, after: previous[name] == before and current[name] == after
        hits = {}
        if crossed("flip", "above", "below") and moved < 0:
            hits["flip_down"] = picture.flip
        if crossed("flip", "below", "above") and moved > 0:
            hits["flip_up"] = picture.flip
        if crossed("put", "above", "below") and moved < 0 and current["flip"] != "above":
            hits["put_break"] = picture.put
        if crossed("call", "below", "above") and moved > 0:
            hits["call_break"] = picture.call

        alerts, cooldown = [], timedelta(minutes=self.options["cooldown_minutes"])
        for direction in ("up", "down"):
            against = picture.bias not in ("neutral", direction)  # "mixed" is against both
            if against and not self.options["counter_bias"]:
                continue  # Wait for a trigger in the direction of the bigger picture.
            for rule in (name for name in PRIORITY if name in hits and DIRECTION[name] == direction):
                fired = self.fired.get((symbol, rule))
                if fired and now - fired < cooldown:
                    continue
                self.fired[(symbol, rule)] = now
                alerts.append(Alert(symbol, direction, rule, hits[rule], spot, now, picture.bias))
                break
        return alerts
