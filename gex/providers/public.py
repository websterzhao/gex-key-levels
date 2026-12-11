"""Option chains from the Public.com Trading API (https://public.com/api/docs).

Needs a personal API secret key from public.com > Settings > API. The key is read from the
PUBLIC_API_SECRET_KEY environment variable, or from ``public.secret_key`` in the user's
``~/.gex_key_levels/config.json``. It is never written to the repository.

Quotes, bids, asks and IV are real-time. Open interest is the OCC figure published once per
trading day, so it changes overnight regardless of the data source.
"""
from __future__ import annotations

from datetime import UTC, datetime, time as hour
from threading import Lock
from time import monotonic, sleep
import os
import re

from .base import OptionChainProvider, ProviderError, ProviderUnavailable
from ..i18n import message
from ..index_futures import IndexMarks, SYMBOLS
from ..model import (
    NY, YEAR_SECONDS, ChainSnapshot, black_scholes_gamma, contract, expiry_close,
    market_session, number, parse_date, quote_time,
)

BASE_URL = "https://api.public.com"
SECRET_ENV = "PUBLIC_API_SECRET_KEY"
ACCOUNT_ENV = "PUBLIC_API_ACCOUNT_ID"
OSI = re.compile(r"^(?P<root>[A-Z0-9.]+?)\s*(?P<date>\d{6})(?P<side>[CP])(?P<strike>\d{8})$")


class PublicProvider(OptionChainProvider):
    """Real-time option chains via Public.com's official REST API."""

    def __init__(self, options, analysis, session=None, cache_dir=None):
        self.options = options
        self.analysis = analysis
        self.secret = (os.environ.get(SECRET_ENV) or options.get("secret_key") or "").strip()
        if not self.secret:
            raise ProviderUnavailable("error.public_key")
        self.account_id = (os.environ.get(ACCOUNT_ENV) or options.get("account_id") or "").strip() or None
        if session is None:
            from requests import Session
            session = Session()
            session.headers["User-Agent"] = "gex-key-levels"
        self.session = session
        self.token = None
        self.token_expires = 0.0
        self.expirations = {}
        self.last_request = None
        self.rate_limited_until = 0.0
        self._lock = Lock()
        self.marks = IndexMarks(market_session, cache_dir) if cache_dir else None

    # -- transport -----------------------------------------------------------------------------

    def close(self):
        self.session.close()

    def clear_rate_limit(self):
        with self._lock:
            self.rate_limited_until = 0.0

    def _pace(self):
        if self.last_request is not None:
            remaining = self.options["request_interval_seconds"] - (monotonic() - self.last_request)
            if remaining > 0:
                sleep(remaining)
        self.last_request = monotonic()

    def _send(self, method, path, body=None, auth=True):
        self._pace()
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            response = self.session.request(method, BASE_URL + path, json=body, headers=headers,
                                            timeout=self.options["timeout_seconds"])
        except Exception as error:
            raise ProviderError("error.public_unavailable") from error
        if response.status_code == 429:
            self.rate_limited_until = monotonic() + 60
            raise ProviderUnavailable("error.public_rate")
        return response

    def _authorize(self):
        if self.token and monotonic() < self.token_expires:
            return
        validity = self.options["token_validity_minutes"]
        response = self._send("POST", "/userapiauthservice/personal/access-tokens",
                              {"secret": self.secret, "validityInMinutes": validity}, auth=False)
        token = response.json().get("accessToken") if response.ok else None
        if not token:
            self.token = None
            raise ProviderUnavailable("error.public_auth")
        self.token = token
        # Renew a minute early so a long refresh never runs on an expiring token.
        self.token_expires = monotonic() + max(60, validity * 60 - 60)

    def _call(self, method, path, body=None):
        with self._lock:
            if monotonic() < self.rate_limited_until:
                raise ProviderUnavailable("error.public_rate")
            self._authorize()
            response = self._send(method, path, body)
            if response.status_code in (401, 403):
                self.token = None
                self._authorize()
                response = self._send(method, path, body)
            if response.status_code in (401, 403):
                raise ProviderUnavailable("error.public_auth")
            if response.status_code in (400, 404):
                raise ProviderError("error.public_chain")
            if not response.ok:
                raise ProviderError("error.public_unavailable")
            try:
                return response.json()
            except ValueError as error:
                raise ProviderError("error.public_unavailable") from error

    def _account(self):
        if self.account_id:
            return self.account_id
        accounts = self._call("GET", "/userapigateway/trading/account").get("accounts") or []
        preferred = [a for a in accounts if a.get("accountType") == "BROKERAGE"] or accounts
        if not preferred or not preferred[0].get("accountId"):
            raise ProviderUnavailable("error.public_account")
        self.account_id = preferred[0]["accountId"]
        return self.account_id

    # -- data ----------------------------------------------------------------------------------

    @staticmethod
    def _instrument(ticker):
        return {"symbol": ticker, "type": "INDEX" if ticker in SYMBOLS else "EQUITY"}

    def _listed(self, ticker, now):
        key = (ticker, now.astimezone(NY).date())
        if key not in self.expirations:
            self.expirations = {k: v for k, v in self.expirations.items() if k[1] == key[1]}
            payload = self._call("POST", f"/userapigateway/marketdata/{self._account()}/option-expirations",
                                 {"instrument": self._instrument(ticker)})
            listed = tuple(sorted({d for raw in payload.get("expirations") or () if (d := parse_date(raw))}))
            if not listed:
                raise ProviderError("error.public_chain")
            self.expirations[key] = listed
        return self.expirations[key]

    def _quote(self, ticker, now):
        if self.marks is not None and ticker in SYMBOLS:
            try:
                mark = self.marks.lookup(ticker, now)
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                mark = None
            if mark:
                return mark.price, mark.at, f"quote.{mark.source}_{ticker.lower()}", (mark.price / mark.cash - 1) * 100
        payload = self._call("POST", f"/userapigateway/marketdata/{self._account()}/quotes",
                             {"instruments": [self._instrument(ticker)]})
        for row in payload.get("quotes") or ():
            if (row.get("instrument") or {}).get("symbol") != ticker or row.get("outcome") not in (None, "SUCCESS"):
                continue
            price, stamp = number(row.get("last")), quote_time(row.get("lastTimestamp"))
            bid, ask = number(row.get("bid")), number(row.get("ask"))
            recent = now.astimezone(NY)
            extended = not (hour(9, 30) <= recent.time() < hour(16))
            if (not price or price <= 0 or extended) and bid and ask and 0 < bid <= ask:
                # Outside regular hours the midpoint tracks the extended session better than a stale last.
                price, stamp = (bid + ask) / 2, quote_time(row.get("bidTimestamp")) or stamp
            if price and price > 0:
                return price, stamp, "quote.public", None
        raise ProviderError("error.public_price")

    def _chain(self, ticker, expiry):
        return self._call("POST", f"/userapigateway/marketdata/{self._account()}/option-chain",
                          {"instrument": self._instrument(ticker), "expirationDate": expiry.isoformat()})

    @staticmethod
    def _standard(symbol, ticker):
        """Skip adjusted deliverables (e.g. SPY1) the way Yahoo's REGULAR filter does."""
        match = OSI.match((symbol or "").upper())
        if not match:
            return True
        root = match["root"].replace(".", "")
        base = ticker.replace(".", "")
        return root in {base, base + "W", base[:-1] + "P"} if ticker in SYMBOLS else root == base

    def snapshot(self, ticker, now, coverage="near"):
        listed = self._listed(ticker, now)
        date_here = now.astimezone(NY).date()
        dates = tuple(d for d in listed if d >= date_here and expiry_close(d) > now)
        if not dates:
            raise ProviderError("error.public_future")
        spot, quote_at, quote_label, change = self._quote(ticker, now)
        result = ChainSnapshot(ticker, "public", spot, quote_at, datetime.now(UTC), quote_label, dates,
                               change_pct=change)
        limit = self.options["max_expirations"]
        selected = dates[:1] if coverage == "near" else dates[:limit] if limit else dates
        use_greeks = self.options["use_public_gamma"]
        warnings, loaded = [], []
        for expiry in selected:
            try:
                chain = self._chain(ticker, expiry)
            except ProviderError:
                if expiry == selected[0]:
                    raise
                warnings.append(message("warning.public_expiry", date=f"{expiry:%m-%d}"))
                break
            loaded.append(expiry)
            years = (expiry_close(expiry) - now).total_seconds() / YEAR_SECONDS
            for side, rows in (("C", chain.get("calls") or ()), ("P", chain.get("puts") or ())):
                seen = set()
                for row in rows:
                    identifier = (row.get("instrument") or {}).get("symbol")
                    if identifier in seen or not self._standard(identifier, ticker):
                        continue
                    if identifier:
                        seen.add(identifier)
                    details = row.get("optionDetails") or {}
                    greeks = details.get("greeks") or {}
                    strike = number(details.get("strikePrice"))
                    if strike is None and identifier and (match := OSI.match(identifier.upper())):
                        strike = int(match["strike"]) / 1000
                    result.expected[expiry] += 1
                    result.add_activity(expiry, side, row.get("openInterest"), row.get("volume"))
                    sigma = number(greeks.get("impliedVolatility"))
                    if sigma and sigma > 5:
                        sigma /= 100  # tolerate IV reported in percent
                    gamma = number(greeks.get("gamma")) if use_greeks else None
                    if gamma is None and strike and sigma:
                        gamma = black_scholes_gamma(spot, strike, sigma, years,
                                                   self.analysis["risk_free_rate"], self.analysis["dividend_yield"])
                    parsed = contract(expiry, strike, side, gamma, row.get("openInterest"), 100)
                    if parsed:
                        result.contracts.append(parsed)
        if not result.contracts:
            raise ProviderError("error.public_fields")
        result.loaded = tuple(loaded)
        result.warnings = tuple(warnings)
        return result
