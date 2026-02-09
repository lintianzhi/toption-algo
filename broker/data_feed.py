import asyncio
import logging
from ib_insync import *
import pandas as pd
from datetime import datetime, timedelta

class DataFeed:
    def __init__(self, connector, config):
        self.ib = connector.ib
        self.config = config
        self.logger = logging.getLogger(__name__)
        
        self.underlying_symbol = config['symbol']['underlying']
        self.vol_symbol = config['symbol']['volatility_index']
        self.exchange = config['symbol']['exchange']
        self.currency = config['symbol']['currency']

        self.underlying_contract = Stock(self.underlying_symbol, self.exchange, self.currency)
        self.vol_contract = Index(self.vol_symbol, 'CBOE', 'USD') # Volatility is typically CBOE/USD

    async def get_market_price(self, contract):
        """Fetch real-time market price (midpoint) for a contract."""
        self.ib.qualifyContracts(contract)
        ticker = self.ib.reqMktData(contract, '', False, False)
        
        # Simple wait for price
        start_time = datetime.now()
        while ticker.marketPrice() != ticker.marketPrice(): # NaN check
             if (datetime.now() - start_time).seconds > 5:
                 self.logger.warning(f"Timeout waiting for price on {contract.symbol}")
                 return 0.0
             await asyncio.sleep(0.1)
             
        return ticker.marketPrice()

    async def get_underlying_price(self):
        """Get current price of underlying."""
        return await self.get_market_price(self.underlying_contract)

    async def get_vxn(self):
        """Get current value of Volatility Index."""
        return await self.get_market_price(self.vol_contract)

    async def get_option_chain(self, dte_target=4):
        """
        Get option chain for a specific expiration date.
        dte_target: Desired days to expiration (e.g., 4 days).
        Returns: list of Option objects (PUTs only for this strategy).
        """
        self.ib.qualifyContracts(self.underlying_contract)
        
        # 1. Get option parameters (exchanges, strikes, expirations)
        # Note: reqSecDefOptParamsAsync needs underlying's conId
        chains = await self.ib.reqSecDefOptParamsAsync(
            self.underlying_contract.symbol, '', self.underlying_contract.secType, self.underlying_contract.conId)
        
        # Filter for SMART exchange to get the most liquid chain
        # If SMART not found, fallback to the first available chain or specific exchange
        smart_chains = [c for c in chains if c.exchange == self.exchange]
        if not smart_chains:
            # Fallback for some symbols that might not list SMART explicitly in chains
            smart_chains = [c for c in chains if c.exchange == 'SMART']
            
        if not smart_chains and chains:
             smart_chains = [chains[0]] # Just take the first one
             
        if not smart_chains:
            self.logger.error(f"No option chain found for {self.underlying_symbol}.")
            return []

        # --- Filter for Standard Trading Class ---
        # QQQ has "QQQ" (Standard) and "2QQQ" (Adjusted). We WANT "QQQ".
        # Usually standard trading class matches the symbol.
        standard_chains = [c for c in smart_chains if c.tradingClass == self.underlying_symbol]
        
        if standard_chains:
            # If we found standard chains, use ONLY them. This avoids 2QQQ/Adjusted garbage.
            # self.logger.info(f"Using standard trading class: {self.underlying_symbol}")
            valid_chains = standard_chains
        else:
            # Fallback: if no standard class found (rare), use all smart chains
            self.logger.warning(f"No standard trading class found for {self.underlying_symbol}. Using all available chains.")
            valid_chains = smart_chains
            
        # 2. Find the expiration date closest to dte_target
        # Aggregate ALL expirations from all valid chains
        all_expirations = set()
        for chain in valid_chains:
            all_expirations.update(chain.expirations)
            
        # Sort expirations
        expirations = sorted(list(all_expirations))
        
        today = datetime.now().date() # Use date() to ignore time-of-day effects on DTE
        selected_expiry = None
        
        for exp in expirations:
            try:
                exp_date = datetime.strptime(exp, '%Y%m%d').date()
                days_diff = (exp_date - today).days
                
                # We want at least dte_target days out
                if days_diff >= dte_target:
                    selected_expiry = exp
                    break
            except ValueError:
                continue
        
        if not selected_expiry and expirations:
             # Fallback: take the furthest one if none match >=
             selected_expiry = expirations[-1]

        if not selected_expiry:
             self.logger.warning("No valid expirations found.")
             return []

        self.logger.info(f"Selected expiration: {selected_expiry} (Target DTE: {dte_target})")

        # 3. Request contract details for PUTs on that expiration
        # We need to find which chain(s) actually contain this expiration
        # and gather strikes from those specific chains.
        relevant_strikes = set()
        for chain in valid_chains: # Use valid_chains (standard/smart)
            if selected_expiry in chain.expirations:
                relevant_strikes.update(chain.strikes)
        
        sorted_strikes = sorted(list(relevant_strikes))
        
        current_price = await self.get_underlying_price()
        
        # Filter strikes: 
        # 1. Price range: +/- 20% range is safe for OTM puts
        # 2. Granularity: Prefer Integers or .5s to avoid "Error 200" on weird adjusted strikes.
        
        valid_strikes = []
        for k in sorted_strikes:
            # Check for range
            if not (current_price * 0.7 < k < current_price * 1.05):
                continue
                
            # Strict Filter: Only allow .0 and .5
            # This drastically reduces "Error 200" by avoiding odd strikes like 578.0 if they aren't standard.
            # Actually 578.0 IS an integer. If IBKR errors on it, it simply doesn't exist for that expiry.
            # We can't know for sure without querying, but filtering keeps list clean.
            if abs(k % 0.5) > 0.01: 
                continue
            
            # Optimization: For high priced stocks (like QQQ > 400), maybe only scan Integers first?
            # Let's keep 0.5 for flexibility but we could enforce Integer-only if Error 200 persists.
                
            valid_strikes.append(k)
            
        contracts = [Option(self.underlying_symbol, selected_expiry, k, 'P', self.exchange) for k in valid_strikes]
        
        # qualifyContracts fills in conId etc.
        # Note: This step WILL trigger "Error 200" logs from IBKR for any strike that doesn't exist.
        # This is expected behavior for discovery. We filter the results below.
        contracts = await self.ib.qualifyContractsAsync(*contracts)
        
        # Filter out contracts that failed qualification (conId=0)
        # This prevents "Unknown contract" warnings downstream and ensures we only trade valid instruments.
        valid_contracts = [c for c in contracts if c.conId > 0]
        
        if len(valid_contracts) < len(contracts):
            self.logger.debug(f"Filtered out {len(contracts) - len(valid_contracts)} invalid contracts.")
            
        return valid_contracts

if __name__ == "__main__":
    # Test
    logging.basicConfig(level=logging.INFO)
    conn = IBConnector()
    async def main():
        await conn.connect()
        feed = DataFeed(conn)
        print(f"QQQ Price: {await feed.get_underlying_price()}")
        print(f"VXN: {await feed.get_vxn()}")
        chain = await feed.get_option_chain(4)
        print(f"Found {len(chain)} contracts for expiry.")
        conn.disconnect()
    asyncio.run(main())
