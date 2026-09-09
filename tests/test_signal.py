import unittest
from unittest.mock import MagicMock
from datetime import datetime
from strategy.signal import SignalGenerator

class TestSignalGenerator(unittest.TestCase):
    def test_dip_uses_current_tier_strike_and_rule_dte(self):
        rule = {'drop_pct': 1, 'max_pos': 10, 'add_qty': 2, 'dte': 3,
                'otm_pct': -0.5}  # Legacy rule field must be ignored.
        for vxn, strike in [(19.99, 100), (20, 99), (25, 99)]:
            with self.subTest(vxn=vxn):
                signal = self.signal_gen.get_dip_sell_signal(100, vxn, rule, 2)
                self.assertEqual(signal['strike'], strike)
                self.assertEqual(signal['dte'], 3)
                self.assertEqual(signal['qty'], 2)

    def test_dip_combines_caps_and_stock_lots(self):
        self.config['strategy']['entry']['tiers'][0]['max_dip_sell_qty'] = 4
        self.config['strategy']['entry']['tiers'][1]['max_dip_sell_qty'] = 12
        rule = {'max_pos': 10}
        for vxn, stocks, cap in [(15, 0, 4), (25, 0, 10), (15, 2, 2),
                                  (15, 5, 0), (25, 2, 8)]:
            with self.subTest(vxn=vxn, stocks=stocks):
                self.assertEqual(self.signal_gen.get_dip_sell_limit(vxn, rule, stocks), cap)
        self.config['strategy']['entry']['tiers'][0]['max_dip_sell_qty'] = 0
        self.assertEqual(self.signal_gen.get_dip_sell_limit(15, rule), 0)

    def test_dip_legacy_missing_cap_preserves_rule_limit(self):
        self.assertEqual(self.signal_gen.get_dip_sell_limit(15, {'max_pos': 10}, 2), 8)

    def setUp(self):
        # Base Config for testing
        self.config = {
            'strategy': {
                'entry': {
                    'dte': 4,
                    'tiers': [
                        {'vxn_min': 0, 'vxn_max': 20, 'qty': 1, 'otm_pct': 0.0},
                        {'vxn_min': 20, 'vxn_max': 30, 'qty': 2, 'otm_pct': -0.01},
                    ]
                },
                'roll': {'trigger_itm_pct': 0.01},
                'close': {
                    'take_profit': {'enabled': True, 'min_profit_pct': 0.9, 'max_price': 0.3},
                    'stop_loss': {'enabled': True, 'max_delta': 0.85}
                }
            }
        }
        self.signal_gen = SignalGenerator(self.config)

    def test_entry_signal_tier_1(self):
        """Test entry logic for low VXN (Tier 1)."""
        # VXN=15, Price=100. Should buy 1 lot @ 100 Strike (0% OTM)
        signal = self.signal_gen.check_entry_signal(current_price=100, vxn_value=15, existing_positions=[])
        
        self.assertIsNotNone(signal)
        self.assertEqual(signal['action'], 'OPEN')
        self.assertEqual(signal['qty'], 1)
        self.assertEqual(signal['strike'], 100) # 100 * 1.0

    def test_entry_signal_tier_2(self):
        """Test entry logic for med VXN (Tier 2)."""
        # VXN=25, Price=100. Should buy 2 lots @ 99 Strike (-1% OTM)
        signal = self.signal_gen.check_entry_signal(current_price=100, vxn_value=25, existing_positions=[])
        
        self.assertIsNotNone(signal)
        self.assertEqual(signal['qty'], 2)
        self.assertEqual(signal['strike'], 99) # 100 * 0.99

    def test_entry_signal_tier_1_fill(self):
        """Test partial fill logic."""
        # VXN=25 (Tier 2, Target=2). Position=1. Should buy 1 more.
        
        # Mock Position Object
        from unittest.mock import MagicMock
        pos = MagicMock()
        pos.position = -1 # Short 1
        
        signal = self.signal_gen.check_entry_signal(current_price=100, vxn_value=25, existing_positions=[pos])
        
        self.assertIsNotNone(signal)
        self.assertEqual(signal['qty'], 1) # 2 - 1 = 1
        self.assertEqual(signal['strike'], 99)

    def test_no_entry_if_full_position(self):
        """Should not open if already at target qty."""
        # VXN=25 (Tier 2, Target=2). Position=2. Should do nothing.
        
        pos1 = MagicMock()
        pos1.position = -2
        
        signal = self.signal_gen.check_entry_signal(100, 25, existing_positions=[pos1])
        self.assertIsNone(signal)

    def test_take_profit(self):
        """Test Take Profit Logic (Profit > 90% and Price < 0.3)."""
        # Sold @ 1.00, Now @ 0.05. Profit = 95%. Price < 0.3. -> CLOSE
        pos = {'avgPrice': 1.00, 'marketPrice': 0.05, 'strike': 100, 'expiry': '20231215'}
        
        signal = self.signal_gen.check_exit_signal(pos, current_price=105, current_delta=-0.01, time_now=datetime.now())
        
        self.assertIsNotNone(signal)
        self.assertEqual(signal['action'], 'CLOSE')
        self.assertEqual(signal['reason'], 'TAKE_PROFIT')

    def test_stop_loss_delta(self):
        """Test Stop Loss on high Delta."""
        # Delta = -0.90 (abs > 0.85). -> CLOSE
        pos = {'avgPrice': 1.00, 'marketPrice': 5.00, 'strike': 100, 'expiry': '20231215'}
        
        signal = self.signal_gen.check_exit_signal(pos, current_price=95, current_delta=-0.90, time_now=datetime.now())
        
        self.assertIsNotNone(signal)
        self.assertEqual(signal['action'], 'CLOSE')
        self.assertEqual(signal['reason'], 'STOP_LOSS_DELTA')



    def test_entry_signal_with_stock_lots(self):
        """Test entry logic adjusts target qty when holding stock."""
        # Target = 2. Stock lots = 1. Remaining target should be 2 - 1 = 1.
        # Position = 0. Should open 1 option.
        signal = self.signal_gen.check_entry_signal(
            current_price=100, vxn_value=25, existing_positions=[], current_stock_lots=1
        )
        self.assertIsNotNone(signal)
        self.assertEqual(signal['qty'], 1)
        self.assertEqual(signal['strike'], 99)

        # Target = 2. Stock lots = 2. Remaining target = 0.
        # Should not open.
        signal_none = self.signal_gen.check_entry_signal(
            current_price=100, vxn_value=25, existing_positions=[], current_stock_lots=2
        )
        self.assertIsNone(signal_none)

    def test_protective_long_put_does_not_consume_short_capacity(self):
        """A long protection leg must not be counted as short-put exposure."""
        short_put = MagicMock()
        short_put.position = -1
        protective_put = MagicMock()
        protective_put.position = 1

        signal = self.signal_gen.check_entry_signal(
            current_price=100,
            vxn_value=25,
            existing_positions=[short_put, protective_put],
        )

        self.assertIsNotNone(signal)
        self.assertEqual(signal['qty'], 1)
        self.assertEqual(signal['context']['current_qty'], 1)

    def test_entry_signal_protection(self):
        """Test entry signal includes long_strike when protection is enabled and VXN >= threshold."""
        self.config['strategy']['entry']['protection'] = {
            'enabled': True,
            'vxn_threshold': 20.0,
            'otm_pct': -0.06
        }
        signal_gen = SignalGenerator(self.config)
        
        # VXN=25 >= 20. Price=100. Short Strike=99 (-1%), Long Protection Strike=94 (-6%)
        signal = signal_gen.check_entry_signal(current_price=100, vxn_value=25, existing_positions=[])
        self.assertIsNotNone(signal)
        self.assertEqual(signal['strike'], 99)
        self.assertEqual(signal['long_strike'], 94) # round(100 * 0.94)

if __name__ == '__main__':
    unittest.main()
