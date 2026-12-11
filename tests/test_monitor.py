from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import TestCase

from gex.monitor import Monitor, combine_bias, read_picture
from gex.worker import QuoteWorker

LEVELS = [(680, -50), (690, -100), (695, -40), (700, -10), (705, 20), (710, 80), (720, 120), (730, 30)]
START = datetime(2026, 12, 11, 15, tzinfo=UTC)


UPBEAT = [(680, -5), (690, -8), (700, 40), (710, 90), (720, 150), (730, 60)]


def card(spot, session="2026-12-11", levels=LEVELS, whole=None, put_call=None):
    return {"symbol": "SPY", "spot": spot, "front": {"levels": levels, "put_call": {"oi": put_call}}, "near": .08,
            "all": {"levels": whole} if whole else None, "session": session, "provider": "public"}


def options(**changes):
    return {"enabled": True, "popup": True, "sound": True, "buffer_pct": .15, "min_wall_share": .12,
            "bias_threshold": .25, "put_call_up": .7, "put_call_down": 1.3, "min_flip_share": .02, "counter_bias": False, "total_refresh_minutes": 10,
            "cooldown_minutes": 30, "popup_seconds": 20} | changes


class MonitorTests(TestCase):
    def run_prices(self, monitor, prices, step=timedelta(minutes=1), whole=None):
        return [[(a.direction, a.rule, a.level) for a in monitor.check(card(p, whole=whole), START + step * i)]
                for i, p in enumerate(prices)]

    def test_read_picture(self):
        picture = read_picture(card(705), options())
        self.assertEqual(picture.bias, "neutral")
        self.assertAlmostEqual(picture.flip, 701.6667, places=3)
        self.assertEqual((picture.put, picture.call), (690, 720))
        self.assertEqual((read_picture(card(705), options(min_wall_share=.5)).put,
                          read_picture(card(705), options(min_flip_share=.1)).flip), (None, None))
        self.assertEqual(read_picture(card(705, whole=UPBEAT), options()).bias, "up")
        self.assertEqual(read_picture(card(705, whole=[(k, -v) for k, v in UPBEAT]), options()).bias, "down")

    def test_bias_mutes_counter_trend_triggers(self):
        prices = [705, 699, 705, 699, 688, 722]
        muted = self.run_prices(Monitor(options(cooldown_minutes=0)), prices, whole=UPBEAT)
        self.assertEqual([[rule for _, rule, _ in r] for r in muted], [[], [], ["flip_up"], [], [], ["call_break"]])
        loud = self.run_prices(Monitor(options(cooldown_minutes=0, counter_bias=True)), prices, whole=UPBEAT)
        self.assertEqual(loud[1][0][1], "flip_down")

    def test_contract_ratio_joins_the_bias(self):
        self.assertEqual([combine_bias(*pair) for pair in (("up", "up"), ("down", "neutral"), ("neutral", "up"),
                                                           ("up", "down"), ("neutral", "neutral"))],
                         ["up", "down", "up", "mixed", "neutral"])
        down_gamma = [(k, -v) for k, v in UPBEAT]
        self.assertEqual(read_picture(card(705, whole=down_gamma, put_call=.5), options()).bias, "mixed")
        self.assertEqual(read_picture(card(705, put_call=.5), options()).bias, "up")
        self.assertEqual(read_picture(card(705, put_call=1.6), options()).bias, "down")
        monitor = Monitor(options(cooldown_minutes=0))
        quiet = [monitor.check(card(p, whole=down_gamma, put_call=.5), START + timedelta(minutes=i))
                 for i, p in enumerate((705, 699, 705, 688))]
        self.assertEqual(quiet, [[], [], [], []])

    def test_cooldown_is_per_rule(self):
        results = self.run_prices(Monitor(options()), [705, 699, 705, 722])
        self.assertEqual([[rule for _, rule, _ in r] for r in results], [[], ["flip_down"], ["flip_up"], ["call_break"]])

    def test_worker_reloads_oldest_totals_first(self):
        now = datetime.now(UTC)
        fresh = {"all": {"captured": now.isoformat()}}
        old = {"all": {"captured": (now - timedelta(minutes=20)).isoformat()}}
        cards = {("public", "A"): fresh, ("public", "B"): old, ("public", "C"): {"all": None}}
        request = SimpleNamespace(provider="public", settings={"alerts": options()})
        self.assertEqual(QuoteWorker.stale_totals(request, ("A", "B", "C", "D"), cards), {"C", "D"})
        self.assertEqual(QuoteWorker.stale_totals(request, ("A", "B"), cards), {"B"})

    def test_alerts_only_on_crossings_and_never_on_first_look(self):
        results = self.run_prices(Monitor(options(cooldown_minutes=0)), [699, 705, 699, 699, 688, 705, 722, 725])
        self.assertEqual(results[0], [])  # first look only records where price is
        self.assertEqual(results[1], [("up", "flip_up", results[1][0][2])])
        self.assertEqual(results[2][0][:2], ("down", "flip_down"))
        self.assertEqual(results[3], [])  # still below: no repeat
        self.assertEqual(results[4], [("down", "put_break", 690)])
        self.assertEqual(results[6], [("up", "call_break", 720)])
        self.assertEqual(results[7], [])

    def test_buffer_ignores_wiggles_around_a_level(self):
        results = self.run_prices(Monitor(options(cooldown_minutes=0)), [705, 701.5, 702, 701.4, 705])
        self.assertEqual(results, [[], [], [], [], []])

    def test_cooldown_and_session_reset(self):
        monitor = Monitor(options())
        results = self.run_prices(monitor, [705, 699, 705, 699])
        self.assertEqual([r[0][:2] if r else None for r in results],
                         [None, ("down", "flip_down"), ("up", "flip_up"), None])  # second drop is in cooldown
        self.assertEqual(monitor.check(card(690, session="2026-12-12"), START + timedelta(hours=2)), [])

    def test_disabled_or_empty(self):
        monitor = Monitor(options(enabled=False))
        self.assertEqual(self.run_prices(monitor, [705, 699]), [[], []])
        monitor = Monitor(options())
        self.assertEqual(monitor.check(card(705, levels=[]), START), [])
