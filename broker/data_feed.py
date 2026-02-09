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

        # 3. Elegant Retrieval: Request ALL valid contracts for this expiry using a Wildcard
        # Instead of guessing strikes and triggering Error 200, we ask IBKR:
        # "Give me all Puts for this Symbol + Expiry + Exchange".
        # Strike=0 in the Option constructor acts as a wildcard for reqContractDetails.
        
        wildcard_contract = Option(
            symbol=self.underlying_symbol,
            lastTradeDateOrContractMonth=selected_expiry,
            strike=0, # Wildcard: match all strikes
            right='P',
            exchange=self.exchange
        )
        
        # This returns a list of ContractDetails objects for ACTUAL trading instruments
        details_list = await self.ib.reqContractDetailsAsync(wildcard_contract)
        
        if not details_list:
            self.logger.warning(f"No contracts found for expiry {selected_expiry}")
            return []

        current_price = await self.get_underlying_price()
        
        # 4. Local Filtering
        # Now we just filter the list of REAL contracts by our price criteria
        valid_contracts = []
        for d in details_list:
            c = d.contract
            # Filter range: +/- 20% around ATM
            if current_price * 0.7 < c.strike < current_price * 1.05:
                valid_contracts.append(c)
        
        # Sort by strike for logic downstream
        valid_contracts.sort(key=lambda x: x.strike)
        
        self.logger.info(f"Retrieved {len(valid_contracts)} valid contracts for {selected_expiry} (Range: {valid_contracts[0].strike}-{valid_contracts[-1].strike})")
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
