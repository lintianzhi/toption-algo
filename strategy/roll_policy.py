def allocate_rolls(candidates, spot, capacity, always_roll_dte, hold_itm_pct=0.02):
    """Allocate one shared assignment capacity across triggered short puts.

    candidates contains (position_data, remaining_quantity, dte), after
    quantities scheduled for time exit have been removed.
    """
    rolls = {}
    capacity = max(0, capacity)
    near_hold = []
    normal = []
    for data, quantity, dte in candidates:
        strike = data['strike']
        itm = (strike - spot) / strike if strike > 0 else 0
        if dte <= always_roll_dte:
            if itm >= hold_itm_pct:
                near_hold.append((data, quantity, dte))
            else:
                rolls[data['contract'].conId] = quantity
        else:
            normal.append((data, quantity))

    # Allocate the shared capacity once, prioritizing nearer expirations.
    for data, quantity, dte in sorted(
        near_hold, key=lambda item: (item[2], item[0]['contract'].conId)
    ):
        held = min(quantity, capacity)
        capacity -= held
        if quantity > held:
            rolls[data['contract'].conId] = quantity - held

    # Preserve the existing policy: roll cheaper distant positions first.
    excess = max(0, sum(q for _, q in normal) - capacity)
    for data, quantity in sorted(normal, key=lambda item: item[0]['marketPrice']):
        if excess <= 0:
            break
        roll_qty = min(quantity, excess)
        rolls[data['contract'].conId] = roll_qty
        excess -= roll_qty
    return rolls
