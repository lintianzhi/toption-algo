import unittest
from unittest.mock import MagicMock, AsyncMock
from datetime import datetime
from strategy.roll_finder import RollFinder

class TestRollFinder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Base Config for testing
        self.config = {
            'strategy': {
                'roll': {'max_days_out': 30, 'target_credit': 0.0}
            },
            'symbol': {
                'underlying': 'QQQ',
                'exchange': 'SMART',
                'currency': 'USD',
                'volatility_index': 'VXN'
            }
        }
        
        # Mock dependencies (IBKR Feed)
        self.mock_feed = MagicMock()
        # Mock IB object inside feed
        self.mock_feed.ib = MagicMock()
        self.mock_feed.ib.reqMktData = MagicMock()
        self.mock_feed.ib.reqSecDefOptParamsAsync = AsyncMock()
        self.mock_feed.ib.qualifyContractsAsync = AsyncMock()
        self.mock_feed.ib.qualifyContracts = MagicMock()
        
        # Mock underlying contract
        self.mock_feed.underlying_contract = MagicMock()
        self.mock_feed.underlying_contract.symbol = 'QQQ'
        self.mock_feed.underlying_contract.secType = 'STK'
        self.mock_feed.underlying_contract.conId = 999
        
        self.roll_finder = RollFinder(self.mock_feed, self.config)

    async def test_find_best_roll_success(self):
        """Should find a roll candidate if conditions met."""
        # Setup: Current Position
        current_contract = MagicMock()
        current_contract.lastTradeDateOrContractMonth = '20231210' # Current Expiry
        current_contract.strike = 100
        current_contract.symbol = 'QQQ'
        current_contract.secType = 'OPT'
        current_contract.conId = 123
        current_contract.localSymbol = 'QQQ 100P'
        
        # Mock Market Data: Ask Price to close current position = $1.00
        mock_ticker_close = MagicMock()
        mock_ticker_close.ask = 1.00
        # When checking current contract price
        self.mock_feed.ib.reqMktData.return_value = mock_ticker_close
        
        # Mock Option Chain Search:
        # 1. Option Params (Expirations)
        mock_chain = MagicMock()
        mock_chain.exchange = 'SMART'
        mock_chain.expirations = ['20231220'] # +10 days (Valid range)
        mock_chain.strikes = [99, 100] # Strikes <= Current (100)
        
        self.mock_feed.ib.reqSecDefOptParamsAsync.return_value = [mock_chain]
        
        # Mock qualifyContractsAsync to return the contract passed to it
        async def side_effect_qualify(*args):
             return list(args)
        self.mock_feed.ib.qualifyContractsAsync.side_effect = side_effect_qualify
        
        # 2. Market Data for Candidates: Bid Price (Sell to Open)
        # We need to simulate that Strike 99 has Bid=1.20 (> 1.00, Credit!)
        # Strike 100 has Bid=1.50 (Even more credit)
        
        # Because `reqMktData` is called multiple times, we use side_effect
        def side_effect_reqMktData(contract, *args):
            ticker = MagicMock()
            # If checking close cost
            if contract == current_contract:
                ticker.ask = 1.00
                return ticker
            
            # If checking candidate
            # Need to handle newly created Option objects
            # We check the strike attribute
            strike = getattr(contract, 'strike', 0)
            if strike == 99:
                ticker.bid = 1.20
            elif strike == 100:
                ticker.bid = 1.50
            else:
                ticker.bid = 0.0 # No bid
            return ticker
        
        self.mock_feed.ib.reqMktData.side_effect = side_effect_reqMktData

        # Run Test
        result_contract = await self.roll_finder.find_best_roll(current_contract, current_price=98)
        
        self.assertIsNotNone(result_contract)
        # We expect the LOWEST strike that gives credit.
        # Strike 99 gives 1.20 (Credit +0.20). Strike 100 gives 1.50 (Credit +0.50).
        # Strategy prefers lowest strike for safety if credit > 0.
        self.assertEqual(result_contract.strike, 99)

if __name__ == '__main__':
    unittest.main()
