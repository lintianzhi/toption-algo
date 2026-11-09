import logging
import unittest

from execution.order_executor import keep_ib_order_log


class TestOrderLogging(unittest.TestCase):
    def test_only_verbose_sdk_modify_info_is_hidden(self):
        msg = 'placeOrder: Modify order Trade(contract=...)'
        for name, level, message, keep in [
            ('ib_insync.ib', logging.INFO, msg, False),
            ('ib_insync.ib', logging.WARNING, msg, True),
            ('ib_insync.ib', logging.INFO, 'placeOrder: New order Trade(...)', True),
            ('ib_insync.wrapper', logging.INFO, 'orderStatus: Trade(...)', True),
            ('ib_insync.wrapper', logging.ERROR, 'too late to replace', True),
        ]:
            with self.subTest(name=name, level=level, message=message):
                record = logging.LogRecord(name, level, '', 0, message, (), None)
                self.assertEqual(keep_ib_order_log(record), keep)
