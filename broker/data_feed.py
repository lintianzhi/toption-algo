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
        Strategy:
        1. Try to calculate the exact target date (Today + DTE).
        2. Query contracts directly for that date.
        3. If fail, fallback to scanning option parameters for the next best date.
        """
        self.ib.qualifyContracts(self.underlying_contract)
        today = datetime.now().date()
        
        # --- Attempt 1: Direct Target Date Query ---
        target_date_obj = today + timedelta(days=dte_target)
        
        # Simple adjustment: if landing on weekend, maybe we want the Friday before or Monday after?
        # But usually DTE logic implies trading days.
        # Let's just try the exact calendar date first.
        target_expiry_str = target_date_obj.strftime('%Y%m%d')
        
        self.logger.info(f"Attempting direct fetch for target expiry: {target_expiry_str}")
        contracts = await self._fetch_contracts_for_expiry(target_expiry_str)
        
        if contracts:
            self.logger.info(f"Direct fetch success! Found {len(contracts)} contracts for {target_expiry_str}")
            return contracts
            
        self.logger.info(f"Direct fetch failed for {target_expiry_str}. Falling back to chain scan.")

        # --- Attempt 2: Fallback to Scan (reqSecDefOptParams) ---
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
            valid_chains = standard_chains
        else:
            valid_chains = smart_chains
            
        # 2. Find the expiration date closest to dte_target
        # Aggregate ALL expirations from all valid chains
        all_expirations = set()
        for chain in valid_chains:
            all_expirations.update(chain.expirations)
            
        # Sort expirations
        expirations = sorted(list(all_expirations))
        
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
             self.logger.warning("No valid expirations found via scan.")
             return []

        self.logger.info(f"Selected fallback expiration: {selected_expiry} (Target DTE: {dte_target})")
        
        return await self._fetch_contracts_for_expiry(selected_expiry)

    async def _fetch_contracts_for_expiry(self, expiry):
        """Helper to fetch and filter contracts for a given expiry string."""
        wildcard_contract = Option(
            symbol=self.underlying_symbol,
            lastTradeDateOrContractMonth=expiry,
            strike=0, # Wildcard
            right='P',
            exchange=self.exchange
        )
        
        details_list = await self.ib.reqContractDetailsAsync(wildcard_contract)
        
        if not details_list:
            return []

        current_price = await self.get_underlying_price()
        
        valid_contracts = []
        for d in details_list:
            c = d.contract
            # Filter range: +/- 20% around ATM
            if current_price * 0.7 < c.strike < current_price * 1.05:
                valid_contracts.append(c)
        
        valid_contracts.sort(key=lambda x: x.strike)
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
