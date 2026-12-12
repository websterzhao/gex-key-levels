from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from queue import Queue
from threading import Event, Thread
import logging

from .i18n import error_message, message
from .presentation import board_data
from .providers import DemoProvider, ProviderError, ProviderUnavailable, make_provider
from .snapshots import SnapshotStore


LOG = logging.getLogger(__name__)


@dataclass
class Refresh:
    generation: int
    provider: str
    settings: dict
    symbols: tuple[str, ...]
    selected: str | None
    manual: bool = False


class QuoteWorker:
    def __init__(self):
        self.requests = Queue()
        self.messages = Queue()
        self.closing = Event()
        self.latest_generation = 0
        self.store = None
        self.thread = Thread(target=self.run, daemon=True, name="gex-quotes")
        self.thread.start()

    def submit(self, provider, settings, symbols, selected, *, manual=False):
        self.latest_generation += 1
        request = Refresh(self.latest_generation, provider, deepcopy(settings), tuple(symbols), selected, manual)
        self.requests.put(request)
        return request.generation

    def current(self, request):
        return not self.closing.is_set() and request.generation == self.latest_generation

    def emit(self, request, kind, payload=None):
        if self.current(request):
            self.messages.put((request.generation, kind, payload))

    def close(self):
        self.closing.set()
        self.requests.put(None)

    def run(self):
        source, source_key = None, None
        by_symbol = {}
        try:
            while not self.closing.is_set():
                request = self.requests.get()
                if request is None:
                    return
                if not self.current(request):
                    continue
                key = (request.provider, request.settings.get(request.provider), request.settings["analysis"])
                if key != source_key:
                    if source:
                        source.close()
                    source, source_key = None, None
                    try:
                        selected = ("demo" if request.provider == "yahoo"
                                    and not request.settings["yahoo"]["allow_network"] else request.provider)
                        source = make_provider(selected, request.settings)
                        source_key = key
                    except ProviderUnavailable as error:
                        self.emit(request, "error", error_message(error))
                        self.emit(request, "done")
                        continue
                try:
                    self.refresh(request, source, by_symbol)
                except Exception as error:
                    LOG.exception("Uncaught quote provider failure")
                    self.emit(request, "error", error_message(error))
                    if source:
                        source.close()
                    source, source_key = None, None
                finally:
                    self.emit(request, "done")
        finally:
            if source:
                source.close()

    @staticmethod
    def stale_totals(request, symbols, by_symbol, per_refresh=2):
        """Symbols whose all-expiry picture is missing or old; a couple are reloaded each refresh.

        The alert monitor reads its bias from all expiries, so every watchlist symbol gets them
        regularly, not only the selected one, while each refresh stays close to its usual length.
        """
        alerts = request.settings.get("alerts") or {}
        if not alerts.get("enabled"):
            return set()
        limit = alerts["total_refresh_minutes"] * 60
        now = datetime.now(UTC)
        ages = {}
        for ticker in symbols:
            card = by_symbol.get((request.provider, ticker))
            whole = card and card.get("all")
            age = (now - datetime.fromisoformat(whole["captured"])).total_seconds() if whole else float("inf")
            if age >= limit:
                ages[ticker] = age
        return set(sorted(ages, key=ages.get, reverse=True)[:per_refresh])

    def keep(self, request, snapshot, coverage):
        """Save the chain for later replays; a failed save never interrupts the refresh."""
        options = request.settings.get("snapshots") or {}
        folder = request.settings.get("_runtime_data_dir")
        if not options.get("enabled") or folder is None or snapshot.provider == "demo":
            return
        if not self.store or self.store.root.parent != folder or self.store.keep_days != options["keep_days"]:
            self.store = SnapshotStore(folder, options["keep_days"])
        try:
            self.store.save(snapshot, coverage)
        except OSError:
            LOG.exception("Could not save the option chain snapshot")

    def refresh(self, request, source, by_symbol):
        analysis = request.settings["analysis"]
        if not request.symbols:
            return
        if request.manual:
            source.clear_rate_limit()
        chosen = request.selected if request.selected in request.symbols else request.symbols[0]
        order = (chosen, *(ticker for ticker in request.symbols if ticker != chosen))
        failed = {}
        selected_source = source
        full = self.stale_totals(request, order[1:], by_symbol)
        plan = [(symbol, "all" if symbol in full else "near") for symbol in order]
        for index, (ticker, coverage) in enumerate((*plan, (chosen, "all"))):
            if not self.current(request):
                return
            if index == len(plan) and ticker in failed:
                continue
            if index < len(plan):
                self.emit(request, "loading", message("status.fetching", ticker=ticker))
            try:
                snapshot = selected_source.snapshot(ticker, datetime.now(UTC), coverage)
            except (ProviderUnavailable, ProviderError) as error:
                failed[ticker] = error_message(error)
                self.emit(request, "symbol_error", (ticker, failed[ticker]))
                continue
            self.keep(request, snapshot, coverage)
            key = (snapshot.provider, ticker)
            card = board_data(snapshot, analysis, coverage == "all", by_symbol.get(key))
            by_symbol[key] = card
            self.emit(request, "card", card)
        if request.provider == "yahoo" and isinstance(source, DemoProvider):
            self.emit(request, "demo")
        elif len(failed) == len(order):
            self.emit(request, "error", next(iter(failed.values())))
        elif request.provider == "demo":
            self.emit(request, "demo")
        else:
            self.emit(request, "ready", message("status.ready" if not failed else "status.partial"))
