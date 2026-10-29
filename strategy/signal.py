import logging
import math
from strategy.entry_policy import rise_reduction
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

    def get_dip_sell_limit(self, vxn_value, rule, current_stock_lots=0):
        """Combined total position cap, including stock lots as before."""
        tier = self.get_tier(vxn_value)
        cap = min(rule['max_pos'], tier.get('max_dip_sell_qty', rule['max_pos']))
        return max(0, cap - current_stock_lots)

    def get_dip_sell_signal(self, current_price, vxn_value, rule, add_qty):
        """
        Generates signal for Dip Sell Put rule.
        Uses volatility-tier OTM percentage and rule-specific DTE.
        """
        # Calculate Strike: Current Price * (1 + otm_pct)
        tier = self.get_tier(vxn_value)
        otm_pct = tier['otm_pct']
        target_strike = round(current_price * (1 + otm_pct))
        
        # Get DTE: Use rule's DTE or fallback to global entry DTE
        rule_dte = rule.get('dte')
        if rule_dte is None:
            rule_dte = self.config['strategy']['entry']['dte']

        # Protection Long Put (Bull Put Spread) Check
        long_strike = None
        protection_cfg = self.config['strategy']['entry'].get('protection', {})
        if protection_cfg.get('enabled', False):
            vxn_threshold = protection_cfg.get('vxn_threshold', 30.0)
            if vxn_value >= vxn_threshold:
                protection_otm = protection_cfg.get('otm_pct', -0.06)
                long_strike = round(current_price * (1 + protection_otm))

        signal_reason = f"DIP SELL: Drop {rule['drop_pct']}% (Target {otm_pct*100:.1f}% OTM, {rule_dte} DTE)"
        if long_strike:
            signal_reason += f" [Spread Protection Long Put Strike {long_strike}]"
        
        return {
            'action': 'OPEN',
            'qty': add_qty,
            'strike': target_strike,
            'long_strike': long_strike,
            'dte': rule_dte,
            'reason': signal_reason,
            'context': {
                'drop_pct': rule['drop_pct'],
                'add_qty': add_qty,
                'target_strike': target_strike,
                'long_strike': long_strike,
                'otm_pct': otm_pct,
                'vxn_value': vxn_value,
                'max_dip_sell_qty': tier.get('max_dip_sell_qty', rule['max_pos']),
                'dte': rule_dte
            }
        }

    def check_entry_signal(self, current_price, vxn_value, existing_positions,
                           current_stock_lots=0, daily_change_pct=None, pending_qty=0):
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
        reduction = rise_reduction(
            self.config['strategy']['entry'].get('rise_reduction', {}), daily_change_pct
        )
        if reduction is None:
            self.logger.warning('Entry skipped: current price/previous close unavailable.')
            return None
        adjusted_target_qty = max(0, target_qty - reduction - current_stock_lots)
        # Only short positions consume short-put capacity. Protective long puts
        # must not reduce or inflate the strategy's target short quantity.
        current_qty = sum(abs(p.position) for p in existing_positions if p.position < 0)
        
        if current_qty + pending_qty >= adjusted_target_qty:
            return None

        qty_to_open = adjusted_target_qty - current_qty - pending_qty
        otm_pct = tier_info['otm_pct']
        
        target_strike_raw = current_price * (1 + otm_pct)
        target_strike = round(target_strike_raw)
        
        # Protection Long Put (Bull Put Spread) Check
        long_strike = None
        protection_cfg = self.config['strategy']['entry'].get('protection', {})
        if protection_cfg.get('enabled', False):
            vxn_threshold = protection_cfg.get('vxn_threshold', 30.0)
            if vxn_value >= vxn_threshold:
                protection_otm = protection_cfg.get('otm_pct', -0.06)
                long_strike = round(current_price * (1 + protection_otm))

        signal_reason = f"VXN {vxn_value} -> Target {target_qty}x, Change {daily_change_pct}%, Reduce {reduction}x, AdjTarget {adjusted_target_qty}x (Current {current_qty}x, Stock {current_stock_lots}x, Pending {pending_qty}x)"
        if long_strike:
            signal_reason += f" [Spread Protection Long Put Strike {long_strike}]"

        return {
            'action': 'OPEN',
            'qty': int(qty_to_open),
            'strike': target_strike,
            'long_strike': long_strike,
            'dte': self.config['strategy']['entry']['dte'],
            'reason': signal_reason,
            'context': {
                'vxn_value': vxn_value,
                'current_price': current_price,
                'target_strike': target_strike,
                'long_strike': long_strike,
                'tier_otm_pct': otm_pct,
                'current_qty': current_qty,
                'target_qty': target_qty,
                'daily_change_pct': daily_change_pct,
                'rise_reduce_qty': reduction,
                'pending_qty': pending_qty,
                'current_stock_lots': current_stock_lots,
                'adjusted_target_qty': adjusted_target_qty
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

        return None # Hold
