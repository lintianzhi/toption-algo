"""Outside underlying RTH: only close existing short puts for take profit."""
import asyncio
import copy
import logging
import math
from datetime import datetime, timezone

from ib_insync import LimitOrder


class ExtendedTakeProfit:
    def __init__(self, connector, config, clock):
        self.ib = connector.ib
        self.market_data = connector.market_data
        self.config, self.clock = config, clock
        self.sessions = {}
        self.logger = logging.getLogger(__name__)

    async def is_trading(self, contract):
        now = datetime.now(timezone.utc)
        key = (contract.conId, self.clock.get_current_time().date())
        if key not in self.sessions:
            details = await asyncio.wait_for(self.ib.reqContractDetailsAsync(contract), 5)
            if not details:
                return False
            self.sessions = {k: v for k, v in self.sessions.items() if k[1] == key[1]}
            self.sessions[key] = details[0].tradingSessions()
        return any(session.start <= now < session.end for session in self.sessions[key])

    async def run(self):
        if not self.clock.is_time_data_ready():
            return
        tp = self.config['strategy']['close'].get('take_profit', {})
        if not tp.get('enabled') or not tp.get('outside_rth', False):
            return
        symbol = self.config['symbol']['underlying']
        account = self.config.get('account', {}).get('id', '')
        positions = await asyncio.wait_for(self.ib.reqPositionsAsync(), 5)
        for position in positions:
            c = position.contract
            if (c.symbol != symbol or c.secType != 'OPT' or c.right != 'P'
                    or position.position >= 0 or (account and position.account != account)):
                continue
            try:
                await self._close_if_profitable(position, tp)
            except Exception:
                self.logger.exception('Extended TP skipped for %s', c.localSymbol)

    async def _close_if_profitable(self, position, tp):
        contract = copy.copy(position.contract)
        contract.exchange = 'SMART'
        if self.clock.is_market_open() or not await self.is_trading(contract):
            return
        async with self.market_data.scope() as lease:
            quote = await lease.get(contract)
            for _ in range(30):
                if math.isfinite(quote.bid) and math.isfinite(quote.ask) and 0 < quote.bid <= quote.ask:
                    break
                await asyncio.sleep(.1)
            # Refresh exposure and orders before submission. Never buy more than
            # the currently held short position; protective long puts are untouched.
            positions = await asyncio.wait_for(self.ib.reqPositionsAsync(), 5)
            current = next((p for p in positions if p.account == position.account
                            and p.contract.conId == contract.conId and p.position < 0), None)
            orders = await asyncio.wait_for(self.ib.reqAllOpenOrdersAsync(), 5)
            if current is None or any(not t.isDone() and
                    (t.contract.conId == contract.conId or
                     (t.contract.secType == 'BAG' and any(l.conId == contract.conId for l in t.contract.comboLegs)))
                    for t in orders):
                return
            if self.clock.is_market_open() or not await self.is_trading(contract):
                return
            bid, ask = quote.bid, quote.ask
            if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
                return
            spread_limit = self.config['strategy'].get('execution', {}).get('max_bid_ask_spread', 1.5)
            if ask - bid > spread_limit:
                return
            entry = current.avgCost / float(contract.multiplier or 100)
            if not math.isfinite(entry) or entry <= 0 or (entry - ask) / entry < tp['min_profit_pct'] or ask >= tp['max_price']:
                return
            # No chasing above the qualifying ask; no market or static-price fallback.
            order = LimitOrder('BUY', abs(current.position), ask, tif='DAY', outsideRth=True,
                               account=current.account, orderRef='EXT_TAKE_PROFIT')
            trade = self.ib.placeOrder(contract, order)
            self.logger.info('Extended TAKE_PROFIT submitted: %s qty=%s limit=%s status=%s (not a fill confirmation)',
                             contract.localSymbol, order.totalQuantity, ask, trade.orderStatus.status)
