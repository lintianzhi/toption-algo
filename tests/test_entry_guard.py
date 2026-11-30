import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from strategy.entry_guard import DrawdownPause, EntryCooldown
from execution.order_executor import OrderExecutor
from utils.session_preparation import prepare_session
from tools import config_bot


class TestDrawdownPause(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.today = date(2026, 11, 10)
        self.bars = [NS(date=date(2026, 11, d), low=99, close=100) for d in (5, 6, 9)]
        self.ib = NS(reqHistoricalDataAsync=AsyncMock(return_value=self.bars))
        self.guard = DrawdownPause(self.ib, 'QQQ', {'enabled': True})

    async def test_premarket_cache_today_threshold_and_latch(self):
        await self.guard.prepare(self.today, reset=True)
        self.assertFalse(await self.guard.blocks_entry(self.today, 100))
        self.assertFalse(await self.guard.blocks_entry(self.today, 98.01))
        self.assertTrue(await self.guard.blocks_entry(self.today, 98))
        self.assertTrue(await self.guard.blocks_entry(self.today, 101))
        self.ib.reqHistoricalDataAsync.assert_awaited_once()

    async def test_previous_two_trading_days_trigger_and_expire(self):
        self.bars[1].low = 98
        self.assertTrue(await self.guard.blocks_entry(self.today, 101))
        self.bars.append(NS(date=self.today, low=99, close=100))
        self.assertFalse(await self.guard.blocks_entry(date(2026, 11, 11), 100))

    async def test_restart_restores_today_low(self):
        self.bars.append(NS(date=self.today, low=97, close=101))
        await self.guard.prepare(self.today, reset=True)
        self.assertTrue(await self.guard.blocks_entry(self.today, 101))

    async def test_same_day_explicit_reset_reloads_history(self):
        self.assertFalse(await self.guard.blocks_entry(self.today, 100))
        self.bars[-1].low = 97
        await self.guard.prepare(self.today, reset=True)
        self.assertTrue(await self.guard.blocks_entry(self.today, 100))
        self.assertEqual(self.ib.reqHistoricalDataAsync.await_count, 2)

    async def test_missing_history_and_network_errors_block_then_retry(self):
        self.ib.reqHistoricalDataAsync.side_effect = [[], RuntimeError('offline'), self.bars]
        self.assertTrue(await self.guard.blocks_entry(self.today, 100))
        self.assertTrue(await self.guard.blocks_entry(self.today, 100))
        self.assertFalse(await self.guard.blocks_entry(self.today, 100))

    async def test_disabled_no_history(self):
        self.guard.config['enabled'] = False
        self.assertFalse(await self.guard.blocks_entry(self.today, 90))
        self.ib.reqHistoricalDataAsync.assert_not_awaited()

    async def test_old_dip_excluded_and_not_cumulative(self):
        self.bars[0].low = 50
        self.bars[1].close = self.bars[1].low = 99
        self.bars[2].close = self.bars[2].low = 98
        self.assertFalse(await self.guard.blocks_entry(self.today, 97))


class TestCooldown(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'state.sqlite3'
        self.now = 1000
        self.timer = EntryCooldown('DU1:QQQ', self.path, lambda: self.now)

    def test_boundary_restart_and_multi_quantity(self):
        self.assertEqual(self.timer.remaining(5), 0)
        self.timer.record_submission(NS(order=NS(totalQuantity=3)))
        self.now += 299
        restored = EntryCooldown('DU1:QQQ', self.path, lambda: self.now)
        self.assertEqual(restored.remaining(5), 1)
        self.now += 1
        self.assertEqual(restored.remaining(5), 0)

    def test_account_isolation_and_zero(self):
        self.timer.record_submission(None)
        self.assertEqual(self.timer.remaining(0), 0)
        self.assertEqual(EntryCooldown('LIVE:QQQ', self.path).remaining(5), 0)
        self.assertEqual(self.timer.remaining(2.5), 150)

    def test_invalid_interval(self):
        for value in (-1, float('inf'), float('nan')):
            with self.assertRaises(ValueError):
                self.timer.remaining(value)
            with self.assertRaises(ValueError):
                config_bot.parse_value(str(value), 'nonnegative_float')


class TestEntrySubmission(unittest.IsolatedAsyncioTestCase):
    async def test_records_before_chasing_with_multiple_contracts(self):
        ib = MagicMock()
        executor = OrderExecutor(NS(ib=ib), {'strategy': {}})
        contract = NS(secType='OPT', localSymbol='QQQ PUT')
        executor.market_data.qualify = AsyncMock(return_value=contract)
        lease = NS(get=AsyncMock(return_value=NS(bid=1, ask=1.1)))
        submitted = MagicMock()
        async def chase(*args, **kwargs):
            submitted.assert_called_once_with(ib.placeOrder.return_value)
            self.assertEqual(ib.placeOrder.call_args.args[1].totalQuantity, 3)
            raise RuntimeError('interrupted')
        executor._smart_chase = chase
        with self.assertRaises(RuntimeError):
            await executor._place_order(lease, contract, 'SELL', 3, on_submit=submitted)

    async def test_no_submission_no_timer(self):
        ib = MagicMock()
        executor = OrderExecutor(NS(ib=ib), {'strategy': {}})
        contract = NS(secType='OPT', localSymbol='QQQ PUT')
        executor.market_data.qualify = AsyncMock(return_value=contract)
        lease = NS(get=AsyncMock(return_value=NS(bid=1, ask=5)))
        submitted = MagicMock()
        self.assertIsNone(await executor._place_order(lease, contract, 'SELL', 3, on_submit=submitted))
        submitted.assert_not_called()
        ib.placeOrder.assert_not_called()

    async def test_startup_and_rollover_preparation(self):
        connector = NS(ib=NS(reqAllOpenOrdersAsync=AsyncMock(return_value=[])))
        feed = NS(underlying_contract='QQQ')
        clock = NS(update_market_hours=AsyncMock(), get_current_time=lambda: datetime(2026, 11, 10, 13))
        pause = NS(prepare=AsyncMock())
        for new_session in (True, False, True):
            await prepare_session(connector, {'symbol': {'underlying': 'QQQ'}}, feed, clock,
                                  pause, new_session=new_session)
        self.assertEqual(connector.ib.reqAllOpenOrdersAsync.await_count, 2)
        self.assertEqual(clock.update_market_hours.await_count, 3)
        pause.prepare.assert_awaited_with(date(2026, 11, 10), reset=True)

    async def test_config_menu_and_retired_keyboard(self):
        with patch.object(config_bot, 'check_auth', AsyncMock(return_value=True)):
            update = NS(callback_query=AsyncMock())
            update.callback_query.data = 'e:strategy.entry.protection.vxn_threshold'
            await config_bot.handle_callback(update, NS(user_data={}))
            self.assertIn('菜单已更新', update.callback_query.edit_message_text.call_args.args[0])
        import copy
        cfg = copy.deepcopy(config_bot.load_config())
        cfg['strategy']['entry']['min_interval_minutes'] = 5
        with patch.object(config_bot, 'load_config', return_value=cfg):
            overview = config_bot.build_show_config()
        self.assertIn('急跌暂停新增 SP', overview)
        self.assertIn('开仓间隔: 5 分钟', overview)
