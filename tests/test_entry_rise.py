import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from ib_insync import Ticker, Trade, Option, LimitOrder, OrderStatus
from broker.data_feed import DataFeed
from test_market_data import fake_ib
from strategy.entry_policy import rise_reduction, pending_entry_quantity
from strategy.signal import SignalGenerator


class TestEntryRise(unittest.TestCase):
    def setUp(self):
        self.config = {'strategy': {'entry': {
            'dte': 3, 'rise_reduction': {'enabled': True},
            'tiers': [dict(vxn_min=0, vxn_max=20, qty=8, otm_pct=-0.01),
                      dict(vxn_min=20, vxn_max=999, qty=10, otm_pct=-0.02)]},
            'close': {}, 'roll': {}}}
        self.strategy = SignalGenerator(self.config)

    def test_boundaries(self):
        for rise, expected in [(-2, 0), (0, 0), (0.4999, 0), (0.5, 1),
                               (0.9999, 1), (1, 2), (1.4999, 2), (1.5, 3),
                               (1.9999, 3), (2, 4), (3, 4)]:
            with self.subTest(rise=rise):
                self.assertEqual(rise_reduction({'enabled': True}, rise), expected)

    def test_falling_rise_restores_capacity_and_vxn_reselects(self):
        positions = [SimpleNamespace(position=-6), SimpleNamespace(position=6)]
        self.assertIsNone(self.strategy.check_entry_signal(100, 19, positions, daily_change_pct=1.01))
        self.assertEqual(self.strategy.check_entry_signal(100, 19, positions, daily_change_pct=.99)['qty'], 1)
        self.assertEqual(self.strategy.check_entry_signal(100, 20, positions, daily_change_pct=.99)['qty'], 3)

    def test_stock_and_pending_occupy_capacity(self):
        signal = self.strategy.check_entry_signal(100, 19, [SimpleNamespace(position=-2)],
                    current_stock_lots=1, daily_change_pct=1, pending_qty=2)
        self.assertEqual(signal['qty'], 1)
        self.assertEqual(signal['context']['adjusted_target_qty'], 5)
        self.assertIsNone(self.strategy.check_entry_signal(100, 19, [], current_stock_lots=8,
                                                          daily_change_pct=2))

    def test_unavailable_data_fails_closed_when_enabled(self):
        for value in [None, float('nan'), float('inf')]:
            self.assertIsNone(self.strategy.check_entry_signal(100, 19, [], daily_change_pct=value))
        self.config['strategy']['entry']['rise_reduction']['enabled'] = False
        self.assertEqual(self.strategy.check_entry_signal(100, 19, [])['qty'], 8)

    def test_custom_unsorted_rules(self):
        rules = {'enabled': True, 'rules': [{'rise_pct': 2, 'reduce_qty': 6},
                                          {'rise_pct': 1, 'reduce_qty': 2}]}
        self.assertEqual(rise_reduction(rules, 2.5), 6)

    def test_pending_uses_remaining_not_original_quantity(self):
        trade = Trade(Option('QQQ', '20261218', 500, 'P', 'SMART'),
                      LimitOrder('SELL', 5, 1), OrderStatus(status='Submitted', filled=2, remaining=3))
        self.assertEqual(pending_entry_quantity([trade], 'QQQ'), 3)
        trade.orderStatus.remaining = 0  # Status acknowledgement not yet populated.
        self.assertEqual(pending_entry_quantity([trade], 'QQQ'), 3)
        self.assertEqual(pending_entry_quantity([trade], 'SPY'), 0)
        trade.orderStatus.status = 'Cancelled'
        self.assertEqual(pending_entry_quantity([trade], 'QQQ'), 0)


class TestEntryMarketData(unittest.IsolatedAsyncioTestCase):
    async def test_missing_close_and_exact_boundary(self):
        connector = SimpleNamespace(ib=fake_ib({'last': 100.5, 'close': 100}))
        feed = DataFeed(connector, {'symbol': {'underlying': 'QQQ', 'volatility_index': 'VXN',
                                             'exchange': 'SMART', 'currency': 'USD'}})
        self.assertEqual(await feed.get_underlying_daily_change_pct(100.5), 0.5)
        quote = await feed.market_data.get(feed.underlying_contract, 'core')
        quote.ticker.close = float('nan')
        with patch('broker.data_feed.asyncio.sleep', new_callable=AsyncMock):
            self.assertIsNone(await feed.get_underlying_daily_change_pct(100.5))
        self.assertIsNone(await feed.get_underlying_daily_change_pct(0))
        feed.market_data.clear()
        # A prior close by itself must not qualify as an entry quote.
        self.assertNotEqual(feed._extract_price(Ticker(close=100)), 100)
        self.assertEqual(feed._extract_price(Ticker(close=100), True), 100)
        self.assertEqual(feed._extract_price(Ticker(last=101, close=100)), 101)
