import unittest
from unittest.mock import MagicMock, AsyncMock
from datetime import datetime
from src.strategy.roll_finder import RollFinder

class TestRollFinder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Base Config for testing
        self.config = {
            'strategy': {
                'roll': {'max_days_out': 30, 'target_credit': 0.0}
            }
        }
        
        # Mock dependencies (IBKR Feed)
        self.mock_feed = MagicMock()
        # Mock IB object inside feed
        self.mock_feed.ib = MagicMock()
        self.mock_feed.ib.reqMktData = MagicMock()
        self.mock_feed.ib.reqSecDefOptParamsAsync = AsyncMock()
        self.mock_feed.ib.qualifyContractsAsync = AsyncMock()
        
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
        
        # 2. Market Data for Candidates: Bid Price (Sell to Open)
        # We need to simulate that Strike 99 has Bid=1.20 (> 1.00, Credit!)
        # Strike 100 has Bid=1.50 (Even more credit)
        
        # Because `reqMktData` is called multiple times, we use side_effect
        def side_effect_reqMktData(contract, *args):
            ticker = MagicMock()
            if contract == current_contract:
                ticker.ask = 1.00
            elif getattr(contract, 'strike', 0) == 99:
                ticker.bid = 1.20
            elif getattr(contract, 'strike', 0) == 100:
                ticker.bid = 1.50
            else:
                ticker.bid = 0.0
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
