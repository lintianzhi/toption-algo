import math


DEFAULT_DIP_RULES = [
    {'drop_pct': drop, 'increase_qty': qty}
    for drop, qty in [(0.3, 1), (0.4, 1), (0.5, 2), (0.6, 2),
                      (0.7, 3), (1.0, 3), (2.0, 4), (3.0, 4)]
]


def matching_drop_rule(rules, change_pct):
    if change_pct is None or not math.isfinite(change_pct):
        return None
    matching = [r for r in rules if -change_pct >= r['drop_pct']]
    return max(matching, key=lambda r: r['drop_pct']) if matching else None


def entry_capacity(config, tier, change_pct, stock_lots=0):
    """One dynamic target, independent of prior triggers and trade history."""
    entry = config['strategy']['entry']
    dip = entry.get('dip_increase', {})
    reduction = rise_reduction(entry.get('rise_reduction', {}), change_pct)
    if reduction is None or (dip.get('enabled', False) and
                            (change_pct is None or not math.isfinite(change_pct))):
        return None
    rule = matching_drop_rule(entry.get('dip_increase', {}).get('rules', DEFAULT_DIP_RULES), change_pct)
    increase = rule['increase_qty'] if dip.get('enabled', False) and rule else 0
    target = max(0, min(tier['qty'] + increase - reduction,
                        tier.get('max_sp_qty', tier['qty'])))
    return dict(target_qty=tier['qty'], dip_increase_qty=increase,
                rise_reduce_qty=reduction, total_target_qty=target,
                adjusted_target_qty=max(0, target - max(0, stock_lots)))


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
