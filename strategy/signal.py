import logging
import math
from datetime import datetime, timedelta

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
        # Calculate current total quantity for underlying Puts
        current_qty = 0
        
        # Determine current tier based on VXN
        tier_info = None
        for tier in self.tiers:
            vxn_min = tier['vxn_min']
            vxn_max = tier['vxn_max']
            if vxn_min <= vxn_value < vxn_max:
                tier_info = tier
                break
        
        if not tier_info:
            self.logger.warning(f"No tier found for VXN={vxn_value}. Using default.")
            tier_info = self.tiers[0]
            
        target_qty = tier_info['qty']
        
        # Calculate current open positions
        # Assuming existing_positions contains only relevant OPT positions
        current_qty = sum(abs(p.position) for p in existing_positions)
        
        # Logic: Only open if we are below the target quantity for this tier
        if current_qty >= target_qty:
            return None

        qty_to_open = target_qty - current_qty
        otm_pct = tier_info['otm_pct']
        
        # Calculate Target Strike
        # Put Strike = Current Price * (1 + otm_pct)
        # For Puts, otm_pct should be negative (e.g. -0.05 for 5% OTM)
        target_strike_raw = current_price * (1 + otm_pct)
        
        # Round strike to nearest integer (or 0.5? strict integer for QQQ is common)
        # IBKR strikes are usually 0.5 or 1.0 increments. Let's round to nearest 1.
        target_strike = round(target_strike_raw)
        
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

    def check_exit_signal(self, position, current_price, current_delta, time_now, market_close_time=None):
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

        # CLOSE Condition 3: Time Exit (Relative to Close)
        # ONLY apply to positions expiring TODAY (0DTE)
        time_exit_config = self.close_config.get('time_exit', {})
        expiry_str = position.get('expiry', '')
        today_str = time_now.strftime('%Y%m%d')

        if time_exit_config.get('enabled') and market_close_time and expiry_str == today_str:
            mins_before = time_exit_config.get('minutes_before_close', 15)
            
            # Combine date from time_now with market_close_time
            close_dt = datetime.combine(time_now.date(), market_close_time)
            
            # Ensure timezone awareness matches time_now
            if time_now.tzinfo:
                close_dt = close_dt.replace(tzinfo=time_now.tzinfo)
                
            deadline_dt = close_dt - timedelta(minutes=mins_before)
            
            if time_now >= deadline_dt:
                return {
                    'action': 'CLOSE',
                    'reason': 'TIME_EXIT_0DTE',
                    'context': {
                        'time_now': str(time_now.time()),
                        'deadline': str(deadline_dt.time()),
                        'minutes_before_close': mins_before,
                        'expiry': expiry_str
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
