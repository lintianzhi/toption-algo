import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from ib_insync import Option
from execution.extended_take_profit import ExtendedTakeProfit


class TestExtendedTakeProfit(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ib = MagicMock()
        self.contract = Option('QQQ', '20261218', 500, 'P', 'SMART', multiplier='100', conId=12)
        self.position = NS(contract=self.contract, position=-2, avgCost=200, account='DU1')
        self.ib.reqPositionsAsync = AsyncMock(return_value=[self.position])
        self.ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
        now = datetime.now(timezone.utc)
        self.detail = MagicMock()
        self.detail.tradingSessions.return_value = [NS(start=now-timedelta(hours=1), end=now+timedelta(hours=1))]
        self.ib.reqContractDetailsAsync = AsyncMock(return_value=[self.detail])
        self.clock = NS(is_market_open=MagicMock(return_value=False), get_current_time=lambda: now,
                        is_time_data_ready=lambda: True)
        self.quote = NS(bid=.19, ask=.20)
        self.released = False

        @asynccontextmanager
        async def scope():
            try:
                yield NS(get=AsyncMock(return_value=self.quote))
            finally:
                self.released = True

        self.config = {'symbol': {'underlying': 'QQQ'}, 'strategy': {'close': {
            'take_profit': {'enabled': True, 'outside_rth': True, 'min_profit_pct': .85, 'max_price': .3}}}}
        self.worker = ExtendedTakeProfit(NS(ib=self.ib, market_data=NS(scope=scope)), self.config, self.clock)

    async def test_profitable_short_closes_with_outside_rth_limit(self):
        await self.worker.run()
        self.ib.placeOrder.assert_called_once()
        contract, order = self.ib.placeOrder.call_args.args
        self.assertEqual((order.action, order.totalQuantity, order.lmtPrice), ('BUY', 2, .2))
        self.assertTrue(order.outsideRth)
        self.assertEqual(order.account, 'DU1')
        self.assertEqual(order.tif, 'DAY')
        self.assertTrue(self.released)

    async def test_no_stop_loss_or_roll_for_unprofitable_quote(self):
        self.quote.ask, self.quote.bid = 8, 7.9
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()

    async def test_regular_hours_and_closed_contract_never_submit(self):
        self.clock.is_market_open.return_value = True
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()
        self.clock.is_market_open.return_value = False
        self.detail.tradingSessions.return_value = []
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()

    async def test_long_protection_and_empty_positions_never_open(self):
        self.position.position = 2
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()
        self.ib.reqPositionsAsync.return_value = []
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()

    async def test_pending_order_blocks_duplicate_close(self):
        trade = NS(contract=self.contract, isDone=lambda: False)
        self.ib.reqAllOpenOrdersAsync.return_value = [trade]
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()

    async def test_recheck_position_and_boundary(self):
        self.ib.reqPositionsAsync.side_effect = [[self.position], []]
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()

    async def test_disabled_and_price_cap(self):
        self.config['strategy']['close']['take_profit']['outside_rth'] = False
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()
        self.config['strategy']['close']['take_profit']['outside_rth'] = True
        self.quote.ask = .3
        await self.worker.run()
        self.ib.placeOrder.assert_not_called()
