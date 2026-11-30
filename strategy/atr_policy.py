"""Pure ATR math and long-position selection; independent of the SP strategy."""
import math
from datetime import datetime, timedelta


DEFAULTS = dict(enabled=False, symbols=[], min_dte=30, atr_period=14,
                initial_stop_atr=2.0, trailing_exit_atr=3.0,
                regular_hours_only=True, max_spread_pct=10.0,
                order_timeout_seconds=60)


def settings(config):
    result = {**DEFAULTS, **config.get('atr_management', {})}
    if type(result['enabled']) is not bool:
        raise ValueError('ATR enabled must be a boolean')
    if not isinstance(result['symbols'], list) or any(
            not isinstance(s, str) or not s.strip() or ' ' in s.strip()
            for s in result['symbols']):
        raise ValueError('ATR symbols must be a list such as [QQQ, QQQ.CALL, TSM.PUT]')
    result['symbols'] = [s.strip().upper() for s in result['symbols']]
    for key in ('atr_period', 'min_dte'):
        if type(result[key]) is not int or result[key] < (1 if key == 'atr_period' else 0):
            raise ValueError(f'Invalid ATR {key}')
    for key in ('initial_stop_atr', 'trailing_exit_atr', 'max_spread_pct', 'order_timeout_seconds'):
        if not math.isfinite(result[key]) or result[key] <= 0:
            raise ValueError(f'Invalid ATR {key}')
    if result['regular_hours_only'] is not True:
        raise ValueError('ATR first version requires regular_hours_only: true')
    return result


def selector(contract):
    if contract.secType == 'STK':
        return contract.symbol.upper()
    if contract.secType == 'OPT' and contract.right in ('C', 'P'):
        return contract.symbol.upper() + ('.CALL' if contract.right == 'C' else '.PUT')
    return None


def dte(contract, today):
    return (datetime.strptime(contract.lastTradeDateOrContractMonth[:8], '%Y%m%d').date() - today).days


def eligible(position, cfg, account, today):
    c = position.contract
    return (position.account == account and position.position > 0 and c.currency == 'USD'
            and selector(c) in cfg['symbols']
            and (c.secType == 'STK' or dte(c, today) > cfg['min_dte']))


def atr_series(bars, period=14):
    """Wilder ATR seeded by mean of first N true ranges. Dates must ascend."""
    if len(bars) < period + 1:
        raise ValueError('Insufficient completed daily bars for ATR')
    if any(a.date >= b.date for a, b in zip(bars, bars[1:])):
        raise ValueError('ATR bars are not strictly ordered')
    if any(not all(math.isfinite(v) and v > 0 for v in (b.high, b.low, b.close))
           or b.high < b.low for b in bars):
        raise ValueError('Invalid ATR bars')
    ranges = [max(b.high - b.low, abs(b.high - a.close), abs(b.low - a.close))
              for a, b in zip(bars, bars[1:])]
    value = sum(ranges[:period]) / period
    result = {bars[period].date: value}
    for bar, tr in zip(bars[period + 1:], ranges[period:]):
        value = (value * (period - 1) + tr) / period
        result[bar.date] = value
    if value <= 0:
        raise ValueError('ATR must be positive')
    return result


def adopt(position, price, atr, now, cfg):
    direction = -1 if position.contract.secType == 'OPT' and position.contract.right == 'P' else 1
    # Only whole bars after adoption can safely reconstruct extremes; retain
    # this separate cursor so minute boundaries aren't skipped on every poll.
    cursor = now.replace(second=0, microsecond=0)
    if cursor < now:
        cursor += timedelta(minutes=1)
    return dict(account=position.account, conid=position.contract.conId,
                label=position.contract.localSymbol or position.contract.symbol,
                symbol=position.contract.symbol, direction=direction, reference=price,
                initial_atr=atr, atr=atr, stop=price - direction * cfg['initial_stop_atr'] * atr,
                trail=price - direction * cfg['trailing_exit_atr'] * atr,
                extreme=price, quantity=position.position, avg_cost=position.avgCost,
                started=now.isoformat(), observed=now.isoformat(), history_cursor=cursor.isoformat(), status='active',
                reason=None, pending=None)


def advance(state, price, atr, multiple, high=None, low=None):
    """Only tighten; initial stop/reference never change after adoption."""
    direction = state['direction']
    if direction == 1:
        state['extreme'] = max(state['extreme'], price, high if high is not None else price)
        state['trail'] = max(state['trail'], state['extreme'] - multiple * atr)
    else:
        state['extreme'] = min(state['extreme'], price, low if low is not None else price)
        state['trail'] = min(state['trail'], state['extreme'] + multiple * atr)
    state['atr'] = atr
    if direction * (price - state['stop']) <= 0:
        return 'INITIAL_STOP'
    if direction * (price - state['trail']) <= 0:
        return 'TRAILING_EXIT'
    return None
