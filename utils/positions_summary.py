"""Read-only strategy context for /positions, sharing the entry calculation."""
import math

from strategy.entry_policy import entry_capacity


def format_entry_summary(config, price, vxn, change_pct, positions):
    symbol = config['symbol']['underlying']
    entry = config['strategy']['entry']
    short_qty = sum(abs(p.position) for p in positions
                    if p.contract.symbol == symbol and p.contract.secType == 'OPT'
                    and p.contract.right == 'P' and p.position < 0)
    stock_lots = max(0, sum(p.position for p in positions
                           if p.contract.symbol == symbol and p.contract.secType == 'STK')) / 100
    valid_vxn = vxn is not None and math.isfinite(vxn) and vxn > 0
    tier = next((t for t in entry['tiers']
                 if valid_vxn and t['vxn_min'] <= vxn < t['vxn_max']), None)
    change = f'{change_pct:+.2f}%' if change_pct is not None and math.isfinite(change_pct) else 'N/A'
    if tier is None:
        return f'SP: {short_qty:g}/N/A | VXN tier: N/A\nChange: {change} | Strike: N/A\n'
    capacity = entry_capacity(config, tier, change_pct, stock_lots)
    limit = str(math.floor(capacity['adjusted_target_qty'])) if capacity else 'N/A'
    adjustment = (f"{capacity['dip_increase_qty'] - capacity['rise_reduce_qty']:+g}"
                  if capacity else 'N/A')
    stock = f' | Stock: {stock_lots:g}' if stock_lots else ''
    return (f"SP: {short_qty:g}/{limit} limit | Base: {tier['qty']:g} | Adj: {adjustment}{stock}\n"
            f"Change: {change} | Strike: Spot × {(1 + tier['otm_pct']) * 100:g}%\n")
