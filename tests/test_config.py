"""验证 TOML 配置读取、密钥注入和非法配置校验。"""

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from app.config import Config


VALID_TOML = """
[feishu]
app_id = "app"
group_chat_id = "chat"
bot_name = "跳蚤交易所"
display_name_refresh_seconds = 300

[concurrency]
message_queue_size = 500
message_workers = 4
ai_queue_size = 100
ai_workers = 2

[matching]
price_threshold = "50"
deal_price_mode = "midpoint"

[orders]
ttl_hours = 72
max_buy_orders_per_user = 3
max_sell_orders_per_user = 0
max_open_orders = 100
max_message_length = 200

[database]
path = "data/test.db"

[logging]
level = "INFO"
metrics_interval_seconds = 60

[notifications]
max_attempts = 5
retry_base_seconds = 2
retry_max_seconds = 300
poll_interval_seconds = 1

[expiry]
scan_interval_seconds = 60

[market]
refresh_debounce_seconds = 1

[sheet]
refresh_interval_seconds = 60

[order_list]
max_chars = 2500
max_orders_per_side = 10

[ai]
enabled = false
url = "https://api.openai.com/v1/chat/completions"
api_key = ""
model = "gpt-4o-mini"
max_input_length = 50
daily_limit = 20
invalid_input_limit = 5
freeze_hours = 24
timeout_seconds = 10
"""


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.path = Path(self.tempdir.name) / "config.toml"
        self.path.write_text(VALID_TOML, encoding="utf-8")

    def tearDown(self):
        self.tempdir.cleanup()

    def load(self, env=None):
        return Config.load(
            self.path, env if env is not None else {"FEISHU_APP_SECRET": "secret"}
        )

    def test_loads_toml_and_secret(self):
        config = self.load()
        self.assertEqual(config.app_id, "app")
        self.assertEqual(config.app_secret, "secret")
        self.assertEqual(config.match_price_threshold, Decimal("50"))
        self.assertEqual(config.max_buy_orders_per_user, 3)
        self.assertEqual(config.max_sell_orders_per_user, 0)
        self.assertEqual(config.order_ttl_hours, 72)
        self.assertEqual(config.database_path, self.path.parent / "data/test.db")
        self.assertEqual(config.notification_max_attempts, 5)
        self.assertEqual(config.expiry_scan_interval_seconds, 60)
        self.assertEqual(config.sheet_refresh_interval_seconds, 60)
        self.assertEqual(config.max_open_orders, 100)
        self.assertEqual(config.order_list_max_orders_per_side, 10)
        self.assertEqual(config.display_name_refresh_seconds, 300)
        self.assertEqual(config.message_queue_size, 500)
        self.assertEqual(config.message_workers, 4)
        self.assertEqual(config.ai_queue_size, 100)
        self.assertEqual(config.ai_workers, 2)
        self.assertEqual(config.metrics_interval_seconds, 60)
        self.assertFalse(config.ai_enabled)
        self.assertEqual(config.ai_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual(config.ai_api_key, "")
        self.assertEqual(config.ai_model, "gpt-4o-mini")
        self.assertEqual(config.ai_max_input_length, 50)
        self.assertEqual(config.ai_daily_limit, 20)
        self.assertEqual(config.ai_invalid_input_limit, 5)
        self.assertEqual(config.ai_freeze_hours, 24)
        self.assertEqual(config.ai_timeout_seconds, 10)

    def test_ai_configuration_is_validated_only_when_enabled(self):
        self.path.write_text(
            VALID_TOML.replace("enabled = false", "enabled = true"), encoding="utf-8"
        )
        with self.assertRaisesRegex(ValueError, "ai.api_key"):
            self.load()
        self.path.write_text(
            VALID_TOML.replace("enabled = false", "enabled = true").replace(
                'api_key = ""', 'api_key = "test-key"'
            ),
            encoding="utf-8",
        )
        self.assertEqual(self.load().ai_api_key, "test-key")

    def test_secret_is_required(self):
        with self.assertRaises(ValueError):
            self.load(env={})

    def test_missing_file_is_rejected(self):
        with self.assertRaises(ValueError):
            Config.load(self.path.parent / "missing.toml", {"FEISHU_APP_SECRET": "secret"})

    def test_invalid_values_are_rejected(self):
        replacements = {
            'price_threshold = "50"': 'price_threshold = "0"',
            "max_buy_orders_per_user = 3": "max_buy_orders_per_user = 0",
            "max_sell_orders_per_user = 0": "max_sell_orders_per_user = -1",
            "max_open_orders = 100": "max_open_orders = 0",
            "max_orders_per_side = 10": "max_orders_per_side = 0",
            "ttl_hours = 72": "ttl_hours = 0",
            'deal_price_mode = "midpoint"': 'deal_price_mode = "unknown"',
            "max_attempts = 5": "max_attempts = 0",
            "scan_interval_seconds = 60": "scan_interval_seconds = 0",
            "refresh_interval_seconds = 60": "refresh_interval_seconds = 0",
            "max_message_length = 200": "max_message_length = true",
            "enabled = false": 'enabled = "false"',
            "max_input_length = 50": "max_input_length = 0",
            "daily_limit = 20": "daily_limit = 0",
            "invalid_input_limit = 5": "invalid_input_limit = 0",
            "freeze_hours = 24": "freeze_hours = 0",
            "timeout_seconds = 10": "timeout_seconds = 0",
            "display_name_refresh_seconds = 300": "display_name_refresh_seconds = 0",
            "message_queue_size = 500": "message_queue_size = 0",
            "message_workers = 4": "message_workers = 0",
            "ai_queue_size = 100": "ai_queue_size = 0",
            "ai_workers = 2": "ai_workers = 0",
            "metrics_interval_seconds = 60": "metrics_interval_seconds = 0",
        }
        for old, new in replacements.items():
            with self.subTest(invalid=new):
                self.path.write_text(VALID_TOML.replace(old, new), encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.load()


if __name__ == "__main__":
    unittest.main()
