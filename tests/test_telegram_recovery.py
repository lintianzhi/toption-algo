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

    async def test_positions_success_only_replies_with_result(self):
        self.bot.get_positions_callback = AsyncMock(return_value='no positions')
        await self.bot._cmd_positions(self.update, None)
        self.update.message.reply_text.assert_awaited_once()
        self.assertIn('no positions', self.update.message.reply_text.call_args.args[0])

    async def test_roll_report_keeps_detail_unless_too_long(self):
        from strategy.roll_finder import RollFinder
        from telegram.error import BadRequest
        send = AsyncMock()
        self.bot.application = SimpleNamespace(bot=SimpleNamespace(send_message=send))
        self.bot.running = True
        for n in (20, 4100):
            report = 'Roll\n<blockquote expandable>' + 'x' * n + '</blockquote>\nBest: QQQ'
            brief = RollFinder.compact_report(report, {'checked': [1, 2]})
            self.assertIn('Checked 2 candidates', brief)
            self.assertIn('Best: QQQ', brief)
            await self.bot.send_message(report, parse_mode='HTML', size_fallback=brief)
            self.assertEqual(send.call_args.kwargs['text'], 'ℹ️ ' + (report if n == 20 else brief))
        send.reset_mock()
        send.side_effect = [BadRequest('Message is too long'), None]
        await self.bot.send_message('full', size_fallback='brief')
        self.assertEqual([call.kwargs['text'] for call in send.await_args_list], ['ℹ️ full', 'ℹ️ brief'])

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
        self.update.message.reply_text.assert_awaited_once()
        self.assertIn('超时', self.update.message.reply_text.call_args.args[0])

    async def test_positions_error_reports_reason_once(self):
        self.bot.get_positions_callback = AsyncMock(side_effect=RuntimeError('IB disconnected'))
        await self.bot._cmd_positions(self.update, None)
        self.update.message.reply_text.assert_awaited_once_with('Error fetching positions: IB disconnected')

    async def test_delivery_timeout_does_not_retry_or_report_query_failure(self):
        self.bot.get_positions_callback = AsyncMock(return_value='no positions')
        self.update.message.reply_text.side_effect = TimeoutError()
        await self.bot._cmd_positions(self.update, None)
        self.update.message.reply_text.assert_awaited_once_with('📊 Positions:\nno positions')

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
