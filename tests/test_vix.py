from datetime import UTC, datetime
from unittest import TestCase

from gex.vix import TERMS, VixFeed, fetch, shape

NOW = {"^VIX9D": (23.29, 28.34), "^VIX": (23.25, 26.23), "^VIX3M": (24.22, 25.83),
       "^VIX6M": (24.89, 25.84), "^VIX1Y": (24.82, 25.27)}


def fake(symbol, interval, span):
    price, previous = NOW[symbol]
    return {"meta": {"regularMarketPrice": price, "chartPreviousClose": previous, "regularMarketTime": 1797023701}}


class VixTests(TestCase):
    def test_curve_and_ratio(self):
        curve = fetch(fake)
        self.assertEqual(curve.labels, tuple(label for label, _ in TERMS))
        self.assertEqual(curve.now[1], 23.25)
        self.assertAlmostEqual(curve.ratio, 23.29 / 24.22)
        self.assertAlmostEqual(curve.previous_ratio, 28.34 / 25.83)
        self.assertEqual(curve.shape, "vix.flat")
        self.assertEqual(curve.status, "vix.calm")
        self.assertEqual(curve.at, datetime.fromtimestamp(1797023701, UTC))

    def test_shapes(self):
        self.assertEqual(shape(.82), "vix.up")
        self.assertEqual(shape(.95), "vix.flat")
        self.assertEqual(shape(1.08), "vix.down")

    def test_missing_previous_close_is_tolerated(self):
        def partial(symbol, interval, span):
            data = fake(symbol, interval, span)
            del data["meta"]["chartPreviousClose"]
            return data
        curve = fetch(partial)
        self.assertEqual(curve.previous, (None,) * 5)
        self.assertIsNone(curve.previous_ratio)

    def test_feed_keeps_the_last_curve_when_a_fetch_fails(self):
        calls = []
        def flaky(symbol, interval, span):
            calls.append(symbol)
            if len(calls) > len(TERMS):
                raise OSError("offline")
            return fake(symbol, interval, span)
        feed = VixFeed({"refresh_seconds": 0}, flaky)
        feed.stop.wait = lambda seconds: feed.stop.set() if len(calls) > len(TERMS) else None
        feed.run()
        first, second = feed.messages.get_nowait(), feed.messages.get_nowait()
        self.assertEqual(first[1], "vix.live")
        self.assertEqual(second, (first[0], "vix.stale"))


    def test_status_turns_to_stress_when_inverted(self):
        from gex.vix import Curve
        calm = Curve(("9D", "1M", "3M"), (20.0, 21.0, 20.2), (None,) * 3, None)
        stress = Curve(("9D", "1M", "3M"), (20.2, 21.0, 20.2), (None,) * 3, None)
        self.assertEqual((calm.status, stress.status), ("vix.calm", "vix.stress"))
