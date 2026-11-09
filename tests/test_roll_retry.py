import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from execution.roll_retry import RollRetry


class TestRollRetry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.retry = RollRetry()
        self.ib = NS(reqCompletedOrdersAsync=AsyncMock(return_value=[]))
        self.candidate = NS(conId=123, localSymbol='QQQ test')
        self.trade = NS(orderStatus=NS(status='PendingCancel', filled=0, permId=42),
                        order=NS(totalQuantity=2, permId=42), filled=lambda: 0)
        self.retry.submitted(self.trade, self.candidate, 4, self.ib)

    async def test_late_cancel_excludes_on_next_cycle(self):
        self.assertFalse(await self.retry.ready(4, self.ib))
        self.assertFalse(self.retry.excluded)
        self.trade.orderStatus.status = 'Cancelled'
        self.assertTrue(await self.retry.ready(4, self.ib))
        self.assertTrue(await self.retry.ready(4, self.ib))
        self.assertEqual(self.retry.excluded, {123, 'QQQ test'})

    async def test_partial_fill_waits_for_position_update(self):
        self.trade.orderStatus.status = 'Cancelled'
        self.trade.orderStatus.filled = 1
        self.assertFalse(await self.retry.ready(4, self.ib))
        self.assertTrue(await self.retry.ready(3, self.ib))
        self.assertIn(123, self.retry.excluded)

    async def test_full_fill_waits_for_position_and_ends_attempt(self):
        self.trade.orderStatus.status = 'Filled'
        self.assertFalse(await self.retry.ready(3, self.ib))
        self.assertTrue(await self.retry.ready(2, self.ib))
        self.assertFalse(self.retry.excluded)

    async def test_reconnect_needs_matching_completed_order(self):
        new_ib = NS(reqCompletedOrdersAsync=AsyncMock(return_value=[]))
        self.assertFalse(await self.retry.ready(4, new_ib))
        done = NS(orderStatus=NS(status='Cancelled', filled=0, permId=42),
                  order=NS(permId=42), filled=lambda: 0)
        new_ib.reqCompletedOrdersAsync.return_value = [done]
        self.assertTrue(await self.retry.ready(4, new_ib))
        self.assertIn(123, self.retry.excluded)
