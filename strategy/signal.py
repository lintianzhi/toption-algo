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
        """
        for tier in self.tiers:
            vxn_min = tier.get('vxn_min', 0)
            vxn_max = tier.get('vxn_max', 9999)
            
            if vxn_min <= vxn_value < vxn_max:
                return tier
        
        self.logger.warning(f"No tier found for VXN={vxn_value}. Using default.")
        return self.tiers[0]

    def get_dip_sell_signal(self, current_price, vxn_value, rule):
        """
        Generates signal for Dip Sell Put rule.
        Uses rule-specific OTM percentage and DTE.
        """
        # Calculate Strike: Current Price * (1 + otm_pct)
        otm_pct = rule.get('otm_pct', -0.05) 
        target_strike = round(current_price * (1 + otm_pct))
        
        # Get DTE: Use rule's DTE or fallback to global entry DTE
        rule_dte = rule.get('dte')
        if rule_dte is None:
            rule_dte = self.config['strategy']['entry']['dte']
        
        return {
            'action': 'OPEN',
            'qty': rule['add_qty'],
            'strike': target_strike,
            'dte': rule_dte,
            'reason': f"DIP SELL: Drop {rule['drop_pct']}% (Target {otm_pct*100:.1f}% OTM, {rule_dte} DTE)",
            'context': {
                'drop_pct': rule['drop_pct'],
                'add_qty': rule['add_qty'],
                'target_strike': target_strike,
                'otm_pct': otm_pct,
                'dte': rule_dte
            }
        }

    def check_entry_signal(self, current_price, vxn_value, existing_positions):
        """
        Checks if we should open a NEW position.
        """
        current_qty = 0
        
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
        current_qty = sum(abs(p.position) for p in existing_positions)
        
        if current_qty >= target_qty:
            return None

        qty_to_open = target_qty - current_qty
        otm_pct = tier_info['otm_pct']
        
        target_strike_raw = current_price * (1 + otm_pct)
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

        # Debug: Check if we are handling a 0DTE option
        if expiry_str == today_str:
            if not market_close_time:
                self.logger.warning(f"0DTE Detected ({expiry_str}) but Market Close Time missing! Cannot execute Time Exit.")
            elif time_exit_config.get('enabled'):
                mins_before = time_exit_config.get('minutes_before_close', 15)
                
                # Calculate Deadline
                close_dt = datetime.combine(time_now.date(), market_close_time)
                if time_now.tzinfo:
                    close_dt = close_dt.replace(tzinfo=time_now.tzinfo)
                    
                deadline_dt = close_dt - timedelta(minutes=mins_before)
                
                # Check Time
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
                else:
                    # Log countdown every once in a while (or rely on debug level)
                    self.logger.debug(f"0DTE Monitor: Now {time_now.time()} < Deadline {deadline_dt.time()}")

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
