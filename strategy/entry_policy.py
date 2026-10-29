import math


DEFAULT_RISE_RULES = [
    {'rise_pct': 0.5, 'reduce_qty': 1},
    {'rise_pct': 1.0, 'reduce_qty': 2},
    {'rise_pct': 1.5, 'reduce_qty': 3},
    {'rise_pct': 2.0, 'reduce_qty': 4},
]


def rise_reduction(config, change_pct):
    if not config.get('enabled', False):
        return 0
    if change_pct is None or not math.isfinite(change_pct):
        return None
    matching = [r for r in config.get('rules', DEFAULT_RISE_RULES)
                if change_pct >= r['rise_pct']]
    return max(matching, key=lambda r: r['rise_pct'])['reduce_qty'] if matching else 0


def pending_entry_quantity(trades, symbol):
    """Count unfilled short-put sells; callers separately defer during combos."""
    return sum(max(0, trade.orderStatus.remaining,
                   trade.order.totalQuantity - trade.orderStatus.filled) for trade in trades
               if not trade.isDone() and trade.contract.symbol == symbol
               and trade.contract.secType == 'OPT' and trade.contract.right == 'P'
               and trade.order.action == 'SELL')


def has_pending_combo(trades, symbol):
    return any(not t.isDone() and t.contract.symbol == symbol
               and t.contract.secType == 'BAG' for t in trades)
