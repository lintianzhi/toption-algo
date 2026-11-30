"""ATR data cache: per-symbol daily bars and independent contract RTH sessions."""
import asyncio
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from ib_insync import Stock
from strategy.atr_policy import atr_series, advance


class ATRData:
    def __init__(self, connector, cfg):
        self.ib, self.market_data, self.cfg = connector.ib, connector.market_data, cfg
        self.contracts, self.details, self.daily = {}, {}, {}
        self.intraday = {}
        self.zone = ZoneInfo('America/New_York')

    def release_unused(self, symbols):
        keep = [self.market_data.key(c) for (symbol, _), c in self.contracts.items() if symbol in symbols]
        self.market_data.release('atr_underlying', keep=keep)
        self.contracts = {k: c for k, c in self.contracts.items() if k[0] in symbols}

    async def detail(self, contract, now):
        key = (contract.conId, contract.secType, contract.symbol, now.astimezone(self.zone).date())
        if key not in self.details:
            rows = await asyncio.wait_for(self.ib.reqContractDetailsAsync(contract), 8)
            if not rows:
                raise ValueError(f'No contract details for {contract.symbol}')
            self.details = {k: v for k, v in self.details.items() if k[-1] == key[-1]}
            self.details[key] = rows[0]
        return self.details[key]

    async def underlying(self, contract, now):
        key = (contract.symbol, contract.currency)
        if key not in self.contracts:
            cid = contract.conId if contract.secType == 'STK' else (await self.detail(contract, now)).underConId
            stock = Stock(contract.symbol, 'SMART', contract.currency, conId=cid)
            self.contracts[key] = await self.market_data.qualify(stock)
        return self.contracts[key]

    async def trading(self, contract, now):
        detail = await self.detail(contract, now)
        return any(s.start <= now < s.end for s in detail.liquidSessions())

    async def series(self, stock, now):
        today = now.astimezone(self.zone).date()
        key = (stock.conId, today)
        if key not in self.daily:
            bars = await self.ib.reqHistoricalDataAsync(
                stock, endDateTime='', durationStr='1 Y', barSizeSetting='1 day',
                whatToShow='TRADES', useRTH=True, timeout=8)
            completed = [b for b in bars if b.date < today]
            values = atr_series(completed, self.cfg['atr_period'])
            # Reject history ending before the last completed exchange session.
            schedule = (await self.detail(stock, now)).liquidSessions()
            previous = [s.start.astimezone(self.zone).date() for s in schedule if s.end < now]
            if previous and max(values) < max(previous):
                raise ValueError('Stale ATR daily history')
            if (today - max(values)).days > 7:
                raise ValueError('ATR history is stale')
            self.daily = {k: v for k, v in self.daily.items() if k[1] == today}
            self.daily[key] = values
        return self.daily[key]

    async def price(self, stock):
        quote = await self.market_data.get(stock, 'atr_underlying')
        for _ in range(20):
            price = quote.marketPrice()
            if math.isfinite(price) and price > 0:
                return price
            await asyncio.sleep(.1)
        raise ValueError(f'No fresh underlying price for {stock.symbol}')

    async def recover_extreme(self, state, stock, series, now):
        """Replay completed minute highs/lows since last observation, not entry-day highs.

        Never claim exact recovery inside the partial minute containing adoption.
        The saved extreme and current quote cover sampled ticks; history supplies
        complete later minutes. A long gap needs manual review, not a silent reset.
        """
        since = datetime.fromisoformat(state.get('history_cursor', state['started']))
        seconds = (now - since).total_seconds()
        if seconds < 60:
            return
        if seconds > 7 * 86400:
            raise ValueError('ATR observation gap exceeds 7 days; review/re-adopt required')
        duration = max(1, math.ceil(seconds / 86400))
        minute = now.replace(second=0, microsecond=0)
        key = (stock.conId, duration, minute)
        if key not in self.intraday:
            self.intraday = {k: v for k, v in self.intraday.items() if k[-1] == minute}
            self.intraday[key] = await self.ib.reqHistoricalDataAsync(
                stock, endDateTime='', durationStr=f'{duration} D',
                barSizeSetting='1 min', whatToShow='TRADES', useRTH=True, formatDate=2, timeout=8)
        bars = self.intraday[key]
        if not bars:
            raise ValueError('Cannot recover ATR intraday extremes')
        for bar in bars:
            if bar.date.tzinfo is None:
                raise ValueError('Intraday history needs timezone-aware timestamps')
            if not (since <= bar.date and bar.date + timedelta(minutes=1) <= now):
                continue
            if not all(math.isfinite(x) and x > 0 for x in (bar.high, bar.low, bar.close)) or bar.high < bar.low:
                raise ValueError('Invalid ATR intraday history')
            day = bar.date.astimezone(self.zone).date()
            dates = [d for d in series if d < day]
            if not dates:
                raise ValueError('Missing ATR for recovery date')
            # A completed bar can prove an already-established line was crossed.
            # Do not assume whether its new high or low came first: the newly
            # tightened line is tested against close, not the same bar's low/high.
            adverse = bar.low if state['direction'] == 1 else bar.high
            if state['direction'] * (adverse - state['stop']) <= 0:
                crossed = 'INITIAL_STOP'
            elif state['direction'] * (adverse - state['trail']) <= 0:
                crossed = 'TRAILING_EXIT'
            else:
                crossed = None
            close_crossed = advance(state, bar.close, series[max(dates)], self.cfg['trailing_exit_atr'], bar.high, bar.low)
            state['history_cursor'] = (bar.date + timedelta(minutes=1)).isoformat()
            if crossed or close_crossed:
                state['reason'], state['status'] = crossed or close_crossed, 'exiting'
                break
