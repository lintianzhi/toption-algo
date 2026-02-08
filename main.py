import asyncio
import logging
import yaml
import sys
from pathlib import Path

# Add src to path
sys.path.append(str(Path(__file__).parent / 'src'))

from broker.connector import IBConnector
from broker.data_feed import DataFeed
from strategy.signal import SignalGenerator
from strategy.roll_finder import RollFinder
from execution.order_executor import OrderExecutor
from utils.time_utils import MarketClock
from utils.audit_logger import AuditLogger

# Load config
def load_config(path='config/config.yaml'):
    with open(path, 'r') as f:
        return yaml.safe_load(f)

async def main_loop():
    # Setup Logging
    logging.basicConfig(level=logging.INFO, 
                        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    logger = logging.getLogger('Main')
    
    config = load_config()
    
    # Initialize Components
    connector = IBConnector(
        host=config['ibkr']['host'],
        port=config['ibkr']['port'],
        client_id=config['ibkr']['client_id']
    )
    audit_logger = AuditLogger()
    
    try:
        await connector.connect()
    except Exception as e:
        logger.error(f"Initial connection failed: {e}")
        return

    feed = DataFeed(connector)
    executor = OrderExecutor(connector)
    strategy = SignalGenerator(config)
    roll_finder = RollFinder(feed, config)
    market_clock = MarketClock(config)
    
    # Wait for market details on startup
    # We need a valid contract to get market hours. QQQ is a good proxy.
    qqq_contract = feed.qqq_contract
    await market_clock.update_market_hours(connector, qqq_contract)
    
    logger.info("Strategy Started. Waiting for market data...")

    while True:
        try:
            # 1. Check Connection
            await connector.ensure_connected()
            
            # Periodically update market hours (e.g. daily restart handles this, or check date change)
            # For simplicity, assume restart daily.
            
            current_time = market_clock.get_current_time()
            if not market_clock.can_manage_positions():
                logger.info(f"Market Closed or Outside Window ({current_time}). Sleeping...")
                await asyncio.sleep(60)
                continue

            # 2. Get Data
            qqq_price = await feed.get_underlying_price()
            vxn_value = await feed.get_vxn() # Note: VXN data might be delayed or limited
            
            logger.info(f"Market Check: QQQ={qqq_price}, VXN={vxn_value}")
            
            # 3. Get Existing Positions
            positions = await connector.ib.reqPositionsAsync()
            qqq_positions = [p for p in positions if p.contract.symbol == 'QQQ' and p.contract.secType == 'OPT']
            
            # 4. Check Exit/Roll Signals for Existing Positions (Manage Risk)
            for pos in qqq_positions:
                contract = pos.contract
                # Get detailed Greeks/Price for this option
                # This requires reqMktData for the option
                opt_ticker = connector.ib.reqMktData(contract, '', False, False)
                await asyncio.sleep(0.5) # Wait for tick
                
                # Calculate current Delta (approximate or from IB)
                current_delta = opt_ticker.modelGreeks.delta if opt_ticker.modelGreeks else 0.0
                
                pos_data = {
                    'avgPrice': pos.avgCost / 100, # avgCost is total cost per contract (x100)
                    'marketPrice': opt_ticker.marketPrice(),
                    'strike': contract.strike,
                    'expiry': contract.lastTradeDateOrContractMonth,
                    'delta': current_delta
                }
                
                signal = strategy.check_exit_signal(pos_data, qqq_price, current_delta, datetime.now())
                
                if signal:
                    logger.info(f"Signal Generated: {signal} for {contract.localSymbol}")
                    qty = abs(pos.position)
                    
                    if signal['action'] == 'CLOSE':
                        trade = await executor.place_order(contract, 'BUY', qty) # Buy to Close
                        audit_logger.log_trade(
                            'CLOSE', contract.localSymbol, qty, trade.order.lmtPrice,
                            signal['reason'], signal.get('context')
                        )
                    
                    elif signal['action'] == 'ROLL':
                        # Find Roll Candidate
                        logger.info("Executing ROLL logic...")
                        roll_candidate = await roll_finder.find_best_roll(contract, qqq_price)
                        
                        if roll_candidate:
                            logger.info(f"Selected Roll Candidate: {roll_candidate.localSymbol}")
                            # Execute Roll (Close Old, Open New)
                            # 1. Buy to Close
                            trade_close = await executor.place_order(contract, 'BUY', qty)
                            audit_logger.log_trade(
                                'ROLL_CLOSE', contract.localSymbol, qty, trade_close.order.lmtPrice,
                                signal['reason'], signal.get('context')
                            )
                            
                            # 2. Sell to Open
                            trade_open = await executor.place_order(roll_candidate, 'SELL', qty)
                            audit_logger.log_trade(
                                'ROLL_OPEN', roll_candidate.localSymbol, qty, trade_open.order.lmtPrice,
                                "Rolling from previous position", {'previous_contract': contract.localSymbol}
                            )
                        else:
                             logger.warning("No Roll Candidate found. Holding position.")

            # 5. Check Entry Signal (Only inside Entry Window)
            if market_clock.can_trade_entry():
                # Simple Logic: If no positions, check entry
                if not qqq_positions:
                    entry_signal = strategy.check_entry_signal(qqq_price, vxn_value, qqq_positions)
                    
                    if entry_signal and entry_signal['action'] == 'OPEN':
                        logger.info(f"Entry Signal: {entry_signal}")
                        
                        # Get Option Chain for Target DTE
                        target_dte = entry_signal['dte']
                        target_strike = entry_signal['strike']
                        qty = entry_signal['qty']
                        
                        chain = await feed.get_option_chain(target_dte)
                        
                        # Find contract closest to target_strike
                        # Filter for Put
                        puts = [c for c in chain if c.right == 'P']
                        if not puts:
                            logger.warning(f"No puts found for DTE={target_dte}")
                            continue

                        best_contract = min(puts, key=lambda x: abs(x.strike - target_strike))
                        
                        logger.info(f"Selected Contract to Sell: {best_contract.localSymbol} (Strike: {best_contract.strike})")
                        
                        # Execute Order (Sell to Open)
                        trade = await executor.place_order(best_contract, 'SELL', qty)
                        
                        audit_logger.log_trade(
                            'OPEN', best_contract.localSymbol, qty, trade.order.lmtPrice,
                            entry_signal['reason'], entry_signal.get('context')
                        )

            else:
                 logger.info("Outside Entry Window. Skipping new trades.")

            # Sleep before next cycle
            await asyncio.sleep(60) # Check every minute

            # Sleep before next cycle
            await asyncio.sleep(60) # Check every minute

        except Exception as e:
            logger.error(f"Error in main loop: {e}")
            await asyncio.sleep(5)

if __name__ == "__main__":
    try:
        asyncio.run(main_loop())
    except KeyboardInterrupt:
        print("Strategy Stopped by User.")
