import asyncio
import copy
import logging
import math
import os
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
from strategy.entry_policy import pending_entry_quantity, has_pending_combo
from strategy.roll_policy import allocate_rolls
from execution.order_executor import OrderExecutor, keep_ib_order_log
from execution.extended_take_profit import ExtendedTakeProfit
from execution.forced_close import ForcedClose
from execution.roll_retry import RollRetry
from utils.time_utils import MarketClock
from utils.audit_logger import AuditLogger
from utils.telegram_bot import TelegramBot
from utils.positions_summary import format_entry_summary

# Load config
def load_config(path='config/config.yaml'):
    with open(path, 'r') as f:
        config = yaml.safe_load(f)

    # Environment-specific Telegram credentials and authorization must not
    # live in the shared strategy configuration.
    telegram = config.setdefault('telegram', {})
    telegram['token'] = os.environ.get('TOPTION_TELEGRAM_TOKEN', '')
    allowed_users = os.environ.get('TOPTION_TELEGRAM_ALLOWED_USERS', '')
    telegram['allowed_users'] = [
        int(uid)
        for uid in allowed_users.replace(',', ' ').split()
        if uid
    ]

    # An empty account ID is valid for paper/test environments; IBKR will use
    # the connected managed account. Production can pin an explicit account.
    config.setdefault('account', {})['id'] = os.environ.get(
        'TOPTION_ACCOUNT_ID', ''
    ).strip()
    config.setdefault('ibkr', {})['port'] = int(
        os.environ.get('TOPTION_IBKR_PORT', '7497')
    )

    return config


def get_previous_close(ticker):
    """Return a valid previous close, or NaN when the feed has none."""
    for attr in ('close', 'delayedClose'):
        value = getattr(ticker, attr, float('nan'))
        if value == value and value > 0:
            return value
    return float('nan')


class SessionContext:
    def __init__(self):
        self.trading_enabled = True

async def run_strategy_session(bot=None, suppress_alert=False, close_intents=None, roll_retries=None):
    """
    Runs a single session of the strategy.
    Args:
        bot: An initialized TelegramBot instance (optional).
        suppress_alert: If True, suppresses startup connection alerts.
    Returns: Status (True/False/String) indicating restart behavior.
    """
    logger = logging.getLogger('Main')
    config = load_config()
    
    context = SessionContext()
    if close_intents is None:
        close_intents = {}
    if roll_retries is None:
        roll_retries = {}

    # --- Initialize Components ---
    connector = IBConnector(
        host=config['ibkr']['host'],
        port=config['ibkr']['port'],
        client_id=config['ibkr']['client_id'],
        allow_delayed_data=config.get('ibkr', {}).get('allow_delayed_data', False)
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
            async with connector.market_data.scope() as lease:
                return await get_positions_impl(lease)

        async def get_positions_impl(lease):
            if not connector.is_connected():
                return "❌ IBKR Disconnected"
            
            # Fetch Market Data for Header
            market_header = ""
            price, vxn, daily_change = None, None, None
            if feed:
                try:
                    price = await feed.get_underlying_price()
                    vxn = await feed.get_vxn()
                    symbol = config['symbol']['underlying']
                    vol_idx = config['symbol']['volatility_index']
                    market_header = f"📉 Market: {symbol}={price:.2f} | {vol_idx}={vxn:.2f}\n"
                except Exception:
                    pass

                if price is not None and math.isfinite(price) and price > 0:
                    try:
                        daily_change = await feed.get_underlying_daily_change_pct(price)
                    except Exception:
                        logger.warning('Positions summary: daily change unavailable.')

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
                    contract_copy = copy.copy(contract)
                    if contract_copy.secType == 'STK' and contract_copy.symbol == 'QQQ':
                        contract_copy.exchange = 'ISLAND'
                    else:
                        contract_copy.exchange = 'SMART'
                    try:
                        tickers[contract.conId] = await lease.get(contract_copy)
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

            # 1. Try to get official broker Daily PnL (includes today's trades and commissions)
            broker_daily_pnl = float('nan')
            account = config.get('account', {}).get('id') or (connector.ib.managedAccounts()[0] if connector.ib.managedAccounts() else "")
            if not account:
                logger.warning("Account ID is empty (managedAccounts is empty). Cannot fetch broker PnL.")
            else:
                try:
                    # Search existing PnL subscription first to avoid AssertionError in ib_insync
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
                except Exception as e:
                    logger.error(f"Error fetching broker PnL: {e}", exc_info=True)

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
                    # Missing delayed data should only suppress daily PnL,
                    # never break /positions.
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
            entry_summary = format_entry_summary(config, price, vxn, daily_change, active_positions)
            return f"{market_header}{daily_pnl_line}{entry_summary}{divider}{pos_text}"

        async def stop_logic():
            context.trading_enabled = False
            logger.warning("Trading Logic STOPPED via Telegram.")

        async def resume_logic():
            context.trading_enabled = True
            logger.info("Trading Logic RESUMED via Telegram.")

        async def flatten_logic():
            if not connector.is_connected():
                return "❌ IBKR Disconnected"
            try:
                # Cancel all pending open orders to prevent double ordering
                open_orders = await connector.ib.reqOpenOrdersAsync()
                for trade in open_orders:
                    connector.ib.cancelOrder(trade.order)
                if open_orders:
                    await asyncio.sleep(0.5)

                positions = await connector.ib.reqPositionsAsync()
            except Exception as e:
                return f"❌ Error preparing flatten: {e}"

            active_options = [p for p in positions if p.position != 0 and p.contract and p.contract.secType == 'OPT']
            if not active_options:
                return "No open option positions to flatten."

            from ib_insync import MarketOrder
            closed_summary = []
            for p in active_options:
                action = 'BUY' if p.position < 0 else 'SELL'
                qty = int(abs(p.position))
                try:
                    contract = p.contract
                    contract.exchange = 'SMART'
                    order = MarketOrder(action, qty)
                    account_id = config.get('account', {}).get('id', '')
                    if account_id:
                        order.account = account_id
                    trade = connector.ib.placeOrder(contract, order)
                    closed_summary.append(f"⚡ FLATTEN MKT: {contract.localSymbol} {action} {qty}")
                except Exception as e:
                    closed_summary.append(f"{p.contract.localSymbol}: Error {e}")
            return "\n".join(closed_summary)

        # Bind callbacks to the long-running bot
        bot.get_health_callback = get_health
        bot.get_positions_callback = get_positions
        bot.stop_logic_callback = stop_logic
        bot.resume_logic_callback = resume_logic
        bot.flatten_logic_callback = flatten_logic
        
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
    extended_tp = ExtendedTakeProfit(connector, config, market_clock)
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

            # Outside RTH is a separate close-only path: no VXN dependency,
            # assignment sale, stop loss, forced expiry exit, roll or entry.
            if not market_clock.is_market_open():
                await extended_tp.run()
                await asyncio.sleep(30)
                continue

            # 3. Get Data
            try:
                underlying_price = await feed.get_underlying_price()
                vxn_value = await feed.get_vxn() 
                if underlying_price <= 0.0 or vxn_value <= 0.0:
                    logger.error(f"Invalid market data received (Timeout or Unresolved): QQQ={underlying_price:.2f}, VXN={vxn_value:.2f}. Skipping loop iteration.")
                    await asyncio.sleep(5)
                    continue
            except Exception as e:
                logger.error(f"Data Fetch Error: {e}")
                await asyncio.sleep(10)
                continue
            
            # 4. Get Existing Positions
            positions = await connector.ib.reqPositionsAsync()
            held_ids = {p.contract.conId for p in positions if p.position}
            shorts = {(p.account, p.contract.conId): -p.position for p in positions if p.position < 0}
            for key, retry in list(roll_retries.items()):
                if key not in shorts and await retry.ready(0, connector.ib):
                    del roll_retries[key]
            for key, intent in list(close_intents.items()):
                if intent.reconcile_order() and intent.short_qty(positions) <= intent.keep_short:
                    del close_intents[key]
            keep = [key for key, (quote, _) in connector.market_data.entries.items()
                    if quote.contract.conId in held_ids]
            connector.market_data.release('positions', keep=keep)
            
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
            current_stock_qty = sum(pos.position for pos in stock_positions)
            current_stock_lots = int(current_stock_qty // 100)
            
            max_held_stock_lots = config['strategy'].get('assignment', {}).get('max_held_stock_lots', 0)
            max_held_shares = max_held_stock_lots * 100
            excess_qty = int(current_stock_qty - max_held_shares)
            
            if excess_qty > 0:
                # Check if we already have a pending sell order for this stock
                is_pending_sell = False
                for trade in open_orders:
                    if trade.contract.secType == 'STK' and trade.contract.symbol == underlying_symbol and trade.order.action == 'SELL':
                        if trade.order.totalQuantity == excess_qty:
                            is_pending_sell = True
                        else:
                            logger.info(f"Cancelling incorrect pending stock sell order (Qty: {trade.order.totalQuantity} vs Expected: {excess_qty})")
                            connector.ib.cancelOrder(trade.order)
                        break
                
                if not is_pending_sell:
                    msg = f"ASSIGNMENT/EXCESS DETECTED: Holding {current_stock_qty} {underlying_symbol} (Max allowed: {max_held_shares}). Selling excess {excess_qty}..."
                    logger.warning(msg)
                    if bot: await bot.send_message(msg, level='ALERT')
                    
                    try:
                        from ib_insync import Stock
                        ref_contract = stock_positions[0].contract if stock_positions else None
                        currency = ref_contract.currency if ref_contract else config['symbol']['currency']
                        sell_contract = Stock(underlying_symbol, 'SMART', currency)
                        
                        trade = await executor.place_order(sell_contract, 'SELL', excess_qty)
                        
                        if trade is None:
                            logger.warning("Assignment sell NOT SUBMITTED: %s shares of %s remain held; will retry next cycle.",
                                           excess_qty, underlying_symbol)
                            if bot:
                                await bot.send_message(f"正股自动卖出未提交：{underlying_symbol} {excess_qty}股，暂无有效报价，等待下一轮重试。", level='WARNING')
                        else:
                            trace_id = str(uuid.uuid4())
                            audit_logger.log_trade(
                                'CLOSE_ASSIGNMENT', trade.contract.localSymbol or underlying_symbol,
                                excess_qty, trade.order.lmtPrice,
                                "Assigned Stock - Sell Order Submitted (not necessarily filled)",
                                {'reason': 'assignment_protection', 'excess_qty': excess_qty,
                                 'order_status': trade.orderStatus.status}, trace_id=trace_id
                            )
                            if executor.has_fill(trade):
                                audit_logger.log_execution(trace_id, trade)
                            logger.info("Assignment sell order submitted: status=%s", trade.orderStatus.status)
                            if bot:
                                await bot.send_message(f"Placed Assignment Sell Order: {trade.orderStatus.status}", level='INFO')
                    except Exception as e:
                        logger.error(f"Failed to sell assigned stock: {e}")
                        if bot: await bot.send_message(f"FAILED to sell assigned stock: {e}", level='ALERT')

            # Strategy-managed positions are short puts only. Long puts are
            # protection legs and must never be counted, closed, or rolled as
            # if they were short exposure.
            underlying_opt_positions = [
                p for p in positions 
                if p.contract.symbol == underlying_symbol 
                and p.contract.secType == 'OPT'
                and p.contract.right == 'P'
                and p.position < 0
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

            # --- Pre-fetch Option Market Data ---
            positions_data = {}
            for pos in underlying_opt_positions:
                contract = pos.contract
                contract.exchange = 'SMART'
                opt_ticker = await connector.market_data.get(contract, 'positions')
                positions_data[contract.conId] = {
                    'pos': pos,
                    'ticker': opt_ticker
                }
            
            await asyncio.sleep(0.5)
            
            resolved_positions = []
            for conId, data in positions_data.items():
                pos = data['pos']
                ticker = data['ticker']
                contract = pos.contract
                
                multiplier = 1.0
                if contract.secType == 'OPT' and contract.multiplier:
                    try:
                        multiplier = float(contract.multiplier)
                    except ValueError:
                        multiplier = 100.0
                
                avg_price = pos.avgCost / multiplier
                if not math.isfinite(ticker.marketPrice()) or ticker.marketPrice() <= 0:
                    continue
                current_delta = ticker.modelGreeks.delta if ticker.modelGreeks and ticker.modelGreeks.delta is not None else math.nan
                
                resolved_positions.append({
                    'pos': pos,
                    'contract': contract,
                    'avgPrice': avg_price,
                    'marketPrice': ticker.marketPrice(),
                    'strike': contract.strike,
                    'expiry': contract.lastTradeDateOrContractMonth,
                    'delta': current_delta,
                    'multiplier': multiplier
                })

            # --- 0DTE Time Exit Evaluation ---
            forced_0dte_closes = {}
            time_exit_config = config['strategy']['close'].get('time_exit', {})
            if time_exit_config.get('enabled') and market_clock.is_time_data_ready() and market_clock.is_market_open():
                mins_before = time_exit_config.get('minutes_before_close', 15)
                close_dt = datetime.combine(market_clock.get_current_time().date(), market_clock.market_close_time)
                if market_clock.get_current_time().tzinfo:
                    close_dt = close_dt.replace(tzinfo=market_clock.get_current_time().tzinfo)
                deadline_dt = close_dt - timedelta(minutes=mins_before)
                
                if market_clock.get_current_time() >= deadline_dt:
                    today_str = market_clock.get_current_time().strftime('%Y%m%d')
                    opts_0dte = [p for p in resolved_positions if p['expiry'] == today_str]
                    
                    if opts_0dte:
                        itm_0dte = []
                        otm_0dte = []
                        for p_data in opts_0dte:
                            if p_data['strike'] >= underlying_price:
                                itm_0dte.append(p_data)
                            else:
                                otm_0dte.append(p_data)
                        
                        for p_data in otm_0dte:
                            forced_0dte_closes[p_data['contract'].conId] = abs(p_data['pos'].position)
                        
                        total_itm_0dte_qty = sum(abs(p_data['pos'].position) for p_data in itm_0dte)
                        excess_to_close = (current_stock_lots + total_itm_0dte_qty) - max_held_stock_lots
                        
                        if excess_to_close > 0:
                            itm_0dte_sorted = sorted(itm_0dte, key=lambda p: p['strike'], reverse=True)
                            remaining_excess = excess_to_close
                            for p_data in itm_0dte_sorted:
                                if remaining_excess <= 0:
                                    break
                                qty_size = abs(p_data['pos'].position)
                                close_qty = min(qty_size, remaining_excess)
                                forced_0dte_closes[p_data['contract'].conId] = forced_0dte_closes.get(p_data['contract'].conId, 0) + close_qty
                                remaining_excess -= close_qty

            # --- Roll Evaluation ---
            forced_rolls = {}
            roll_config = config['strategy'].get('roll', {})
            assignment_config = config['strategy'].get('assignment', {})
            always_roll_dte = assignment_config.get('always_roll_within_dte', 7)
            roll_stop_before_close = roll_config.get(
                'stop_before_close_minutes', 15
            )
            can_roll_now = market_clock.can_roll_positions(
                roll_stop_before_close
            )

            if roll_config.get('enabled', True) and can_roll_now:
                roll_trigger = roll_config.get('trigger_itm_pct', 0.01)
                roll_triggered_positions = []
                
                for p_data in resolved_positions:
                    if p_data['strike'] > underlying_price:
                        itm_pct = (p_data['strike'] - underlying_price) / p_data['strike']
                        if itm_pct > roll_trigger:
                            pos_qty = abs(p_data['pos'].position)
                            fc_qty = forced_0dte_closes.get(p_data['contract'].conId, 0)
                            available_qty = pos_qty - fc_qty
                            if available_qty > 0:
                                dte = 999
                                try:
                                    expiry_dt = datetime.strptime(p_data['expiry'], '%Y%m%d').date()
                                    current_date = market_clock.get_current_time().date()
                                    dte = (expiry_dt - current_date).days
                                except Exception:
                                    pass
                                roll_triggered_positions.append((p_data, available_qty, dte))
                
                if roll_triggered_positions:
                    capacity = max(0, max_held_stock_lots - current_stock_lots)
                    forced_rolls = allocate_rolls(
                        roll_triggered_positions, underlying_price, capacity,
                        always_roll_dte,
                        assignment_config.get('hold_instead_of_roll_itm_pct', 0.02),
                    )

            # 5. Check Exit/Roll Signals
            for p_data in resolved_positions:
                pos = p_data['pos']
                contract = p_data['contract']
                avg_price = p_data['avgPrice']
                multiplier = p_data['multiplier']
                
                is_pending = False
                for trade in open_orders:
                    if trade.contract.conId == contract.conId: is_pending = True; break
                    if trade.contract.secType == 'BAG':
                        for leg in trade.contract.comboLegs:
                            if leg.conId == contract.conId: is_pending = True; break
                
                if is_pending: continue

                close_key = (pos.account, contract.conId)
                retry = roll_retries.get(close_key)
                if retry and not await retry.ready(abs(pos.position), connector.ib):
                    continue  # Pending cancellation or fills not yet reflected in positions.
                if retry and not forced_rolls.get(contract.conId):
                    roll_retries.pop(close_key, None)  # Roll episode ended.

                async def pursue_close(intent):
                    retry_contract = copy.copy(contract)
                    retry_contract.exchange = 'SMART'
                    trade = await executor.retry_forced_close(retry_contract, intent, lambda:
                        context.trading_enabled and market_clock.can_roll_positions(roll_stop_before_close))
                    if trade is None:
                        return  # Retain intent: no quote, pending order, or price above cap.
                    status = trade.orderStatus
                    msg = (f'Forced close #{trade.order.orderId}: {contract.localSymbol} '
                           f'{status.status}, filled {status.filled:g}/{trade.order.totalQuantity:g}, '
                           f'limit {trade.order.lmtPrice:.2f}')
                    logger.info(msg)
                    close_trace = str(uuid.uuid4())
                    audit_logger.log_trade('CLOSE_FORCE', contract.localSymbol, trade.order.totalQuantity,
                                           trade.order.lmtPrice, msg, trace_id=close_trace)
                    if executor.has_fill(trade):
                        audit_logger.log_execution(close_trace, trade)
                    if bot: await bot.send_message(msg, level='INFO')

                if close_key in close_intents:
                    intent = close_intents[close_key]
                    if not intent.reconcile_order():
                        continue
                    # A mandatory 0DTE exit is still a CLOSE, never a Roll.
                    if not forced_0dte_closes.get(contract.conId):
                        await pursue_close(intent)
                        continue

                forced_close_qty = forced_0dte_closes.get(contract.conId, 0)
                forced_roll_qty = forced_rolls.get(contract.conId, 0)
                
                signal = None
                qty = 0
                
                if forced_close_qty > 0:
                    signal = {
                        'action': 'CLOSE',
                        'reason': 'TIME_EXIT_0DTE_FORCED',
                        'context': {
                            'reason': '0DTE forced exit (exceeds stock limits or OTM safety)',
                            'forced_qty': forced_close_qty
                        }
                    }
                    qty = forced_close_qty
                elif forced_roll_qty > 0:
                    signal = {
                        'action': 'ROLL',
                        'reason': 'ITM_PROTECTION_FORCED',
                        'context': {
                            'strike': contract.strike,
                            'current_price': underlying_price,
                            'forced_roll_qty': forced_roll_qty
                        }
                    }
                    qty = forced_roll_qty
                else:
                    pos_data = {
                        'avgPrice': avg_price,
                        'marketPrice': p_data['marketPrice'],
                        'strike': contract.strike,
                        'expiry': contract.lastTradeDateOrContractMonth,
                        'delta': p_data['delta']
                    }
                    signal = strategy.check_exit_signal(
                        pos_data, underlying_price, p_data['delta'], 
                        market_clock.get_current_time(), 
                        market_close_time=market_clock.market_close_time
                    )
                    qty = abs(pos.position)
                
                if signal:
                    logger.info(f"Signal Generated: {signal} for {contract.localSymbol}")
                    if bot: await bot.send_message(f"Signal: {signal['action']} {contract.localSymbol} ({signal['reason']})", level='INFO')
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
                    clean_contract.tradingClass = getattr(contract, 'tradingClass', '')
                    clean_contract.localSymbol = getattr(contract, 'localSymbol', '') or f"{contract.symbol} {contract.lastTradeDateOrContractMonth} {contract.strike}{contract.right}"
                    
                    trace_id = str(uuid.uuid4())
                    
                    # Pre-flight verify
                    async def verify_position(target_conId, required_qty):
                        fresh_positions = await connector.ib.reqPositionsAsync()
                        match = next((p for p in fresh_positions if p.account == pos.account and
                                      p.contract.conId == target_conId and p.position < 0), None)
                        current_qty = -match.position if match else 0.0
                        if signal['action'] == 'ROLL' and current_qty != abs(pos.position):
                            logger.info('Roll deferred: short position changed during scan; recalculate next cycle.')
                            return False
                        if current_qty < required_qty:
                            msg = f"Pos Mismatch for {target_conId}: Need {required_qty}, Have {current_qty}"
                            logger.warning(msg)
                            return False
                        return True

                    if signal['action'] == 'CLOSE':
                        if not await verify_position(clean_contract.conId, qty): continue
                        
                        if bot: await bot.send_message(f"Executing CLOSE for {clean_contract.localSymbol}", level='ALERT')
                        
                        trade = await executor.place_order(clean_contract, 'BUY', qty)
                        
                        if trade and executor.has_fill(trade):
                            exec_price = trade.orderStatus.avgFillPrice if trade.orderStatus.avgFillPrice > 0 else pos_data['marketPrice']
                            filled_qty = executor.get_filled_quantity(trade)
                            pnl = (avg_price - exec_price) * filled_qty * multiplier
                            price_src = "Exec" if trade.orderStatus.avgFillPrice > 0 else "Mkt"
                            msg_pnl = (
                                f"📊 Close Report: Filled {filled_qty:g}/{qty:g} | "
                                f"Cost {avg_price:.2f} | {price_src} {exec_price:.2f} | "
                                f"PnL {pnl:+.2f}"
                            )
                            logger.info(msg_pnl)
                            if bot: await bot.send_message(msg_pnl, level='INFO')
                        elif bot:
                            await bot.send_message(
                                f"Close Order Not Filled for {clean_contract.localSymbol}",
                                level='ALERT'
                            )

                        audit_logger.log_trade(
                            'CLOSE', clean_contract.localSymbol, qty, trade.order.lmtPrice if trade else 0,
                            signal['reason'], signal.get('context'), trace_id=trace_id
                        )
                        if trade: audit_logger.log_execution(trace_id, trade)
                    
                    elif signal['action'] == 'ROLL':
                        logger.info("Executing ROLL logic...")
                        retry = roll_retries.setdefault(close_key, RollRetry())
                        exclude_con_ids = retry.excluded
                        
                        while True:
                            if not market_clock.can_roll_positions(roll_stop_before_close):
                                msg = (
                                    f"Roll skipped for {clean_contract.localSymbol}: "
                                    f"inside {roll_stop_before_close}-minute "
                                    "pre-close safety window. Position left unchanged."
                                )
                                logger.warning(msg)
                                if bot:
                                    await bot.send_message(msg, level='WARNING')
                                break

                            roll_result = await roll_finder.find_best_roll(clean_contract, underlying_price, exclude_con_ids=exclude_con_ids)
                            roll_candidate = roll_result['candidate']
                            if roll_result.get('error'):
                                logger.warning('%s', RollFinder.format_skip(roll_result, clean_contract.localSymbol))
                                if bot:
                                    await bot.send_message(RollFinder.format_skip(
                                        roll_result, clean_contract.localSymbol, max_examples=5), level='WARNING')
                                break

                            # Searching market data can take long enough to cross
                            # the cutoff. Never execute or force-close as a roll
                            # fallback after the safety window has begun.
                            if not market_clock.can_roll_positions(roll_stop_before_close):
                                msg = (
                                    f"Roll search stopped for {clean_contract.localSymbol}: "
                                    f"entered {roll_stop_before_close}-minute "
                                    "pre-close safety window. Position left unchanged."
                                )
                                logger.warning(msg)
                                if bot:
                                    await bot.send_message(msg, level='WARNING')
                                break
                            
                            # Send diagnostic report to Telegram (single HTML message with expandable blockquote)
                            report_text, report_parse_mode = RollFinder.format_report(roll_result, clean_contract.localSymbol)
                            logger.info(f"Roll Report:\n{report_text}")
                            if bot:
                                await bot.send_message(report_text, level='INFO', parse_mode=report_parse_mode,
                                                       size_fallback=RollFinder.compact_report(report_text, roll_result))
                            
                            if roll_candidate:
                                if not await verify_position(clean_contract.conId, qty): break

                                if not market_clock.can_roll_positions(roll_stop_before_close):
                                    msg = (
                                        f"Roll order skipped for {clean_contract.localSymbol}: "
                                        "pre-close cutoff reached before submission. "
                                        "Position left unchanged."
                                    )
                                    logger.warning(msg)
                                    if bot:
                                        await bot.send_message(msg, level='WARNING')
                                    break

                                msg = f"Rolling {clean_contract.localSymbol} -> {roll_candidate.localSymbol}"
                                logger.info(msg)
                                if bot: await bot.send_message(msg, level='INFO')
                                
                                trade_roll = await executor.execute_roll(clean_contract, roll_candidate, qty,
                                    on_submit=lambda trade: retry.submitted(trade, roll_candidate,
                                                                            abs(pos.position), connector.ib))
                                
                                if trade_roll is None:
                                    logger.warning("Roll not submitted; leaving position unchanged.")
                                    break
                                is_filled = executor.is_filled(trade_roll, qty)
                                audit_logger.log_trade(
                                    'ROLL_COMBO', f"{clean_contract.localSymbol}->{roll_candidate.localSymbol}", qty, 
                                    trade_roll.order.lmtPrice if trade_roll else 0, signal['reason'], signal.get('context'), trace_id=trace_id
                                )
                                
                                if is_filled:
                                    # Use close_cost from roll search (actual market mid) for accurate PnL
                                    old_exit_price = roll_result.get('close_cost') or pos_data['marketPrice']
                                    pnl = (avg_price - old_exit_price) * qty * multiplier
                                    msg_pnl = f"📊 Roll PnL (Old Leg): Sold {avg_price:.2f} | BuyBack Mid {old_exit_price:.2f} | PnL {pnl:+.2f}"
                                    logger.info(msg_pnl)
                                    if bot: await bot.send_message(msg_pnl, level='INFO')
                                    audit_logger.log_execution(trace_id, trade_roll)
                                    break  # Success! Exit retry loop
                                else:
                                    if (trade_roll.orderStatus.status not in ('Cancelled', 'ApiCancelled')
                                            or executor.has_fill(trade_roll)):
                                        logger.warning('Roll not confirmed fully cancelled without fills; '
                                                       'defer further orders until fresh broker reconciliation.')
                                        break
                                    msg_fail = f"⚠️ Roll 追单未成交被撤单 ({roll_candidate.localSymbol})，排除该合约，继续寻找下一个备选标的..."
                                    logger.warning(msg_fail)
                                    if bot: await bot.send_message(msg_fail, level='ALERT')
                                    if not await retry.ready(abs(pos.position), connector.ib):
                                        break
                            else:
                                msg = f"Roll Failed: No (more) valid roll candidates found for {clean_contract.localSymbol}. Closing position to mitigate risk."
                                logger.warning(msg)
                                if bot: await bot.send_message(msg, level='ALERT')
                                
                                intent = ForcedClose(pos.account, contract.conId,
                                                     max(0, abs(pos.position) - qty), qty)
                                close_intents[close_key] = intent
                                roll_retries.pop(close_key, None)
                                await pursue_close(intent)
                                break

            # 7. Check Entry Signal (Only if Market Active)
            if is_market_active:
                # Check for pending entry orders first to avoid duplicates
                # We specifically check for open SELL orders on Puts
                open_orders_req = await connector.ib.reqOpenOrdersAsync()
                pending_entry_qty = pending_entry_quantity(open_orders_req, underlying_symbol)
                if has_pending_combo(open_orders_req, underlying_symbol):
                    logger.info('Skipping Entry Check: combo order still pending.')
                    await asyncio.sleep(60)
                    continue

                daily_change_pct = None
                underlying_price = await feed.get_underlying_price(allow_previous_close=False)
                vxn_value = await feed.get_vxn()
                if underlying_price <= 0 or vxn_value <= 0:
                    await asyncio.sleep(60)
                    continue
                if (config['strategy']['entry'].get('rise_reduction', {}).get('enabled', False)
                        or config['strategy']['entry'].get('dip_increase', {}).get('enabled', False)):
                    daily_change_pct = await feed.get_underlying_daily_change_pct(underlying_price)
                entry_positions = await connector.ib.reqPositionsAsync()
                underlying_opt_positions = [
                    p for p in entry_positions if p.contract.symbol == underlying_symbol
                    and p.contract.secType == 'OPT' and p.contract.right == 'P' and p.position < 0]
                current_stock_lots = max(0, sum(
                    p.position for p in entry_positions if p.contract.symbol == underlying_symbol
                    and p.contract.secType == 'STK')) / 100
                entry_signal = strategy.check_entry_signal(
                    underlying_price, vxn_value, underlying_opt_positions, 
                    current_stock_lots=current_stock_lots,
                    daily_change_pct=daily_change_pct, pending_qty=pending_entry_qty
                )
                
                if entry_signal and entry_signal['action'] == 'OPEN':
                    if entry_signal['entry_mode'] == 'normal' and not market_clock.can_trade_entry():
                        await asyncio.sleep(60)
                        continue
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
                    
                    long_strike = entry_signal.get('long_strike')
                    long_contract = None
                    if long_strike:
                        long_contract = await feed.get_option_contract_by_strike(best_contract.lastTradeDateOrContractMonth, long_strike, right='P')

                    if long_contract:
                        msg = f"Opening Entry (Spread): Sell {qty}x Bull Put Spread ({best_contract.localSymbol} / {long_contract.localSymbol})"
                    else:
                        msg = f"Opening Entry: Sell {qty}x {best_contract.localSymbol} (Strike {best_contract.strike})"
                    
                    logger.info(msg)
                    if bot: await bot.send_message(msg, level='INFO')
                    
                    # Pre-flight re-check
                    fresh_positions = await connector.ib.reqPositionsAsync()
                    fresh_opt_positions = [
                        p for p in fresh_positions
                        if p.contract.symbol == underlying_symbol
                        and p.contract.secType == 'OPT'
                        and p.contract.right == 'P'
                        and p.position < 0
                    ]
                    fresh_orders = await connector.ib.reqOpenOrdersAsync()
                    if has_pending_combo(fresh_orders, underlying_symbol):
                        continue
                    fresh_stock_lots = max(0, sum(
                        p.position for p in fresh_positions
                        if p.contract.symbol == underlying_symbol and p.contract.secType == 'STK'
                    )) / 100
                    fresh_price = await feed.get_underlying_price(allow_previous_close=False)
                    fresh_vxn = await feed.get_vxn()
                    if fresh_price <= 0 or fresh_vxn <= 0:
                        continue
                    fresh_change = None
                    if (config['strategy']['entry'].get('rise_reduction', {}).get('enabled', False)
                        or config['strategy']['entry'].get('dip_increase', {}).get('enabled', False)):
                        fresh_change = await feed.get_underlying_daily_change_pct(fresh_price)
                    refreshed_signal = strategy.check_entry_signal(
                        fresh_price, fresh_vxn, fresh_opt_positions,
                        current_stock_lots=fresh_stock_lots, daily_change_pct=fresh_change,
                        pending_qty=pending_entry_quantity(fresh_orders, underlying_symbol),
                    )
                    if not refreshed_signal:
                        logger.info('Entry skipped after exposure/market re-check.')
                        continue
                    if (refreshed_signal['strike'] != target_strike or
                            refreshed_signal.get('long_strike') != long_strike or
                            refreshed_signal['dte'] != target_dte or
                            refreshed_signal['entry_mode'] != entry_signal['entry_mode']):
                        logger.info('Entry deferred: strike changed during contract selection.')
                        continue
                    qty = min(qty, refreshed_signal['qty'])
                    entry_signal = refreshed_signal
                    if (not market_clock.can_manage_positions() or
                            (entry_signal['entry_mode'] == 'normal' and not market_clock.can_trade_entry())):
                        continue
                    logger.info('Entry pre-flight: %s; submitting %s', entry_signal['reason'], qty)
                    
                    trace_id = str(uuid.uuid4())
                    if long_contract:
                        trade = await executor.execute_spread(best_contract, long_contract, qty)
                        symbol_desc = f"{best_contract.localSymbol}/{long_contract.localSymbol}"
                    else:
                        trade = await executor.place_order(best_contract, 'SELL', qty)
                        symbol_desc = best_contract.localSymbol
                    
                    if trade and executor.has_fill(trade):
                        audit_logger.log_trade(
                            'OPEN_DIP' if entry_signal['entry_mode'] == 'dip' else 'OPEN', symbol_desc, qty, trade.order.lmtPrice,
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
        connector.disconnect()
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
    logging.getLogger('ib_insync.ib').addFilter(keep_ib_order_log)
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
    
    connection_alert_sent = False
    close_intents = {}  # Survives strategy-session reconnects within this process.
    roll_retries = {}
    try:
        while True:

            try:
                # Pass the long-running bot instance and state to the session
                status = await run_strategy_session(bot, suppress_alert=connection_alert_sent,
                                                    close_intents=close_intents, roll_retries=roll_retries)
                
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
