"""Shared startup preparation for initial sessions, restarts and date rollover."""
import asyncio
import logging


async def prepare_session(connector, config, feed, market_clock, entry_pause, bot=None, *, new_session=True, atr_manager=None):
    logger = logging.getLogger("Main")
    if new_session:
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

    # Wait for market details on startup
    try:
        underlying_contract = feed.underlying_contract
        await market_clock.update_market_hours(connector, underlying_contract)
    except Exception as e:
        logger.error(f"Failed to fetch market hours: {e}")
        if bot: await bot.send_message(f"Market Data Error: {e}", level='WARNING')
        # Don't kill session yet, maybe we can fetch it later
    await entry_pause.prepare(market_clock.get_current_time().date(), reset=True)
    if atr_manager:
        await atr_manager.prepare()

