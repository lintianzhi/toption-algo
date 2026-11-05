import asyncio
import copy
import math
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from eventkit import Event
from ib_insync import IB, Stock, Option, Contract, ComboLeg, Ticker, TickData, OptionComputation
from broker.market_data import MarketData, trading_day
from execution.order_executor import OrderExecutor


def publish(ticker, **fields):
    codes = {'bid': 1, 'ask': 2, 'last': 4, 'close': 9}
    ticker.ticks = []
    for field, value in fields.items():
        setattr(ticker, field, value)
        ticker.ticks.append(TickData(datetime.now(), codes[field], value, 1))
    ticker.updateEvent.emit(ticker)


def fake_ib(prices=None):
    ib = MagicMock()
    ib.isConnected.return_value = True
    ib.disconnectedEvent = Event()
    ib.connectedEvent = Event()
    ib.errorEvent = Event()
    ids = {}

    async def qualify(contract):
        key = MarketData.key(contract)
        contract.conId = ids.setdefault(key, len(ids) + 100)
        return [contract]

    def request(contract, *args):
        ticker = Ticker(contract=contract)
        values = prices(contract) if callable(prices) else prices
        if values:
            asyncio.get_running_loop().call_soon(lambda: publish(ticker, **values))
        return ticker

    ib.qualifyContractsAsync = AsyncMock(side_effect=qualify)
    ib.reqMktData.side_effect = request
    return ib


class TestMarketData(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ib = fake_ib({'bid': 100, 'ask': 102, 'last': 101, 'close': 99})
        self.manager = MarketData(self.ib)
        self.contract = Stock('QQQ', 'ISLAND', 'USD')

    async def asyncTearDown(self):
        self.manager.clear()

    async def test_concurrent_sharing_and_last_owner_cancels_exact_object(self):
        a, b = await asyncio.gather(self.manager.get(self.contract, 'a'),
                                   self.manager.get(copy.copy(self.contract), 'b'))
        await asyncio.sleep(0)
        self.assertIs(a, b)
        self.assertEqual(a.marketPrice(), 101)
        self.ib.qualifyContractsAsync.assert_awaited_once()
        self.ib.reqMktData.assert_called_once()
        self.manager.release('a')
        self.ib.cancelMktData.assert_not_called()
        self.manager.release('b')
        self.assertIs(self.ib.cancelMktData.call_args.args[0],
                      self.ib.reqMktData.call_args.args[0])
        self.assertTrue(math.isnan(a.last))

    async def test_scope_releases_on_exception_and_cancellation(self):
        for error in (ValueError(), asyncio.CancelledError()):
            with self.assertRaises(type(error)):
                async with self.manager.scope() as lease:
                    await lease.get(self.contract)
                    raise error
            self.assertFalse(self.manager.entries)

    async def test_disconnect_invalidates_old_data_and_requalifies(self):
        old = await self.manager.get(self.contract, 'core')
        await asyncio.sleep(0)
        self.ib.isConnected.return_value = False
        self.ib.disconnectedEvent.emit()
        self.assertTrue(math.isnan(old.last))
        self.assertFalse(self.manager.entries)
        self.ib.isConnected.return_value = True
        new = await self.manager.get(self.contract, 'core')
        self.assertTrue(math.isnan(new.last))
        await asyncio.sleep(0)
        self.assertEqual(new.last, 101)
        self.assertEqual(self.ib.qualifyContractsAsync.await_count, 2)

    async def test_field_freshness_not_refreshed_by_unrelated_updates(self):
        quote = await self.manager.get(self.contract, 'core')
        await asyncio.sleep(0)
        quote.received['bid'] = (float('-inf'), trading_day())
        publish(quote.ticker, last=103)
        self.assertTrue(math.isnan(quote.bid))
        self.assertEqual(quote.last, 103)
        self.assertEqual(quote.close, 99)

    async def test_day_rollover_replaces_subscription_and_close(self):
        quote = await self.manager.get(self.contract, 'core')
        await asyncio.sleep(0)
        tomorrow = trading_day() + timedelta(days=1)
        with patch('broker.market_data.trading_day', return_value=tomorrow):
            self.assertTrue(math.isnan(quote.close))
            new = await self.manager.get(self.contract, 'core')
            self.assertIsNot(new, quote)
            self.assertTrue(math.isnan(new.close))
            await asyncio.sleep(0)
            self.assertEqual(new.close, 99)
        self.ib.cancelMktData.assert_called_once()

    async def test_stale_subscription_refreshes_without_old_values(self):
        quote = await self.manager.get(self.contract, 'core')
        await asyncio.sleep(0)
        quote.created = float('-inf')
        quote.received['bid'] = (float('-inf'), trading_day())
        new = await self.manager.get(self.contract, 'another')
        self.assertIsNot(new, quote)
        self.assertTrue(math.isnan(new.bid))
        self.manager.release('another')
        self.assertEqual(len(self.manager.entries), 1)

    async def test_route_and_bag_legs_are_distinct(self):
        await self.manager.get(Stock('QQQ', 'SMART', 'USD', conId=1), 'a')
        await self.manager.get(Stock('QQQ', 'ISLAND', 'USD', conId=1), 'a')
        for leg_id in (2, 3):
            bag = Contract(secType='BAG', symbol='QQQ', exchange='SMART',
                           comboLegs=[ComboLeg(conId=leg_id, ratio=1, action='BUY', exchange='SMART')])
            await self.manager.get(bag, 'a')
        self.assertEqual(len(self.manager.entries), 4)

    async def test_limit_and_position_reconciliation(self):
        self.manager.max_subscriptions = 1
        quote = await self.manager.get(self.contract, 'positions')
        await self.manager.get(self.contract, 'telegram')
        with self.assertRaises(RuntimeError):
            await self.manager.get(Stock('SPY', 'SMART', 'USD'), 'other')
        self.manager.release('positions')
        self.assertEqual(len(self.manager.entries), 1)
        self.manager.release('telegram')
        self.assertFalse(self.manager.entries)

    async def test_executor_missing_quotes_does_not_place_or_leak(self):
        ib = fake_ib()
        connector = SimpleNamespace(ib=ib)
        executor = OrderExecutor(connector, {'strategy': {}})
        contract = Option('QQQ', '20261218', 500, 'P', 'SMART', conId=123)
        with patch('execution.order_executor.asyncio.sleep', new_callable=AsyncMock):
            self.assertIsNone(await executor.place_order(contract, 'BUY', 1))
            self.assertIsNone(await executor.execute_roll(contract, copy.copy(contract), 1))
        ib.placeOrder.assert_not_called()
        self.assertFalse(executor.market_data.entries)

    async def test_stock_close_only_cannot_trigger_sale(self):
        ib = fake_ib({'close': 100})
        executor = OrderExecutor(SimpleNamespace(ib=ib), {'strategy': {
            'execution': {'stock_quote_timeout_seconds': .1}}})
        self.assertIsNone(await executor.place_order(self.contract, 'SELL', 1))
        ib.placeOrder.assert_not_called()
        self.assertFalse(executor.market_data.entries)

    async def test_assignment_reuses_core_quote_but_orders_on_smart(self):
        core = Stock('QQQ', 'ISLAND', 'USD', conId=123)
        await self.manager.get(core, 'core')
        await asyncio.sleep(0)
        connector = SimpleNamespace(ib=self.ib, market_data=self.manager)
        executor = OrderExecutor(connector, {'strategy': {}})
        order_contract = Stock('QQQ', 'SMART', 'USD', conId=123)
        trade = await executor.place_order(order_contract, 'SELL', 100)
        self.assertIs(trade, self.ib.placeOrder.return_value)
        self.ib.reqMktData.assert_called_once()
        self.ib.cancelMktData.assert_not_called()
        submitted, order = self.ib.placeOrder.call_args.args
        self.assertEqual(submitted.exchange, 'SMART')
        self.assertEqual(order_contract.exchange, 'SMART')
        self.assertEqual(order.lmtPrice, 99.99)
        self.assertEqual(order.totalQuantity, 100)
        self.assertTrue(order.outsideRth)
        self.assertEqual(order.tif, 'GTC')

    async def test_assignment_waits_for_first_quote_then_releases(self):
        ib = fake_ib()
        original_request = ib.reqMktData.side_effect

        def request(contract, *args):
            ticker = original_request(contract, *args)
            asyncio.get_running_loop().call_later(.2, lambda: publish(ticker, bid=100))
            return ticker

        ib.reqMktData.side_effect = request
        executor = OrderExecutor(SimpleNamespace(ib=ib), {'strategy': {
            'execution': {'stock_quote_timeout_seconds': 1}}})
        await executor.place_order(Stock('QQQ', 'SMART', 'USD', conId=123), 'SELL', 100)
        self.assertEqual(ib.reqMktData.call_args.args[0].exchange, 'ISLAND')
        self.assertEqual(ib.placeOrder.call_args.args[0].exchange, 'SMART')
        self.assertEqual(ib.placeOrder.call_args.args[1].lmtPrice, 99)
        ib.cancelMktData.assert_called_once()
        self.assertFalse(executor.market_data.entries)

    async def test_assignment_does_not_force_non_qqq_to_island(self):
        executor = OrderExecutor(SimpleNamespace(ib=self.ib, market_data=self.manager),
                                 {'strategy': {}, 'symbol': {'exchange': 'SMART'}})
        await executor.place_order(Stock('SPY', 'SMART', 'USD', conId=789), 'SELL', 100)
        self.assertEqual(self.ib.reqMktData.call_args.args[0].exchange, 'SMART')

    async def test_gateway_loss_with_open_socket_invalidates_quotes(self):
        quote = await self.manager.get(self.contract, 'core')
        await asyncio.sleep(0)
        self.ib.errorEvent.emit(0, 1100, 'lost', None)
        self.assertTrue(math.isnan(quote.last))
        with self.assertRaises(ConnectionError):
            await self.manager.get(self.contract, 'core')
        self.ib.errorEvent.emit(0, 1101, 'restored', None)
        new = await self.manager.get(self.contract, 'core')
        self.assertTrue(math.isnan(new.last))
        await asyncio.sleep(0)
        self.assertEqual(new.last, 101)

    async def test_greeks_have_their_own_freshness(self):
        quote = await self.manager.get(self.contract, 'positions')
        await asyncio.sleep(0)
        quote.ticker.modelGreeks = OptionComputation(0, .2, -.3, 1, 0, .1, .1, -.1, 100)
        publish(quote.ticker, last=101)
        self.assertEqual(quote.modelGreeks.delta, -.3)
        quote.received['modelGreeks'] = (float('-inf'), trading_day())
        publish(quote.ticker, last=102)
        self.assertIsNone(quote.modelGreeks)

    async def test_cancel_removes_sdk_strong_references(self):
        ib = IB()
        ib.isConnected = MagicMock(return_value=True)
        ids = iter(range(1, 10))
        ib.reqMktData = MagicMock(side_effect=lambda c, *a: ib.wrapper.startTicker(next(ids), c, 'mktData'))
        ib.cancelMktData = MagicMock(side_effect=lambda c: ib.wrapper.endTicker(ib.ticker(c), 'mktData'))
        manager = MarketData(ib)
        async with manager.scope() as lease:
            await lease.get(Stock('QQQ', 'SMART', 'USD', conId=1))
            self.assertEqual(len(ib.wrapper.tickers), 1)
        self.assertFalse(ib.wrapper.tickers)
        self.assertFalse(ib.wrapper.reqId2Ticker)
        self.assertFalse(ib.wrapper.ticker2ReqId['mktData'])

    async def test_qualified_contract_primary_exchange_does_not_duplicate(self):
        a = Stock('QQQ', 'SMART', 'USD', conId=1, primaryExchange='NASDAQ')
        b = Stock('QQQ', 'SMART', 'USD', conId=1)
        self.assertIs(await self.manager.get(a, 'a'), await self.manager.get(b, 'b'))
        self.ib.reqMktData.assert_called_once()

    async def test_qualification_failure_does_not_subscribe(self):
        self.ib.qualifyContractsAsync.side_effect = None
        self.ib.qualifyContractsAsync.return_value = []
        with self.assertRaises(ValueError):
            async with self.manager.scope() as lease:
                await lease.get(self.contract)
        self.ib.reqMktData.assert_not_called()
        self.assertFalse(self.manager.entries)
