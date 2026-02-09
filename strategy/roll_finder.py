import logging
import asyncio
from datetime import datetime, timedelta

class RollFinder:
    def __init__(self, data_feed, config):
        self.feed = data_feed
        self.config = config
        self.logger = logging.getLogger(__name__)

    async def find_best_roll(self, current_contract, current_price, target_credit=0.0):
        """
        Finds the best contract to roll into.
        Criteria:
        1. Expiration: Further out (e.g. +7 days to +30 days).
        2. Strike: Lower or equal to current strike.
        3. Premium: New Premium >= Current Cost + Target Credit.
        """
        # 1. Get cost to close current position
        # We need Ask price to Buy to Close
        ticker = self.feed.ib.reqMktData(current_contract, '', False, False)
        start_time = datetime.now()
        while ticker.ask != ticker.ask: # Wait for data (NaN check)
            if (datetime.now() - start_time).seconds > 5:
                self.logger.warning(f"Timeout waiting for price on {current_contract.localSymbol}")
                return None
            await asyncio.sleep(0.1)
        
        close_cost = ticker.ask
        
        if close_cost <= 0:
            self.logger.warning(f"Invalid close cost for {current_contract.localSymbol}: {close_cost}")
            # If market data is bad, maybe assume mid or last?
            # For safety, abort roll.
            return None

        self.logger.info(f"Looking for Roll. Cost to Close: {close_cost}. Target Credit: {target_credit}")

        # 2. Iterate through future expirations
        # Strategy for Daily Options (QQQ/SPY):
        # Scan DAY BY DAY from current expiry + 1 day up to max_days_out.
        # We want the NEAREST valid roll that gives credit.
        
        try:
            current_expiry = datetime.strptime(current_contract.lastTradeDateOrContractMonth, '%Y%m%d')
        except ValueError:
             self.logger.error(f"Invalid expiry format: {current_contract.lastTradeDateOrContractMonth}")
             return None

        max_days = self.config['strategy']['roll']['max_days_out']
        # Start scanning from tomorrow relative to current expiry
        # (Usually we roll forward, not backward)
        start_scan_date = current_expiry + timedelta(days=1)
        
        candidates = []
        
        # Scan loop: check each day for max_days
        for i in range(max_days):
            target_date = start_scan_date + timedelta(days=i)
            
            # Optimization: Skip Weekends (Saturday=5, Sunday=6)
            # IBKR will return Error 200 for these anyway, so save the network call and log noise.
            if target_date.weekday() >= 5:
                continue
                
            target_str = target_date.strftime('%Y%m%d')
            
            # Fetch ALL puts for this date directly (Wildcard)
            # This avoids "missing chain" issues for Dailies.
            
            from ib_insync import Option # Ensure Option is imported locally or globally
            wildcard = Option(self.feed.underlying_symbol, target_str, 0, 'P', self.config['symbol']['exchange'])
            details = await self.feed.ib.reqContractDetailsAsync(wildcard)
            
            if not details:
                continue # No options for this date (e.g. weekend/holiday)
                
            # Filter contracts for this date
            # Strategy: Prioritize ATM/OTM relative to CURRENT SPOT PRICE.
            # We want to roll our ITM position to a new position that is ideally ATM or OTM,
            # clearing the risk, provided we can do it for a Credit.
            
            # Candidates: Strikes <= Current Spot Price (OTM Puts)
            # We allow strikes slightly above spot (ITM) only if we can't get credit otherwise?
            # User instruction: "Look at daily ATM options".
            # So we focus on strikes around Spot Price.
            
            # Let's collect all strikes <= Spot Price * 1.02 (Allow slight ITM)
            # And definitely <= Current Strike (We don't want to roll UP into deeper ITM)
            
            daily_candidates = []
            max_allowed_strike = min(current_contract.strike, current_price * 1.02) # Cap at current strike or slightly ITM
            
            for d in details:
                c = d.contract
                # Filter: Strike must be safe (<= max_allowed) AND reasonable (> 80% spot)
                if c.strike <= max_allowed_strike and c.strike > current_price * 0.8:
                    daily_candidates.append(c)
            
            # Sort descending: Highest Strike (Closest to ATM/ITM) first.
            # This maximizes Premium. We want the highest strike that still gives a credit.
            daily_candidates.sort(key=lambda x: x.strike, reverse=True)
            
            # Check top 10 strikes
            for cand in daily_candidates[:10]:
                # Qualify/Fix Exchange
                cand.exchange = self.config['symbol']['exchange']
                
                # Get Market Data
                cand_ticker = self.feed.ib.reqMktData(cand, '', False, False)
                
                w_start = datetime.now()
                while cand_ticker.bid != cand_ticker.bid:
                        if (datetime.now() - w_start).seconds > 1: # Fast timeout for scanning
                            break
                        await asyncio.sleep(0.1)
                
                new_premium = cand_ticker.bid
                if new_premium and new_premium > 0:
                    net_credit = new_premium - close_cost
                    
                    if net_credit >= target_credit:
                        # FOUND ONE! 
                        # Since we iterate days from nearest to furthest, and strikes from highest to lowest,
                        # the first match we find is locally optimal (Nearest date, Highest strike, Good credit).
                        self.logger.info(f"Found Roll Candidate: {cand.localSymbol} (Date: {target_str}, Credit: {net_credit:.2f})")
                        return cand
        
        self.logger.warning("No suitable roll candidate found in next 30 days.")
        return None
