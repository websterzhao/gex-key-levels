from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock

from gex.model import ChainSnapshot, OptionContract
from gex.presentation import board_data
from gex.replay import later, replay_day
from gex.snapshots import SnapshotStore, read_day
from gex.worker import QuoteWorker, Refresh
from test_monitor import options

ANALYSIS = {"view_pct": 10, "near_pct": 8}


def chain(spot=700.0, at=datetime(2026, 12, 11, 15, 31, tzinfo=UTC)):
    day = date(2026, 12, 11)
    snapshot = ChainSnapshot("MU", "public", spot, at, at, "quote.live", (day, date(2026, 12, 18)), (day,),
                             [OptionContract(day, 700, "C", .021, 1200, 100, .45), OptionContract(day, 690, "P", .018, 800)])
    snapshot.expected[day] = 2
    snapshot.add_activity(day, "C", 1200, 50)
    snapshot.add_activity(day, "P", 800, 70)
    return snapshot


class SnapshotTests(TestCase):
    def test_round_trip_gives_the_same_card(self):
        with TemporaryDirectory() as folder:
            store = SnapshotStore(folder, 14)
            store.save(chain(), "near")
            store.save(chain(702.5, datetime(2026, 12, 11, 15, 32, tzinfo=UTC)), "all")
            rows = read_day(Path(folder) / "snapshots" / "2026-12-11")
        self.assertEqual([coverage for _, coverage in rows], ["near", "all"])
        again, _ = rows[0]
        self.assertEqual(board_data(again, ANALYSIS), board_data(chain(), ANALYSIS))
        self.assertEqual(rows[1][0].spot, 702.5)
        self.assertEqual([row.sigma for row in again.contracts], [.45, None])

    def test_lines_saved_before_iv_was_kept_still_load(self):
        from gex.snapshots import decode, encode
        import json
        raw = encode(chain(), "near")
        raw["contracts"] = [row[:6] for row in raw["contracts"]]
        snapshot, _ = decode(json.dumps(raw))
        self.assertEqual([row.sigma for row in snapshot.contracts], [None, None])

    def test_only_market_hours_are_kept(self):
        with TemporaryDirectory() as folder:
            store = SnapshotStore(folder, 14)
            self.assertFalse(store.save(chain(at=datetime(2026, 12, 11, 23, 0, tzinfo=UTC)), "near"))
            self.assertFalse(store.save(chain(at=datetime(2026, 12, 12, 15, 0, tzinfo=UTC)), "near"))  # Saturday
            self.assertFalse(store.save(chain(at=datetime(2026, 12, 11, 14, 29, tzinfo=UTC)), "near"))  # 9:29
            self.assertTrue(store.save(chain(at=datetime(2026, 12, 11, 14, 30, tzinfo=UTC)), "near"))  # 9:30
            self.assertTrue(store.save(chain(at=datetime(2026, 12, 11, 21, 0, tzinfo=UTC)), "near"))  # 4:00
            self.assertFalse(store.save(chain(at=datetime(2026, 12, 11, 21, 1, tzinfo=UTC)), "near"))

    def test_old_days_are_pruned(self):
        with TemporaryDirectory() as folder:
            old = Path(folder) / "snapshots" / "2026-11-20"
            old.mkdir(parents=True)
            (Path(folder) / "snapshots" / "notes").mkdir()
            SnapshotStore(folder, 14).save(chain(), "near")
            self.assertEqual(sorted(p.name for p in (Path(folder) / "snapshots").iterdir()), ["2026-12-11", "notes"])

    def test_worker_saves_only_when_enabled_and_never_for_demo(self):
        with TemporaryDirectory() as folder:
            worker = QuoteWorker.__new__(QuoteWorker)
            worker.store = None
            settings = {"snapshots": {"enabled": True, "keep_days": 14}, "_runtime_data_dir": Path(folder)}
            worker.keep(Refresh(1, "public", settings, ("MU",), "MU"), chain(), "near")
            demo = chain(); demo.provider = "demo"
            worker.keep(Refresh(1, "demo", settings, ("MU",), "MU"), demo, "near")
            off = settings | {"snapshots": {"enabled": False, "keep_days": 14}}
            worker.keep(Refresh(1, "public", off, ("MU",), "MU"), chain(), "near")
            self.assertEqual(len(read_day(Path(folder) / "snapshots" / "2026-12-11")), 1)

    def test_a_failed_save_does_not_raise(self):
        worker = QuoteWorker.__new__(QuoteWorker)
        worker.store = MagicMock(root=Path("x") / "snapshots", keep_days=14)
        worker.store.save.side_effect = OSError("disk full")
        settings = {"snapshots": {"enabled": True, "keep_days": 14}, "_runtime_data_dir": Path("x")}
        with self.assertLogs("gex.worker", "ERROR"):
            worker.keep(Refresh(1, "public", settings, ("MU",), "MU"), chain(), "near")


class ReplayTests(TestCase):
    def test_later_price(self):
        start = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
        prices = [(start + timedelta(minutes=m), 100 + m) for m in range(0, 50, 10)]
        self.assertEqual(later(prices, start, 25), 130)
        self.assertEqual(later(prices, start, 90), 140)

    def test_replay_runs_saved_day(self):
        alerts = options(min_score=0)
        with TemporaryDirectory() as folder:
            store = SnapshotStore(folder, 14)
            start = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)
            for minute, spot in enumerate((725, 720.5, 720.2, 721, 722.6, 723)):
                store.save(dip_chain(spot, start + timedelta(minutes=minute)), "all" if minute == 0 else "near")
            results = replay_day(Path(folder) / "snapshots" / "2026-12-11", ANALYSIS | {"view_pct": 10}, alerts)
        self.assertEqual([(a.rule, a.level, outcome) for a, outcome, _, _ in results], [("dip_buy", 720, "sent")])
        self.assertTrue(results[0][3])


def dip_chain(spot, at):
    day = date(2026, 12, 11)
    rows = [OptionContract(day, 720, "C", .05, 20000), OptionContract(day, 730, "C", .01, 2000),
            OptionContract(day, 700, "P", .01, 2000), OptionContract(day, 710, "C", .01, 1000)]
    snapshot = ChainSnapshot("MU", "public", spot, at, at, "quote.live", (day,), (day,), rows)
    snapshot.add_activity(day, "C", 23000, 0)
    snapshot.add_activity(day, "P", 2000, 0)
    return snapshot
