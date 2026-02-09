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
                    # Filter for strikes relative to current underlying price (ATM/OTM)
                    # Strategy: We want to roll to a strike that is <= Current Strike AND Ideally ATM or OTM relative to spot.
                    # But most importantly, we need Credit.
                    
                    # 1. Start with strikes <= current_strike (Defensive Roll)
                    # 2. Also consider strikes near current spot price (ATM) if current_strike is deep ITM.
                    #    (Rolling up/down to ATM might be better liquidity, but rolling ITM -> ATM is usually debit. 
                    #     We stick to <= current_strike for safety, but prioritize those closest to ATM).
                    
                    # Candidates: All strikes in chain <= current_contract.strike
                    valid_strikes = [k for k in chain.strikes if k <= current_contract.strike]
                    
                    # Optimization: We only care about strikes that are somewhat close to ATM or current strike.
                    # Don't scan deep deep OTM puts (which have 0 premium).
                    # Filter: Strike > 80% of current spot price
                    valid_strikes = [k for k in valid_strikes if k > current_price * 0.8]
                    
                    # Sort strikes descending (Highest first -> Closest to ATM/ITM -> Highest Premium)
                    # We want the highest strike that gives us a credit.
                    valid_strikes.sort(reverse=True)
                    
                    # Check top 10 strikes
                    for strike in valid_strikes[:10]:
                        # Construct contract
                        from ib_insync import Option
                        candidate = Option(underlying.symbol, exp, strike, 'P', exchange)
                        
                        contracts = await self.feed.ib.qualifyContractsAsync(candidate)
                        if not contracts:
                             continue
                        candidate = contracts[0]
                        candidate.exchange = exchange 
                        
                        # Get Bid Price
                        cand_ticker = self.feed.ib.reqMktData(candidate, '', False, False)
                        
                        # Wait loop
                        w_start = datetime.now()
                        while cand_ticker.bid != cand_ticker.bid:
                             if (datetime.now() - w_start).seconds > 2:
                                 break
                             await asyncio.sleep(0.1)
                        
                        new_premium = cand_ticker.bid
                        
                        if new_premium != new_premium or new_premium <= 0:
                             continue
                        
                        net_credit = new_premium - close_cost
                        
                        # We are looking for ANY credit >= 0 (even flat roll is okay if it buys time)
                        # or slightly negative if configured? (No, config says target_credit=0.0)
                        
                        if net_credit >= target_credit:
                            # self.logger.info(f"Found Candidate: {candidate.localSymbol} (Bid: {new_premium}, Net: {net_credit:.2f})")
                            candidates.append((candidate, net_credit))
                            
                            # Optimization: Since we iterate strikes descending (highest premium first),
                            # the first one we find that meets credit criteria is likely the "highest strike possible" (most aggressive/ATM).
                            # Do we stop here for this expiry? 
                            # Maybe we want to see if we can get MORE credit? 
                            # Actually, higher strike = higher premium.
                            # So the first one (highest strike) is the BEST credit we can get for this expiry.
                            # So yes, we can break inner loop here to save time.
                            break 
                            
            except ValueError:
                continue
        
        if not candidates:
            self.logger.warning("No suitable roll candidate found (Credit condition not met).")
            return None

        # 3. Select Best Candidate
        # We have a list of (candidate, credit) from different expirations.
        # Strategy:
        # - Prioritize Credit? Or Prioritize Time (Further out)?
        # - Usually: Roll to the nearest expiry that works? Or furthest?
        # - Let's sort by Credit descending (Maximize premium collection).
        # - Secondary sort: Expiry (Sooner? Later? Let's say Sooner to churn faster).
        
        # Sort keys: 1. Credit (Desc), 2. Expiry (Asc - handled by stable sort if list was sorted by expiry)
        best_roll = sorted(candidates, key=lambda x: x[1], reverse=True)[0]
        
        self.logger.info(f"Best Roll Selected: {best_roll[0].localSymbol} (Credit: {best_roll[1]:.2f})")
        return best_roll[0]
