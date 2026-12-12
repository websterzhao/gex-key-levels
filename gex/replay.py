"""Replay saved trading days through the alert monitor.

    python -m gex.replay                 every saved day
    python -m gex.replay 2026-12-14      one day
    python -m gex.replay --set min_score=70 --set max_alerts_per_day=0

Cards are rebuilt from the saved chains exactly as the app builds them, and the monitor sees
them in the order they were captured. Each candidate setup, sent or not, is listed with the
price move 30 and 60 minutes later.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import timedelta
import argparse
import json
import sys

from .config import Settings
from .model import NY
from .monitor import Monitor
from .presentation import board_data
from .snapshots import FOLDER, read_day


def later(prices, at, minutes):
    """The first saved price at least ``minutes`` after ``at``, or the day's last one."""
    times = [moment for moment, _ in prices]
    index = bisect_left(times, at + timedelta(minutes=minutes))
    return prices[min(index, len(prices) - 1)][1]


def replay_day(folder, analysis, alerts):
    rows = read_day(folder)
    prices = {}
    for snapshot, _ in rows:
        prices.setdefault(snapshot.symbol, []).append((snapshot.captured, snapshot.spot))
    monitor, cards, results = Monitor(alerts), {}, []
    for snapshot, coverage in rows:
        card = board_data(snapshot, analysis, coverage == "all", cards.get(snapshot.symbol))
        cards[snapshot.symbol] = card
        monitor.check(card, snapshot.captured)
        journal, monitor.journal = monitor.journal, []
        for alert, outcome in journal:
            moves = [later(prices[alert.symbol], alert.at, minutes) / alert.spot - 1 for minutes in (30, 60)]
            sign = 1 if alert.direction == "up" else -1
            results.append((alert, outcome, moves, sign * moves[1] > 0))
    return results


def value(text):
    try:
        return json.loads(text)
    except ValueError:
        return text


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m gex.replay", description=__doc__.splitlines()[0])
    parser.add_argument("days", nargs="*", help="session dates (YYYY-MM-DD); all saved days when left out")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                        help="override an alerts setting for this replay")
    args = parser.parse_args(argv)
    settings = Settings()
    alerts = dict(settings.values["alerts"])
    for item in args.set:
        key, _, text = item.partition("=")
        if key not in alerts:
            parser.error(f"unknown alerts setting: {key}")
        alerts[key] = value(text)
    root = settings.data_dir / FOLDER
    days = args.days or sorted(path.name for path in root.glob("????-??-??") if path.is_dir())
    if not days:
        print(f"No saved snapshots in {root}")
        return 1
    sent = right = 0
    for day in days:
        results = replay_day(root / day, settings.values["analysis"], alerts)
        print(f"== {day}: {len(results)} candidates")
        for alert, outcome, moves, won in results:
            mark = "SENT" if outcome == "sent" else outcome
            print(f"{alert.at.astimezone(NY):%H:%M} {alert.symbol:6} {alert.direction:4} {alert.rule:9} "
                  f"level {alert.level:9.2f} price {alert.spot:9.2f} score {alert.score:5.1f} bias {alert.bias:7} "
                  f"+30m {moves[0]:+.2%} +60m {moves[1]:+.2%} {'right' if won else 'wrong'} [{mark}]")
            if outcome == "sent":
                sent += 1
                right += won
    print(f"== sent {sent}, right after 60 minutes {right}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
