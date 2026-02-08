import asyncio
import logging
from ib_insync import Order, LimitOrder, Trade

class OrderExecutor:
    def __init__(self, connector):
        self.ib = connector.ib
        self.logger = logging.getLogger(__name__)

    async def place_order(self, contract, action, quantity, limit_price=None, algo_params=None):
        """
        Places a limit order and manages it (e.g., chasing the price).
        action: 'BUY' or 'SELL'
        quantity: Number of contracts (float or int)
        limit_price: Initial limit price. If None, uses Mid Price.
        """
        self.ib.qualifyContracts(contract)
        
        # Get current market data for pricing
        ticker = self.ib.reqMktData(contract, '', False, False)
        while ticker.bid != ticker.bid: # Wait for valid data
             await asyncio.sleep(0.1)
        
        # Determine initial price
        if limit_price:
            price = limit_price
        else:
            # Default to Mid Price
            if ticker.bid > 0 and ticker.ask > 0:
                price = round((ticker.bid + ticker.ask) / 2, 2)
            else:
                 # Fallback to Last or Close if Bid/Ask missing
                 price = ticker.last if ticker.last > 0 else ticker.close
        
        # Create Order
        order = LimitOrder(action, quantity, price)
        # IB Algo parameters could be added here (e.g. Adaptive Algo)
        # order.algoStrategy = 'Adaptive' 
        # order.algoParams = [TagValue('adaptivePriority', 'Normal')]

        trade = self.ib.placeOrder(contract, order)
        self.logger.info(f"Placed {action} {quantity} {contract.localSymbol} @ {price}")

        return trade

    async def execute_roll(self, close_contract, open_contract, quantity, net_credit_target=0.0):
        """
        Executes a Roll: Close existing leg, Open new leg.
        Ideally as a Combo (Spread) order to guarantee execution of both legs.
        """
        # IBKR Combo Construction
        # Buy Close_Contract + Sell Open_Contract
        # Ratio 1:1
        
        # For simplicity in this version, we use separate orders or a Bag order?
        # A Bag (Combo) order is safer to avoid leg risk.
        
        from ib_insync import Contract, ComboLeg
        
        # Construct the Combo Contract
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
        
        # Limit Price for the Combo
        # Net Credit target means we want to receive money. 
        # In a Combo, if we Buy (Debit) and Sell (Credit), positive price implies Debit?
        # IBKR Convention: 
        # Buy Combo = Buy Leg1 + Sell Leg2. 
        # Price = Leg1_Price - Leg2_Price (if buying the combo).
        # We want Leg2 (Credit) > Leg1 (Debit). So Price should be Negative?
        # Actually for BAG:
        # If we "BUY" the BAG: Action Buy Leg1, Sell Leg2.
        # Cost = Leg1 - Leg2. We want Net Credit, so Leg2 > Leg1 => Cost < 0.
        # So we place a Limit Order to BUY the BAG at a Negative Price (e.g. -0.05).
        # Wait, if we use order action 'SELL' on the BAG, logic flips.
        
        # Standard: BUY the spread (Buy Close, Sell Open). 
        # Limit Price = Debit. If we want Credit, Limit Price should be negative.
        # target_credit > 0 means we want to RECEIVE cash.
        # So Limit Price <= -target_credit.
        
        price = -1 * abs(net_credit_target) 
        
        order = LimitOrder('BUY', quantity, price)
        trade = self.ib.placeOrder(contract, order)
        self.logger.info(f"Placed Roll Combo: Buy {close_contract.localSymbol} / Sell {open_contract.localSymbol} @ {price}")
        return trade
