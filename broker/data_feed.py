import asyncio
import logging
from ib_insync import *
import pandas as pd
from datetime import datetime, timedelta

class DataFeed:
    def __init__(self, connector):
        self.ib = connector.ib
        self.logger = logging.getLogger(__name__)
        self.qqq_contract = Stock('QQQ', 'SMART', 'USD')
        self.vxn_contract = Index('VXN', 'CBOE', 'USD') # VXN is an index on CBOE

    async def get_market_price(self, contract):
        """Fetch real-time market price (midpoint) for a contract."""
        ticker = self.ib.reqMktData(contract, '', False, False)
        while ticker.marketPrice() != ticker.marketPrice(): # wait for valid price (nan check)
            self.logger.debug(f"Waiting for price data for {contract.symbol}...")
            await asyncio.sleep(0.5)
            # Timeout or retry logic could be added here
        return ticker.marketPrice()

    async def get_underlying_price(self):
        """Get current price of QQQ."""
        self.ib.qualifyContracts(self.qqq_contract)
        return await self.get_market_price(self.qqq_contract)

    async def get_vxn(self):
        """Get current value of VXN."""
        self.ib.qualifyContracts(self.vxn_contract)
        return await self.get_market_price(self.vxn_contract)

    async def get_option_chain(self, dte_target=4):
        """
        Get QQQ option chain for a specific expiration date.
        dte_target: Desired days to expiration (e.g., 4 days).
        Returns: list of Option objects (PUTs only for this strategy).
        """
        self.ib.qualifyContracts(self.qqq_contract)
        
        # 1. Get option parameters (exchanges, strikes, expirations)
        chains = await self.ib.reqSecDefOptParamsAsync(
            self.qqq_contract.symbol, '', self.qqq_contract.secType, self.qqq_contract.conId)
        
        # Filter for SMART exchange to get the most liquid chain
        smart_chains = [c for c in chains if c.exchange == 'SMART']
        if not smart_chains:
            self.logger.error("No SMART option chain found for QQQ.")
            return []
        chain = smart_chains[0]

        # 2. Find the expiration date closest to dte_target
        # expiration format in ib_insync is 'YYYYMMDD'
        today = datetime.now()
        target_date = today + timedelta(days=dte_target)
        
        # Sort expirations by proximity to target_date
        expirations = sorted(chain.expirations)
        # Simple logic: find first expiration >= target_date (or just pick closest)
        # Strategy says "4 working days", so we look for DTE >= 4
        
        selected_expiry = None
        min_diff = float('inf')
        
        for exp in expirations:
            exp_date = datetime.strptime(exp, '%Y%m%d')
            days_diff = (exp_date - today).days
            # We want at least dte_target days out
            if days_diff >= dte_target:
                selected_expiry = exp
                break
        
        if not selected_expiry:
             # Fallback: take the furthest one if none match >=
             selected_expiry = expirations[-1]

        self.logger.info(f"Selected expiration: {selected_expiry} (Target DTE: {dte_target})")

        # 3. Request contract details for PUTs on that expiration
        # We only need strikes around the current price to save bandwidth, 
        # but for simplicity let's grab a reasonable range or all strikes?
        # IBKR limits this. Better to filter strikes first.
        
        current_price = await self.get_underlying_price()
        # Filter strikes: +/- 10% range is plenty for this strategy (OTM puts)
        strikes = [k for k in chain.strikes if current_price * 0.8 < k < current_price * 1.05]
        
        contracts = [Option('QQQ', selected_expiry, k, 'P', 'SMART') for k in strikes]
        
        # qualifyContracts fills in conId etc.
        contracts = await self.ib.qualifyContractsAsync(*contracts)
        return contracts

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
