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
   Price must hold past the level for confirm_refreshes refreshes in a row. Each symbol and rule
   then waits out a cooldown, each level alerts at most once a day per rule, and nothing new
   alerts in the last quiet_last_minutes of the session.
4. Picky: every setup gets a 0-100 score (bias strength, contracts, level size, SPY/QQQ tailwind,
   entry distance). Only setups at or above min_score alert, at most max_alerts_per_day across the
   whole watchlist. Every scored setup is kept in the journal so the threshold can be calibrated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import math

from . import model as g

# Strongest rule first: a wall break says more than a flip cross in the same refresh.
PRIORITY = ("dip_buy", "rip_sell", "put_break", "call_break", "flip_down", "flip_up")
DIRECTION = {"put_break": "down", "flip_down": "down", "call_break": "up", "flip_up": "up",
             "dip_buy": "up", "rip_sell": "down"}
SAME_LEVEL = .005  # levels within 0.5% count as the same level for the once-a-day rule


@dataclass(frozen=True)
class Alert:
    symbol: str
    direction: str
    rule: str
    level: float
    spot: float
    at: datetime
    bias: str = "neutral"
    score: float = 0.0


@dataclass(frozen=True)
class Picture:
    bias: str
    lean: float
    flip: float | None
    put: float | None
    call: float | None
    support: float | None = None
    resistance: float | None = None
    put_call: float | None = None
    strength: dict | None = None  # share of nearby gamma held by each level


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
        return Picture(bias, lean, None, None, None, put_call=ratio)
    values = dict(card["front"]["levels"])
    flip = g.panel_flip(card["front"], spot)
    modeled = card["front"].get("flip") is not None
    if (flip and not modeled
            and (abs(values[flip.low]) + abs(values[flip.high])) / near_total < options["min_flip_share"]):
        flip = None  # a sign change between two tiny strikes is noise, not a flip
    put = min(((k, v) for k, v in near if v < -g.ZERO), key=lambda item: item[1], default=None)
    call = max(((k, v) for k, v in near if v > g.ZERO), key=lambda item: item[1], default=None)
    strong = lambda item: item[0] if item and abs(item[1]) / near_total >= options["min_wall_share"] else None
    flip_at = flip.estimate if flip else None
    # Mean-reversion levels: the big positive-gamma strike (or the flip) under price is support, the
    # big negative-gamma strike (or the flip, the top of the negative zone) over price is resistance.
    below = max(((k, v) for k, v in near if k < spot and v > g.ZERO), key=lambda item: item[1], default=None)
    above = min(((k, v) for k, v in near if k > spot and v < -g.ZERO), key=lambda item: item[1], default=None)
    support = max([level for level in (strong(below), flip_at) if level is not None and level < spot], default=None)
    resistance = min([level for level in (strong(above), flip_at) if level is not None and level > spot],
                     default=None)
    strength = {k: abs(v) / near_total for k, v in near}
    if flip:
        strength[flip_at] = (abs(values.get(flip.low, 0)) + abs(values.get(flip.high, 0))) / near_total
    return Picture(bias, lean, flip_at, strong(put), strong(call), support, resistance, ratio, strength)


def clamp(value):
    return max(0.0, min(1.0, value))


def setup_score(direction, level, spot, picture, market):
    """0-100 quality of a setup: how strong the bias, the level and the market tailwind are.

    * Gamma lean in the trade's direction (20) and few puts per call, or the reverse (20).
    * The level's share of nearby gamma (25): a big wall holds better than a small strike.
    * Market (25): SPY/QQQ moving the same way over the last half hour; 12.5 when flat or unknown.
    * Entry (10): price still close to the level, so the trade is not already gone.
    """
    sign = 1 if direction == "up" else -1
    lean = 20 * clamp(sign * picture.lean / .8)
    ratio = picture.put_call
    contracts = 0.0 if ratio is None else 20 * clamp((1 - ratio) / .7 if sign > 0 else (ratio - 1) / 1.5)
    wall = 25 * clamp((picture.strength or {}).get(level, 0.0) / .3)
    tailwind = 25 * clamp(.5 + sign * (market or 0.0) / .6)
    entry = 10 * clamp(1 - abs(spot / level - 1) / .01)
    return round(lean + contracts + wall + tailwind + entry, 1)


def touch_and_turn(zone, spot, level, sign, options):
    """Track a pullback into a level; return (zone, hit) where hit means price turned away from it.

    sign +1 watches support under price (dip, then bounce up); -1 watches resistance over price
    (rally, then turn down). Price closing beyond the level by the buffer means it failed.
    """
    buffer, touch, turn = (options[key] / 100 for key in ("buffer_pct", "touch_pct", "bounce_pct"))
    if zone and sign * (spot - zone["level"]) < -zone["level"] * buffer:
        zone = None  # broke through: the level did not hold
    if level is not None and -buffer <= sign * (spot / level - 1) <= touch:
        if not zone or abs(zone["level"] / level - 1) > SAME_LEVEL:
            zone = {"level": level, "extreme": spot}
        zone["extreme"] = min(zone["extreme"], spot) if sign > 0 else max(zone["extreme"], spot)
    if zone and sign * (spot / zone["extreme"] - 1) >= turn:
        return None, zone["level"]
    return zone, None


class Monitor:
    def __init__(self, options):
        self.options = options
        self.state = {}
        self.fired = {}
        self.levels = {}
        self.trail = {}
        self.daily = {}
        self.journal = []  # every scored setup, sent or not, for calibrating min_score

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
        trail = self.trail.setdefault(symbol, [])
        trail[:] = [item for item in trail if now - item[0] <= timedelta(minutes=90)] + [(now, spot)]
        previous = self.state.get(symbol)
        if previous and (previous["session"], previous["provider"]) != (card["session"], card["provider"]):
            previous = None
        last = previous or {}
        current = {"session": card["session"], "provider": card["provider"], "spot": spot,
                   "flip": side_of(spot, picture.flip, buffer, last.get("flip")),
                   "put": side_of(spot, picture.put, buffer, last.get("put")),
                   "call": side_of(spot, picture.call, buffer, last.get("call"))}
        # Keep the last few refreshes: a cross counts once price has held past the level for
        # confirm_refreshes refreshes in a row, which filters a quick poke through a level.
        confirm = max(1, int(self.options["confirm_refreshes"]))
        history = [*(last.get("history") or ()), {key: current[key] for key in ("spot", "flip", "put", "call")}]
        current["history"] = history[-(confirm + 1):]
        current["dip"], dip = touch_and_turn(last.get("dip"), spot, picture.support, 1, self.options)
        current["rip"], rip = touch_and_turn(last.get("rip"), spot, picture.resistance, -1, self.options)
        self.state[symbol] = current
        if len(current["history"]) < confirm + 1:
            return []  # First looks at this symbol today: remember where price is, do not alert.

        start, recent = current["history"][0], current["history"][1:]
        moved = spot - start["spot"]
        crossed = lambda name, before, after: (start[name] == before
                                               and all(step[name] == after for step in recent))
        hits = {}
        if crossed("flip", "above", "below") and moved < 0:
            hits["flip_down"] = picture.flip
        if crossed("flip", "below", "above") and moved > 0:
            hits["flip_up"] = picture.flip
        if crossed("put", "above", "below") and moved < 0 and current["flip"] != "above":
            hits["put_break"] = picture.put
        if crossed("call", "below", "above") and moved > 0:
            hits["call_break"] = picture.call
        hits |= {"dip_buy": dip, "rip_sell": rip}
        enabled = set(self.options["triggers"])
        hits = {rule: level for rule, level in hits.items() if level is not None and rule in enabled}
        if hits and self.near_close(card, now):
            return []  # Too late in the session for a new trade.

        alerts, cooldown = [], timedelta(minutes=self.options["cooldown_minutes"])
        for direction in ("up", "down"):
            against = picture.bias not in ("neutral", direction)  # "mixed" is against both
            if against and not self.options["counter_bias"]:
                continue  # Wait for a trigger in the direction of the bigger picture.
            for rule in (name for name in PRIORITY if name in hits and DIRECTION[name] == direction):
                fired = self.fired.get((symbol, rule))
                if fired and now - fired < cooldown:
                    continue
                # Once per level per day: price chopping around one strike alerts only the first time.
                used = self.levels.setdefault((symbol, card["session"], rule), [])
                if any(abs(hits[rule] / level - 1) <= SAME_LEVEL for level in used):
                    continue
                score = setup_score(direction, hits[rule], spot, picture, self.market_move(now))
                candidate = Alert(symbol, direction, rule, hits[rule], spot, now, picture.bias, score)
                taken = self.daily.setdefault(card["session"], 0)
                if score < self.options["min_score"]:
                    self.journal.append((candidate, "below_score"))
                    continue  # not a top setup
                if self.options["max_alerts_per_day"] and taken >= self.options["max_alerts_per_day"]:
                    self.journal.append((candidate, "daily_cap"))
                    continue  # today's alerts are used up
                self.journal.append((candidate, "sent"))
                self.daily[card["session"]] = taken + 1
                used.append(hits[rule])
                self.fired[(symbol, rule)] = now
                alerts.append(Alert(symbol, direction, rule, hits[rule], spot, now, picture.bias, score))
                break
        return alerts

    def market_move(self, now):
        """Average % move of the market symbols (SPY, QQQ) over the last market_minutes, if watched."""
        window = timedelta(minutes=self.options["market_minutes"])
        moves = []
        for symbol in self.options["market_symbols"]:
            trail = [item for item in self.trail.get(symbol, ()) if now - item[0] <= window + timedelta(minutes=1)]
            if len(trail) >= 2 and now - trail[0][0] >= window * .5:
                moves.append((trail[-1][1] / trail[0][1] - 1) * 100)
        return sum(moves) / len(moves) if moves else None

    def near_close(self, card, now):
        minutes = self.options["quiet_last_minutes"]
        if not minutes:
            return False
        try:
            session = g.market_session(date.fromisoformat(card["session"]))
        except (KeyError, ValueError):
            return False
        return bool(session) and now >= session[1] - timedelta(minutes=minutes)
