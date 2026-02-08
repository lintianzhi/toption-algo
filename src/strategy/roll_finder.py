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
        while ticker.ask != ticker.ask: # Wait for data
            await asyncio.sleep(0.1)
        close_cost = ticker.ask
        
        if close_cost <= 0:
            self.logger.warning(f"Invalid close cost for {current_contract.localSymbol}: {close_cost}")
            return None

        self.logger.info(f"Looking for Roll. Cost to Close: {close_cost}. Target Credit: {target_credit}")

        # 2. Iterate through future expirations
        # Start from current expiry + 7 days, up to max_days_out
        current_expiry = datetime.strptime(current_contract.lastTradeDateOrContractMonth, '%Y%m%d')
        max_days = self.config['strategy']['roll']['max_days_out']
        
        # Get Option Params to find available expiries
        chains = await self.feed.ib.reqSecDefOptParamsAsync(
            current_contract.symbol, '', current_contract.secType, current_contract.conId)
        
        smart_chains = [c for c in chains if c.exchange == 'SMART']
        if not smart_chains:
            return None
        chain = smart_chains[0] # Assume main chain
        
        candidates = []
        
        for exp in sorted(chain.expirations):
            exp_date = datetime.strptime(exp, '%Y%m%d')
            days_diff = (exp_date - current_expiry).days
            
            if 7 <= days_diff <= max_days: # Look for rolls 1-4 weeks out
                # Get chain for this expiry
                # We only need Puts with Strike <= Current Strike
                strikes = [k for k in chain.strikes if k <= current_contract.strike]
                # Filter strikes to be reasonably close (e.g. within 10%) to save requests
                strikes = [k for k in strikes if k > current_contract.strike * 0.9]
                
                # Request market data for these candidates
                # Note: This can be slow if too many strikes. 
                # Optimization: Binary search or check ATM/OTM first?
                # For now, check top 5 strikes below current strike
                top_strikes = sorted(strikes, reverse=True)[:5] 
                
                for strike in top_strikes:
                    # Construct contract
                    from ib_insync import Option
                    candidate = Option(current_contract.symbol, exp, strike, 'P', 'SMART')
                    await self.feed.ib.qualifyContractsAsync(candidate)
                    
                    # Get Bid Price (Sell to Open)
                    cand_ticker = self.feed.ib.reqMktData(candidate, '', False, False)
                    # Wait briefly for data
                    await asyncio.sleep(0.2) 
                    new_premium = cand_ticker.bid
                    
                    if new_premium > 0:
                        net_credit = new_premium - close_cost
                        if net_credit >= target_credit:
                            self.logger.info(f"Found Candidate: {candidate.localSymbol} (Bid: {new_premium}, Net: {net_credit:.2f})")
                            candidates.append((candidate, net_credit))
        
        if not candidates:
            self.logger.warning("No suitable roll candidate found (Credit condition not met).")
            return None

        # 3. Select Best Candidate
        # Strategy: "Find ATM option... not pay extra money"
        # We want the one with Lowest Strike that still gives Credit? 
        # Or Highest Credit at same Strike?
        # User said: "Prioritize Credit" but also "Drop Strike > 1%... roll".
        # Usually, best defensive roll is: Lowest possible strike for Even/Small Credit.
        
        # Sort by Strike (Ascending), then Credit (Descending)
        # We want lowest strike. If strikes equal, max credit.
        best_roll = sorted(candidates, key=lambda x: (x[0].strike, -x[1]))[0]
        
        return best_roll[0]
