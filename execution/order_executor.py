import asyncio
import logging
from ib_insync import Order, LimitOrder, Trade, Contract, ComboLeg

class OrderExecutor:
    def __init__(self, connector):
        self.ib = connector.ib
        self.logger = logging.getLogger(__name__)

    async def place_order(self, contract, action, quantity, limit_price=None, algo_params=None):
        """
        Places a limit order with smart chasing logic (Passive -> Aggressive).
        
        Args:
            contract: IB Contract
            action: 'BUY' or 'SELL'
            quantity: Float/Int
            limit_price: Hard limit price (Worst case). If None, uses Market Price with protection.
        """
        self.ib.qualifyContracts(contract)
        
        # 1. Get Market Data
        ticker = self.ib.reqMktData(contract, '', False, False)
        for _ in range(20): # Wait up to 2 seconds for data
            if ticker.bid > 0 and ticker.ask > 0:
                break
            await asyncio.sleep(0.1)
            
        if ticker.bid <= 0 or ticker.ask <= 0:
            self.logger.warning(f"No valid quotes for {contract.localSymbol}. Aborting Smart Execution.")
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

        self.logger.info(f"SmartExec {action}: Start {start_price} -> End {end_price} (Step {step})")

        # 3. Place Initial Order
        current_price = start_price
        order = LimitOrder(action, quantity, current_price)
        trade = self.ib.placeOrder(contract, order)
        
        # 4. Chase Loop
        max_attempts = 10 # 5 seconds * 10 = 50 seconds max duration
        for i in range(max_attempts):
            await asyncio.sleep(5) # Wait 5 seconds
            
            if trade.isDone():
                self.logger.info(f"Order Filled @ {trade.orderStatus.avgFillPrice}")
                return trade
                
            # Check if we reached limit
            if (action == 'SELL' and current_price <= end_price) or \
               (action == 'BUY' and current_price >= end_price):
                self.logger.info("Reached price limit. Waiting for fill...")
                continue # Just wait, don't adjust further
            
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

        # If still not filled after loop, maybe cancel or leave it?
        # Strategy: Leave it at worst price (limit) or Cancel?
        # Leaving it at limit_price is safer than cancelling.
        if not trade.isDone():
            self.logger.warning(f"Order NOT filled after chasing. Left at {current_price}.")
            
        return trade

    async def execute_roll(self, close_contract, open_contract, quantity, net_credit_target=0.0):
        """
        Smart Roll Execution using Combo Order.
        Action: BUY Combo (Buy CloseLeg + Sell OpenLeg).
        Price: Negative (Credit).
        Strategy: Start with High Credit -> Chase to Target Credit.
        """
        # ... Construct Combo Contract (Same as before) ...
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

        # Pricing Logic for Roll
        # We want Credit. Price should be negative.
        # Target: -net_credit_target (e.g. 0.0 -> 0.0)
        # Optimistic: More Credit! (e.g. -0.10)
        
        # Get Market Data for LEGS to estimate Combo Spread
        # This is tricky for Combos. IBKR might not give Combo Bid/Ask directly quickly.
        # We can approximate from legs or just use "Mid Credit" and chase.
        
        # Simplification: 
        # Start: Target Credit + 0.10 (Try to get extra dime)
        # End: Target Credit (Don't accept less than plan)
        
        start_credit = net_credit_target + 0.10
        end_credit = net_credit_target
        step = 0.02
        
        # Convert to Limit Prices (Negative)
        # Start Price: -(Target + 0.10) = -0.10 (Lower price = More Credit for Seller? Wait)
        # BUY Combo Order: Price is Debit you pay.
        # If Price = -0.10, you PAY -0.10 => You RECEIVE 0.10.
        # So Lower Price (more negative) = More Credit.
        
        # Wait: 
        # If I Limit Buy @ -0.10 (Receive 0.10).
        # If I Limit Buy @ -0.20 (Receive 0.20).
        # -0.20 is smaller than -0.10.
        # To be "Optimistic" (get more money), I should start with SMALLER price (more negative).
        # e.g. Start @ -0.20 -> Adjust to -0.10 -> End @ 0.0
        
        start_price = -1 * abs(start_credit) 
        end_price = -1 * abs(end_credit)
        # Step: Increase price (move towards positive/zero)
        price_adjustment = step 
        
        self.logger.info(f"SmartRoll: Start {start_price} (Credit {start_credit}) -> End {end_price} (Credit {end_credit})")
        
        current_price = start_price
        order = LimitOrder('BUY', quantity, current_price)
        trade = self.ib.placeOrder(contract, order)
        
        # Chase Loop
        for i in range(10): # 50 secs
            await asyncio.sleep(5)
            if trade.isDone():
                return trade
                
            new_price = round(current_price + price_adjustment, 2)
            if new_price > end_price: # Don't cross limit (don't pay debit if target is 0)
                new_price = end_price
                
            if abs(new_price - current_price) < 0.001 and current_price == end_price:
                 continue # Already at limit
            
            self.logger.info(f"Adjusting Roll Price: {current_price} -> {new_price}")
            order.lmtPrice = new_price
            self.ib.placeOrder(contract, order)
            current_price = new_price
            
        return trade
