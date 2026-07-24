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

        allow_debit = self.config['strategy']['roll'].get('allow_debit', 0.0)
        effective_min_credit = target_credit - abs(allow_debit)
        self.logger.info(f"Looking for Roll. Cost to Close: {close_cost}. Target Credit: {target_credit} (Allow Debit: {allow_debit}, Min Credit: {effective_min_credit:.2f})")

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
        
        today = datetime.now().date()
        
        # Calculate search window
        # Start: max(tomorrow, current_expiry + 1)
        # End: today + 30
        
        start_date = max(today + timedelta(days=1), current_expiry.date() + timedelta(days=1))
        end_date = today + timedelta(days=max_days)
        
        # Calculate days count for loop
        days_to_scan = (end_date - start_date).days
        
        if days_to_scan <= 0:
            self.logger.warning(f"Roll window exhausted. Current expiry {current_expiry.date()} is beyond max horizon {end_date}.")
            return None
        
        candidates = []
        
        # Scan loop
        for i in range(days_to_scan + 1): # +1 to include end_date
            target_date = start_date + timedelta(days=i)
            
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
            # Strategy: STRICTLY target ATM or OTM Puts relative to SPOT PRICE.
            # We must NOT roll into a new ITM position. The goal is to reduce risk.
            # So Candidate Strike <= Current Spot Price.
            
            # Candidates: Strikes <= Current Spot Price (OTM Puts)
            # And definitely <= Current Strike (Rolling down or same)
            
            daily_candidates = []
            # Max allowable strike is the current Spot Price (ATM) or Current Strike, whichever is lower?
            # Actually, if we are deep ITM, we WANT to roll down to Spot.
            # So max strike is Spot Price.
            # But we also shouldn't roll UP if we were already OTM (unlikely for a roll logic).
            # Let's just say: Strike <= Spot Price.
            
            max_allowed_strike = current_price # Strict ATM/OTM cap
            
            for d in details:
                c = d.contract
                # Filter: Strike must be OTM (<= Spot) AND reasonable (> 80% spot)
                if c.strike <= max_allowed_strike and c.strike > current_price * 0.8:
                    daily_candidates.append(c)
            
            # Sort descending: Highest Strike (Closest to ATM) first.
            # This maximizes Premium. We want the highest strike that is still OTM/ATM.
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
                    
                    if net_credit >= effective_min_credit:
                        # FOUND ONE! 
                        # Since we iterate days from nearest to furthest, and strikes from highest to lowest,
                        # the first match we find is locally optimal (Nearest date, Highest strike, Good credit).
                        self.logger.info(f"Found Roll Candidate: {cand.localSymbol} (Date: {target_str}, Credit: {net_credit:.2f})")
                        return cand
        
        self.logger.warning("No suitable roll candidate found in next 30 days.")
        return None
