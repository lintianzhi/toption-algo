"""Independent long-stock/long-option exits; no SP entry, roll or VXN dependency."""
import asyncio
import copy
import logging
import math
import uuid
from datetime import datetime, timezone
from ib_insync import LimitOrder

from broker.atr_data import ATRData
from strategy.atr_policy import settings, eligible, adopt, advance
from utils.atr_store import ATRStore


class ATRManager:
    def __init__(self, connector, config, bot=None, store=None, data=None, now=None):
        self.ib, self.config, self.bot = connector.ib, config, bot
        self.cfg = settings(config)
        self.store = store
        if self.cfg['enabled'] and self.store is None:
            self.store = ATRStore()
        self.data = data or ATRData(connector, self.cfg)
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.logger = logging.getLogger(__name__)
        self.trades, self.notices = {}, set()
        self.lock = asyncio.Lock()

    def account(self):
        account = self.config.get('account', {}).get('id')
        if account:
            return account
        accounts = self.ib.managedAccounts()
        if len(accounts) != 1:
            raise ValueError('ATR requires account.id when multiple/no accounts are available')
        return accounts[0]

    async def notice(self, key, text, level='INFO'):
        if key in self.notices:
            return
        self.logger.info(text)
        if self.bot:
            try:
                await self.bot.send_message(text, level=level)
            except Exception:
                self.logger.exception('ATR notification delivery failed')
                return
        self.notices.add(key)

    async def prepare(self):
        """Warm daily inputs; no orders or first-time adoption outside RTH."""
        if not self.cfg['enabled']:
            return
        try:
            positions = await asyncio.wait_for(self.ib.reqPositionsAsync(), 8)
            account, now = self.account(), self.now()
            for pos in positions:
                if eligible(pos, self.cfg, account, now.astimezone(self.data.zone).date()):
                    try:
                        stock = await self.data.underlying(pos.contract, now)
                        await self.data.series(stock, now)
                    except Exception as e:
                        await self.notice(('prepare', pos.contract.conId, now.date()), f'ATR preparation unavailable: {pos.contract.symbol}: {e}', 'WARNING')
        except Exception as e:
            await self.notice(('prepare', str(e)), f'ATR preparation paused: {e}', 'WARNING')

    async def run(self, allowed=lambda: True):
        if not self.cfg['enabled'] or not allowed():
            return
        async with self.lock:
            try:
                await self._run(allowed)
            except Exception as e:
                self.logger.exception('ATR cycle failed; SP module remains independent')
                await self.notice(('cycle', str(e)), f'ATR paused: {e}', 'WARNING')

    async def _run(self, allowed):
        account, now = self.account(), self.now()
        today = now.astimezone(self.data.zone).date()
        positions = {p.contract.conId: p for p in await asyncio.wait_for(self.ib.reqPositionsAsync(), 8)
                     if p.account == account and p.position != 0}
        self.data.release_unused({p.contract.symbol for p in positions.values()
                                  if eligible(p, self.cfg, account, today)})
        states = self.store.all(account)
        for cid in states.keys() | positions.keys():
            pos, state = positions.get(cid), states.get(cid)
            try:
                selected = bool(pos and eligible(pos, self.cfg, account, today))
                if not selected:
                    if state and state['status'] not in ('closed', 'released'):
                        state['status'] = 'handoff'
                        self.store.save(state)
                        if await self.settle(state, pos, cancel=True):
                            state['status'] = 'closed' if pos is None else 'released'
                            self.store.save(state)
                            await self.notice(('handoff', cid, state['started']),
                                f"ATR {state['label']}: management stopped (DTE/whitelist/position); manual management required.")
                    continue
                if not allowed():
                    return
                if state and state.get('pending') and not await self.settle(state, pos):
                    continue
                if state and state['status'] in ('review', 'released', 'handoff'):
                    continue
                stock = await self.data.underlying(pos.contract, now)
                if not await self.data.trading(stock, now) or not await self.data.trading(pos.contract, now):
                    continue
                if state and state['status'] == 'exiting':
                    # A durable exit intent no longer depends on recovering ATR history.
                    if (pos.position > state['quantity'] or
                            not math.isclose(pos.avgCost, state['avg_cost'], rel_tol=1e-5, abs_tol=.01)):
                        state['status'] = 'review'
                        self.store.save(state)
                        await self.notice(('exit-review', cid, state['started']),
                            f"ATR {state['label']}: position increased during exit; manual review required.", 'WARNING')
                    else:
                        await self.submit_close(state, pos, stock, allowed)
                    continue
                series = await self.data.series(stock, now)
                atr = series[max(series)]
                price = await self.data.price(stock)
                if not state or state['status'] in ('closed', 're_adopt'):
                    state = adopt(pos, price, atr, now, self.cfg)
                    self.store.save(state)
                    await self.notice(('adopt', cid, state['started']),
                        f"ATR adopted {state['label']} [{cid}]: qty={pos.position:g}, underlying={price:.2f}, ATR={atr:.2f}, stop={state['stop']:.2f}, trail={state['trail']:.2f}")
                elif (pos.position > state['quantity'] or
                      not math.isclose(pos.avgCost, state['avg_cost'], rel_tol=1e-5, abs_tol=.01)):
                    state['status'] = 'review'
                    self.store.save(state)
                    await self.notice(('review', cid, state['started']),
                        f"ATR {state['label']} [{cid}]: quantity/cost changed; paused. Review then /atr_adopt {cid} CONFIRM to start a NEW reference.", 'WARNING')
                    continue
                else:
                    await self.data.recover_extreme(state, stock, series, now)
                state['quantity'] = pos.position
                state['observed'] = now.isoformat()
                reason = advance(state, price, atr, self.cfg['trailing_exit_atr'])
                if reason and not state['reason']:
                    state['reason'], state['status'] = reason, 'exiting'
                self.store.save(state)
                if state['status'] == 'exiting':
                    await self.submit_close(state, pos, stock, allowed)
            except Exception as e:
                await self.notice(('position', cid, str(e), today), f'ATR [{cid}] skipped: {e}', 'WARNING')

    async def settle(self, state, pos, cancel=False):
        """Don't resubmit until the previous order is terminal AND fills are reflected."""
        pending = state.get('pending')
        if not pending:
            return True
        trade = self.trades.get(pending['ref'])
        if trade is None:
            orders = list(await asyncio.wait_for(self.ib.reqAllOpenOrdersAsync(), 8))
            orders += list(await asyncio.wait_for(self.ib.reqCompletedOrdersAsync(apiOnly=True), 8))
            trade = next((t for t in orders if t.order.account == state['account'] and
                          t.order.orderRef == pending['ref']), None)
            if trade is None:
                await self.notice(('unknown', pending['ref']),
                    f"ATR {state['label']}: previous order status unknown; no retry. Check IBKR orders.", 'WARNING')
                return False
            self.trades[pending['ref']] = trade
        filled = float(trade.orderStatus.filled or 0)
        if filled > pending.get('reported', 0):
            multiplier = float(pos.contract.multiplier or 100) if pos and pos.contract.secType == 'OPT' else pending['multiplier']
            fill_price = float(trade.orderStatus.avgFillPrice)
            pnl = (fill_price * multiplier - pending['avg_cost']) * filled
            pnl_text = f'{pnl:.2f}' if math.isfinite(fill_price) and fill_price > 0 else 'N/A'
            await self.notice(('fill', pending['ref'], filled),
                f"ATR {state['reason']} {state['label']}: filled {filled:g}/{pending['qty']:g}, avg={trade.orderStatus.avgFillPrice:g}, estimated PnL={pnl_text} vs broker cost (before closing fees)")
            pending['reported'] = filled
            self.store.save(state)
        status = trade.orderStatus.status
        if status not in ('Filled', 'Cancelled', 'ApiCancelled'):
            if status == 'Inactive':
                await self.notice(('inactive', pending['ref']),
                    f"ATR {state['label']}: order inactive/rejected; confirm broker status before retrying.", 'WARNING')
            age = (self.now() - datetime.fromisoformat(pending['at'])).total_seconds()
            if (cancel or age >= self.cfg['order_timeout_seconds']) and status not in ('PendingCancel', 'Inactive'):
                self.ib.cancelOrder(trade.order)
            return False
        current = max(0, pos.position) if pos else 0
        if current > pending['before_qty'] - filled + 1e-8:
            return False  # Wait for position synchronization, never oversell.
        state['pending'] = None
        self.store.save(state)
        self.trades.pop(pending['ref'], None)
        return True

    async def submit_close(self, state, pos, stock, allowed):
        if state.get('pending') or not allowed():
            return
        contract = copy.copy(pos.contract)
        contract.exchange = 'SMART'
        async with self.data.market_data.scope() as lease:
            quote = await lease.get(contract)
            for _ in range(20):
                if 0 < quote.bid <= quote.ask:
                    break
                await asyncio.sleep(.1)
            bid, ask = quote.bid, quote.ask
            if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
                raise ValueError('No valid exit bid/ask; exit intent retained')
            if (ask - bid) / ((ask + bid) / 2) * 100 > self.cfg['max_spread_pct']:
                raise ValueError('Exit spread too wide; exit intent retained')
            positions = await asyncio.wait_for(self.ib.reqPositionsAsync(), 8)
            current = next((p for p in positions if p.account == state['account'] and p.contract.conId == state['conid']), None)
            orders = await asyncio.wait_for(self.ib.reqAllOpenOrdersAsync(), 8)
            if current is None or current.position <= 0:
                return
            if current.position != pos.position or not math.isclose(current.avgCost, pos.avgCost, rel_tol=1e-5, abs_tol=.01):
                return
            if any(not t.isDone() and (not t.order.account or t.order.account == state['account']) and
                   (t.contract.conId == state['conid'] or any(l.conId == state['conid'] for l in t.contract.comboLegs)) for t in orders):
                return
            now = self.now()
            if (not allowed() or not eligible(current, self.cfg, state['account'], now.astimezone(self.data.zone).date())
                    or not await self.data.trading(stock, now) or not await self.data.trading(contract, now)):
                return
            # Use current quote after the position/order round trips, not its old snapshot.
            bid, ask = quote.bid, quote.ask
            if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask) or (ask-bid)/((ask+bid)/2)*100 > self.cfg['max_spread_pct']:
                return
            detail = await self.data.detail(contract, now)
            tick = float(detail.minTick)
            if not math.isfinite(tick) or tick <= 0:
                raise ValueError('Missing valid minimum order tick')
            price = round(math.floor((bid + 1e-10) / tick) * tick, 8)
            if price <= 0:
                return
            ref = 'ATR_' + uuid.uuid4().hex[:20]
            state['pending'] = dict(ref=ref, at=now.isoformat(), before_qty=current.position,
                                    qty=current.position, avg_cost=current.avgCost,
                                    multiplier=float(contract.multiplier or 100) if contract.secType == 'OPT' else 1)
            self.store.save(state)  # Durable intent BEFORE sending; uncertain sends never duplicate.
            order = LimitOrder('SELL', current.position, price, tif='DAY', outsideRth=False,
                               account=state['account'], orderRef=ref)
            trade = self.ib.placeOrder(contract, order)
            self.trades[ref] = trade
            await self.notice(('submit', ref),
                f"ATR {state['reason']} {state['label']}: SELL {current.position:g} @ {price:g} submitted, not yet filled.")

    def summary(self):
        if not self.cfg['enabled']:
            return 'ATR management disabled.'
        rows = self.store.all(self.account()).values()
        lines = ['ATR:']
        for s in rows:
            if s['status'] != 'closed':
                lines.append(f"{s['label']} [{s['conid']}] {s['status']} | ref {s['reference']:.2f} | ATR {s['atr']:.2f} | stop {s['stop']:.2f} | trail {s['trail']:.2f}")
        return '\n'.join(lines) if len(lines) > 1 else 'ATR: no managed positions.'

    async def readopt(self, conid):
        if not self.cfg['enabled']:
            return 'ATR management disabled.'
        async with self.lock:
            state = self.store.all(self.account()).get(conid)
            if not state:
                return 'No ATR record for this conId.'
            if state.get('pending'):
                return 'Cannot re-adopt while an ATR order is unresolved.'
            # Explicit operator action. Actual eligibility/data are checked on next run.
            state['status'] = 're_adopt'
            self.store.save(state)
            return 'Re-adoption requested: next eligible RTH check will establish a NEW reference and stop.'
