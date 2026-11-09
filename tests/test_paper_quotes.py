import asyncio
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
                       'ibkr': {'paper_qqq_quote_exchange': 'SMART'}}

    def tearDown(self):
        self.connector.market_data.clear()

    def test_live_unknown_mixed_accounts_do_not_switch(self):
        for accounts in ([], ['U123'], ['DU123', 'U123']):
            self.ib.managedAccounts.return_value = accounts
            self.assertEqual(stock_quote_exchange(self.connector, self.config, 'QQQ', 'SMART'), 'ISLAND')

    async def test_paper_stock_quote_reused_by_assignment(self):
        feed = DataFeed(self.connector, self.config)
        price, mode = await feed.get_price_and_mode(feed.underlying_contract)
        self.assertEqual((price, mode), (101, 'UNKNOWN'))
        self.assertEqual(feed.vol_contract.exchange, 'CBOE')
        contract = self.ib.reqMktData.call_args.args[0]
        self.assertEqual(contract.exchange, 'SMART')
        executor = OrderExecutor(self.connector, self.config)
        await executor.place_order(Stock('QQQ', 'SMART', 'USD', conId=contract.conId), 'SELL', 1)
        self.ib.reqMktData.assert_called_once()
        self.assertEqual(self.ib.placeOrder.call_args.args[0].exchange, 'SMART')

    async def test_do_not_treat_default_sdk_value_as_live(self):
        q = await self.connector.market_data.get(Stock('QQQ', 'SMART', 'USD', conId=123), 'core')
        await asyncio.sleep(0)
        self.assertEqual(q.data_mode, 'UNKNOWN')
        q.ticker.ticks = [TickData(datetime.now(), 68, 101, 1)]
        q.ticker.updateEvent.emit(q.ticker)
        self.assertEqual(q.data_mode, 'DELAYED')
        for number, mode in [(3, 'DELAYED'), (4, 'DELAYED FROZEN'), (1, 'LIVE'), (2, 'FROZEN')]:
            q.ticker.marketDataType = number
            self.assertEqual(q.data_mode, mode)
        self.connector.market_data.clear()
        self.assertEqual(q.data_mode, 'UNKNOWN')
