import asyncio
import math
import unittest
from types import SimpleNamespace
from datetime import datetime
from ib_insync import Stock, TickData
from broker.data_feed import DataFeed
from broker.market_data import MarketData
from broker.quote_route import stock_quote_exchange
from execution.order_executor import OrderExecutor
from test_market_data import fake_ib


class TestPaperQuotes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.ib = fake_ib({'bid': 100, 'ask': 102, 'last': 101})
        self.ib.managedAccounts.return_value = ['DU123']
        self.connector = SimpleNamespace(ib=self.ib, market_data=MarketData(self.ib))
        self.config = {'symbol': {'underlying': 'QQQ', 'exchange': 'SMART', 'currency': 'USD',
                                  'volatility_index': 'VXN'}, 'strategy': {},
                       'ibkr': {}}

    def tearDown(self):
        self.connector.market_data.clear()

    def test_live_unknown_mixed_accounts_do_not_switch(self):
        for accounts in ([], ['U123'], ['DU123', 'U123']):
            self.ib.managedAccounts.return_value = accounts
            self.assertEqual(stock_quote_exchange(self.connector, self.config, 'QQQ', 'SMART'), 'ISLAND')

    async def test_paper_stock_quote_reused_by_assignment(self):
        feed = DataFeed(self.connector, self.config)
        price = await feed.get_underlying_price()
        self.assertEqual(price, 101)
        self.assertEqual(feed.vol_contract.exchange, 'CBOE')
        contract = self.ib.reqMktData.call_args.args[0]
        self.assertEqual(contract.exchange, 'ISLAND')
        executor = OrderExecutor(self.connector, self.config)
        await executor.place_order(Stock('QQQ', 'SMART', 'USD', conId=contract.conId), 'SELL', 1)
        self.ib.reqMktData.assert_called_once()
        self.assertEqual(self.ib.placeOrder.call_args.args[0].exchange, 'SMART')

    async def test_delayed_ticks_are_usable_and_clear_invalidates_quotes(self):
        q = await self.connector.market_data.get(Stock('QQQ', 'SMART', 'USD', conId=123), 'core')
        await asyncio.sleep(0)
        q.received.clear()
        # SDK values alone are not fresh data, irrespective of marketDataType.
        self.assertTrue(math.isnan(q.last))
        q.ticker.bid, q.ticker.ask, q.ticker.last = 103, 105, 104
        q.ticker.ticks = [TickData(datetime.now(), code, price, 1)
                          for code, price in [(66, 103), (67, 105), (68, 104)]]
        q.ticker.updateEvent.emit(q.ticker)
        self.assertEqual((q.bid, q.ask, q.last), (103, 105, 104))
        self.assertEqual(q.marketPrice(), 104)
        self.connector.market_data.clear()
        for field in ('bid', 'ask', 'last'):
            self.assertTrue(math.isnan(getattr(q, field)))

    def test_quote_route_helper_paper_override_is_not_an_order_route(self):
        # Helper-only coverage: current DataFeed/executor use ISLAND directly.
        self.config['ibkr']['paper_qqq_quote_exchange'] = 'SMART'
        self.assertEqual(stock_quote_exchange(self.connector, self.config, 'QQQ', 'SMART'), 'SMART')
        self.assertEqual(stock_quote_exchange(self.connector, self.config, 'SPY', 'ARCA'), 'ARCA')
