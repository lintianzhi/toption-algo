import unittest
from types import SimpleNamespace
from ib_insync import Stock, Option
from utils.positions_summary import format_entry_summary


class TestPositionsSummary(unittest.TestCase):
    def setUp(self):
        self.config = {'symbol': {'underlying': 'QQQ'}, 'strategy': {'entry': {
            'tiers': [{'vxn_min': 20, 'vxn_max': 25, 'qty': 8, 'max_sp_qty': 11, 'otm_pct': -.015}],
            'dip_increase': {'enabled': True, 'rules': [{'drop_pct': 1, 'increase_qty': 4}]},
            'rise_reduction': {'enabled': True}}}}
        self.positions = [SimpleNamespace(contract=Option('QQQ', right='P'), position=-3),
                          SimpleNamespace(contract=Option('QQQ', right='P'), position=3),
                          SimpleNamespace(contract=Option('QQQ', right='C'), position=-5),
                          SimpleNamespace(contract=Stock('SPY'), position=100),
                          SimpleNamespace(contract=Stock('QQQ'), position=200)]

    def test_drop_cap_stock_occupancy_and_price_ratio(self):
        text = format_entry_summary(self.config, 700, 24, -1, self.positions)
        for part in ['SP: 3/9 limit', 'Stock: 2', 'Base: 8', 'Adj: +4',
                     'Change: -1.00%', 'Strike: Spot × 98.5%']:
            self.assertIn(part, text)
        self.assertEqual(len(text.splitlines()), 2)

    def test_rise_reduces_target(self):
        text = format_entry_summary(self.config, 700, 24, 1, [])
        self.assertIn('Adj: -2', text)
        self.assertIn('SP: 0/6 limit', text)

    def test_missing_values_not_presented_as_zero_adjustment(self):
        text = format_entry_summary(self.config, 700, 24, None, [])
        self.assertIn('N/A', text)
        self.assertNotIn('Adj: +0', text)
        for vxn in [None, 0, float('nan'), 25]:
            text = format_entry_summary(self.config, None, vxn, None, [])
            self.assertIn('VXN tier: N/A', text)

    def test_disabled_adjustments_and_missing_spot(self):
        entry = self.config['strategy']['entry']
        entry['dip_increase']['enabled'] = False
        entry['rise_reduction']['enabled'] = False
        text = format_entry_summary(self.config, None, 24, None, [])
        self.assertIn('SP: 0/8 limit', text)
        self.assertIn('Adj: +0', text)
        self.assertIn('Strike: Spot × 98.5%', text)
