"""New-entry-only filters. Never used by roll or exit execution."""
import math
import logging
import sqlite3
import time
from decimal import Decimal
from pathlib import Path


class DrawdownPause:
    def __init__(self, ib, contract, config):
        self.ib, self.contract, self.config = ib, contract, config
        self.date = None
        self.ready = False
        self.triggered = False
        self.previous_close = None

    async def prepare(self, today, reset=False):
        try:
            await self._prepare(today, reset)
        except Exception:
            self.ready = False
            logging.getLogger(__name__).exception('Drawdown history unavailable; new entries paused.')

    async def _prepare(self, today, reset=False):
        if reset or today != self.date:
            self.date, self.ready, self.triggered = today, False, False
            self.previous_close = None
        if self.ready or not self.config.get('enabled', False):
            return
        days = self.config.get('lookback_trading_days', 3)
        threshold = self.config.get('daily_drop_pct', 2.0)
        if not isinstance(days, int) or days < 1 or not 0 < threshold < 100:
            return
        bars = await self.ib.reqHistoricalDataAsync(
            self.contract, endDateTime='', durationStr=f'{max(14, days * 3 + 7)} D',
            barSizeSetting='1 day', whatToShow='TRADES', useRTH=True, timeout=8)
        previous = [b for b in bars if b.date < today][-days:]
        if len(previous) < days:
            return
        if any(a.date >= b.date for a, b in zip(previous, previous[1:])):
            return
        if not all(math.isfinite(b.close) and b.close > 0 for b in previous):
            return
        comparisons = [(a.close, b.low) for a, b in zip(previous, previous[1:])]
        # During a restart, recover today's already-observed crash even after a rebound.
        comparisons.extend((previous[-1].close, b.low) for b in bars if b.date == today)
        if any(not math.isfinite(low) or low <= 0 for _, low in comparisons):
            return
        self.triggered = any(self._breached(close, low) for close, low in comparisons)
        self.previous_close = previous[-1].close
        self.ready = True

    def _breached(self, close, price):
        return Decimal(str(price)) <= Decimal(str(close)) * (
            1 - Decimal(str(self.config.get('daily_drop_pct', 2.0))) / 100)

    async def blocks_entry(self, today, price):
        if not self.config.get('enabled', False):
            return False
        await self.prepare(today)
        if not self.ready:
            return True  # Fail closed if history is missing.
        if self.triggered:
            return True
        if not math.isfinite(price) or price <= 0:
            return True
        self.triggered = self._breached(self.previous_close, price)
        return self.triggered


class EntryCooldown:
    def __init__(self, key, path=None, clock=time.time):
        self.key, self.clock = key, clock
        self.path = Path(path) if path else Path(__file__).resolve().parents[1] / 'data' / 'entry_cooldown.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS entries (key TEXT PRIMARY KEY, submitted REAL NOT NULL)')

    def remaining(self, minutes):
        minutes = float(minutes)
        if not math.isfinite(minutes) or minutes < 0:
            raise ValueError('min_interval_minutes must be finite and non-negative')
        if minutes == 0:
            return 0
        with sqlite3.connect(self.path) as db:
            row = db.execute('SELECT submitted FROM entries WHERE key=?', (self.key,)).fetchone()
        return max(0, row[0] + minutes * 60 - self.clock()) if row else 0

    def record_submission(self, trade):
        with sqlite3.connect(self.path) as db:
            db.execute('INSERT OR REPLACE INTO entries VALUES (?, ?)', (self.key, self.clock()))
