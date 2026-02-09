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
        # Start from current expiry + 7 days, up to max_days_out
        try:
            current_expiry = datetime.strptime(current_contract.lastTradeDateOrContractMonth, '%Y%m%d')
        except ValueError:
             # Handle rare cases where format might be YYYYMMDD without day? Or different?
             self.logger.error(f"Invalid expiry format: {current_contract.lastTradeDateOrContractMonth}")
             return None

        max_days = self.config['strategy']['roll']['max_days_out']
        
        # Get Option Params to find available expiries
        # IMPORTANT: Use the underlying contract from DataFeed, not the option contract itself
        # reqSecDefOptParamsAsync needs underlying info
        underlying = self.feed.underlying_contract
        self.feed.ib.qualifyContracts(underlying) # ensure conId is set

        chains = await self.feed.ib.reqSecDefOptParamsAsync(
            underlying.symbol, '', underlying.secType, underlying.conId)
        
        exchange = self.config['symbol']['exchange']
        smart_chains = [c for c in chains if c.exchange == exchange]
        if not smart_chains:
             smart_chains = [c for c in chains if c.exchange == 'SMART']
             
        if not smart_chains:
            self.logger.warning(f"No option chains found for {underlying.symbol}")
            return None
            
        chain = smart_chains[0] # Assume main chain
        
        candidates = []
        
        for exp in sorted(chain.expirations):
            try:
                exp_date = datetime.strptime(exp, '%Y%m%d')
                days_diff = (exp_date - current_expiry).days
                
                if 7 <= days_diff <= max_days: # Look for rolls 1-4 weeks out
                    # Get chain for this expiry
                    # We only need Puts with Strike <= Current Strike
                    strikes = [k for k in chain.strikes if k <= current_contract.strike]
                    # Filter strikes to be reasonably close (e.g. within 10%) to save requests
                    strikes = [k for k in strikes if k > current_contract.strike * 0.9]
                    
                    # Request market data for these candidates
                    # Optimization: Check top 5 strikes below current strike (highest strikes <= current)
                    top_strikes = sorted(strikes, reverse=True)[:5] 
                    
                    for strike in top_strikes:
                        # Construct contract
                        from ib_insync import Option
                        candidate = Option(underlying.symbol, exp, strike, 'P', exchange)
                        
                        # Use wildcard qualification to find the real contract conId first
                        # Because constructed Option might have missing fields causing 321
                        # But qualifyContractsAsync is usually good. 
                        # The problem is candidate[0] from qualify returns the Qualified Contract.
                        # Let's ensure exchange is explicit.
                        
                        contracts = await self.feed.ib.qualifyContractsAsync(candidate)
                        if not contracts:
                             continue
                        candidate = contracts[0]
                        candidate.exchange = exchange # Force SMART again just in case qualify overwrote it with primary
                        
                        # Get Bid Price (Sell to Open)
                        cand_ticker = self.feed.ib.reqMktData(candidate, '', False, False)
                        
                        # Wait briefly for data
                        # Parallel wait optimization possible here?
                        # For simplicity, sequential with timeout
                        w_start = datetime.now()
                        while cand_ticker.bid != cand_ticker.bid:
                             if (datetime.now() - w_start).seconds > 2:
                                 break
                             await asyncio.sleep(0.1)
                        
                        new_premium = cand_ticker.bid
                        
                        # If invalid bid, skip
                        if new_premium != new_premium or new_premium <= 0:
                             continue
                        
                        net_credit = new_premium - close_cost
                        if net_credit >= target_credit:
                            # self.logger.info(f"Found Candidate: {candidate.localSymbol} (Bid: {new_premium}, Net: {net_credit:.2f})")
                            candidates.append((candidate, net_credit))
            except ValueError:
                continue
        
        if not candidates:
            self.logger.warning("No suitable roll candidate found (Credit condition not met).")
            return None

        # 3. Select Best Candidate
        # Strategy: Prefer safer strike (lower) if credit is positive.
        # Candidates are tuples (contract, credit)
        # Sort by Strike (Ascending) -> Lowest Strike first
        # Then by Credit (Descending) -> Highest Credit second
        
        # We want the lowest possible strike that meets the credit requirement.
        best_roll = sorted(candidates, key=lambda x: (x[0].strike, -x[1]))[0]
        
        self.logger.info(f"Best Roll Selected: {best_roll[0].localSymbol} (Strike: {best_roll[0].strike}, Credit: {best_roll[1]:.2f})")
        return best_roll[0]
