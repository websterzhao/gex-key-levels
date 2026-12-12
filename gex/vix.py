"""Spot VIX term structure: VIX9D, VIX, VIX3M, VIX6M and VIX1Y, now and at the previous close.

Public.com quotes only the 30-day VIX, so the whole curve comes from Yahoo's Cboe index feed,
which keeps every point from the same source and moment.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Queue
from threading import Event, Thread
import logging

from .index_futures import chart, positive


LOG = logging.getLogger(__name__)
TERMS = (("9D", "^VIX9D"), ("1M", "^VIX"), ("3M", "^VIX3M"), ("6M", "^VIX6M"), ("1Y", "^VIX1Y"))
# VIX9D / VIX3M: well under 1 is an upward (calm) curve, near 1 is flat, above 1 is inverted (stress).
CALM, STRESS = .9, 1.0


@dataclass(frozen=True)
class Curve:
    labels: tuple[str, ...]
    now: tuple[float, ...]
    previous: tuple[float | None, ...]
    at: datetime | None

    @property
    def ratio(self):
        return self.now[0] / self.now[2]

    @property
    def previous_ratio(self):
        first, third = self.previous[0], self.previous[2]
        return first / third if first and third else None

    @property
    def shape(self):
        return shape(self.ratio)

    @property
    def status(self):
        """Two-word read: Stress once the short end is at or above 3 months (an inverted curve), else Calm."""
        return "vix.stress" if self.ratio >= STRESS else "vix.calm"


def shape(ratio):
    return "vix.up" if ratio < CALM else "vix.down" if ratio >= STRESS else "vix.flat"


def fetch(load=chart):
    now, previous, stamps = [], [], []
    for _, symbol in TERMS:
        meta = load(symbol, "1m", "1d")["meta"]
        now.append(positive(meta["regularMarketPrice"]))
        try:
            previous.append(positive(meta.get("chartPreviousClose") or meta.get("previousClose")))
        except (TypeError, ValueError):
            previous.append(None)
        if meta.get("regularMarketTime"):
            stamps.append(datetime.fromtimestamp(meta["regularMarketTime"], UTC))
    return Curve(tuple(label for label, _ in TERMS), tuple(now), tuple(previous), max(stamps, default=None))


class VixFeed:
    def __init__(self, options, load=chart):
        self.options = options
        self.load = load
        self.messages = Queue()
        self.stop = Event()
        self.thread = Thread(target=self.run, daemon=True, name="vix-curve")

    def run(self):
        last = None
        while not self.stop.is_set():
            try:
                last = fetch(self.load)
                self.messages.put((last, "vix.live"))
            except (OSError, ValueError, LookupError, TypeError):
                LOG.info("VIX curve unavailable", exc_info=True)
                self.messages.put((last, "vix.stale" if last else "vix.unavailable"))
            self.stop.wait(self.options["refresh_seconds"])
