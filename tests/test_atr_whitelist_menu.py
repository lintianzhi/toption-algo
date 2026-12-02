import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
import yaml
from tools import config_bot as bot


class TestATRWhitelistMenu(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'config.yaml'
        self.path.write_text(yaml.safe_dump({'strategy': {'entry': {}},
                                           'atr_management': {'symbols': ['QQQ', 'TSM.CALL']}}))
        for patcher in (patch.object(bot, 'CONFIG_PATH', str(self.path)),
                        patch.object(bot, 'BACKUP_DIR', str(self.path.parent / 'backups')),
                        patch.object(bot, 'check_auth', AsyncMock(return_value=True))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.update = NS(callback_query=AsyncMock(), message=AsyncMock())
        self.context = NS(user_data={})

    async def click(self, data):
        self.update.callback_query.data = data
        await bot.handle_callback(self.update, self.context)

    async def send(self, text):
        self.update.message.text = text
        await bot.handle_message(self.update, self.context)

    def symbols(self):
        return bot.load_config()['atr_management']['symbols']

    async def test_add_one_preserves_latest_list_and_other_settings(self):
        await self.click('atr_symbols:add')
        cfg = bot.load_config()
        cfg['atr_management']['symbols'].append('AAPL')
        cfg['atr_management']['atr_period'] = 20
        bot.save_config(cfg)
        await self.send(' qqq.put ')
        self.assertEqual(self.symbols(), ['QQQ', 'TSM.CALL', 'AAPL', 'QQQ.PUT'])
        self.assertEqual(bot.load_config()['atr_management']['atr_period'], 20)
        self.assertNotIn('_atr_symbol_action', self.context.user_data)

    async def test_remove_exact_item_and_allow_empty(self):
        await self.click('atr_symbols:remove')
        await self.send('qqq')
        self.assertEqual(self.symbols(), ['TSM.CALL'])
        await self.click('atr_symbols:remove')
        await self.send('TSM.CALL')
        self.assertEqual(self.symbols(), [])

    async def test_duplicate_and_missing_do_not_write(self):
        before = self.path.read_bytes()
        await self.click('atr_symbols:add')
        await self.send('qqq')
        self.assertEqual(self.path.read_bytes(), before)
        await self.click('atr_symbols:remove')
        await self.send('QQQ.PUT')
        self.assertEqual(self.path.read_bytes(), before)

    async def test_invalid_list_rejected_then_single_item_accepted(self):
        await self.click('atr_symbols:add')
        for invalid in ('QQQ TSM', 'QQQ,TSM', '[QQQ]', '', '[]', 'TSM\nAAPL'):
            await self.send(invalid)
            self.assertEqual(self.symbols(), ['QQQ', 'TSM.CALL'])
            self.assertEqual(self.context.user_data['_atr_symbol_action'], 'add')
        await self.send('TSM.PUT')
        self.assertIn('TSM.PUT', self.symbols())

    async def test_cancel_navigation_and_config_abort_input(self):
        for action in ('cancel', 'back', 'config'):
            await self.click('atr_symbols:add')
            if action == 'cancel':
                await bot.cmd_cancel(self.update, self.context)
            elif action == 'back':
                await self.click('c:atr')
            else:
                await bot.cmd_config(self.update, self.context)
            await self.send('AAPL')
            self.assertNotIn('AAPL', self.symbols())

    async def test_old_keyboard_and_unauthorized_cannot_replace(self):
        await self.click('e:atr_management.symbols')
        self.assertNotIn('editing', self.context.user_data)
        await self.click('atr_symbols:add')
        with patch.object(bot, 'check_auth', AsyncMock(return_value=False)):
            await self.send('AAPL')
        self.assertNotIn('AAPL', self.symbols())

    def test_menu_has_two_actions_not_whole_list_editor(self):
        _, keyboard = bot.build_category_menu('atr')
        callbacks = [b.callback_data for row in keyboard.inline_keyboard for b in row]
        self.assertIn('atr_symbols:add', callbacks)
        self.assertIn('atr_symbols:remove', callbacks)
        self.assertNotIn('e:atr_management.symbols', callbacks)
