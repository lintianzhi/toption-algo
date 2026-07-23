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

        # QQQ trades on NASDAQ (represented as ISLAND in IBKR).
        # Using 'ISLAND' for QQQ stock market data requests avoids Error 10089 caused by SMART routing to unsubscribed exchanges.
        stock_exchange = 'ISLAND' if self.underlying_symbol == 'QQQ' else self.exchange
        self.underlying_contract = Stock(self.underlying_symbol, stock_exchange, self.currency)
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

    async def get_underlying_daily_drop_pct(self):
        """Calculates percentage drop from previous close. Positive value means DROP (e.g. 1.5 = -1.5%)."""
        self.ib.qualifyContracts(self.underlying_contract)
        ticker = self.ib.reqMktData(self.underlying_contract, '', False, False)
        
        # Wait for price and close
        start_time = datetime.now()
        while ticker.marketPrice() != ticker.marketPrice() or not ticker.close: 
             if (datetime.now() - start_time).seconds > 5:
                 return 0.0 # Timeout or Data Unavailable
             await asyncio.sleep(0.1)
             
        current = ticker.marketPrice()
        prev_close = ticker.close
        
        if not prev_close or prev_close == 0:
            return 0.0
            
        change = (current - prev_close) / prev_close
        return -change * 100.0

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
        
        # --- Attempt 1: Direct Target Date Query (Range Scan) ---
        # Instead of betting on a single day, scan a small window starting from DTE.
        # This handles cases where DTE lands on a weekend or holiday.
        # We scan [DTE, DTE+7] to find the first valid expiration.
        
        start_date = today + timedelta(days=dte_target)
        found_contracts = []
        
        # Try up to 5 different dates starting from target
        for i in range(5):
            query_date = start_date + timedelta(days=i)
            # Skip if weekend? (Optional, but IBKR query just returns empty anyway)
            # But let's just query.
            
            query_str = query_date.strftime('%Y%m%d')
            # self.logger.debug(f"Scanning direct expiry: {query_str}")
            
            contracts = await self._fetch_contracts_for_expiry(query_str)
            if contracts:
                found_contracts = contracts
                self.logger.info(f"Direct scan success! Found {len(contracts)} contracts for {query_str}")
                return contracts
        
        self.logger.info(f"Direct scan failed for range {start_date} -> +5 days. Falling back to chain parameter scan.")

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
            # Force exchange to match config (SMART)
            # reqContractDetails results might have specific primary exchange or empty exchange.
            # We MUST set it to SMART for trading/market data.
            c.exchange = self.exchange
            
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
