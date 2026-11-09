import unittest
from unittest.mock import MagicMock, AsyncMock
from datetime import datetime
from strategy.roll_finder import RollFinder
from broker.market_data import MarketData
from test_market_data import fake_ib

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
        self.mock_feed.ib.reqContractDetailsAsync = AsyncMock()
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
        from ib_insync import Option
        current_contract = Option('QQQ', '20231210', 100, 'P', 'SMART', conId=123, tradingClass='QQQ')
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
        
        # Mock Option Chain Search using reqContractDetailsAsync
        from ib_insync import Option
        
        mock_detail_97 = MagicMock()
        mock_detail_97.contract = Option('QQQ', '20231220', 97, 'P', 'SMART', tradingClass='QQQ')
        mock_detail_98 = MagicMock()
        mock_detail_98.contract = Option('QQQ', '20231220', 98, 'P', 'SMART', tradingClass='QQQ')
        
        self.mock_feed.ib.reqContractDetailsAsync.return_value = [mock_detail_97, mock_detail_98]
        
        # Mock qualifyContractsAsync to return the contract passed to it
        async def side_effect_qualify(*args):
             return list(args)
        self.mock_feed.ib.qualifyContractsAsync.side_effect = side_effect_qualify
        
        # 2. Market Data for Candidates: Bid Price (Sell to Open)
        # Simulate Strike 98 bid=0.80 (gives no credit since close cost is 1.00)
        # Simulate Strike 97 bid=1.20 (gives +0.20 credit)
        
        def side_effect_reqMktData(contract, *args):
            ticker = MagicMock()
            if contract == current_contract:
                ticker.bid = 0.95
                ticker.ask = 1.05  # mid = 1.00
                return ticker
            
            strike = getattr(contract, 'strike', 0)
            if strike == 97:
                ticker.bid = 1.15
                ticker.ask = 1.25  # mid = 1.20, net = 1.20 - 1.00 = +0.20
            elif strike == 98:
                ticker.bid = 0.75
                ticker.ask = 0.85  # mid = 0.80, net = 0.80 - 1.00 = -0.20
            else:
                ticker.bid = 0.0
                ticker.ask = 0.0
            return ticker
        
        def prices(contract):
            if contract.conId == 123:
                return {'bid': .95, 'ask': 1.05}
            ticker = side_effect_reqMktData(contract)
            return {'bid': ticker.bid, 'ask': ticker.ask}
        self.mock_feed.ib = fake_ib(prices)
        self.mock_feed.ib.reqContractDetailsAsync = AsyncMock(return_value=[mock_detail_97, mock_detail_98])
        self.mock_feed.market_data = MarketData(self.mock_feed.ib)
 
        # Run Test
        result = await self.roll_finder.find_best_roll(current_contract, current_price=98)
        
        self.assertIsNotNone(result['candidate'])
        # We expect strike 97 because strike 98 (highest / checked first) does not yield net credit,
        # while strike 97 does.
        self.assertEqual(result['candidate'].strike, 97)
        self.assertFalse(self.mock_feed.market_data.entries)
        self.assertEqual(self.mock_feed.ib.cancelMktData.call_count, 3)

    async def test_standard_650_655_checked_not_other_class_652(self):
        from ib_insync import Option
        from types import SimpleNamespace
        def option(strike, cls, cid):
            return Option('QQQ', '20261204', strike, 'P', 'SMART', tradingClass=cls, conId=cid)
        held = option(678, 'QQQ', 1)
        held.lastTradeDateOrContractMonth = '20231210'
        chain = [option(652, '2QQQ', 2), option(650, 'QQQ', 3), option(655, 'QQQ', 4)]
        ib = fake_ib(lambda c: {'bid': 2, 'ask': 2} if c.strike != 655 else {'bid': 1, 'ask': 1})
        ib.reqContractDetailsAsync = AsyncMock(return_value=[SimpleNamespace(contract=c) for c in chain])
        self.mock_feed.ib = ib
        self.mock_feed.market_data = MarketData(ib)
        result = await self.roll_finder.find_best_roll(held, 660)
        self.assertEqual([item['strike'] for item in result['checked']], [655, 650])
        self.assertEqual(result['candidate'].strike, 650)
        self.assertEqual(ib.reqContractDetailsAsync.call_args.args[0].tradingClass, 'QQQ')
        self.assertNotIn(652, [call.args[0].strike for call in ib.reqMktData.call_args_list])

    def test_format_report_with_diagnostics(self):
        result = {
            'candidate': None,
            'close_cost': 22.18,
            'close_bid': 21.96,
            'close_ask': 22.39,
            'min_credit': -0.25,
            'spot': 683.83,
            'checked': [],
            'diagnostics': [
                "┌ 07/28: ⚠️ 该日期无可用的有效到期链 (查无对应合约或未交易)",
                "┌ 07/29: 共拉取 10 个期权但全超出可滚动行权范围 [需 547.1 ~ 690.7]"
            ],
            'dates_scanned': 3,
            'error': None
        }
        text, parse_mode = self.roll_finder.format_report(result, "QQQ 260727P00701000")
        self.assertEqual(parse_mode, 'HTML')
        self.assertIn("QQQ 260727P00701000", text)
        self.assertIn("<blockquote expandable>", text)
        self.assertIn("⚠️ 该日期无可用的有效到期链", text)

    def test_skip_report_distinguishes_bad_quotes_from_low_credit(self):
        result = dict(error='Incomplete candidate market data; do not force-close', min_credit=0,
                      checked=[dict(status='NO_DATA', symbol='A', bid=None, ask=2),
                               dict(status='NO_DATA', symbol='B', bid=3, ask=None),
                               dict(status='NO_DATA', symbol='C', bid=3, ask=2),
                               dict(status='NO_DATA', symbol='', expiry='20261130', strike=660, bid=None, ask=None),
                               dict(status='EXCLUDED'), dict(status='REJECTED')])
        report = RollFinder.format_skip(result, '678P')
        self.assertIn('Invalid quote 4 | Below credit 0.00: 1 | Excluded 1', report)
        for line in ['A: bid=N/A ask=2.00 (no valid bid)', 'B: bid=3.00 ask=N/A (no valid ask)',
                     'C: bid=3.00 ask=2.00 (crossed bid/ask)', '20261130 660P: bid=N/A ask=N/A']:
            self.assertIn(line, report)
        brief = RollFinder.format_skip(result, '678P', max_examples=2)
        self.assertNotIn('crossed bid/ask', brief)
        self.assertIn('+2 more in bot.log', brief)

    def test_skip_before_candidate_search_reports_original_error(self):
        report = RollFinder.format_skip(dict(error='Timeout getting close cost (5s)', min_credit=0,
                                             checked=[]), '678P')
        self.assertIn('Timeout getting close cost', report)
        self.assertIn('Checked 0', report)

if __name__ == '__main__':
    unittest.main()

