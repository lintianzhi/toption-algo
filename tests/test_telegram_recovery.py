import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from utils.telegram_bot import TelegramBot, PollingRequest


class TestTelegramRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch('utils.telegram_bot.PollingRequest'):
            self.bot = TelegramBot('test', [1])
        self.bot.poll_request = SimpleNamespace(
            last_success=0, shutdown=AsyncMock(), initialize=AsyncMock())
        self.update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            message=SimpleNamespace(reply_text=AsyncMock()))

    async def test_positions_success_acknowledges_and_replies(self):
        self.bot.get_positions_callback = AsyncMock(return_value='no positions')
        await self.bot._cmd_positions(self.update, None)
        self.assertEqual(self.update.message.reply_text.await_count, 2)
        self.assertIn('no positions', self.update.message.reply_text.call_args.args[0])

    async def test_positions_timeout_cancels_query_and_releases_finally(self):
        released = asyncio.Event()

        async def query():
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        self.bot.get_positions_callback = query
        self.bot.positions_timeout = .01
        await self.bot._cmd_positions(self.update, None)
        self.assertTrue(released.is_set())
        self.assertIn('超时', self.update.message.reply_text.call_args.args[0])

    async def test_unauthorized_never_queries(self):
        self.update.effective_user = SimpleNamespace(id=2, username='test')
        self.bot.get_positions_callback = AsyncMock()
        await self.bot._cmd_positions(self.update, None)
        self.bot.get_positions_callback.assert_not_awaited()

    async def test_recovery_stops_before_rebuilding_and_preserves_updates(self):
        calls = []
        updater = SimpleNamespace(running=True, stop=AsyncMock(side_effect=lambda: calls.append('stop')),
                                  start_polling=AsyncMock(side_effect=lambda **kw: calls.append('start')))
        self.bot.application = SimpleNamespace(updater=updater)
        self.bot.poll_request.shutdown.side_effect = lambda: calls.append('close')
        self.bot.poll_request.initialize.side_effect = lambda: calls.append('open')
        await self.bot.recover_polling()
        self.assertEqual(calls, ['stop', 'close', 'open', 'start'])
        self.assertFalse(updater.start_polling.call_args.kwargs['drop_pending_updates'])

    async def test_failed_stop_cannot_start_duplicate_polling(self):
        updater = SimpleNamespace(running=True, stop=AsyncMock(side_effect=TimeoutError()),
                                  start_polling=AsyncMock())
        self.bot.application = SimpleNamespace(updater=updater)
        with self.assertRaises(TimeoutError):
            await self.bot.recover_polling()
        updater.start_polling.assert_not_awaited()
        self.bot.poll_request.shutdown.assert_not_awaited()

    async def test_heartbeat_only_advances_on_success(self):
        request = PollingRequest()
        try:
            request.last_success = 0
            with patch('telegram.request.HTTPXRequest.do_request', new=AsyncMock(return_value=(200, b'{}'))):
                await request.do_request()
            self.assertGreater(request.last_success, 0)
            stamp = request.last_success
            with patch('telegram.request.HTTPXRequest.do_request', new=AsyncMock(side_effect=OSError())):
                with self.assertRaises(OSError):
                    await request.do_request()
            self.assertEqual(request.last_success, stamp)
        finally:
            await request.shutdown()
