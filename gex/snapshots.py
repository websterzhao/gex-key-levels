"""Saved option chains, one gzip line per symbol per refresh, so a trading day can be replayed later.

Live providers only return the chain as it is right now, so the app keeps its own history:
data_dir/snapshots/YYYY-MM-DD/SYMBOL.jsonl.gz, pruned after ``keep_days``.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
import gzip
import json
import shutil

from . import model as g


FOLDER = "snapshots"


def encode(snapshot, coverage):
    return {"symbol": snapshot.symbol, "provider": snapshot.provider, "coverage": coverage,
            "spot": snapshot.spot, "captured": snapshot.captured.isoformat(),
            "quote_at": snapshot.quote_at.isoformat() if snapshot.quote_at else None,
            "quote_label": snapshot.quote_label, "change_pct": snapshot.change_pct,
            "expirations": [day.isoformat() for day in snapshot.expirations],
            "loaded": [day.isoformat() for day in snapshot.loaded],
            "expected": [[day.isoformat() if day else None, count] for day, count in snapshot.expected.items()],
            "activity": [[day.isoformat(), side, oi, volume] for (day, side), (oi, volume) in snapshot.activity.items()],
            "contracts": [[row.side, row.expiry.isoformat(), row.strike, round(row.gamma, 8), row.open_interest, row.multiplier,
                           round(row.sigma, 5) if row.sigma else None] for row in snapshot.contracts]}


def decode(line):
    """A saved line back as (ChainSnapshot, coverage)."""
    raw = json.loads(line)
    day = date.fromisoformat
    snapshot = g.ChainSnapshot(
        raw["symbol"], raw["provider"], raw["spot"],
        datetime.fromisoformat(raw["quote_at"]) if raw["quote_at"] else None,
        datetime.fromisoformat(raw["captured"]), raw["quote_label"],
        tuple(map(day, raw["expirations"])), tuple(map(day, raw["loaded"])),
        [g.OptionContract(day(expiry), strike, side, gamma, oi, multiplier, *sigma)
         for side, expiry, strike, gamma, oi, multiplier, *sigma in raw["contracts"]],
        change_pct=raw["change_pct"])
    for expiry, count in raw["expected"]:
        snapshot.expected[day(expiry) if expiry else None] = count
    snapshot.activity = {(day(expiry), side): (oi, volume) for expiry, side, oi, volume in raw["activity"]}
    return snapshot, raw["coverage"]


class SnapshotStore:
    def __init__(self, data_dir, keep_days):
        self.root = Path(data_dir) / FOLDER
        self.keep_days = keep_days
        self.pruned = None
        self.hours = {}

    def open_at(self, moment):
        """Regular session only (9:30 to 4:00 New York, earlier on half days); other refreshes are not kept."""
        day = moment.astimezone(g.NY).date()
        if day not in self.hours:
            self.hours[day] = g.market_session(day)
        hours = self.hours[day]
        return bool(hours) and hours[0] <= moment <= hours[1]

    def save(self, snapshot, coverage):
        if not self.open_at(snapshot.captured):
            return False
        session = snapshot.captured.astimezone(g.NY).date()
        folder = self.root / session.isoformat()
        folder.mkdir(parents=True, exist_ok=True)
        with gzip.open(folder / f"{snapshot.symbol}.jsonl.gz", "at", encoding="utf-8") as file:
            file.write(json.dumps(encode(snapshot, coverage), separators=(",", ":")) + "\n")
        if self.pruned != session:
            self.prune(session)
            self.pruned = session
        return True

    def prune(self, today):
        oldest = today - timedelta(days=self.keep_days)
        for folder in self.root.iterdir():
            try:
                stale = date.fromisoformat(folder.name) < oldest
            except ValueError:
                continue
            if stale and folder.is_dir():
                shutil.rmtree(folder, ignore_errors=True)


def read_day(folder):
    """Every saved snapshot of one session folder, oldest first, across all symbols."""
    rows = []
    for path in sorted(Path(folder).glob("*.jsonl.gz")):
        with gzip.open(path, "rt", encoding="utf-8") as file:
            for line in file:
                try:
                    rows.append(decode(line))
                except (ValueError, KeyError, TypeError):
                    continue  # a line cut short when the app closed mid-write
    return sorted(rows, key=lambda item: item[0].captured)
