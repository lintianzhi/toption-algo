"""Per-position roll attempts, carried across supervisor cycles in memory."""
from dataclasses import dataclass, field


@dataclass
class RollRetry:
    excluded: set = field(default_factory=set)
    trade: object = None
    candidate: object = None
    held_before: float = 0
    owner_ib: object = None

    def submitted(self, trade, candidate, held_before, ib):
        self.trade, self.candidate = trade, candidate
        self.held_before, self.owner_ib = held_before, ib

    async def ready(self, held, ib):
        if self.trade is None:
            return True
        # Trades from a disconnected IB object stop receiving status events.
        # Absence from open orders does not prove cancellation.
        if self.owner_ib is not ib and self.trade.orderStatus.status not in ('Filled', 'Cancelled', 'ApiCancelled'):
            perm = self.trade.orderStatus.permId or self.trade.order.permId
            if not perm:
                return False
            for t in await ib.reqCompletedOrdersAsync(apiOnly=True):
                if (t.order.permId or t.orderStatus.permId) == perm:
                    self.trade = t
                    break
        status = self.trade.orderStatus
        if status.status not in ('Filled', 'Cancelled', 'ApiCancelled'):
            return False
        # Account for late/partial fills before permitting any further BUY.
        filled = max(status.filled or 0, self.trade.filled())
        if status.status == 'Filled':
            filled = max(filled, self.trade.order.totalQuantity)
        if filled and held > self.held_before - filled:
            return False
        if status.status != 'Filled':
            self.excluded.update(k for k in (self.candidate.conId, self.candidate.localSymbol) if k)
        else:
            self.excluded.clear()
        self.trade = self.candidate = self.owner_ib = None
        return True
