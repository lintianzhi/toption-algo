from dataclasses import dataclass


@dataclass
class ForcedClose:
    """Buy back only the original excess, retaining the first valid ask as a cap."""
    account: str
    con_id: int
    keep_short: float
    remaining: float
    ceiling: float = None
    order: object = None

    def reconcile_order(self):
        if self.order is None:
            return True
        status = self.order.orderStatus
        if status.status not in ('Cancelled', 'ApiCancelled', 'Filled'):
            return False  # PendingCancel / uncertain status is NOT terminal.
        self.remaining = max(0, self.remaining - float(status.filled or 0))
        self.order = None
        return True

    def short_qty(self, positions):
        return sum(-p.position for p in positions if p.account == self.account
                   and p.contract.conId == self.con_id and p.position < 0)

    async def retry_quantity(self, ib):
        if not self.reconcile_order():
            return 0
        orders = await ib.reqAllOpenOrdersAsync()
        if any(not t.isDone() and (t.contract.conId == self.con_id or
               any(l.conId == self.con_id for l in (t.contract.comboLegs or []))) for t in orders):
            return 0
        held = self.short_qty(await ib.reqPositionsAsync())
        return max(0, min(self.remaining, held - self.keep_short))
