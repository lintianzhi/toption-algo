"""Connection-scoped streaming subscriptions with explicit ownership.

Cache subscriptions, not prices. Consumers see only fields received on the
current connection, within their freshness window.
"""
import asyncio
import copy
import logging
import math
import time
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from ib_insync import IB


def trading_day():
    return datetime.now(ZoneInfo('America/New_York')).date()


class Quote:
    def __init__(self, manager, contract, ticker):
        self.manager, self.contract, self.ticker = manager, contract, ticker
        self.generation = manager.generation
        self.day = trading_day()
        self.created = time.monotonic()
        self.received = {}
        self.greeks = ticker.modelGreeks
        ticker.updateEvent += self.update

    def update(self, ticker):
        fields = {1: 'bid', 2: 'ask', 4: 'last', 9: 'close',
                  66: 'bid', 67: 'ask', 68: 'last', 75: 'close'}
        for tick in ticker.ticks:
            field = fields.get(tick.tickType)
            if field:
                self.received[field] = (time.monotonic(), trading_day())
        if ticker.modelGreeks is not self.greeks:
            self.greeks = ticker.modelGreeks
            self.received['modelGreeks'] = (time.monotonic(), trading_day())

    def __getattr__(self, field):
        if field not in ('bid', 'ask', 'last', 'close', 'modelGreeks'):
            raise AttributeError(field)
        stamp, day = self.received.get(field, (float('-inf'), None))
        valid = (self.generation == self.manager.generation
                 and self.manager.available() and day == trading_day()
                 and (field == 'close' or time.monotonic() - stamp <= self.manager.max_age))
        if field == 'modelGreeks':
            return self.ticker.modelGreeks if valid else None
        value = getattr(self.ticker, field)
        return value if valid and math.isfinite(value) and (value >= 0 or self.contract.secType == 'BAG') else math.nan

    def marketPrice(self):
        bid, ask, last = self.bid, self.ask, self.last
        if bid > 0 and ask >= bid:
            return last if bid <= last <= ask else (bid + ask) / 2
        return last


class MarketData:
    def __init__(self, ib, max_age=60, max_subscriptions=80):
        self.ib = ib
        self.max_age = max_age
        self.max_subscriptions = max_subscriptions
        self.generation = 0
        self.entries = {}
        self.qualified = {}
        self.lock = asyncio.Lock()
        self.qualification_lock = asyncio.Lock()
        self.logger = logging.getLogger(__name__)
        self.upstream_available = True
        ib.disconnectedEvent += self.clear
        ib.connectedEvent += self._connected
        ib.errorEvent += self._error

    def available(self):
        return self.ib.isConnected() and self.upstream_available

    def _connected(self, *args):
        self.upstream_available = True

    def _error(self, req_id, code, message, contract=None):
        # TWS can lose its server connection while the API socket stays open.
        if code == 1100:
            self.upstream_available = False
            self.clear()
        elif code in (1101, 1102):
            self.clear()
            self.upstream_available = True

    @staticmethod
    def key(contract):
        # BAG conId is not unique; its ordered legs are part of the identity.
        legs = tuple((l.conId, l.ratio, l.action, l.exchange) for l in contract.comboLegs)
        identity = contract.conId or (contract.symbol, contract.secType,
            contract.lastTradeDateOrContractMonth, contract.strike, contract.right,
            contract.multiplier, contract.tradingClass)
        primary = contract.primaryExchange if not contract.conId else ''
        return (identity, contract.exchange, primary, contract.currency, legs)

    async def qualify(self, contract):
        async with self.qualification_lock:
            return await self._qualify(contract)

    async def _qualify(self, contract):
        generation = self.generation
        key = self.key(contract)
        if key not in self.qualified:
            qualified = copy.deepcopy(contract)
            if not qualified.conId and qualified.secType != 'BAG':
                results = await self.ib.qualifyContractsAsync(qualified)
                if generation != self.generation or not self.ib.isConnected():
                    raise ConnectionError('Connection changed during qualification')
                if not results or not qualified.conId:
                    raise ValueError('Cannot qualify market data contract')
            self.qualified[key] = qualified
        return self.qualified[key]

    async def get(self, contract, owner):
        async with self.lock:
            if not self.available():
                raise ConnectionError('Market data connection is unavailable')
            generation = self.generation
            contract = await self.qualify(contract)
            if generation != self.generation or not self.ib.isConnected():
                self.qualified.clear()
                raise ConnectionError('Connection changed while qualifying contract')
            key = self.key(contract)
            if key in self.entries:
                previous, owners = self.entries[key]
                expired = (time.monotonic() - previous.created >= self.max_age
                           and (not math.isfinite(previous.marketPrice())
                                or any(field in previous.received and not math.isfinite(getattr(previous, field))
                                       for field in ('bid', 'ask'))))
                if previous.day != trading_day() or expired:
                    retained = set(owners)
                    self._cancel(key)
                    quote = self._subscribe(contract)
                    self.entries[key] = (quote, retained)
            if key not in self.entries:
                if len(self.entries) >= self.max_subscriptions:
                    raise RuntimeError('Market data subscription limit reached')
                quote = self._subscribe(contract)
                self.entries[key] = (quote, set())
                self.logger.debug('Subscribed: %s', key)
            quote, owners = self.entries[key]
            owners.add(owner)
            return quote

    def release(self, owner, keep=()):
        for key, (quote, owners) in list(self.entries.items()):
            if key in keep:
                continue
            owners.discard(owner)
            if not owners:
                self._cancel(key)

    def _subscribe(self, contract):
        # A fresh object also prevents ib_insync from reusing a cancelled ticker.
        original = copy.deepcopy(contract)
        ticker = self.ib.reqMktData(original, '', False, False)
        return Quote(self, original, ticker)

    def _cancel(self, key):
        quote, _ = self.entries.pop(key)
        quote.ticker.updateEvent -= quote.update
        quote.generation = -1
        try:
            if self.ib.isConnected():
                self.ib.cancelMktData(quote.contract)
                self._forget_sdk_ticker(quote)
        except Exception:
            self.logger.exception('Unable to cancel market data: %s', key)
        self.logger.debug('Unsubscribed: %s', key)

    def _forget_sdk_ticker(self, quote):
        # ib_insync 0.9.x endTicker leaves these strong references behind.
        # Only remove our exclusive contract object, after successful cancel.
        if not isinstance(self.ib, IB):
            return
        wrapper = self.ib.wrapper
        ticker = quote.ticker
        if any(ticker in mapping for mapping in wrapper.ticker2ReqId.values()):
            return
        if wrapper.tickers.get(id(quote.contract)) is ticker:
            wrapper.tickers.pop(id(quote.contract), None)
        for req_id, saved in list(wrapper.reqId2Ticker.items()):
            if saved is ticker:
                wrapper.reqId2Ticker.pop(req_id, None)
        wrapper.pendingTickers.discard(ticker)

    def clear(self, *args):
        self.generation += 1
        for key in list(self.entries):
            self._cancel(key)
        self.qualified.clear()

    @asynccontextmanager
    async def scope(self):
        owner = object()
        try:
            yield Lease(self, owner)
        finally:
            self.release(owner)


class Lease:
    def __init__(self, manager, owner):
        self.manager, self.owner = manager, owner

    async def get(self, contract):
        return await self.manager.get(contract, self.owner)

    def release(self):
        self.manager.release(self.owner)


def for_connector(connector):
    manager = getattr(connector, 'market_data', None)
    if not isinstance(manager, MarketData):
        manager = connector.market_data = MarketData(connector.ib)
    return manager
