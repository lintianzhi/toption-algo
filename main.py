import asyncio
import logging
import yaml
import sys
from datetime import datetime
from pathlib import Path

# Add src to path (Removed, project is now flat)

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

# Patch for nested event loops (Jupyter/Interactive environments)
import nest_asyncio
nest_asyncio.apply()

async def run_strategy_session():
    """
    Runs a single session of the strategy.
    Returns: True if should restart immediately, False if fatal error.
    """
    # Setup Logging (Reuse or reconfigure?)
    # Reconfiguring basicConfig is tricky if already set.
    # We rely on existing loggers.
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
        # Wait a bit before retry
        await asyncio.sleep(60) 
        return True # Restart

    feed = DataFeed(connector, config)
    executor = OrderExecutor(connector, config)
    strategy = SignalGenerator(config)
    roll_finder = RollFinder(feed, config)
    market_clock = MarketClock(config)
    
    # Wait for market details on startup
    try:
        underlying_contract = feed.underlying_contract
        await market_clock.update_market_hours(connector, underlying_contract)
    except Exception as e:
        logger.error(f"Failed to fetch market hours: {e}")
        # Might be TWS offline or no data. Retry later.
        connector.disconnect()
        await asyncio.sleep(60)
        return True

    logger.info("Strategy Session Started.")

    # Tracking for Daily Restart
    last_check_date = datetime.now().date()
    
    underlying_symbol = config['symbol']['underlying']
    
    # State tracking for clean logs
    last_positions_summary = None

    while True:
        try:
            # 1. Check Connection
            if not connector.is_connected():
                logger.warning("Connection lost inside loop. Attempting quick reconnect...")
                try:
                    await connector.reconnect()
                    # Re-subscribe to market data if needed?
                    # DataFeed tickers might be stale.
                    # Safest is to BREAK and restart session.
                    logger.info("Reconnect successful, but restarting session to refresh subscriptions.")
                    return True 
                except Exception:
                    logger.error("Reconnect failed. Restarting session completely.")
                    return True

            # 2. Daily Restart Check (e.g. at 08:30 AM before market open)
            # This handles TWS daily reset which might kill connection silently or mess up state.
            current_dt = datetime.now()
            if current_dt.date() > last_check_date:
                if current_dt.hour >= 8 and current_dt.hour < 9: # Restart window
                    logger.info("Daily Scheduled Restart (08:00-09:00).")
                    connector.disconnect()
                    return True
            
            # Periodically update market hours
            current_time = market_clock.get_current_time()
            if not market_clock.can_manage_positions():
                logger.info(f"Market Closed or Outside Window ({current_time}). Sleeping...")
                await asyncio.sleep(60)
                continue

            # 3. Get Data
            underlying_price = await feed.get_underlying_price()
            vxn_value = await feed.get_vxn() 
            
            logger.info(f"Market Check: {underlying_symbol}={underlying_price}, Vol={vxn_value}")
            
            # 4. Get Existing Positions
            positions = await connector.ib.reqPositionsAsync()
            
            # Debug: Log positions only on change to avoid spam
            current_positions_summary = sorted([
                f"{p.contract.localSymbol}:{p.position}" 
                for p in positions 
                if p.contract.symbol == underlying_symbol
            ])
            
            if current_positions_summary != last_positions_summary:
                logger.info(f"Account Positions: {current_positions_summary}")
                last_positions_summary = current_positions_summary
            
            # --- FEATURE: Sell if Exercised (Long Stock) ---
            # If we hold the underlying stock (STK) and position > 0, it means we were assigned (Put exercised).
            # We should sell it immediately if the market is open (which it is, per market_clock check above).
            stock_positions = [p for p in positions if p.contract.symbol == underlying_symbol and p.contract.secType == 'STK']
            for pos in stock_positions:
                if pos.position > 0:
                    logger.warning(f"ASSIGNMENT DETECTED: Holding {pos.position} shares of {underlying_symbol}. Selling to close...")
                    # Close the stock position
                    try:
                        # Construct a CLEAN contract with SMART routing.
                        # Do not use pos.contract directly as it may specify a direct exchange (e.g. NASDAQ) triggers TWS warnings.
                        from ib_insync import Stock
                        sell_contract = Stock(pos.contract.symbol, 'SMART', pos.contract.currency)
                        
                        trade = await executor.place_order(sell_contract, 'SELL', abs(pos.position))
                        
                        # Generate Trace ID for audit linking
                        import uuid
                        trace_id = str(uuid.uuid4())
                        
                        audit_logger.log_trade(
                            'CLOSE_ASSIGNMENT', sell_contract.localSymbol, abs(pos.position), trade.order.lmtPrice,
                            "Assigned Stock - Auto Sell", {'reason': 'assignment_protection'},
                            trace_id=trace_id
                        )
                        if trade:
                            audit_logger.log_execution(trace_id, trade)
                            
                        logger.info(f"Placed order to sell assigned stock: {trade}")
                    except Exception as e:
                        logger.error(f"Failed to sell assigned stock {underlying_symbol}: {e}")

            # Filter for Option positions on the underlying
            # MUST filter for non-zero positions to avoid processing closed/zombie records (common in Paper Trading)
            underlying_opt_positions = [
                p for p in positions 
                if p.contract.symbol == underlying_symbol 
                and p.contract.secType == 'OPT'
                and abs(p.position) > 0
            ]
            
            # 5. Check Exit/Roll Signals for Existing Positions (Manage Risk)
            # Track active orders to avoid duplicate signals
            open_orders = await connector.ib.reqOpenOrdersAsync()
            
            for pos in underlying_opt_positions:
                contract = pos.contract
                
                # Sanitize contract for Market Data request
                contract.exchange = 'SMART' 
                
                # CHECK: If there is already an open order for this contract (or a combo involving it), SKIP.
                # This prevents infinite loops of Roll/Close orders if the previous one hasn't filled yet.
                is_pending = False
                for trade in open_orders:
                    # Check single leg orders
                    if trade.contract.conId == contract.conId:
                        is_pending = True
                        break
                    # Check combo legs (BAG)
                    if trade.contract.secType == 'BAG':
                        for leg in trade.contract.comboLegs:
                            if leg.conId == contract.conId:
                                is_pending = True
                                break
                
                if is_pending:
                    logger.info(f"Skipping {contract.localSymbol} (Active Order Pending)")
                    continue

                # Get detailed Greeks/Price for this option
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
                
                signal = strategy.check_exit_signal(
                    pos_data, 
                    underlying_price, 
                    current_delta, 
                    market_clock.get_current_time(), # Use market timezone
                    market_close_time=market_clock.market_close_time # Pass dynamic close time
                )
                
                if signal:
                    logger.info(f"Signal Generated: {signal} for {contract.localSymbol}")
                    qty = abs(pos.position)
                    
                    # Sanitize contract to ensure SMART routing
                    from ib_insync import Option
                    clean_contract = Option(
                        symbol=contract.symbol,
                        lastTradeDateOrContractMonth=contract.lastTradeDateOrContractMonth,
                        strike=contract.strike,
                        right=contract.right,
                        exchange='SMART',
                        currency=contract.currency
                    )
                    # Qualify to fill conId (good practice for SMART routing)
                    # Note: We can reuse the original conId if we trust it, but SMART routing works best with just symbol/right/expiry/strike
                    # However, to be safe and fast, we can try to use the conId but force exchange SMART
                    clean_contract.conId = contract.conId
                    clean_contract.exchange = 'SMART' 
                    
                    # Generate Trace ID for audit linking
                    import uuid
                    trace_id = str(uuid.uuid4())
                    
                    # === Pre-flight Check Helper ===
                    async def verify_position(target_conId, required_qty):
                        # Force refresh positions to handle race conditions (e.g. manual close or stop loss hit during calculation)
                        fresh_positions = await connector.ib.reqPositionsAsync()
                        # Find position for this specific conId
                        match = next((p for p in fresh_positions if p.contract.conId == target_conId), None)
                        current_qty = abs(match.position) if match else 0.0
                        
                        if current_qty < required_qty:
                            logger.warning(f"Position Mismatch for {target_conId}! Expected {required_qty}, Found {current_qty}. Skipping action.")
                            return False
                        return True

                    if signal['action'] == 'CLOSE':
                        # Double check before placing order
                        if not await verify_position(clean_contract.conId, qty):
                            continue
                            
                        trade = await executor.place_order(clean_contract, 'BUY', qty) # Buy to Close
                        
                        audit_logger.log_trade(
                            'CLOSE', clean_contract.localSymbol, qty, trade.order.lmtPrice if trade else 0,
                            signal['reason'], signal.get('context'),
                            trace_id=trace_id
                        )
                        if trade:
                            audit_logger.log_execution(trace_id, trade)
                    
                    elif signal['action'] == 'ROLL':
                        # Find Roll Candidate
                        logger.info("Executing ROLL logic...")
                        roll_candidate = await roll_finder.find_best_roll(clean_contract, underlying_price)
                        
                        if roll_candidate:
                            # Double check before executing Roll (Scanning took time!)
                            if not await verify_position(clean_contract.conId, qty):
                                continue

                            logger.info(f"Selected Roll Candidate: {roll_candidate.localSymbol}")
                            
                            # Execute Roll as a Single Combo Order (Atomic)
                            trade_roll = await executor.execute_roll(clean_contract, roll_candidate, qty, net_credit_target=0.0)
                            
                            # Log Main Roll Decision
                            audit_logger.log_trade(
                                'ROLL_COMBO', 
                                f"Combo: {clean_contract.localSymbol} -> {roll_candidate.localSymbol}", 
                                qty, 
                                trade_roll.order.lmtPrice if trade_roll else 0,
                                signal['reason'], 
                                signal.get('context'),
                                trace_id=trace_id
                            )
                            
                            # Log Individual Legs for Clarity (Same UUID)
                            audit_logger.log_trade(
                                'ROLL_CLOSE_LEG', 
                                clean_contract.localSymbol, 
                                qty, 
                                0, # Price is part of combo
                                "Closing Leg of Roll",
                                {'strike': clean_contract.strike, 'expiry': clean_contract.lastTradeDateOrContractMonth},
                                trace_id=trace_id
                            )
                            
                            audit_logger.log_trade(
                                'ROLL_OPEN_LEG', 
                                roll_candidate.localSymbol, 
                                qty, 
                                0, # Price is part of combo
                                "Opening Leg of Roll",
                                {'strike': roll_candidate.strike, 'expiry': roll_candidate.lastTradeDateOrContractMonth},
                                trace_id=trace_id
                            )

                            if trade_roll:
                                audit_logger.log_execution(trace_id, trade_roll)
                        else:
                             logger.warning("No Roll Candidate found. Holding position.")

            # 6. Check Entry Signal (Only inside Entry Window)
            if market_clock.can_trade_entry():
                # Let SignalGenerator decide if we need more positions
                entry_signal = strategy.check_entry_signal(underlying_price, vxn_value, underlying_opt_positions)
                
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
                    
                    # Pre-flight Check for Entry: Do we still need this position?
                    # Refresh positions to ensure we don't double open if a previous loop just filled something.
                    fresh_positions = await connector.ib.reqPositionsAsync()
                    # Filter for underlying options
                    fresh_opt_positions = [p for p in fresh_positions if p.contract.symbol == underlying_symbol and p.contract.secType == 'OPT']
                    
                    # Re-verify signal condition (simplistic check: total quantity)
                    # We reuse logic from SignalGenerator, or just check if total qty is still below target?
                    # Let's trust SignalGenerator's context which had 'current_qty'.
                    # If fresh total > context['current_qty'], abort.
                    
                    fresh_total_qty = sum(abs(p.position) for p in fresh_opt_positions)
                    expected_qty_at_signal = entry_signal['context']['current_qty']
                    
                    if fresh_total_qty > expected_qty_at_signal:
                         logger.warning(f"Entry Pre-flight Mismatch: Total Qty changed from {expected_qty_at_signal} to {fresh_total_qty}. Skipping Entry.")
                         continue
                    
                    # Generate Trace ID for audit linking
                    import uuid
                    trace_id = str(uuid.uuid4())
                    
                    # Execute Order (Sell to Open)
                    trade = await executor.place_order(best_contract, 'SELL', qty)
                    
                    if trade:
                        audit_logger.log_trade(
                            'OPEN', best_contract.localSymbol, qty, trade.order.lmtPrice,
                            entry_signal['reason'], entry_signal.get('context'),
                            trace_id=trace_id
                        )
                        audit_logger.log_execution(trace_id, trade)
                    else:
                        logger.error(f"Order placement failed for {best_contract.localSymbol} (Likely no market data). Skipping.")

            else:
                 logger.info("Outside Entry Window. Skipping new trades.")

            # Sleep before next cycle
            await asyncio.sleep(60) # Check every minute

        except Exception as e:
            logger.error(f"Error in main loop: {e}")
            await asyncio.sleep(5)
            # If critical error (e.g. logic bug), maybe don't restart?
            # But for robustness, we usually restart.
            return True

async def main():
    logging.basicConfig(level=logging.INFO, 
                        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    logger = logging.getLogger('Supervisor')
    
    logger.info("Starting Strategy Supervisor...")
    while True:
        try:
            should_restart = await run_strategy_session()
            if not should_restart:
                break
            
            logger.info("Session ended. Restarting in 5 seconds...")
            await asyncio.sleep(5)
            
        except KeyboardInterrupt:
            logger.info("Supervisor stopped by user.")
            break
        except Exception as e:
            logger.critical(f"Supervisor crashed: {e}")
            await asyncio.sleep(60)

if __name__ == "__main__":
    asyncio.run(main())
