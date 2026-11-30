import unittest
from pathlib import Path
from types import SimpleNamespace
from ib_insync import Option, Trade, LimitOrder, OrderStatus

from entry_fixture import entry_config
from strategy.entry_policy import entry_capacity, pending_entry_quantity
from strategy.signal import SignalGenerator


class TestEntryCapacity(unittest.TestCase):
    def setUp(self):
        self.config = entry_config()
        self.strategy = SignalGenerator(self.config)

    def cap(self, vxn, change, stocks=0):
        return entry_capacity(self.config, self.strategy.get_tier(vxn), change, stocks)

    def test_agreed_examples(self):
        # Explicit examples for the stable fixture, not values
        # calculated through the same production helper under test.
        for vxn, drop, expected in [(19, .5, 4), (19, 1, 6), (24, .5, 8),
                                    (24, 1, 10), (28, 1, 12), (28, 3, 13),
                                    (33, 1, 13), (33, 3, 15), (40, .5, 13), (40, 3, 16)]:
            with self.subTest(vxn=vxn, drop=drop):
                self.assertEqual(self.cap(vxn, -drop)['total_target_qty'], expected)

    def test_thresholds_do_not_accumulate(self):
        for drop, qty in [(0, 0), (.2999, 0), (.3, 1), (.4, 1), (.5, 1),
                          (.6, 2), (.7, 2), (.9, 3), (1, 3), (1.2, 4),
                          (1.5, 5), (1.8, 6), (2, 6), (2.1, 7), (3, 7), (10, 7)]:
            with self.subTest(drop=drop):
                self.assertEqual(self.cap(33, -drop)['dip_increase_qty'], qty)

    def test_rise_drop_and_vxn_are_recomputed(self):
        self.assertEqual(self.cap(24, -1)['total_target_qty'], 10)
        self.assertEqual(self.cap(24, 1)['total_target_qty'], 5)
        self.assertEqual(self.cap(19, -1)['total_target_qty'], 6)
        self.assertEqual(self.cap(24, -1)['total_target_qty'], 10)
        self.assertEqual(self.cap(20.37, 0)['total_target_qty'], 5)
        self.assertEqual(self.cap(22.7, 0)['total_target_qty'], 7)

    def test_missing_change_fails_closed_even_without_rise_reduction(self):
        self.config['strategy']['entry']['rise_reduction']['enabled'] = False
        for change in [None, float('nan'), float('inf')]:
            self.assertIsNone(self.cap(24, change))

    def test_disabled_dip_does_not_increase(self):
        self.config['strategy']['entry']['dip_increase']['enabled'] = False
        self.assertEqual(self.cap(24, -3)['total_target_qty'], 7)

    def test_fill_all_remaining_capacity(self):
        # One request fills base + increment, less existing exposure.
        signal = self.strategy.check_entry_signal(100, 24, [], daily_change_pct=-.3)
        self.assertEqual(signal['qty'], 8)
        self.assertEqual(signal['entry_mode'], 'dip')
        self.assertEqual(signal['context']['total_target_qty'], 8)
        signal = self.strategy.check_entry_signal(100, 24, [], daily_change_pct=-1)
        self.assertEqual(signal['qty'], 10)  # full capacity, not a per-order limit
        positions = [SimpleNamespace(position=-7), SimpleNamespace(position=7)]
        signal = self.strategy.check_entry_signal(100, 24, positions,
                    daily_change_pct=-1, current_stock_lots=1, pending_qty=1)
        self.assertEqual(signal['qty'], 1)

    def test_capacity_decline_never_emits_close(self):
        positions = [SimpleNamespace(position=-11)]
        self.assertIsNone(self.strategy.check_entry_signal(100, 24, positions, daily_change_pct=1))
        self.assertIsNone(self.strategy.check_entry_signal(100, 19, positions, daily_change_pct=-1))

    def test_partial_fill_pending_remainder_prevents_duplicate_topup(self):
        put = Option('QQQ', '20261218', 98, 'P', 'SMART')
        order = Trade(put, LimitOrder('SELL', 10, 1),
                      OrderStatus(status='Submitted', filled=4, remaining=6))
        held = [SimpleNamespace(position=-4)]
        self.assertIsNone(self.strategy.check_entry_signal(
            100, 24, held, daily_change_pct=-1,
            pending_qty=pending_entry_quantity([order], 'QQQ')))
        order.orderStatus.status = 'Cancelled'
        signal = self.strategy.check_entry_signal(
            100, 24, held, daily_change_pct=-1,
            pending_qty=pending_entry_quantity([order], 'QQQ'))
        self.assertEqual(signal['qty'], 6)

    def test_dip_uses_common_dte_and_tier_strike(self):
        self.config['strategy']['entry']['dte'] = 5
        signal = self.strategy.check_entry_signal(100, 24, [], daily_change_pct=-1)
        self.assertEqual(signal['dte'], 5)
        self.assertEqual(signal['strike'], 98)
        self.assertEqual(signal['qty'], 10)

    def test_unsorted_rules_still_select_highest_threshold(self):
        rules = self.config['strategy']['entry']['dip_increase']['rules']
        rules.reverse()
        self.assertEqual(self.cap(24, -1.2)['dip_increase_qty'], 4)

    def test_partial_stock_lot_does_not_produce_zero_quantity_order(self):
        # 10 total - 9 short - 0.5 stock leaves 0.5: round down, never send qty=0.
        positions = [SimpleNamespace(position=-9)]
        self.assertIsNone(self.strategy.check_entry_signal(100, 24, positions,
                         daily_change_pct=-1, current_stock_lots=.5))

    def test_tg_config_handles_new_fields(self):
        from tools import config_bot
        config = config_bot.load_config()
        self.assertIsInstance(config['strategy']['entry']['dip_increase']['rules'], list)
        for name in ('dip_capacity', 'entry'):
            path, title, fields, label = config_bot.CATS[name]['array']
            values = config
            for key in path.split('.'):
                values = values[key]
            for i, value in enumerate(values):
                self.assertTrue(label(i, value))
        self.assertNotIn('dip', config_bot.CATS)

    def test_no_legacy_limits_and_main_has_single_open_path(self):
        self.assertNotIn('dip_sell_put', self.config['strategy'])
        self.assertTrue(all('max_sp_qty' in t and 'max_dip_sell_qty' not in t
                            for t in self.config['strategy']['entry']['tiers']))
        source = (Path(__file__).parents[1] / 'main.py').read_text()
        self.assertNotIn("dip_state['triggered']", source)
        self.assertNotIn('get_dip_sell_limit(', source)
        self.assertEqual(source.count('entry_signal = strategy.check_entry_signal('), 1)
