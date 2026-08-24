import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from main import load_config
from tools.config_bot import (
    acquire_instance_lock,
    get_allowed_users,
    load_local_environment,
)


class TestEnvironmentConfig(unittest.TestCase):
    def test_main_loads_token_and_uids_from_environment(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp, 'config.yaml')
            config_path.write_text('strategy: {}\n', encoding='utf-8')

            env = {
                'TOPTION_TELEGRAM_TOKEN': 'test-token',
                'TOPTION_TELEGRAM_ALLOWED_USERS': '123, 456 789',
                'TOPTION_ACCOUNT_ID': 'DU123456',
                'TOPTION_IBKR_PORT': '4002',
            }
            with patch.dict(os.environ, env, clear=False):
                config = load_config(config_path)

        self.assertEqual(config['telegram']['token'], 'test-token')
        self.assertEqual(config['telegram']['allowed_users'], [123, 456, 789])
        self.assertEqual(config['account']['id'], 'DU123456')
        self.assertEqual(config['ibkr']['port'], 4002)

    def test_empty_account_id_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp, 'config.yaml')
            config_path.write_text('account:\n  currency: USD\n', encoding='utf-8')

            with patch.dict(
                os.environ,
                {'TOPTION_ACCOUNT_ID': ''},
                clear=False,
            ):
                config = load_config(config_path)

        self.assertEqual(config['account']['id'], '')

    def test_config_bot_uses_same_uid_environment_variable(self):
        with patch.dict(
            os.environ,
            {'TOPTION_TELEGRAM_ALLOWED_USERS': '123,456'},
            clear=False,
        ):
            self.assertEqual(get_allowed_users(), {123, 456})

    def test_config_bot_can_load_ignored_local_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp, '.tokens.env')
            env_path.write_text(
                "TOPTION_CONFIG_BOT_TOKEN='config-token'\n"
                "TOPTION_TELEGRAM_ALLOWED_USERS='123,456'\n",
                encoding='utf-8',
            )

            with patch.dict(os.environ, {}, clear=True):
                loaded = load_local_environment(env_path)
                allowed_users = get_allowed_users()
                token = os.environ.get('TOPTION_CONFIG_BOT_TOKEN')

        self.assertTrue(loaded)
        self.assertEqual(token, 'config-token')
        self.assertEqual(allowed_users, {123, 456})

    def test_config_bot_rejects_second_instance_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp, 'config_bot.lock')
            first_lock = acquire_instance_lock(lock_path)
            try:
                with self.assertRaises(RuntimeError):
                    acquire_instance_lock(lock_path)
            finally:
                first_lock.close()


if __name__ == '__main__':
    unittest.main()
