import unittest
from datetime import datetime, time
from unittest.mock import patch

import pytz

from utils.time_utils import MarketClock


class TestRollTradingWindow(unittest.TestCase):
    def setUp(self):
        self.clock = MarketClock({
            'strategy': {
                'timezone': 'America/New_York',
                'schedule': {},
            }
        })
        self.clock.market_open_time = time(9, 30)
        self.clock.market_close_time = time(16, 0)
        self.tz = pytz.timezone('America/New_York')

    def set_now(self, hour, minute):
        now = self.tz.localize(datetime(2026, 9, 4, hour, minute))
        return patch.object(self.clock, 'get_current_time', return_value=now)

    def test_roll_allowed_before_cutoff(self):
        with self.set_now(15, 29):
            self.assertTrue(self.clock.can_roll_positions(30))

    def test_roll_blocked_at_cutoff(self):
        with self.set_now(15, 30):
            self.assertFalse(self.clock.can_roll_positions(30))

    def test_roll_cutoff_uses_early_market_close(self):
        self.clock.market_close_time = time(13, 0)
        with self.set_now(12, 30):
            self.assertFalse(self.clock.can_roll_positions(30))

    def test_roll_blocked_when_market_hours_are_missing(self):
        self.clock.market_close_time = None
        with self.set_now(12, 0):
            self.assertFalse(self.clock.can_roll_positions(30))


if __name__ == '__main__':
    unittest.main()
