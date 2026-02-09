import asyncio
import logging
from ib_insync import Order, LimitOrder, Trade, Contract, ComboLeg

class OrderExecutor:
    def __init__(self, connector, config):
        self.ib = connector.ib
        self.config = config
        self.logger = logging.getLogger(__name__)
        
        # Load execution settings
        exec_config = config['strategy'].get('execution', {})
        self.wait_time = exec_config.get('algo_wait_seconds', 5)
        self.max_attempts = exec_config.get('max_chase_attempts', 10)

    async def place_order(self, contract, action, quantity, limit_price=None, algo_params=None):
        """
        Places a limit order with smart chasing logic (Passive -> Aggressive).
        """
        self.ib.qualifyContracts(contract)
        
        # --- Handle Stock Assignment Sell specifically ---
        # If it's a Stock Sell (likely assignment), just dump it at Mid/Bid to clear fast.
        # Avoid complex chasing if spread is tight, or just use simpler logic.
        if contract.secType == 'STK' and action == 'SELL':
             # Simple MARKET or Aggressive Limit for stock dump
             # To be safe and avoid "Market orders not allowed" on some instruments/sessions, use marketable limit.
             ticker = self.ib.reqMktData(contract, '', False, False)
             await asyncio.sleep(1) # Wait for data
             
             price = ticker.bid if ticker.bid > 0 else ticker.last
             if price <= 0: price = ticker.close # Fallback
             
             # Undercut slightly to ensure fill
             limit_price = round(price * 0.995, 2) 
             
             self.logger.info(f"Auto-Sell Stock {contract.symbol}: Placing Limit Sell @ {limit_price} (Marketable)")
             order = LimitOrder(action, quantity, limit_price)
             trade = self.ib.placeOrder(contract, order)
             
             # Wait for fill loop
             for _ in range(20):
                 await asyncio.sleep(1)
                 if trade.isDone():
                     return trade
             
             self.logger.warning("Stock Sell timed out (partial/no fill).")
             return trade

        # --- Standard Option Logic (Smart Chasing) ---
        
        import math
        # 1. Get Market Data
        ticker = self.ib.reqMktData(contract, '', False, False)
        for _ in range(20): # Wait up to 2 seconds for data
            # Check for valid numbers (not nan) and positive values
            if (ticker.bid is not None and not math.isnan(ticker.bid) and ticker.bid > 0) and \
               (ticker.ask is not None and not math.isnan(ticker.ask) and ticker.ask > 0):
                break
            await asyncio.sleep(0.1)
            
        # Final validation before proceeding
        valid_quote = (
            ticker.bid is not None and not math.isnan(ticker.bid) and ticker.bid > 0 and
            ticker.ask is not None and not math.isnan(ticker.ask) and ticker.ask > 0
        )

        if not valid_quote:
            self.logger.warning(f"No valid quotes for {contract.localSymbol} (Bid={ticker.bid}, Ask={ticker.ask}). Aborting Smart Execution.")
            return None

        mid_price = (ticker.bid + ticker.ask) / 2
        spread = ticker.ask - ticker.bid
        
        # 2. Define Strategy
        # Step size: 10% of spread or min tick 0.01
        step = max(0.01, round(spread * 0.1, 2))
        
        if action == 'SELL': # Short Put (Open) -> Want High Price
            # Start: Mid + 20% Spread (Optimistic)
            start_price = round(mid_price + (spread * 0.2), 2)
            # End: Bid (Aggressive) - ensure fill
            end_price = ticker.bid
            price_adjustment = -step
            
            if limit_price and limit_price > end_price:
                end_price = limit_price # Don't go below user limit
                
        else: # BUY (Close) -> Want Low Price
            # Start: Mid - 20% Spread (Optimistic)
            start_price = round(mid_price - (spread * 0.2), 2)
            # End: Ask (Aggressive)
            end_price = ticker.ask
            price_adjustment = step
            
            if limit_price and limit_price < end_price:
                end_price = limit_price # Don't go above user limit

        self.logger.info(f"SmartExec {action}: Start {start_price} -> End {end_price} (Step {step}, Wait {self.wait_time}s)")

        # 3. Place Initial Order
        current_price = start_price
        order = LimitOrder(action, quantity, current_price)
        trade = self.ib.placeOrder(contract, order)
        
        # 4. Chase Loop
        for i in range(self.max_attempts):
            await asyncio.sleep(self.wait_time) 
            
            if trade.isDone():
                self.logger.info(f"Order Filled @ {trade.orderStatus.avgFillPrice}")
                return trade
                
            # Check if we reached limit
            if (action == 'SELL' and current_price <= end_price) or \
               (action == 'BUY' and current_price >= end_price):
                self.logger.info("Reached price limit. Waiting for fill...")
                continue # Just wait
            
            # Adjust Price
            new_price = round(current_price + price_adjustment, 2)
            
            # Boundary Check
            if action == 'SELL' and new_price < end_price:
                new_price = end_price
            elif action == 'BUY' and new_price > end_price:
                new_price = end_price
            
            self.logger.info(f"Adjusting Price: {current_price} -> {new_price}")
            order.lmtPrice = new_price
            self.ib.placeOrder(contract, order) # Update
            current_price = new_price

        if not trade.isDone():
            self.logger.warning(f"Order NOT filled after chasing. Left at {current_price}.")
            
        return trade

    async def execute_roll(self, close_contract, open_contract, quantity, net_credit_target=0.0):
        """
        Smart Roll Execution using Combo Order.
        Action: BUY Combo (Buy CloseLeg + Sell OpenLeg).
        Price: Negative (Credit).
        Strategy: Start with High Credit -> Chase to Target Credit (Min Credit).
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

        # Pricing Logic
        # We want Credit. In IBKR Combo 'BUY', negative price = Credit.
        # e.g. Price -1.00 means "I pay -1.00" = "I receive 1.00".
        
        # Start: Try to get slightly MORE credit than the mid/market suggests?
        # Or start at market and walk to limit?
        # Let's start at a "Good Credit" and walk towards "Min Credit".
        
        # Min Credit (Floor): net_credit_target (usually 0.0)
        min_credit = net_credit_target
        
        # Start Credit: Min Credit + 0.10 (Optimistic)
        start_credit = min_credit + 0.15 
        
        # Convert to Combo Prices (Negative)
        # Higher Credit = More Negative Price
        # Lower Credit = Less Negative (closer to 0)
        
        start_price = -1 * abs(start_credit) # e.g. -0.15
        end_price = -1 * abs(min_credit)     # e.g. 0.00
        
        # To go from -0.15 (Better) to 0.00 (Worse), we INCREASE the price (add step)
        step = 0.02
        price_adjustment = step 
        
        self.logger.info(f"SmartRoll: Start {start_price} (Credit {start_credit}) -> End {end_price} (Credit {min_credit})")
        
        current_price = start_price
        order = LimitOrder('BUY', quantity, current_price)
        trade = self.ib.placeOrder(contract, order)
        
        # Chase Loop
        for i in range(self.max_attempts):
            await asyncio.sleep(self.wait_time)
            
            if trade.isDone():
                self.logger.info(f"Roll Filled @ {trade.orderStatus.avgFillPrice}")
                return trade
                
            # Check Limit
            # If current_price is already >= end_price (0.0), we can't go further (don't pay debit)
            if current_price >= end_price:
                 self.logger.info("Roll price reached limit (0.0). Waiting...")
                 continue
                 
            new_price = round(current_price + price_adjustment, 2)
            if new_price > end_price: 
                new_price = end_price
                
            self.logger.info(f"Adjusting Roll Price: {current_price} -> {new_price}")
            order.lmtPrice = new_price
            self.ib.placeOrder(contract, order)
            current_price = new_price
            
        if not trade.isDone():
            self.logger.warning("Roll timed out (not filled). Canceling to retry later.")
            self.ib.cancelOrder(order)
            
        return trade
