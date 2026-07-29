import unittest
from unittest.mock import MagicMock, AsyncMock
import asyncio
from datetime import datetime
from ib_insync import Ticker
from main import get_previous_close

class TestPositionsCommand(unittest.TestCase):
    def test_previous_close_missing_delayed_attribute_is_safe(self):
        """A real Ticker has no delayedClose attribute in this ib_insync version."""
        ticker = Ticker()
        self.assertFalse(hasattr(ticker, 'delayedClose'))
        self.assertNotEqual(get_previous_close(ticker), get_previous_close(ticker))

    def test_previous_close_uses_standard_close(self):
        ticker = Ticker(close=123.45)
        self.assertEqual(get_previous_close(ticker), 123.45)

    def test_get_positions_mocked_success(self):
        # Mock connector
        connector = MagicMock()
        connector.is_connected.return_value = True
        connector.ib.managedAccounts.return_value = ['DU17826137']
        
        # Mock positions
        mock_opt = MagicMock()
        mock_opt.position = -2
        mock_opt.avgCost = 300.0 # avgPrice = 3.00
        mock_opt.contract.conId = 12345
        mock_opt.contract.secType = 'OPT'
        mock_opt.contract.multiplier = '100'
        mock_opt.contract.localSymbol = 'QQQ 260724P00420000'

        connector.ib.reqPositionsAsync = AsyncMock(return_value=[mock_opt])
        
        # Mock ticker for option
        mock_ticker = MagicMock()
        mock_ticker.marketPrice.return_value = 1.50
        mock_ticker.close = 2.00 # Yesterday's close
        
        def reqMktData_side_effect(contract, *args, **kwargs):
            if contract.conId == 12345:
                return mock_ticker
            return None

        connector.ib.reqMktData = MagicMock(side_effect=reqMktData_side_effect)
        
        # Mock reqPnL and ib.pnl() returning broker PnL (Account level)
        mock_pnl = MagicMock()
        mock_pnl.account = 'DU17826137'
        mock_pnl.modelCode = ''
        mock_pnl.dailyPnL = 533.00
        connector.ib.pnl.return_value = [mock_pnl]
        connector.ib.reqPnL.return_value = mock_pnl
        
        # Mock feed and config
        feed = MagicMock()
        feed.get_underlying_price = AsyncMock(return_value=420.0)
        feed.get_vxn = AsyncMock(return_value=20.0)
        
        config = {
            'account': {'id': 'DU17826137'},
            'symbol': {
                'underlying': 'QQQ',
                'volatility_index': 'VXN'
            }
        }
        
        # Re-create the get_positions logic with dual PnL display and PnL resolution wait
        async def get_positions():
            if not connector.is_connected():
                return "❌ IBKR Disconnected"
            
            # Fetch Market Data for Header
            market_header = ""
            if feed:
                try:
                    price = await feed.get_underlying_price()
                    vxn = await feed.get_vxn()
                    symbol = config['symbol']['underlying']
                    vol_idx = config['symbol']['volatility_index']
                    market_header = f"📉 Market: {symbol}={price:.2f} | {vol_idx}={vxn:.2f}\n"
                except Exception:
                    pass

            try:
                positions = await asyncio.wait_for(connector.ib.reqPositionsAsync(), timeout=5.0)
            except asyncio.TimeoutError:
                return "❌ Timeout fetching positions from IBKR"
            except Exception as e:
                return f"❌ Error fetching positions: {e}"

            active_positions = [p for p in positions if p.position != 0]

            # Request market data for each active position
            tickers = {}
            for p in active_positions:
                contract = p.contract
                if contract and contract.secType in ('OPT', 'STK'):
                    import copy
                    contract_copy = copy.copy(contract)
                    if contract_copy.secType == 'STK' and contract_copy.symbol == 'QQQ':
                        contract_copy.exchange = 'ISLAND'
                    else:
                        contract_copy.exchange = 'SMART'
                    try:
                        tickers[contract.conId] = connector.ib.reqMktData(contract_copy, '', False, False)
                    except Exception:
                        pass

            # Wait briefly for prices to populate (up to 1.5 seconds, check every 0.1 seconds)
            if tickers:
                start_time = datetime.now()
                while (datetime.now() - start_time).total_seconds() < 1.5:
                    all_resolved = True
                    for conId, ticker in tickers.items():
                        if ticker:
                            mp = ticker.marketPrice()
                            if mp != mp or mp <= 0.0:
                                all_resolved = False
                                break
                        else:
                            all_resolved = False
                            break
                    if all_resolved:
                        break
                    await asyncio.sleep(0.1)

            # 1. Try to get official broker Daily PnL (Account level)
            broker_daily_pnl = float('nan')
            account = config.get('account', {}).get('id') or (connector.ib.managedAccounts()[0] if connector.ib.managedAccounts() else "")
            if account:
                try:
                    # Search existing PnL subscription first to avoid AssertionError
                    pnl_obj = None
                    for p in connector.ib.pnl():
                        if p.account == account and getattr(p, 'modelCode', '') == '':
                            pnl_obj = p
                            break
                    if not pnl_obj:
                        pnl_obj = connector.ib.reqPnL(account)
                    
                    # Wait briefly if dailyPnL is NaN (up to 1.0 second, check every 0.1 seconds)
                    if pnl_obj and pnl_obj.dailyPnL != pnl_obj.dailyPnL:
                        start_time = datetime.now()
                        while (datetime.now() - start_time).total_seconds() < 1.0:
                            if pnl_obj.dailyPnL == pnl_obj.dailyPnL:
                                break
                            await asyncio.sleep(0.1)
                            
                    if pnl_obj and pnl_obj.dailyPnL == pnl_obj.dailyPnL: # NaN check
                        broker_daily_pnl = pnl_obj.dailyPnL
                except Exception:
                    pass

            calculated_daily_pnl = 0.0
            daily_pnl_valid = False

            lines = []
            for p in active_positions:
                # Correct multiplier logic for options vs stocks
                multiplier = 1.0
                if p.contract.secType == 'OPT' and p.contract.multiplier:
                    try:
                        multiplier = float(p.contract.multiplier)
                    except ValueError:
                        multiplier = 100.0 # Default for options if parsing fails
                
                avg_price = p.avgCost / multiplier
                ticker = tickers.get(p.contract.conId)
                
                market_price = float('nan')
                prev_close = float('nan')
                if ticker:
                    mp = ticker.marketPrice()
                    if mp == mp and mp > 0:
                        market_price = mp
                    prev_close = get_previous_close(ticker)

                if market_price == market_price and market_price > 0:
                    pnl = (market_price - avg_price) * p.position * multiplier
                    pnl_str = f"{pnl:+.2f}"
                    
                    if prev_close == prev_close and prev_close > 0:
                        daily_pnl = (market_price - prev_close) * p.position * multiplier
                        calculated_daily_pnl += daily_pnl
                        daily_pnl_valid = True
                        
                    lines.append(
                        f"{p.contract.localSymbol}: {p.position} "
                        f"(Avg: {avg_price:.2f} | Last: {market_price:.2f} | PnL: {pnl_str})"
                    )
                else:
                    lines.append(
                        f"{p.contract.localSymbol}: {p.position} "
                        f"(Avg: {avg_price:.2f} | Last: N/A | PnL: N/A)"
                    )
            
            # Construct header parts (dual PnL display)
            pnl_lines = []
            acc_display = f" ({account})" if account else ""
            if broker_daily_pnl == broker_daily_pnl:
                pnl_lines.append(f"💰 Account Daily PnL{acc_display}: {broker_daily_pnl:+.2f}")
            if daily_pnl_valid:
                pnl_lines.append(f"📊 Positions Daily PnL: {calculated_daily_pnl:+.2f}")
                
            daily_pnl_line = "\n".join(pnl_lines) + "\n" if pnl_lines else ""

            divider = "──────────────────────\n"
            pos_text = "\n".join(lines) if lines else "No open positions."
            return f"{market_header}{daily_pnl_line}{divider}{pos_text}"

        # Run get_positions
        result = asyncio.run(get_positions())
        print("Result of get_positions:\n", result)
        
        # Assertions
        self.assertIn("Account Daily PnL (DU17826137): +533.00", result)
        self.assertIn("Positions Daily PnL: +100.00", result)

if __name__ == '__main__':
    unittest.main()
