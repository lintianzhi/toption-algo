from broker.market_data import for_connector
import asyncio
import copy
import logging
from ib_insync import Order, LimitOrder, Trade, Contract, ComboLeg, TagValue
import math


def keep_ib_order_log(record):
    """Smart chasing logs its own compact replacement request."""
    return not (record.name == 'ib_insync.ib' and record.levelno == logging.INFO
                and record.getMessage().startswith('placeOrder: Modify order Trade('))

class OrderExecutor:
    def __init__(self, connector, config):
        self.ib = connector.ib
        self.market_data = for_connector(connector)
        self.config = config
        self.logger = logging.getLogger(__name__)
        
        # Load execution settings
        exec_config = config['strategy'].get('execution', {})
        self.wait_time = exec_config.get('algo_wait_seconds', 5)
        self.max_attempts = exec_config.get('max_chase_attempts', 10)
        self.stock_quote_timeout = max(0.1, float(exec_config.get('stock_quote_timeout_seconds', 10)))

    @staticmethod
    def get_filled_quantity(trade):
        """Return the broker-reported filled quantity, or zero."""
        if not trade or not getattr(trade, 'orderStatus', None):
            return 0.0
        try:
            return float(trade.orderStatus.filled or 0)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def has_fill(cls, trade):
        """True when at least part of an order actually filled."""
        return cls.get_filled_quantity(trade) > 0

    @classmethod
    def is_filled(cls, trade, expected_quantity=None):
        """True only when IBKR reports a complete fill."""
        if not trade or not getattr(trade, 'orderStatus', None):
            return False
        if trade.orderStatus.status != 'Filled':
            return False

        filled = cls.get_filled_quantity(trade)
        if expected_quantity is None:
            return filled > 0
        return filled >= float(expected_quantity)

    async def place_order(self, contract, action, quantity, limit_price=None, algo_params=None, on_submit=None):
        async with self.market_data.scope() as lease:
            return await self._place_order(lease, contract, action, quantity, limit_price, algo_params,
                                           on_submit=on_submit)

    async def retry_forced_close(self, contract, intent, allowed):
        if not allowed() or not intent.reconcile_order():
            return None
        async with self.market_data.scope() as lease:
            return await self._place_order(lease, contract, 'BUY', intent.remaining,
                                           forced_close=intent, allowed=allowed)

    async def _place_order(self, lease, contract, action, quantity, limit_price=None, algo_params=None,
                           forced_close=None, allowed=None, on_submit=None):
        """
        Places a limit order with smart chasing logic (Passive -> Aggressive).
        """
        contract = await self.market_data.qualify(contract)
        
        # --- Handle Stock Assignment Sell specifically ---
        # 针对正股行权后的卖出，使用 OutsideRth=True 允许盘前盘后执行
        if contract.secType == 'STK' and action == 'SELL':
             # Quote routing is independent of order routing. Match DataFeed's
             # QQQ ISLAND subscription while retaining SMART for the sell order.
             quote_contract = copy.copy(contract)
             quote_contract.exchange = ('ISLAND' if contract.symbol == 'QQQ'
                                        else self.config.get('symbol', {}).get('exchange', contract.exchange))
             ticker = await lease.get(quote_contract)
             deadline = asyncio.get_running_loop().time() + self.stock_quote_timeout
             while True:
                 if ticker.last > 0 or ticker.bid > 0:
                     break
                 if asyncio.get_running_loop().time() >= deadline:
                     break
                 await asyncio.sleep(0.1)

             # Determine Price Priority: Last -> Bid
             price = ticker.last if ticker.last > 0 else ticker.bid
             
             if not math.isfinite(price) or price <= 0:
                 self.logger.error(
                     "Assignment sell NOT SUBMITTED: %s quote_exchange=%s order_exchange=%s "
                     "last=%s bid=%s timeout=%ss. No valid fresh quote; stock remains held.",
                     contract.symbol, quote_contract.exchange, contract.exchange,
                     ticker.last, ticker.bid, self.stock_quote_timeout)
                 return None

             # Limit Price Logic:
             # If market is closed/thin, spreads can be huge. 
             # Safety: Use 1% below 'price' to be marketable but not get wrecked.
             limit_price = round(price * 0.99, 2) 
             
             self.logger.info(f"Auto-Sell Stock {contract.symbol}: Placing Limit Sell @ {limit_price} (OutsideRth=True)")
             
             order = LimitOrder(action, quantity, limit_price)
             account_id = self.config.get('account', {}).get('id', '')
             if account_id:
                 order.account = account_id

             order.outsideRth = True  # ENABLE PRE/POST MARKET
             order.tif = 'GTC'        # Good Till Cancelled (persist if not filled)
             
             trade = self.ib.placeOrder(contract, order)
             if on_submit:
                 on_submit(trade)
             return trade

        # --- Standard Option Logic (Smart Chasing) ---
        # 1. Get Market Data
        ticker = await lease.get(contract)
        for _ in range(20): 
            if (ticker.bid and ticker.bid > 0) and (ticker.ask and ticker.ask > 0):
                break
            await asyncio.sleep(0.1)
            
        if forced_close is not None:
            quantity = await forced_close.retry_quantity(self.ib)
            if quantity <= 0 or not allowed():
                return None
        valid_quote = (math.isfinite(ticker.bid) and math.isfinite(ticker.ask) and 0 < ticker.bid <= ticker.ask)

        if not valid_quote:
            self.logger.warning(f"No valid quotes for {contract.localSymbol}. Aborting Smart Execution.")
            return None

        mid_price = (ticker.bid + ticker.ask) / 2
        spread = ticker.ask - ticker.bid
        
        max_spread = self.config['strategy'].get('execution', {}).get('max_bid_ask_spread', 1.50)
        if spread > max_spread:
            self.logger.warning(f"Spread too wide ({spread:.2f} > {max_spread:.2f}) for {contract.localSymbol}. Aborting Smart Execution to prevent slippage.")
            return None

        step = max(0.01, round(spread * 0.1, 2))
        if forced_close is not None:
            if forced_close.ceiling is None:
                forced_close.ceiling = ticker.ask
            if ticker.ask > forced_close.ceiling:
                self.logger.info('Forced close deferred: ask %.2f above original ceiling %.2f', ticker.ask, forced_close.ceiling)
                return None
            limit_price = forced_close.ceiling
        
        # Determine Limit Prices for Chasing
        if action == 'SELL': # Short Put (Open) -> Want High Price
            start_price = round(mid_price + (spread * 0.2), 2)
            end_price = ticker.bid # Aggressive limit
            price_adjustment = -step
            if limit_price and limit_price > end_price: 
                end_price = limit_price # Respect user limit
                
        else: # BUY (Close) -> Want Low Price
            start_price = round(mid_price - (spread * 0.2), 2)
            end_price = ticker.ask # Aggressive limit
            price_adjustment = step
            if limit_price and limit_price < end_price: 
                end_price = limit_price # Respect user limit

        self.logger.info(f"SmartExec {action}: Start {start_price} -> End {end_price} (Step {step})")

        # 2. Place Initial Order
        current_price = start_price
        order = LimitOrder(action, quantity, current_price)
        order.tif = 'DAY'
        account_id = self.config.get('account', {}).get('id', '')
        if account_id:
            order.account = account_id

        if forced_close is not None:
            order.account = forced_close.account
            order.orderRef = 'ROLL_FAILED_CLOSE'
        trade = self.ib.placeOrder(contract, order)
        if on_submit:
            on_submit(trade)
        if forced_close is not None:
            forced_close.order = trade  # Retain even if chasing is interrupted.

        # 3. Chasing Logic
        adjustment = -step if action == 'SELL' else step
        return await self._smart_chase(trade, contract, current_price, end_price, adjustment,
                                       quotes=(ticker,), forced_allowed=allowed)

    async def execute_spread(self, short_contract, long_contract, quantity):
        """
        Executes a Bull Put Spread (Short Put + Long Protection Put).
        Executes Leg 1 (Short Put) and Leg 2 (Long Protection Put) sequentially
        to ensure compatibility across all account types and routing.
        """
        short_contract = await self.market_data.qualify(short_contract)
        long_contract = await self.market_data.qualify(long_contract)

        self.logger.info(f"Executing Bull Put Spread: Leg 1 SELL {quantity}x {short_contract.localSymbol}, Leg 2 BUY {quantity}x {long_contract.localSymbol}")
        
        # Leg 1: Sell Short Put
        trade_short = await self.place_order(short_contract, 'SELL', quantity)
        if not self.is_filled(trade_short, quantity):
            self.logger.warning("Short Put leg failed or was not filled. Aborting spread execution.")
            return trade_short

        # Leg 2: Buy Protection Long Put
        trade_long = await self.place_order(long_contract, 'BUY', quantity)
        if not self.is_filled(trade_long, quantity):
            self.logger.warning("Long Put protection leg failed to fill. Short Put is open.")
        
        return trade_short

    async def execute_roll(self, close_contract, open_contract, quantity, net_credit_target=0.0, on_submit=None):
        async with self.market_data.scope() as lease:
            return await self._execute_roll(lease, close_contract, open_contract, quantity, net_credit_target, on_submit)

    async def _execute_roll(self, lease, close_contract, open_contract, quantity, net_credit_target=0.0, on_submit=None):
        """
        Smart Roll Execution using Combo Order.
        """
        # Construct Combo Contract
        contract = Contract()
        contract.symbol = close_contract.symbol
        contract.secType = 'BAG'
        contract.currency = close_contract.currency
        contract.exchange = 'SMART'
        
        leg1 = ComboLeg()
        leg1.conId = close_contract.conId
        leg1.ratio = 1
        leg1.action = 'BUY' # Buy to Close
        leg1.exchange = 'SMART'
        
        leg2 = ComboLeg()
        leg2.conId = open_contract.conId
        leg2.ratio = 1
        leg2.action = 'SELL' # Sell to Open
        leg2.exchange = 'SMART'
        
        contract.comboLegs = [leg1, leg2]

        # BAG contracts are identified by their legs; no qualification request.

        # 1. Fetch Market Data for the combo contract to determine a realistic starting price
        ticker = await lease.get(contract)
        for _ in range(50):
            if ticker.bid == ticker.bid and ticker.ask == ticker.ask: # check not nan
                if ticker.ask > ticker.bid:
                    break
            await asyncio.sleep(0.1)

        allow_debit = abs(self.config['strategy'].get('roll', {}).get('allow_debit', 0.0))

        pricing_quotes = (ticker,)
        # Pricing Logic
        if ticker.bid == ticker.bid and ticker.ask == ticker.ask and ticker.ask > ticker.bid:
            mid_price = round((ticker.bid + ticker.ask) / 2.0, 2)
            spread = ticker.ask - ticker.bid
            # Start slightly better than mid price (lower price for BUY order)
            start_price = round(mid_price - (spread * 0.2), 2)
            
            # Allow slippage up to allow_debit from mid_price during smart chase
            max_willing_to_pay = round(mid_price + allow_debit, 2)
            # Chase up to the Ask, but no worse than our maximum allowed slippage
            end_price = round(min(ticker.ask, max_willing_to_pay), 2)
            
            step = max(0.01, round(spread * 0.1, 2))
        else:
            self.logger.warning("Could not get valid bid/ask for Combo. Attempting synthetic pricing.")
            ticker1 = await lease.get(close_contract)
            ticker2 = await lease.get(open_contract)
            pricing_quotes = (ticker1, ticker2)
            for _ in range(20):
                if ticker1.ask == ticker1.ask and ticker2.bid == ticker2.bid and ticker1.bid == ticker1.bid and ticker2.ask == ticker2.ask:
                    break
                await asyncio.sleep(0.1)

            if 0 < ticker1.bid <= ticker1.ask and 0 < ticker2.bid <= ticker2.ask and (ticker1.ask - ticker2.bid) > (ticker1.bid - ticker2.ask):
                synthetic_ask = ticker1.ask - ticker2.bid
                synthetic_bid = ticker1.bid - ticker2.ask
                mid_price = round((synthetic_bid + synthetic_ask) / 2.0, 2)
                spread = synthetic_ask - synthetic_bid
                start_price = round(mid_price - (spread * 0.2), 2)
                max_willing_to_pay = round(mid_price + allow_debit, 2)
                end_price = round(min(synthetic_ask, max_willing_to_pay), 2)
                step = max(0.01, round(spread * 0.1, 2))
                self.logger.info(f"Synthetic pricing success: Ask={synthetic_ask}, Bid={synthetic_bid}")
            else:
                self.logger.error("No valid roll quotes. Aborting execution.")
                return None
            
        if start_price > end_price:
            start_price = end_price
        
        self.logger.info(f"SmartRoll: Start Price {start_price} -> End {end_price} (Step {step}, Max Slippage Allowed: {allow_debit})")
        
        current_price = start_price
        order = LimitOrder('BUY', quantity, current_price)
        order.tif = 'DAY'
        account_id = self.config.get('account', {}).get('id', '')
        if account_id:
            order.account = account_id

        trade = self.ib.placeOrder(contract, order)
        
        if on_submit:
            on_submit(trade)
        return await self._smart_chase(trade, contract, current_price, end_price, step, quotes=pricing_quotes)

    async def _smart_chase(self, trade, contract, current_price, end_price, price_adjustment,
                           quotes=(), forced_allowed=None):
        """
        Shared logic to monitor order and adjust price stepwise.
        """
        order = trade.order
        # Use max_attempts from config (default 10) instead of hardcoded 2
        attempts = self.max_attempts 
        
        for i in range(attempts): 
            await asyncio.sleep(self.wait_time)
            
            if trade.isDone():
                status = trade.orderStatus.status
                filled = self.get_filled_quantity(trade)
                expected = getattr(order, 'totalQuantity', None)
                if self.is_filled(trade, expected):
                    self.logger.info(f"Order Filled @ {trade.orderStatus.avgFillPrice}")
                elif filled > 0:
                    self.logger.warning(
                        f"Order ended with partial fill: status={status}, "
                        f"filled={filled}/{expected}"
                    )
                else:
                    self.logger.warning(f"Order ended without a fill: status={status}")
                return trade
            
            if not self.ib.isConnected():
                return trade
            if forced_allowed is not None:
                if trade.orderStatus.status == 'PendingCancel':
                    return trade  # Intent retains the handle until broker confirmation.
                if not forced_allowed() or i == attempts - 1:
                    break
                if (trade.orderStatus.status not in ('Submitted', 'PreSubmitted') or
                        (trade.log and trade.log[-1].message == 'Modify')):
                    continue  # Don't stack unacknowledged amendments.
            if any(not math.isfinite(q.bid) or not math.isfinite(q.ask) for q in quotes):
                self.logger.warning("Quotes expired; cancelling unfilled order instead of chasing.")
                self.ib.cancelOrder(order)
                return trade

            # Adjust Price
            new_price = round(current_price + price_adjustment, 2)
            
            # Boundary Check
            # If adjustment is negative (SELL), we don't want to go BELOW end_price
            # If adjustment is positive (BUY/ROLL), we don't want to go ABOVE end_price
            if price_adjustment < 0:
                if new_price < end_price: new_price = end_price
            else:
                if new_price > end_price: new_price = end_price
            
            if new_price != current_price:
                order.lmtPrice = new_price
                self.ib.placeOrder(contract, order)
                self.logger.info('%s modify requested | order=%s | limit=%.2f -> %.2f | status=%s | filled=%g/%g',
                                 'Roll' if contract.secType == 'BAG' else contract.localSymbol,
                                 order.orderId, current_price, new_price, trade.orderStatus.status,
                                 self.get_filled_quantity(trade), order.totalQuantity)
                current_price = new_price
            else:
                self.logger.debug(f"Reached end price {end_price}, waiting for execution ({i+1}/{attempts})...")

        if not trade.isDone():
            self.logger.warning(f"Order for {contract.localSymbol} did not fill after {attempts} attempts. Cancelling...")
            self.ib.cancelOrder(order)
            await asyncio.sleep(0.5)

        return trade
