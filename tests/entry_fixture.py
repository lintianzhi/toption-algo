"""Stable strategy example; intentionally independent of deploy-time sizing."""
def entry_config():
    tiers = [(0, 20.37, 3, 6, -.005), (20.37, 22.7, 5, 10, -.01),
             (22.7, 25, 7, 11, -.015), (25, 30, 9, 13, -.02),
             (30, 36, 10, 15, -.02), (36, 45, 12, 16, -.02), (45, 999, 13, 16, -.03)]
    return {'strategy': {'entry': {
        'dte': 3, 'min_interval_minutes': 5,
        'tiers': [dict(vxn_min=lo, vxn_max=hi, qty=q, max_sp_qty=cap, otm_pct=otm)
                  for lo, hi, q, cap, otm in tiers],
        'dip_increase': {'enabled': True, 'rules': [dict(drop_pct=d, increase_qty=q)
            for d, q in [(.3, 1), (.6, 2), (.9, 3), (1.2, 4), (1.5, 5), (1.8, 6), (2.1, 7)]]},
        'rise_reduction': {'enabled': True, 'rules': [dict(rise_pct=d, reduce_qty=q)
            for d, q in [(.4, 1), (.8, 2), (1.2, 3), (1.6, 4), (2, 5)]]},
        'protection': {'enabled': True, 'lookback_trading_days': 3, 'daily_drop_pct': 2.0}
    }, 'close': {}, 'roll': {}}}
