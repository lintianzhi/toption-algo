import asyncio
import logging
import yaml
import sys
from datetime import datetime, timedelta
from pathlib import Path
import uuid

# Patch for nested event loops (Jupyter/Interactive environments)
import nest_asyncio
nest_asyncio.apply()

from broker.connector import IBConnector
from broker.data_feed import DataFeed
from strategy.signal import SignalGenerator
from strategy.roll_finder import RollFinder
from execution.order_executor import OrderExecutor
from utils.time_utils import MarketClock
from utils.audit_logger import AuditLogger
from utils.telegram_bot import TelegramBot

# Load config
def load_config(path='config/config.yaml'):
    with open(path, 'r') as f:
        return yaml.safe_load(f)

class SessionContext:
    def __init__(self):
        self.trading_enabled = True

async def run_strategy_session(bot=None, suppress_alert=False, dip_state=None):
    """
    Runs a single session of the strategy.
    Args:
        bot: An initialized TelegramBot instance (optional).
        suppress_alert: If True, suppresses startup connection alerts.
        dip_state: Dict tracking daily trigger state {'date': date, 'triggered': set()}.
    Returns: Status (True/False/String) indicating restart behavior.
    """
    logger = logging.getLogger('Main')
    config = load_config()
    
    context = SessionContext()

    # --- Initialize Components ---
    connector = IBConnector(
        host=config['ibkr']['host'],
        port=config['ibkr']['port'],
        client_id=config['ibkr']['client_id']
    )
    audit_logger = AuditLogger()
    
    # Declare feed early for closure access in callbacks
    feed = None
    market_clock = MarketClock(config) # Declare market_clock early too
    
    # --- Define Bot Callbacks ---
    if bot:
        async def get_health():
            conn_status = "✅ Connected" if connector.is_connected() else "❌ Disconnected"
            logic_status = "▶️ Running" if context.trading_enabled else "🛑 Stopped"
            
            # Expanded Market Time Info
            mt_status = "✅ Ready" if market_clock.is_time_data_ready() else "⚠️ Missing"
            mt_details = ""
            if market_clock.is_time_data_ready():
                # Fix 1900-01-01: Combine with current date for display
                # Note: This is just for display and assumes the current date matches the market session date.
                now_date = datetime.now().date()
                open_dt = datetime.combine(now_date, market_clock.market_open_time)
                close_dt = datetime.combine(now_date, market_clock.market_close_time)
                
                open_str = open_dt.strftime('%Y-%m-%d %H:%M:%S')
                close_str = close_dt.strftime('%Y-%m-%d %H:%M:%S')
                mt_details = f"\nOpen: {open_str}\nClose: {close_str}"

            # Timezone & Consistency Check
            sys_now = datetime.now().astimezone()
            market_now = market_clock.get_current_time()
            
            # Check if offsets match (ignore minor differences like seconds, focus on minutes/hours)
            sys_offset = sys_now.utcoffset() or timedelta(0)
            mkt_offset = market_now.utcoffset() or timedelta(0)
            
            tz_msg = ""
            if sys_offset != mkt_offset:
                tz_msg = f"\n⚠️ TZ Mismatch: Local {sys_now.strftime('%Z')} ({sys_offset}) != Market {market_now.strftime('%Z')} ({mkt_offset})"

            return (f"Status: {conn_status}\n"
                    f"Logic: {logic_status}\n"
                    f"MarketTimes: {mt_status}{mt_details}\n"
                    f"SysTime: {sys_now.strftime('%Y-%m-%d %H:%M:%S %Z')}"
                    f"{tz_msg}")
        
        async def get_positions():
            if not connector.is_connected():
                return "❌ IBKR Disconnected"
            
            # Fetch Market Data for Header
            market_info = ""
            if feed:
                try:
                    price = await feed.get_underlying_price()
                    vxn = await feed.get_vxn()
                    symbol = config['symbol']['underlying']
                    vol_idx = config['symbol']['volatility_index']
                    market_info = f"📉 Market: {symbol}={price:.2f} | {vol_idx}={vxn:.2f}\n"
                    market_info += "──────────────────────\n"
                except Exception:
                    pass

            positions = await connector.ib.reqPositionsAsync()
            lines = []
            for p in positions:
                if p.position != 0:
                    # Correct multiplier logic for options vs stocks
                    multiplier = 1.0
                    if p.contract.secType == 'OPT' and p.contract.multiplier:
                        try:
                            multiplier = float(p.contract.multiplier)
                        except ValueError:
                            multiplier = 100.0 # Default for options if parsing fails
                    
                    avg_price = p.avgCost / multiplier
                    lines.append(f"{p.contract.localSymbol}: {p.position} (Avg: {avg_price:.2f})")
            
            pos_text = "\n".join(lines) if lines else "No open positions."
            return f"{market_info}{pos_text}"

        async def stop_logic():
            context.trading_enabled = False
            logger.warning("Trading Logic STOPPED via Telegram.")

        async def resume_logic():
            context.trading_enabled = True
            logger.info("Trading Logic RESUMED via Telegram.")

        # Bind callbacks to the long-running bot
        bot.get_health_callback = get_health
        bot.get_positions_callback = get_positions
        bot.stop_logic_callback = stop_logic
        bot.resume_logic_callback = resume_logic
        
        # await bot.send_message("🤖 System Session Starting...", level='INFO')

    try:
        await connector.connect()
    except Exception as e:
        logger.error(f"Initial connection failed: {e}")
        # Only send alert if we haven't sent one for this connection sequence
        if bot and not suppress_alert: 
            await bot.send_message(f"Startup Connection Failed: {e}", level='ALERT')
        await asyncio.sleep(60)
        return 'CONNECT_FAIL' # Restart

    # --- Startup: Cancel Existing Orders for Configured Symbol ---
    try:
        logger.info("Checking for existing orders to cancel...")
        # Use reqAllOpenOrdersAsync to ensure we see orders from previous sessions/clientIds
        existing_orders = await connector.ib.reqAllOpenOrdersAsync()
        target_symbol = config['symbol']['underlying']
        
        cancelled_count = 0
        for trade in existing_orders:
            # Check symbol for both STK and OPT
            is_target = False
            if trade.contract.symbol == target_symbol:
                is_target = True
            
            if is_target:
                # If the order was placed by another client, we may need to bind it to this client or just cancel it carefully.
                # ib_insync 'cancelOrder' usually works if the order object is valid.
                # However, manual or other-client orders might have 0 as orderId in some contexts if not fully bound, 
                # but reqAllOpenOrders should populate it.
                # Error 10147 with OrderId 0 suggests we are sending a cancel for an order without a valid ID.
                
                if trade.order.orderId == 0:
                    # If orderId is 0, we can't cancel it easily via API unless we bind it. 
                    # But usually reqAllOpenOrders provides valid IDs.
                    # If it's a manual order, it has a permId.
                    logger.warning(f"Skipping cancel for {trade.contract.localSymbol} (OrderId 0). Manual intervention required.")
                    continue

                logger.info(f"Cancelling existing order: {trade.contract.localSymbol} {trade.order.action} {trade.order.totalQuantity} (ClientId: {trade.order.clientId}, OrderId: {trade.order.orderId})")
                connector.ib.cancelOrder(trade.order)
                cancelled_count += 1
        
        if cancelled_count > 0:
            msg = f"Startup: Cancelled {cancelled_count} existing orders for {target_symbol}."
            logger.info(msg)
            if bot: await bot.send_message(msg, level='INFO')
            # Wait a bit for cancellations to propagate
            await asyncio.sleep(2)
            
    except Exception as e:
        logger.error(f"Failed to cancel existing orders on startup: {e}")

    feed = DataFeed(connector, config)
    executor = OrderExecutor(connector, config)
    strategy = SignalGenerator(config)
    roll_finder = RollFinder(feed, config)
    
    # Wait for market details on startup
    try:
        underlying_contract = feed.underlying_contract
        await market_clock.update_market_hours(connector, underlying_contract)
    except Exception as e:
        logger.error(f"Failed to fetch market hours: {e}")
        if bot: await bot.send_message(f"Market Data Error: {e}", level='WARNING')
        # Don't kill session yet, maybe we can fetch it later
        
    logger.info("Strategy Session Started.")
    if bot: await bot.send_message("Strategy Session Started.", level='SUCCESS')

    # Tracking for Daily Restart
    # We want to restart every day between 8:00 and 9:00 AM.
    # If we start BEFORE 8:00 AM today, we want to restart TODAY at 8:00 AM.
    # If we start AFTER 8:00 AM today, we want to restart TOMORROW at 8:00 AM.
    
    current_startup_dt = datetime.now()
    target_restart_date = current_startup_dt.date()
    
    # If we are already past 8 AM, the next restart is tomorrow.
    if current_startup_dt.hour >= 8:
        target_restart_date = target_restart_date + timedelta(days=1)
        
    logger.info(f"Session Start: {current_startup_dt}. Next Scheduled Restart: {target_restart_date} @ 08:00-09:00")

    
    underlying_symbol = config['symbol']['underlying']
    
    last_positions_summary = None
    was_connected = True

    try:
        while True:
            # 1. Check Connection
            if not connector.is_connected():
                if was_connected:
                    logger.warning("Connection lost inside loop.")
                    if bot: await bot.send_message("Connection Lost! Attempting reconnect...", level='ALERT')
                    was_connected = False
                
                try:
                    await connector.reconnect()
                    logger.info("Reconnect successful.")
                    if bot: await bot.send_message("Connection Restored.", level='SUCCESS')
                    return True # Restart session to refresh subscriptions
                except Exception:
                    logger.error("Reconnect failed.")
                    await asyncio.sleep(5)
                    return True # Restart completely

            was_connected = True

            # 1.1 Telegram Watchdog
            if bot and not bot.is_running():
                logger.error("Telegram Bot Polling has stopped! Restarting session to recover.")
                # 这里不需要 return True，因为 bot 是独立的
                # 但如果是 bot 死了，也许我们需要重启 bot，但这在当前架构下比较难，
                # 除非 main 循环里能检测 bot 状态并重启。
                # 暂时保持仅仅是 log error，不重启策略 session，因为策略可以没有 bot 运行。

            # 1.2 Recovery: Ensure Market Times are Set
            if not market_clock.is_time_data_ready():
                logger.info("Attempting to fetch missing Market Hours...")
                try:
                    await market_clock.update_market_hours(connector, feed.underlying_contract)
                except Exception as e:
                    logger.error(f"Retry fetching market hours failed: {e}")

            # 2. Daily Restart Check
            current_dt = datetime.now()
            
            # Restart if we've reached the target date AND it's >= 8:00 AM
            if current_dt.date() >= target_restart_date and current_dt.hour >= 8:
                logger.info(f"Daily Scheduled Restart (Target: {target_restart_date}, Current: {current_dt}).")
                if bot: await bot.send_message(f"Daily Scheduled Restart ({current_dt}).", level='INFO')
                connector.disconnect()
                return True

            
            # Check Logic Switch
            if not context.trading_enabled:
                await asyncio.sleep(5)
                continue

            # 3. Get Data
            try:
                underlying_price = await feed.get_underlying_price()
                vxn_value = await feed.get_vxn() 
            except Exception as e:
                logger.error(f"Data Fetch Error: {e}")
                await asyncio.sleep(10)
                continue
            
            # 4. Get Existing Positions
            positions = await connector.ib.reqPositionsAsync()
            
            # Log/Notify positions on change
            # Format explicitly here for consistency with bot
            current_positions_summary_list = []
            for p in positions:
                if p.contract.symbol == underlying_symbol and p.position != 0:
                    # Correct multiplier logic for options vs stocks
                    multiplier = 1.0
                    if p.contract.secType == 'OPT' and p.contract.multiplier:
                        try:
                            multiplier = float(p.contract.multiplier)
                        except ValueError:
                            multiplier = 100.0 # Default fallback
                    
                    avg = p.avgCost / multiplier
                    current_positions_summary_list.append(f"{p.contract.localSymbol}:{p.position}@{avg:.2f}")
            
            current_positions_summary = sorted(current_positions_summary_list)
            
            if current_positions_summary != last_positions_summary:
                logger.info(f"Account Positions: {current_positions_summary}")
                if bot: 
                    await bot.send_message(f"Positions Changed:\n{current_positions_summary}", level='INFO')
                last_positions_summary = current_positions_summary
            
            # --- Get Open Orders (Once per loop) ---
            open_orders = await connector.ib.reqOpenOrdersAsync()

            # --- FEATURE: Sell if Exercised (Long Stock) ---
            stock_positions = [p for p in positions if p.contract.symbol == underlying_symbol and p.contract.secType == 'STK']
            for pos in stock_positions:
                if pos.position > 0:
                    # Check if we already have a pending sell order for this stock
                    is_pending_sell = False
                    for trade in open_orders:
                        if trade.contract.secType == 'STK' and trade.contract.symbol == underlying_symbol and trade.order.action == 'SELL':
                            is_pending_sell = True
                            break
                    
                    if is_pending_sell: continue

                    msg = f"ASSIGNMENT DETECTED: Holding {pos.position} {underlying_symbol}. Selling..."
                    logger.warning(msg)
                    if bot: await bot.send_message(msg, level='ALERT')
                    
                    try:
                        from ib_insync import Stock
                        sell_contract = Stock(pos.contract.symbol, 'SMART', pos.contract.currency)
                        
                        trade = await executor.place_order(sell_contract, 'SELL', abs(pos.position))
                        
                        trace_id = str(uuid.uuid4())
                        audit_logger.log_trade(
                            'CLOSE_ASSIGNMENT', sell_contract.localSymbol, abs(pos.position), trade.order.lmtPrice,
                            "Assigned Stock - Auto Sell", {'reason': 'assignment_protection'}, trace_id=trace_id
                        )
                        if trade: audit_logger.log_execution(trace_id, trade)
                            
                        logger.info(f"Placed sell order: {trade}")
                        if bot: await bot.send_message(f"Placed Assignment Sell Order: {trade.orderStatus.status}", level='INFO')
                    except Exception as e:
                        logger.error(f"Failed to sell assigned stock: {e}")
                        if bot: await bot.send_message(f"FAILED to sell assigned stock: {e}", level='ALERT')

            # Filter for Option positions
            underlying_opt_positions = [
                p for p in positions 
                if p.contract.symbol == underlying_symbol 
                and p.contract.secType == 'OPT'
                and abs(p.position) > 0
            ]
            
            # --- Logic Gate for Option Strategies ---
            # IMPORTANT: We allow pass-through if we hold a 0DTE option, 
            # even if market_clock.can_manage_positions() is False (e.g. last 5 mins).
            
            # If the market is literally closed, we can never trade options. Sleep.
            if not market_clock.is_market_open():
                await asyncio.sleep(60)
                continue

            is_market_active = market_clock.can_manage_positions()
            has_0dte = False
            today_str = market_clock.get_current_time().strftime('%Y%m%d')
            
            for pos in underlying_opt_positions:
                if pos.contract.lastTradeDateOrContractMonth == today_str:
                    has_0dte = True
                    break
            
            # If market is open but outside the manage window, AND we don't have urgent 0DTEs, we sleep.
            if not is_market_active and not has_0dte:
                # logger.info("Market Outside Management Window - Sleeping")
                await asyncio.sleep(60)
                continue

            # 5. Check Exit/Roll Signals
            for pos in underlying_opt_positions:
                contract = pos.contract
                contract.exchange = 'SMART' 
                
                # Check pending orders
                is_pending = False
                for trade in open_orders:
                    if trade.contract.conId == contract.conId: is_pending = True; break
                    if trade.contract.secType == 'BAG':
                        for leg in trade.contract.comboLegs:
                            if leg.conId == contract.conId: is_pending = True; break
                
                if is_pending: continue

                # Get Data
                opt_ticker = connector.ib.reqMktData(contract, '', False, False)
                await asyncio.sleep(0.5)
                current_delta = opt_ticker.modelGreeks.delta if opt_ticker.modelGreeks else 0.0
                
                # Correct Avg Price calculation based on multiplier
                # For options, multiplier is usually 100
                multiplier = 1.0
                if contract.secType == 'OPT' and contract.multiplier:
                    try:
                        multiplier = float(contract.multiplier)
                    except ValueError:
                        multiplier = 100.0 # Default fallback
                
                avg_price = pos.avgCost / multiplier

                pos_data = {
                    'avgPrice': avg_price,
                    'marketPrice': opt_ticker.marketPrice(),
                    'strike': contract.strike,
                    'expiry': contract.lastTradeDateOrContractMonth,
                    'delta': current_delta
                }
                
                signal = strategy.check_exit_signal(
                    pos_data, underlying_price, current_delta, 
                    market_clock.get_current_time(), 
                    market_close_time=market_clock.market_close_time
                )
                
                if signal:
                    logger.info(f"Signal Generated: {signal} for {contract.localSymbol}")
                    if bot: await bot.send_message(f"Signal: {signal['action']} {contract.localSymbol} ({signal['reason']})", level='INFO')
                    
                    qty = abs(pos.position)
                    from ib_insync import Option
                    clean_contract = Option(
                        symbol=contract.symbol,
                        lastTradeDateOrContractMonth=contract.lastTradeDateOrContractMonth,
                        strike=contract.strike,
                        right=contract.right,
                        exchange='SMART',
                        currency=contract.currency
                    )
                    clean_contract.conId = contract.conId
                    clean_contract.exchange = 'SMART' 
                    
                    trace_id = str(uuid.uuid4())
                    
                    # Pre-flight verify
                    async def verify_position(target_conId, required_qty):
                        fresh_positions = await connector.ib.reqPositionsAsync()
                        match = next((p for p in fresh_positions if p.contract.conId == target_conId), None)
                        current_qty = abs(match.position) if match else 0.0
                        if current_qty < required_qty:
                            msg = f"Pos Mismatch for {target_conId}: Need {required_qty}, Have {current_qty}"
                            logger.warning(msg)
                            return False
                        return True

                    if signal['action'] == 'CLOSE':
                        if not await verify_position(clean_contract.conId, qty): continue
                        
                        if bot: await bot.send_message(f"Executing CLOSE for {clean_contract.localSymbol}", level='ALERT')
                        
                        trade = await executor.place_order(clean_contract, 'BUY', qty)
                        
                        if trade:
                            exec_price = trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice > 0 else pos_data['marketPrice']
                            pnl = (avg_price - exec_price) * qty * multiplier
                            price_src = "Exec" if trade.orderStatus.avgFillPrice > 0 else "Mkt"
                            msg_pnl = f"📊 Close Report: Cost {avg_price:.2f} | {price_src} {exec_price:.2f} | PnL {pnl:+.2f}"
                            logger.info(msg_pnl)
                            if bot: await bot.send_message(msg_pnl, level='INFO')

                        audit_logger.log_trade(
                            'CLOSE', clean_contract.localSymbol, qty, trade.order.lmtPrice if trade else 0,
                            signal['reason'], signal.get('context'), trace_id=trace_id
                        )
                        if trade: audit_logger.log_execution(trace_id, trade)
                    
                    elif signal['action'] == 'ROLL':
                        logger.info("Executing ROLL logic...")
                        roll_candidate = await roll_finder.find_best_roll(clean_contract, underlying_price)
                        
                        if roll_candidate:
                            if not await verify_position(clean_contract.conId, qty): continue

                            msg = f"Rolling {clean_contract.localSymbol} -> {roll_candidate.localSymbol}"
                            logger.info(msg)
                            if bot: await bot.send_message(msg, level='INFO')
                            
                            trade_roll = await executor.execute_roll(clean_contract, roll_candidate, qty, net_credit_target=0.0)
                            
                            if trade_roll:
                                old_exit_price = pos_data['marketPrice']
                                pnl = (avg_price - old_exit_price) * qty * multiplier
                                msg_pnl = f"📊 Roll Report (Old): Cost {avg_price:.2f} | Mkt {old_exit_price:.2f} | PnL {pnl:+.2f}"
                                logger.info(msg_pnl)
                                if bot: await bot.send_message(msg_pnl, level='INFO')

                            audit_logger.log_trade(
                                'ROLL_COMBO', f"{clean_contract.localSymbol}->{roll_candidate.localSymbol}", qty, 
                                trade_roll.order.lmtPrice if trade_roll else 0, signal['reason'], signal.get('context'), trace_id=trace_id
                            )
                            if trade_roll: 
                                audit_logger.log_execution(trace_id, trade_roll)
                            else:
                                if bot: await bot.send_message("Roll Order Failed.", level='ALERT')

                        else:
                             msg = f"Roll Failed: No candidate found for {clean_contract.localSymbol}. Closing position to mitigate risk."
                             logger.warning(msg)
                             if bot: await bot.send_message(msg, level='ALERT')
                             
                             # Fallback to CLOSE
                             trade = await executor.place_order(clean_contract, 'BUY', qty)
                             
                             audit_logger.log_trade(
                                 'CLOSE_FORCE', clean_contract.localSymbol, qty, 
                                 trade.order.lmtPrice if trade else 0,
                                 "Roll Failed - Forced Close", 
                                 signal.get('context'), 
                                 trace_id=trace_id
                             )
                             if trade: 
                                 audit_logger.log_execution(trace_id, trade)

            # 6. Check DIP SELL PUT Signal
            dip_config = config['strategy'].get('dip_sell_put', {})
            if dip_config.get('enabled') and is_market_active and dip_state is not None:
                current_sp_qty = sum(abs(p.position) for p in underlying_opt_positions)
                
                # Get Drop %
                drop_pct = await feed.get_underlying_daily_drop_pct()
                
                for idx, rule in enumerate(dip_config.get('rules', [])):
                    if idx in dip_state['triggered']:
                        continue
                        
                    if drop_pct >= rule['drop_pct']:
                        if current_sp_qty < rule['max_pos']:

                            max_add_qty = math.min(rule['max_pos'] - current_sp_qty, rule['add_qty'])
                            # Trigger!
                            dip_signal = strategy.get_dip_sell_signal(underlying_price, vxn_value, rule, max_add_qty)
                            
                            logger.info(f"DIP SELL Triggered: {dip_signal}")
                            
                            target_dte = dip_signal['dte']
                            target_strike = dip_signal['strike']
                            qty = dip_signal['qty']
                            
                            chain = await feed.get_option_chain(target_dte)
                            puts = [c for c in chain if c.right == 'P']
                            if not puts:
                                logger.warning(f"No puts found for Dip Sell DTE={target_dte}")
                                continue

                            best_contract = min(puts, key=lambda x: abs(x.strike - target_strike))
                            
                            msg = f"📉 DIP SELL: Sell {qty}x {best_contract.localSymbol} (Strike {best_contract.strike}, DTE {target_dte}, Drop {drop_pct:.2f}%)"
                            logger.info(msg)
                            if bot: await bot.send_message(msg, level='INFO')
                            
                            # Pre-flight Check (Fresh Positions + Open Orders)
                            fresh_positions = await connector.ib.reqPositionsAsync()
                            fresh_opt_pos = [p for p in fresh_positions if p.contract.symbol == underlying_symbol and p.contract.secType == 'OPT']
                            fresh_qty = sum(abs(p.position) for p in fresh_opt_pos)
                            
                            open_orders_req = await connector.ib.reqOpenOrdersAsync()
                            pending_qty = 0
                            for o in open_orders_req:
                                if o.contract.symbol == underlying_symbol and o.contract.secType == 'OPT' and o.order.action == 'SELL':
                                    pending_qty += (o.order.totalQuantity - o.order.filledQuantity)

                            total_exposure = fresh_qty + pending_qty
                            
                            if total_exposure + max_add_qty > rule['max_pos']:
                                logger.warning(f"Dip Sell Skipped: Max Exposure Reached ({fresh_qty} Pos + {pending_qty} Pending + {max_add_qty} > {rule['max_pos']})")
                                continue

                            # Execute
                            trace_id = str(uuid.uuid4())
                            trade = await executor.place_order(best_contract, 'SELL', qty)
                            
                            if trade:
                                # Mark as triggered IMMEDIATELY
                                dip_state['triggered'].add(idx)
                                
                                audit_logger.log_trade(
                                    'OPEN_DIP', best_contract.localSymbol, qty, trade.order.lmtPrice,
                                    dip_signal['reason'], dip_signal.get('context'), trace_id=trace_id
                                )
                                audit_logger.log_execution(trace_id, trade)
                            else:
                                if bot: await bot.send_message(f"Dip Sell Order Failed for {best_contract.localSymbol}", level='ALERT')

            # 7. Check Entry Signal (Only if Market Active)
            if is_market_active and market_clock.can_trade_entry():
                # Check for pending entry orders first to avoid duplicates
                # We specifically check for open SELL orders on Puts
                open_orders_req = await connector.ib.reqOpenOrdersAsync()
                pending_entry_qty = 0
                for o in open_orders_req:
                    if (o.contract.symbol == underlying_symbol and 
                        o.contract.secType == 'OPT' and 
                        o.contract.right == 'P' and
                        o.order.action == 'SELL'): 
                        # Check remaining quantity
                        remaining = o.order.totalQuantity - o.order.filledQuantity
                        if remaining > 0:
                            pending_entry_qty += remaining
                
                if pending_entry_qty > 0:
                    logger.info(f"Skipping Entry Check: Found {pending_entry_qty} pending SELL orders (potential entry duplicates).")
                    await asyncio.sleep(60)
                    continue

                entry_signal = strategy.check_entry_signal(underlying_price, vxn_value, underlying_opt_positions)
                
                if entry_signal and entry_signal['action'] == 'OPEN':
                    logger.info(f"Entry Signal: {entry_signal}")
                    
                    target_dte = entry_signal['dte']
                    target_strike = entry_signal['strike']
                    qty = entry_signal['qty']
                    
                    chain = await feed.get_option_chain(target_dte)
                    puts = [c for c in chain if c.right == 'P']
                    if not puts:
                        logger.warning(f"No puts found for DTE={target_dte}")
                        continue

                    best_contract = min(puts, key=lambda x: abs(x.strike - target_strike))
                    
                    msg = f"Opening Entry: Sell {qty}x {best_contract.localSymbol} (Strike {best_contract.strike})"
                    logger.info(msg)
                    if bot: await bot.send_message(msg, level='INFO')
                    
                    # Pre-flight re-check
                    fresh_positions = await connector.ib.reqPositionsAsync()
                    fresh_opt_positions = [p for p in fresh_positions if p.contract.symbol == underlying_symbol and p.contract.secType == 'OPT']
                    fresh_total_qty = sum(abs(p.position) for p in fresh_opt_positions)
                    expected_qty_at_signal = entry_signal['context']['current_qty']
                    
                    if fresh_total_qty > expected_qty_at_signal:
                         logger.warning("Entry Aborted: Position count changed.")
                         continue
                    
                    trace_id = str(uuid.uuid4())
                    trade = await executor.place_order(best_contract, 'SELL', qty)
                    
                    if trade:
                        audit_logger.log_trade(
                            'OPEN', best_contract.localSymbol, qty, trade.order.lmtPrice,
                            entry_signal['reason'], entry_signal.get('context'), trace_id=trace_id
                        )
                        audit_logger.log_execution(trace_id, trade)
                    else:
                        if bot: await bot.send_message(f"Entry Order Failed for {best_contract.localSymbol}", level='ALERT')

            await asyncio.sleep(60)

    except Exception as e:
        logger.error(f"Error in main loop: {e}")
        if bot: await bot.send_message(f"Main Loop Crash: {e}", level='ALERT')
        await asyncio.sleep(5)
        return True
    finally:
        # Don't shutdown bot here. Just clear callbacks if needed, or let next session overwrite them.
        # Clearing callbacks is good practice to avoid calling dead objects.
        if bot:
            bot.get_health_callback = None
            bot.get_positions_callback = None
            bot.stop_logic_callback = None
            bot.resume_logic_callback = None
            await bot.send_message("⚠️ Strategy Session Ended (Reconnecting...)", level='WARNING')


async def main():
    logging.basicConfig(level=logging.INFO, 
                        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    logger = logging.getLogger('Supervisor')
    
    config = load_config()
    bot = None
    
    # --- Initialize Telegram Bot (Long-Running) ---
    if config.get('telegram', {}).get('token'):
        try:
            bot = TelegramBot(
                token=config['telegram']['token'],
                allowed_users=config['telegram']['allowed_users']
            )
            await bot.initialize()
            logger.info("Telegram Bot initialized successfully.")
        except Exception as e:
            logger.error(f"Failed to initialize Telegram Bot: {e}")
            bot = None # Continue without bot if failed

    logger.info("Starting Strategy Supervisor...")
    
    dip_state = {'date': datetime.now().date(), 'triggered': set()}
    connection_alert_sent = False
    try:
        while True:
            # Daily Reset Logic for State
            if datetime.now().date() > dip_state['date']:
                 logger.info("New Day: Resetting Dip Buy State.")
                 dip_state = {'date': datetime.now().date(), 'triggered': set()}

            try:
                # Pass the long-running bot instance and state to the session
                status = await run_strategy_session(bot, suppress_alert=connection_alert_sent, dip_state=dip_state)
                
                if status == 'CONNECT_FAIL':
                    connection_alert_sent = True
                    continue # Retry immediately (already slept inside)
                else:
                    connection_alert_sent = False

                if not status:
                    break
                
                logger.info("Session ended. Restarting in 5 seconds...")
                await asyncio.sleep(5)
                
            except Exception as e:
                logger.critical(f"Supervisor loop crashed: {e}")
                if bot: await bot.send_message(f"🔥 SUPERVISOR CRASH: {e}", level='ALERT')
                await asyncio.sleep(60)
    except KeyboardInterrupt:
        logger.info("Supervisor stopped by user.")
    finally:
        if bot:
            await bot.shutdown()

if __name__ == "__main__":
    asyncio.run(main())