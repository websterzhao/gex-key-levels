from datetime import UTC, date, datetime
from unittest import TestCase

from gex.model import (ChainSnapshot, OptionContract, black_scholes_gamma, expiry_close, panel_flip,
                       YEAR_SECONDS, zero_gamma)

DAY = date(2026, 12, 18)
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)


def chain(spot=100.0, rows=None):
    rows = rows or [(90, "P", 5000), (95, "P", 3000), (100, "C", 1000), (105, "C", 3000), (110, "C", 5000)]
    contracts = [OptionContract(DAY, k, side, .01, oi, 100, .3) for k, side, oi in rows]
    return ChainSnapshot("MU", "public", spot, NOW, NOW, "quote.live", (DAY,), (DAY,), contracts)


def total(snapshot, price):
    years = (expiry_close(DAY) - NOW).total_seconds() / YEAR_SECONDS
    return sum((1 if row.side == "C" else -1) * black_scholes_gamma(price, row.strike, row.sigma, years, 0, 0)
               * row.open_interest * 100 for row in snapshot.contracts)


class ZeroGammaTests(TestCase):
    def test_matches_brute_force_root(self):
        snapshot = chain()
        low, high = 90.0, 110.0  # put wall below, call wall above: total gamma rises through zero between
        self.assertLess(total(snapshot, low), 0)
        self.assertGreater(total(snapshot, high), 0)
        for _ in range(60):
            middle = (low + high) / 2
            low, high = (middle, high) if total(snapshot, middle) < 0 else (low, middle)
        self.assertAlmostEqual(zero_gamma(snapshot), low, delta=.1)

    def test_none_without_iv_or_without_a_crossing(self):
        no_iv = chain()
        no_iv.contracts = [OptionContract(DAY, row.strike, row.side, .01, row.open_interest) for row in no_iv.contracts]
        self.assertIsNone(zero_gamma(no_iv))
        self.assertIsNone(zero_gamma(chain(rows=[(95, "C", 100), (105, "C", 100)])))

    def test_only_the_requested_expiry(self):
        snapshot = chain()
        self.assertIsNone(zero_gamma(snapshot, date(2026, 12, 24)))

    def test_panel_flip_prefers_the_modeled_level(self):
        levels = [(95, -2.0), (100, -1.0), (105, 3.0)]
        modeled = panel_flip({"levels": levels, "flip": 101.2}, 100)
        self.assertEqual((modeled.low, modeled.high, modeled.estimate), (100, 105, 101.2))
        fallback = panel_flip({"levels": levels, "flip": None}, 100)
        self.assertAlmostEqual(fallback.estimate, 101.25)


class ChartRangeTests(TestCase):
    def test_axis_stretches_to_show_a_distant_flip(self):
        from gex.presentation import axis_bounds
        card = {"spot": 352.0, "view": .06, "near": .08, "all": None,
                "front": {"levels": [(340, -1.0), (360, 2.0)], "flip": 322.16}}
        low, high = axis_bounds(card)
        self.assertLess(low, 322.16)
        self.assertAlmostEqual(high, 352 * 1.06)
        card["front"]["flip"] = 250.0  # beyond the zero-gamma search range: leave the axis alone
        self.assertAlmostEqual(axis_bounds(card)[0], 352 * .94)
