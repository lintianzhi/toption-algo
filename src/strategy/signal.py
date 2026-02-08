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
            Dict {'action': 'OPEN', 'qty': int, 'strike': float, 'dte': int} if actionable.
        """
        # 1. Check if we already have positions (Simple logic: Max 1 active strategy per account for now?)
        # Strategy implies "add 2 hands" at different VXN levels. 
        # If we interpret "tiers" as states, we should check if we are *under-positioned* for current VXN.
        # But simpler start: If no position, open based on current VXN.
        
        if existing_positions:
            # For this MVP, we assume we manage one "basket" of trades.
            # If we already have a position, we skip entry and look for adjustments (Rolls).
            # (To support multi-tier adding, we'd need more complex position tracking)
            return None

        tier = self.get_tier(vxn_value)
        qty = tier['qty']
        otm_pct = tier['otm_pct']
        
        # Calculate Target Strike
        # Put Strike = Current Price * (1 + otm_pct)  (otm_pct is negative, e.g., -0.01)
        # Round to nearest 0.5 or 1.0? QQQ strikes are usually 0.5 or 1.
        raw_strike = current_price * (1 + otm_pct)
        target_strike = round(raw_strike) # Simple rounding. 
        # Better: math.floor(raw_strike) for PUT to ensure it's at least that OTM?
        # Strategy says "OTM -1%", implying <= 99% of price.
        if otm_pct < 0:
            target_strike = math.floor(raw_strike)
        else:
            target_strike = round(raw_strike)

        return {
            'action': 'OPEN',
            'qty': qty,
            'strike': target_strike,
            'dte': self.config['strategy']['entry']['dte']
        }

    def check_exit_signal(self, position, current_price, current_delta, time_now):
        """
        Checks CLOSE or ROLL signals for an existing position.
        position: Object/Dict with 'avgPrice', 'marketPrice', 'strike', 'expiry', 'delta'
        """
        # 1. Check CLOSE (Take Profit / Stop Loss / Time)
        
        # Calculate Unrealized PnL %
        # Short position: Profit = (Entry Price - Current Price) / Entry Price
        # e.g. Sold @ 1.00, Now 0.10 -> (1 - 0.1)/1 = 0.90 (90%)
        entry_price = position['avgPrice']
        current_opt_price = position['marketPrice']
        
        if entry_price > 0:
            pnl_pct = (entry_price - current_opt_price) / entry_price
        else:
            pnl_pct = 0.0

        # CLOSE Condition 1: Take Profit (90% AND Price < 0.3)
        tp_config = self.close_config['take_profit']
        if tp_config['enabled']:
            if pnl_pct >= tp_config['min_profit_pct'] and current_opt_price < tp_config['max_price']:
                return {'action': 'CLOSE', 'reason': 'TAKE_PROFIT'}

        # CLOSE Condition 2: Stop Loss (Delta > 0.85)
        # Strategy says: abs(delta) > 0.85
        sl_config = self.close_config['stop_loss']
        if sl_config['enabled']:
            if abs(current_delta) > sl_config['max_delta']:
                # Wait, before Stop Loss, we might want to ROLL?
                # Strategy: "When price drops below strike > 1%, roll"
                pass 

        # ROLL Logic
        # "Price drops below strike > 1%" -> (Strike - Current) / Strike > 0.01?
        # Or Current < Strike * 0.99?
        roll_trigger = self.roll_config['trigger_itm_pct']
        strike = position['strike']
        
        # If Put is ITM (Price < Strike)
        if current_price < strike:
            itm_pct = (strike - current_price) / strike
            if itm_pct > roll_trigger:
                return {'action': 'ROLL', 'reason': 'ITM_PROTECTION'}

        # CLOSE Condition 3: Time (Before expiration)
        # Check if today is expiration day
        # expiry_date = datetime.strptime(position['expiry'], '%Y%m%d')
        # if expiry_date.date() == time_now.date():
        #     if time_now.hour >= 15: # 1 hour before close
        #         return {'action': 'CLOSE', 'reason': 'EXPIRY_TIME'}
        
        return None # Hold

