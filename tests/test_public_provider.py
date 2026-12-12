from datetime import UTC, datetime
from unittest import TestCase
from unittest.mock import patch

from gex.config import Settings
from gex.model import black_scholes_gamma, expiry_close, YEAR_SECONDS
from gex.providers import ProviderError, ProviderUnavailable, PublicProvider, make_provider
from gex.providers.public import stale


class Response:
    def __init__(self, status, payload=None):
        self.status_code = status
        self.ok = 200 <= status < 300
        self._payload = payload or {}

    def json(self):
        return self._payload


def option(symbol, strike, oi, iv=0.2, gamma=0.05, volume=10):
    return {"instrument": {"symbol": symbol, "type": "OPTION"}, "outcome": "SUCCESS", "openInterest": oi,
            "volume": volume, "optionDetails": {"strikePrice": str(strike),
                                                "greeks": {"gamma": str(gamma), "impliedVolatility": str(iv)}}}


class FakeSession:
    def __init__(self, chain=None, token_status=200, quote=None):
        self.quote = quote or {"last": "600.5", "lastTimestamp": "2026-12-11T15:00:00Z"}
        self.calls = []
        self.chain = chain
        self.token_status = token_status
        self.closed = False

    def close(self):
        self.closed = True

    def request(self, method, url, json=None, headers=None, timeout=None):
        path = url.removeprefix("https://api.public.com")
        self.calls.append((method, path, json, headers))
        if path.endswith("/access-tokens"):
            return Response(self.token_status, {"accessToken": "token-1"})
        if path == "/userapigateway/trading/account":
            return Response(200, {"accounts": [{"accountId": "IRA1", "accountType": "IRA"},
                                               {"accountId": "B1", "accountType": "BROKERAGE"}]})
        if path.endswith("/option-expirations"):
            return Response(200, {"baseSymbol": "SPY", "expirations": ["2026-12-14", "2026-12-15"]})
        if path.endswith("/quotes"):
            return Response(200, {"quotes": [{"instrument": {"symbol": "SPY", "type": "EQUITY"},
                                              "outcome": "SUCCESS"} | self.quote]})
        if path.endswith("/option-chain"):
            return Response(200, self.chain(json["expirationDate"]))
        return Response(404)


def chain(expiry):
    stamp = expiry.replace("-", "")[2:]
    return {"baseSymbol": "SPY",
            "calls": [option(f"SPY{stamp}C00600000", 600, 1000), option(f"SPY1{stamp}C00600000", 600, 50)],
            "puts": [option(f"SPY{stamp}P00590000", 590, 800, iv=20)]}


class PublicProviderTests(TestCase):
    def setUp(self):
        self.settings = Settings().values
        self.options = self.settings["public"] | {"secret_key": "s", "request_interval_seconds": 0}
        self.now = datetime(2026, 12, 11, 15, 0, tzinfo=UTC)

    def provider(self, session, fallback=None):
        with patch.dict("os.environ", {}, clear=True):
            return PublicProvider(self.options, self.settings["analysis"], session=session,
                                  fallback_quote=fallback or self.no_fallback)

    def no_fallback(self, ticker, now):
        raise AssertionError("a fresh Public quote needs no fallback")

    def test_missing_key_is_reported_without_network(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ProviderUnavailable) as raised:
                PublicProvider(self.settings["public"], self.settings["analysis"], session=FakeSession())
        self.assertEqual(str(raised.exception), "error.public_key")

    def test_env_key_and_factory(self):
        with patch.dict("os.environ", {"PUBLIC_API_SECRET_KEY": "env"}, clear=True):
            provider = make_provider("public", self.settings)
        self.assertEqual(provider.secret, "env")
        provider.close()

    def test_snapshot_uses_local_black_scholes_like_yahoo(self):
        session = FakeSession(chain)
        snapshot = self.provider(session).snapshot("SPY", self.now, "near")
        self.assertEqual(snapshot.provider, "public")
        self.assertEqual(snapshot.spot, 600.5)
        self.assertEqual(snapshot.quote_label, "quote.public")
        self.assertEqual([c.side for c in snapshot.contracts], ["C", "P"])  # SPY1 adjusted contract skipped
        expiry = snapshot.loaded[0]
        years = (expiry_close(expiry) - self.now).total_seconds() / YEAR_SECONDS
        expected = black_scholes_gamma(600.5, 600, 0.2, years, .04, 0)
        self.assertAlmostEqual(snapshot.contracts[0].gamma, expected)
        # IV reported as a percent is normalized to a decimal.
        self.assertAlmostEqual(snapshot.contracts[1].gamma, black_scholes_gamma(600.5, 590, 0.2, years, .04, 0))
        self.assertEqual(snapshot.contracts[0].open_interest, 1000)
        first = session.calls[0]
        self.assertEqual(first[2], {"secret": "s", "validityInMinutes": 60})
        self.assertIn("/marketdata/B1/", session.calls[-1][1])
        self.assertEqual(session.calls[-1][3]["Authorization"], "Bearer token-1")

    def test_public_gamma_option_and_expirations_cached(self):
        self.options["use_public_gamma"] = True
        session = FakeSession(chain)
        provider = self.provider(session)
        snapshot = provider.snapshot("SPY", self.now, "all")
        self.assertEqual(len(snapshot.loaded), 2)
        self.assertEqual({c.gamma for c in snapshot.contracts}, {0.05})
        provider.snapshot("SPY", self.now, "near")
        paths = [call[1] for call in session.calls]
        self.assertEqual(sum(p.endswith("/option-expirations") for p in paths), 1)
        self.assertEqual(sum(p.endswith("/access-tokens") for p in paths), 1)

    def test_rate_limit_cools_down_until_manual_refresh(self):
        session = FakeSession(chain, token_status=429)
        provider = self.provider(session)
        with self.assertRaises(ProviderUnavailable):
            provider.snapshot("SPY", self.now)
        with self.assertRaises(ProviderUnavailable):
            provider.snapshot("SPY", self.now)
        self.assertEqual(len(session.calls), 1)
        provider.clear_rate_limit()
        session.token_status = 200
        provider.snapshot("SPY", self.now)

    def test_bad_key_and_empty_chain(self):
        with self.assertRaises(ProviderUnavailable):
            self.provider(FakeSession(chain, token_status=401)).snapshot("SPY", self.now)
        with self.assertRaises(ProviderError):
            self.provider(FakeSession(lambda _: {"calls": [], "puts": []})).snapshot("SPY", self.now)

    def test_public_refreshes_every_minute_by_default(self):
        settings = Settings()
        self.assertEqual(settings.refresh_seconds("public"), 60)
        self.assertEqual(settings.refresh_seconds("yahoo"), settings.values["refresh_seconds"])


FROZEN = {"last": "698.80", "lastTimestamp": "2026-12-11T08:58:29Z", "bid": "697.00", "ask": "705.23",
          "bidTimestamp": "2026-12-11T09:00:00Z"}
EVENING = datetime(2026, 12, 12, 1, 14, tzinfo=UTC)  # Friday 8:14 PM New York


class StaleQuoteTests(TestCase):
    def setUp(self):
        self.settings = Settings().values
        self.options = self.settings["public"] | {"secret_key": "s", "request_interval_seconds": 0}

    def provider(self, quote, fallback):
        with patch.dict("os.environ", {}, clear=True):
            return PublicProvider(self.options, self.settings["analysis"], session=FakeSession(quote=quote),
                                  fallback_quote=fallback)

    def test_frozen_quote_is_replaced_by_a_fresher_price(self):
        calls = []
        def yahoo(ticker, now):
            calls.append(ticker)
            return 708.11, datetime(2026, 12, 12, 0, 59, tzinfo=UTC)
        provider = self.provider(FROZEN, yahoo)
        price, at, label, _ = provider._quote("SPY", EVENING)
        self.assertEqual((price, label), (708.11, "quote.public_stale_yahoo"))
        provider._quote("SPY", EVENING)
        self.assertEqual(calls, ["SPY"])  # the backup price is reused for a minute

    def test_frozen_quote_is_kept_but_labeled_when_no_backup(self):
        price, _, label, _ = self.provider(FROZEN, lambda ticker, now: None)._quote("SPY", EVENING)
        self.assertEqual((price, label), ((697.00 + 705.23) / 2, "quote.public_stale"))
        def broken(ticker, now):
            raise OSError("offline")
        self.assertEqual(self.provider(FROZEN, broken)._quote("SPY", EVENING)[2], "quote.public_stale")

    def test_stale_rules(self):
        at = lambda *args: datetime(*args, tzinfo=UTC)
        self.assertFalse(stale(at(2026, 12, 11, 15, 50), at(2026, 12, 11, 16, 0)))   # 10 minutes, in session
        self.assertTrue(stale(at(2026, 12, 11, 15, 30), at(2026, 12, 11, 16, 0)))    # 30 minutes, in session
        self.assertFalse(stale(at(2026, 12, 12, 0, 50), at(2026, 12, 12, 3, 0)))     # after-hours print, at night
        self.assertTrue(stale(at(2026, 12, 11, 9, 0), at(2026, 12, 12, 1, 14)))      # 4 AM print at 8 PM
        self.assertFalse(stale(at(2026, 12, 12, 0, 59), at(2026, 12, 13, 18, 0)))    # Friday evening, on Sunday
        self.assertTrue(stale(None, at(2026, 12, 11, 16, 0)))

    def test_summary_names_the_fallback_price_without_switching_source(self):
        from gex.i18n import Translator
        from gex.presentation import quote_noun
        provider = self.provider(FROZEN, lambda ticker, now: (708.11, datetime(2026, 12, 12, 0, 59, tzinfo=UTC)))
        label = provider._quote("SPY", EVENING)[2]
        card = {"kind": label, "source": "provider.public"}
        t = Translator("en")
        self.assertEqual(quote_noun(card, t), "Latest price")
        self.assertIn("Yahoo", t(label))
