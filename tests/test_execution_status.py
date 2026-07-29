import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock

from execution.order_executor import OrderExecutor
from utils.audit_logger import AuditLogger


def make_trade(status, filled, total=2):
    trade = MagicMock()
    trade.orderStatus.status = status
    trade.orderStatus.filled = filled
    trade.orderStatus.avgFillPrice = 1.25 if filled else 0.0
    trade.order.totalQuantity = total
    trade.order.orderId = 42
    trade.order.action = 'SELL'
    trade.contract.localSymbol = 'QQQ TEST PUT'
    trade.fills = []
    return trade


class TestExecutionStatus(unittest.TestCase):
    def test_cancelled_order_is_not_a_fill(self):
        trade = make_trade('Cancelled', 0)
        self.assertFalse(OrderExecutor.has_fill(trade))
        self.assertFalse(OrderExecutor.is_filled(trade, 2))

    def test_partial_fill_is_not_complete(self):
        trade = make_trade('Cancelled', 1)
        self.assertTrue(OrderExecutor.has_fill(trade))
        self.assertFalse(OrderExecutor.is_filled(trade, 2))

    def test_complete_fill_requires_broker_filled_status(self):
        trade = make_trade('Filled', 2)
        self.assertTrue(OrderExecutor.has_fill(trade))
        self.assertTrue(OrderExecutor.is_filled(trade, 2))

    def test_audit_skips_unfilled_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = AuditLogger(log_dir=tmp)
            before = Path(tmp, 'order_audit.csv').read_text().splitlines()

            recorded = audit.log_execution('trace-1', make_trade('Cancelled', 0))

            after = Path(tmp, 'order_audit.csv').read_text().splitlines()
            self.assertFalse(recorded)
            self.assertEqual(after, before)

    def test_audit_records_partial_fill_quantity(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit = AuditLogger(log_dir=tmp)

            recorded = audit.log_execution('trace-2', make_trade('Cancelled', 1))

            rows = Path(tmp, 'order_audit.csv').read_text().splitlines()
            self.assertTrue(recorded)
            self.assertEqual(len(rows), 2)
            self.assertIn(',1.0,', rows[1])


if __name__ == '__main__':
    unittest.main()
