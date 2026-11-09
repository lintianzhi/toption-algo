import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock
from ib_insync import Option

from execution.forced_close import ForcedClose
from execution.order_executor import OrderExecutor
from test_market_data import fake_ib


class TestForcedClose(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.intent = ForcedClose('DU1', 123, keep_short=2, remaining=2)
        self.c = Option('QQQ', '20261218', 678, 'P', 'SMART', conId=123)
        self.ib = fake_ib({'bid': 1, 'ask': 1.1})
        self.pos = NS(account='DU1', contract=self.c, position=-4)
        self.ib.reqPositionsAsync = AsyncMock(return_value=[self.pos])
        self.ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
        self.executor = OrderExecutor(NS(ib=self.ib), {'strategy': {}})
        self.executor._smart_chase = AsyncMock(side_effect=lambda t, *a, **k: t)

    async def test_pending_cancel_then_partial_and_lagging_position(self):
        status = NS(status='PendingCancel', filled=1)
        self.intent.order = NS(orderStatus=status)
        self.assertEqual(await self.intent.retry_quantity(self.ib), 0)
        status.status = 'Cancelled'
        self.assertEqual(await self.intent.retry_quantity(self.ib), 1)
        self.assertEqual(await self.intent.retry_quantity(self.ib), 1)  # fill counted only once
        self.pos.position = -2
        self.assertEqual(await self.intent.retry_quantity(self.ib), 0)

    async def test_combo_or_external_close_reserves_position(self):
        self.ib.reqAllOpenOrdersAsync.return_value = [NS(isDone=lambda: False, contract=NS(
            conId=0, comboLegs=[NS(conId=123)]))]
        self.assertEqual(await self.intent.retry_quantity(self.ib), 0)
        self.ib.reqAllOpenOrdersAsync.return_value = []
        self.pos.position = -3
        self.assertEqual(await self.intent.retry_quantity(self.ib), 1)
        self.pos.account = 'another'
        self.assertEqual(await self.intent.retry_quantity(self.ib), 0)

    async def test_retry_keeps_first_ceiling_and_does_not_duplicate_order(self):
        trade = NS(orderStatus=NS(status='PendingCancel', filled=0))
        self.ib.placeOrder.return_value = trade
        self.assertIs(await self.executor.retry_forced_close(self.c, self.intent, lambda: True), trade)
        self.assertEqual(self.intent.ceiling, 1.1)
        self.assertEqual(self.ib.placeOrder.call_args.args[1].totalQuantity, 2)
        self.assertIsNone(await self.executor.retry_forced_close(self.c, self.intent, lambda: True))
        trade.orderStatus.status = 'Cancelled'
        self.intent.ceiling = 1.05
        self.assertIsNone(await self.executor.retry_forced_close(self.c, self.intent, lambda: True))
        self.ib.placeOrder.assert_called_once()

    async def test_outside_window_never_retries(self):
        self.assertIsNone(await self.executor.retry_forced_close(self.c, self.intent, lambda: False))
        self.ib.placeOrder.assert_not_called()

    async def test_full_fill_blocks_retry_even_before_position_updates(self):
        self.intent.order = NS(orderStatus=NS(status='Filled', filled=2))
        self.assertEqual(await self.intent.retry_quantity(self.ib), 0)
