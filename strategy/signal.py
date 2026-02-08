import logging
import math
from datetime import datetime

class SignalGenerator:
    def __init__(self, config):
        self.config = config
        self.logger = logging.getLogger(__name__)
        self.tiers = config['strategy']['entry']['tiers']
        self.close_config = config['strategy']['close']
        self.roll_config = config['strategy']['roll']

    def get_tier(self, vxn_value):
        """
        Determines the trading tier based on VXN value.
        Returns: dict with 'qty' and 'otm_pct'
        """
        for tier in self.tiers:
            # Handle open-ended ranges (e.g. 45+)
            vxn_min = tier.get('vxn_min', 0)
            vxn_max = tier.get('vxn_max', 9999)
            
            if vxn_min <= vxn_value < vxn_max:
                return tier
        
        # Default fallback (should not happen if config covers all ranges)
        self.logger.warning(f"No tier found for VXN={vxn_value}. Using default.")
        return self.tiers[0]

    def check_entry_signal(self, current_price, vxn_value, existing_positions):
        """
        Checks if we should open a NEW position.
        Returns: 
            None if no action.
            Dict {'action': 'OPEN', 'qty': int, 'strike': float, 'dte': int, 'context': dict} if actionable.
        """
        # Calculate current total quantity for QQQ Puts
        current_qty = sum(abs(pos.position) for pos in existing_positions)
        
        tier = self.get_tier(vxn_value)
        target_qty = tier['qty']
        
        # Logic: Only open if we are below the target quantity for this tier
        if current_qty >= target_qty:
            return None

        qty_to_open = target_qty - current_qty
        otm_pct = tier['otm_pct']
        
        # Calculate Target Strike
        # Put Strike = Current Price * (1 + otm_pct)
        raw_strike = current_price * (1 + otm_pct)
        
        if otm_pct < 0:
            target_strike = math.floor(raw_strike)
        else:
            target_strike = round(raw_strike)

        return {
            'action': 'OPEN',
            'qty': int(qty_to_open),
            'strike': target_strike,
            'dte': self.config['strategy']['entry']['dte'],
            'reason': f"VXN {vxn_value} -> Target {target_qty}x (Current {current_qty}x)",
            'context': {
                'vxn_value': vxn_value,
                'current_price': current_price,
                'target_strike': target_strike,
                'tier_otm_pct': otm_pct,
                'current_qty': current_qty,
                'target_qty': target_qty
            }
        }

    def check_exit_signal(self, position, current_price, current_delta, time_now):
        """
        Checks CLOSE or ROLL signals for an existing position.
        """
        entry_price = position['avgPrice']
        current_opt_price = position['marketPrice']
        strike = position['strike']
        
        if entry_price > 0:
            pnl_pct = (entry_price - current_opt_price) / entry_price
        else:
            pnl_pct = 0.0

        # CLOSE Condition 1: Take Profit
        tp_config = self.close_config['take_profit']
        if tp_config['enabled']:
            if pnl_pct >= tp_config['min_profit_pct'] and current_opt_price < tp_config['max_price']:
                return {
                    'action': 'CLOSE',
                    'reason': 'TAKE_PROFIT',
                    'context': {
                        'pnl_pct': round(pnl_pct, 4),
                        'current_opt_price': current_opt_price,
                        'entry_price': entry_price,
                        'tp_threshold': tp_config['min_profit_pct']
                    }
                }

        # CLOSE Condition 2: Stop Loss (Delta)
        sl_config = self.close_config['stop_loss']
        if sl_config['enabled']:
            if abs(current_delta) > sl_config['max_delta']:
                return {
                    'action': 'CLOSE',
                    'reason': 'STOP_LOSS_DELTA',
                    'context': {
                        'current_delta': round(current_delta, 4),
                        'sl_threshold': sl_config['max_delta']
                    }
                }

        # ROLL Logic
        roll_trigger = self.roll_config['trigger_itm_pct']
        
        if current_price < strike:
            itm_pct = (strike - current_price) / strike
            if itm_pct > roll_trigger:
                return {
                    'action': 'ROLL',
                    'reason': 'ITM_PROTECTION',
                    'context': {
                        'strike': strike,
                        'current_price': current_price,
                        'itm_pct': round(itm_pct, 4),
                        'roll_threshold': roll_trigger
                    }
                }
        
        return None # Hold
