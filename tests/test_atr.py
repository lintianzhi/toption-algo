import copy
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

from ib_insync import Stock, Option, Trade, OrderStatus
from strategy.atr_policy import settings, eligible, atr_series, adopt, advance
from execution.atr_manager import ATRManager
from broker.atr_data import ATRData
from utils.atr_store import ATRStore


def position(kind='CALL', qty=3, cid=123):
    c = Stock('QQQ', 'SMART', 'USD') if kind == 'STK' else Option(
        'QQQ', '20270129', 100, 'C' if kind == 'CALL' else 'P', 'SMART', currency='USD', multiplier='100')
    c.conId, c.localSymbol = cid, 'QQQ ' + kind
    return NS(account='DU1', contract=c, position=qty, avgCost=500 if kind != 'STK' else 100)


class TestATRPolicy(unittest.TestCase):
    def setUp(self):
        self.cfg = settings({'atr_management': {'enabled': True, 'symbols': ['QQQ', 'QQQ.CALL', 'QQQ.PUT']}})
        self.now = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)

    def test_wilder_seed_gap_and_smoothing(self):
        bars = [NS(date=date(2026, 1, 1) + timedelta(days=i), high=101, low=99, close=100) for i in range(16)]
        bars[-1].high, bars[-1].low, bars[-1].close = 108, 106, 107
        result = atr_series(bars)
        self.assertEqual(result[bars[14].date], 2)
        self.assertAlmostEqual(result[bars[15].date], (2 * 13 + 8) / 14)
        with self.assertRaises(ValueError):
            atr_series(bars[:14])
        bars[-1].low = float('nan')
        with self.assertRaises(ValueError):
            atr_series(bars)

    def test_selector_direction_account_and_dte(self):
        for kind in ('CALL', 'PUT', 'STK'):
            p = position(kind)
            self.assertTrue(eligible(p, self.cfg, 'DU1', self.now.date()))
            p.position = -1
            self.assertFalse(eligible(p, self.cfg, 'DU1', self.now.date()))
        p = position()
        self.assertFalse(eligible(p, self.cfg, 'OTHER', self.now.date()))
        p.contract.lastTradeDateOrContractMonth = '20261227'  # exactly 30
        self.assertFalse(eligible(p, self.cfg, 'DU1', self.now.date()))
        p.contract.lastTradeDateOrContractMonth = '20261228'
        self.assertTrue(eligible(p, self.cfg, 'DU1', self.now.date()))
        self.cfg['symbols'] = ['QQQ']
        self.assertFalse(eligible(p, self.cfg, 'DU1', self.now.date()))

    def test_call_trailing_not_fixed_profit_and_never_loosen(self):
        s = adopt(position(), 100, 4, self.now, self.cfg)
        self.assertEqual(s['stop'], 92)
        self.assertIsNone(advance(s, 120, 4, 3))  # no fixed +3 ATR take profit
        self.assertEqual(s['trail'], 108)
        self.assertIsNone(advance(s, 119, 8, 3))
        self.assertEqual(s['trail'], 108)
        self.assertEqual(s['stop'], 92)
        self.assertEqual(advance(s, 108, 8, 3), 'TRAILING_EXIT')

    def test_put_is_mirrored_and_initial_stop_fixed(self):
        s = adopt(position('PUT'), 100, 4, self.now, self.cfg)
        self.assertEqual(s['stop'], 108)
        self.assertIsNone(advance(s, 80, 4, 3))
        self.assertEqual(s['trail'], 92)
        self.assertEqual(advance(s, 92, 4, 3), 'TRAILING_EXIT')
        s = adopt(position(), 100, 4, self.now, self.cfg)
        self.assertEqual(advance(s, 91, 10, 3), 'INITIAL_STOP')


class TestATRManager(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'atr.sqlite3'
        self.store = ATRStore(self.path)
        self.now = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
        self.pos = position()
        self.ib = NS(managedAccounts=lambda: ['DU1'], reqPositionsAsync=AsyncMock(return_value=[self.pos]),
                     reqAllOpenOrdersAsync=AsyncMock(return_value=[]), reqCompletedOrdersAsync=AsyncMock(return_value=[]),
                     cancelOrder=MagicMock())
        self.ib.placeOrder = MagicMock(side_effect=lambda c, o: Trade(c, o, OrderStatus(status='Submitted')))
        self.quote = NS(bid=4.9, ask=5.1)
        @asynccontextmanager
        async def scope():
            yield NS(get=AsyncMock(return_value=self.quote))
        self.data = NS(zone=ZoneInfo('America/New_York'), underlying=AsyncMock(return_value=Stock('QQQ', 'SMART', 'USD')),
                       release_unused=MagicMock(),
                       trading=AsyncMock(return_value=True), series=AsyncMock(return_value={date(2026, 11, 26): 4}),
                       price=AsyncMock(return_value=100), recover_extreme=AsyncMock(),
                       detail=AsyncMock(return_value=NS(minTick=.01)), market_data=NS(scope=scope))
        self.config = {'account': {'id': ''}, 'atr_management': {'enabled': True, 'symbols': ['QQQ.CALL']}}
        self.bot = NS(send_message=AsyncMock())
        self.manager = ATRManager(NS(ib=self.ib), self.config, self.bot, self.store, self.data, lambda: self.now)

    async def exit_order(self):
        await self.manager.run()
        self.data.price.return_value = 120
        await self.manager.run()
        self.data.price.return_value = 107
        await self.manager.run()

    async def test_adopts_without_round_trip_and_restores_stop(self):
        await self.manager.run()
        self.ib.placeOrder.assert_not_called()
        self.data.price.return_value = 120
        await self.manager.run()
        restored = ATRStore(self.path).all('DU1')[123]
        self.assertEqual(restored['reference'], 100)
        self.assertEqual(restored['trail'], 108)
        self.assertEqual(ATRStore(self.path).all('OTHER'), {})
        self.assertIn('108.00', self.manager.summary())

    async def test_exit_uses_option_bid_and_whole_quantity_once(self):
        await self.exit_order()
        c, order = self.ib.placeOrder.call_args.args
        self.assertEqual(c.conId, 123)
        self.assertEqual((order.action, order.totalQuantity, order.lmtPrice), ('SELL', 3, 4.9))
        self.assertEqual(order.account, 'DU1')
        self.assertFalse(order.outsideRth)
        await self.manager.run()
        self.ib.placeOrder.assert_called_once()

    async def test_partial_cancel_waits_for_positions_before_retry(self):
        await self.exit_order()
        trade = next(iter(self.manager.trades.values()))
        trade.orderStatus.status, trade.orderStatus.filled, trade.orderStatus.avgFillPrice = 'Cancelled', 1, 4.9
        await self.manager.run()  # stale broker position=3, cannot sell 3 again
        self.ib.placeOrder.assert_called_once()
        self.pos.position = 2
        await self.manager.run()
        self.assertEqual(self.ib.placeOrder.call_count, 2)
        self.assertEqual(self.ib.placeOrder.call_args.args[1].totalQuantity, 2)

    async def test_unknown_order_after_restart_blocks_resubmission(self):
        await self.exit_order()
        self.manager.trades.clear()
        await self.manager.run()
        self.ib.placeOrder.assert_called_once()
        self.ib.reqCompletedOrdersAsync.assert_awaited()

    async def test_restored_order_is_reconciled_by_reference(self):
        await self.exit_order()
        trade = next(iter(self.manager.trades.values()))
        self.manager.trades.clear()
        self.ib.reqAllOpenOrdersAsync.return_value = [trade]
        await self.manager.run()
        self.ib.placeOrder.assert_called_once()

    async def test_dte_handoff_cancels_only_own_order_then_releases(self):
        await self.exit_order()
        trade = next(iter(self.manager.trades.values()))
        self.pos.contract.lastTradeDateOrContractMonth = '20261227'
        await self.manager.run()
        self.ib.cancelOrder.assert_called_once_with(trade.order)
        self.assertEqual(self.store.all('DU1')[123]['status'], 'handoff')
        trade.orderStatus.status = 'Cancelled'
        await self.manager.run()
        self.assertEqual(self.store.all('DU1')[123]['status'], 'released')
        self.ib.placeOrder.assert_called_once()

    async def test_manual_pending_order_blocks_close(self):
        await self.manager.run()
        self.data.price.return_value = 91
        manual = Trade(self.pos.contract)
        manual.order.account = 'DU1'
        self.ib.reqAllOpenOrdersAsync.return_value = [manual]
        await self.manager.run()
        self.ib.placeOrder.assert_not_called()

    async def test_addition_pauses_and_explicit_readopt_resets(self):
        await self.manager.run()
        self.pos.position = 4
        await self.manager.run()
        self.assertEqual(self.store.all('DU1')[123]['status'], 'review')
        await self.manager.readopt(123)
        self.data.price.return_value = 110
        await self.manager.run()
        self.assertEqual(self.store.all('DU1')[123]['reference'], 110)
        self.assertEqual(self.store.all('DU1')[123]['quantity'], 4)

    async def test_no_market_or_quote_or_permission_no_order(self):
        self.data.trading.return_value = False
        await self.manager.run()
        self.assertEqual(self.store.all('DU1'), {})
        self.data.trading.return_value = True
        await self.manager.run()
        self.data.price.return_value = 91
        self.quote.ask = 9  # too wide
        await self.manager.run()
        self.assertEqual(self.store.all('DU1')[123]['status'], 'exiting')
        self.ib.placeOrder.assert_not_called()
        self.quote.ask = 5.1
        await self.manager.run(allowed=lambda: False)
        self.ib.placeOrder.assert_not_called()

    async def test_disabled_and_ambiguous_account_do_not_trade(self):
        self.manager.cfg['enabled'] = False
        await self.manager.run()
        self.ib.reqPositionsAsync.assert_not_awaited()
        self.manager.cfg['enabled'] = True
        self.ib.managedAccounts = lambda: ['DU1', 'DU2']
        await self.manager.run()
        self.ib.placeOrder.assert_not_called()

    async def test_failure_is_contained_in_atr_module(self):
        self.data.series.side_effect = RuntimeError('history unavailable')
        await self.manager.run()
        self.ib.placeOrder.assert_not_called()
        self.bot.send_message.assert_awaited()


class TestATRData(unittest.IsolatedAsyncioTestCase):
    async def test_daily_cache_excludes_today(self):
        now = datetime(2026, 11, 27, 16, tzinfo=timezone.utc)
        bars = [NS(date=date(2026, 11, 1) + timedelta(days=i), high=102, low=98, close=100) for i in range(27)]
        bars[-1].high = 1000  # unfinished today must not enter ATR
        ib = NS(reqHistoricalDataAsync=AsyncMock(return_value=bars))
        data = ATRData(NS(ib=ib, market_data=None), settings({}))
        data.detail = AsyncMock(return_value=NS(liquidSessions=lambda: []))
        stock = Stock('QQQ', 'SMART', 'USD', conId=1)
        first = await data.series(stock, now)
        second = await data.series(stock, now)
        self.assertEqual(first[max(first)], 4)
        self.assertIs(first, second)
        ib.reqHistoricalDataAsync.assert_awaited_once()

    async def test_recovery_ignores_high_before_adoption(self):
        now = datetime(2026, 11, 27, 16, 5, tzinfo=timezone.utc)
        ib = NS(reqHistoricalDataAsync=AsyncMock(return_value=[
            NS(date=now-timedelta(minutes=5), high=200, low=90, close=100),
            NS(date=now-timedelta(minutes=2), high=120, low=110, close=115)]))
        cfg = settings({})
        data = ATRData(NS(ib=ib, market_data=None), cfg)
        state = adopt(position(), 100, 4, now-timedelta(minutes=4, seconds=30), cfg)
        await data.recover_extreme(state, Stock('QQQ', 'SMART', 'USD'), {date(2026, 11, 26): 4}, now)
        self.assertEqual(state['extreme'], 120)
        self.assertEqual(state['trail'], 108)

    async def test_recovery_latches_crossing_even_after_rebound(self):
        now = datetime(2026, 11, 27, 16, 5, tzinfo=timezone.utc)
        ib = NS(reqHistoricalDataAsync=AsyncMock(return_value=[
            NS(date=now-timedelta(minutes=2), high=115, low=106, close=114)]))
        cfg = settings({})
        data = ATRData(NS(ib=ib, market_data=None), cfg)
        state = adopt(position(), 100, 4, now-timedelta(minutes=3), cfg)
        advance(state, 120, 4, 3)
        await data.recover_extreme(state, Stock('QQQ', 'SMART', 'USD'), {date(2026, 11, 26): 4}, now)
        self.assertEqual(state['status'], 'exiting')
        self.assertEqual(state['reason'], 'TRAILING_EXIT')

    async def test_partial_minutes_do_not_advance_recovery_cursor(self):
        start = datetime(2026, 11, 27, 16, 0, 30, tzinfo=timezone.utc)
        bar = NS(date=start.replace(minute=1, second=0), high=120, low=100, close=115)
        ib = NS(reqHistoricalDataAsync=AsyncMock(return_value=[bar]))
        cfg = settings({})
        data = ATRData(NS(ib=ib, market_data=None), cfg)
        state = adopt(position(), 100, 4, start, cfg)
        stock = Stock('QQQ', 'SMART', 'USD')
        series = {date(2026, 11, 26): 4}
        await data.recover_extreme(state, stock, series, start+timedelta(minutes=1))
        self.assertEqual(state['extreme'], 100)
        await data.recover_extreme(state, stock, series, start+timedelta(minutes=2))
        self.assertEqual(state['extreme'], 120)


class TestATRControls(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_readopt_needs_auth_and_confirmation(self):
        from utils.telegram_bot import TelegramBot
        bot = TelegramBot('', [])
        bot._check_auth = AsyncMock(return_value=True)
        bot.atr_adopt_callback = AsyncMock(return_value='requested')
        update = NS(message=NS(reply_text=AsyncMock()))
        await bot._cmd_atr_adopt(update, NS(args=['123']))
        bot.atr_adopt_callback.assert_not_awaited()
        await bot._cmd_atr_adopt(update, NS(args=['123', 'CONFIRM']))
        bot.atr_adopt_callback.assert_awaited_once_with(123)
        bot._check_auth.return_value = False
        await bot._cmd_atr_adopt(update, NS(args=['123', 'CONFIRM']))
        self.assertEqual(bot.atr_adopt_callback.await_count, 1)

    def test_menu_validation_and_symbol_list(self):
        from tools import config_bot
        self.assertEqual(config_bot.parse_value('QQQ, QQQ.CALL TSM.PUT', 'symbols'), ['QQQ', 'QQQ.CALL', 'TSM.PUT'])
        self.assertEqual(config_bot.parse_value('[]', 'symbols'), [])
        self.assertEqual(config_bot.find_field_type('atr_management.symbols'), 'symbols')
        for bad in ('0', '-1', 'nan'):
            with self.assertRaises(ValueError):
                config_bot.parse_value(bad, 'positive_float')
