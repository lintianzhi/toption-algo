import unittest
from types import SimpleNamespace

from strategy.roll_policy import allocate_rolls


def candidate(cid, quantity=1, dte=3, price=3):
    return ({'contract': SimpleNamespace(conId=cid), 'strike': 100,
             'marketPrice': price}, quantity, dte)


class TestRollPolicy(unittest.TestCase):
    def test_shallow_itm_still_rolls_inside_dte(self):
        self.assertEqual(allocate_rolls([candidate(1)], 98.5, 2, 5), {1: 1})

    def test_deep_itm_at_threshold_is_held_within_capacity(self):
        self.assertEqual(allocate_rolls([candidate(1, 2, 5)], 98, 2, 5), {})

    def test_excess_rolls_even_when_deep_itm(self):
        self.assertEqual(allocate_rolls([candidate(1, 3)], 95, 2, 5), {1: 1})

    def test_no_remaining_stock_capacity_rolls_all(self):
        self.assertEqual(allocate_rolls([candidate(1, 2)], 95, 0, 5), {1: 2})

    def test_shared_capacity_prioritizes_earliest_expiry(self):
        candidates = [candidate(1, 2, 4), candidate(2, 1, 1), candidate(3, 1, 10)]
        self.assertEqual(allocate_rolls(candidates, 97, 2, 5), {1: 1, 3: 1})

    def test_custom_threshold(self):
        self.assertEqual(allocate_rolls([candidate(1)], 97, 2, 5, 0.04), {1: 1})

    def test_distant_positions_keep_original_policy(self):
        candidates = [candidate(1, 2, 6, 4), candidate(2, 2, 10, 2)]
        self.assertEqual(allocate_rolls(candidates, 98.5, 3, 5), {2: 1})

    def test_time_exit_remaining_quantity_only(self):
        # Caller already removed the quantities scheduled for forced 0DTE exit.
        self.assertEqual(allocate_rolls([candidate(1, 1, 0)], 97, 1, 5), {})
