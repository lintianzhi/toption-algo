import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from main import load_config
from tools.config_bot import get_allowed_users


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


if __name__ == '__main__':
    unittest.main()
