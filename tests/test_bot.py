"""验证消息入口、完整撮合流程与后台任务协作。"""

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import lark_oapi as lark

from app.config import Config
from app.main import FleaSwapBot, IncomingMessage


class MutableClock:
    def __init__(self):
        self.value = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value += timedelta(**kwargs)


class FakeFeishu:
    def __init__(self):
        self.replies = []
        self.private = []
        self.fallbacks = []
        self.cards = []
        self.updates = []
        self.fail_private = set()
        self.sheet_creations = []
        self.sheet_permissions = []
        self.sheet_writes = []
        self.sheet_styles = []
        self.sheet_widths = []

    def resolve_display_name(self, chat_id, open_id, callback):
        callback(f"昵称-{open_id}")

    def start_display_names(self, chat_id):
        pass

    def stop_display_names(self):
        pass

    def drain_api_stats(self):
        return {}

    def reply_text(self, message_id, text):
        self.replies.append((message_id, text))

    def send_text(self, open_id, text):
        if open_id in self.fail_private:
            raise RuntimeError("private message blocked")
        self.private.append((open_id, text))

    def send_trade_fallback(self, payload):
        self.fallbacks.append(payload)

    def create_order_sheet(self, title):
        self.sheet_creations.append(title)
        return "spreadsheet-token", "sheet-id", "https://example.test/orders"

    def set_order_sheet_readonly(self, spreadsheet_token):
        self.sheet_permissions.append(spreadsheet_token)

    def configure_order_worksheets(self, spreadsheet_token, buy_sheet_id):
        return buy_sheet_id, "sell-sheet-id"

    def write_sheet_values(self, spreadsheet_token, cell_range, values):
        self.sheet_writes.append((spreadsheet_token, cell_range, values))

    def set_sheet_header_style(self, spreadsheet_token, sheet_id):
        self.sheet_styles.append((spreadsheet_token, sheet_id))

    def set_sheet_column_width(self, spreadsheet_token, sheet_id, column, width):
        self.sheet_widths.append((spreadsheet_token, sheet_id, column, width))

    def create_card(self, chat_id, text):
        self.cards.append((chat_id, text))
        return "card-message-1"

    def update_card(self, message_id, text):
        self.updates.append((message_id, text))


class FakeAI:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    def parse(self, text):
        self.calls.append(text)
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class BotTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.clock = MutableClock()
        self.feishu = FakeFeishu()
        config = Config(
            app_id="app",
            app_secret="secret",
            group_chat_id="chat",
            match_price_threshold=Decimal("50"),
            max_buy_orders_per_user=3,
            database_path=Path(self.tempdir.name) / "bot.db",
        )
        self.bot = FleaSwapBot(config, self.feishu, self.clock)
        self.bot.start_processing()
        self.sequence = 0

    def tearDown(self):
        self.bot.stop()
        self.tempdir.cleanup()

    def handle(self, user, text, event_id=None):
        self.sequence += 1
        event_id = event_id or f"event-{self.sequence}"
        deferred = self.bot.handle_text(
            event_id, "chat", user, f"昵称-{user}", text, f"message-{self.sequence}"
        )
        if deferred:
            self.bot.ai_pool.join()
        return event_id

    def test_complete_matching_query_and_market_flow(self):
        self.handle("seller", "元旦卡 1470 出")
        self.assertIn("S000001", self.feishu.replies[-1][1])
        self.handle("buyer", "元旦卡 1500 收")
        self.assertIn("T000001", self.feishu.replies[-1][1])
        self.assertIn("1485.00", self.feishu.replies[-1][1])

        self.bot.notifier.process_pending()
        self.assertEqual(len(self.feishu.private), 2)
        self.assertTrue(all("T000001" in text for _, text in self.feishu.private))
        self.assertTrue(all("不处理支付、付款" in text for _, text in self.feishu.private))

        self.handle("third", "元旦卡 1500 收")
        self.assertIn("待成交", self.feishu.replies[-1][1])
        with self.bot.repository.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)

        self.bot.order_sheet.sync("chat")
        sheet_write_count = len(self.feishu.sheet_writes)
        self.handle("third", "")
        self.assertEqual(len(self.feishu.sheet_writes), sheet_write_count)
        self.assertTrue(
            self.feishu.private[-1][1].startswith(
                "实时订单表格：https://example.test/orders\n"
            )
        )
        self.assertIn("B000003", self.feishu.private[-1][1])
        self.assertNotIn("S000001", self.feishu.private[-1][1])
        self.assertEqual(len(self.feishu.sheet_creations), 1)
        self.assertEqual(self.feishu.sheet_permissions, ["spreadsheet-token"])
        private_count = len(self.feishu.private)
        self.handle("third", "", event_id="event-4")
        self.assertEqual(len(self.feishu.private), private_count)

        self.bot.market.refresh("chat")
        self.assertEqual(len(self.feishu.cards), 1)
        self.assertIn("最近成交：1485.00", self.feishu.cards[0][1])
        self.bot.market.refresh("chat")
        self.assertEqual(len(self.feishu.updates), 1)

    def test_cancel_commands_enforce_ownership_and_cancel_all(self):
        self.handle("user", "元旦卡 1500 收")
        self.handle("other", "撤销 B000001")
        self.assertIn("只能撤销自己的订单", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.repository.get_order(1).status, "OPEN")

        self.handle("user", "撤销 B000001")
        self.assertIn("撤单成功", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.repository.get_order(1).status, "CANCELLED")
        self.handle("user", "元旦卡 1500 收")
        self.handle("user", "其他卡 1400 出")
        event_id = self.handle("user", "撤销所有订单")
        self.assertIn("2 笔", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])
        reply_count = len(self.feishu.replies)
        self.handle("user", "撤销所有订单", event_id=event_id)
        self.assertEqual(len(self.feishu.replies), reply_count)

    def test_direct_deal_command_notifies_both_and_deduplicates_event(self):
        self.handle("seller", "元旦卡 1470 出")
        event_id = self.handle("buyer", "成交 s000001")
        self.assertIn("成交成功", self.feishu.replies[-1][1])
        self.assertIn("T000001", self.feishu.replies[-1][1])
        self.assertIn("1470.00", self.feishu.replies[-1][1])
        self.bot.notifier.process_pending()
        self.assertEqual({user for user, _ in self.feishu.private}, {"seller", "buyer"})
        self.assertTrue(all("已成交" in text for _, text in self.feishu.private))
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])

        reply_count = len(self.feishu.replies)
        private_count = len(self.feishu.private)
        self.handle("buyer", "成交 S000001", event_id=event_id)
        self.assertEqual(len(self.feishu.replies), reply_count)
        self.bot.notifier.process_pending()
        self.assertEqual(len(self.feishu.private), private_count)

    def test_my_orders_is_private_and_separates_open_orders_and_trades(self):
        self.handle("user", "卖卡 1000 出")
        self.handle("user", "买卡 1500 收")
        self.handle("user", "成交卡 1200 出")
        self.handle("other", "成交卡 1200 收")
        self.handle("other", "别人的卡 900 出")
        private_count = len(self.feishu.private)
        event_id = self.handle("user", "我的订单")
        messages = self.feishu.private[private_count:]
        self.assertTrue(messages)
        self.assertTrue(all(user == "user" for user, _ in messages))
        text = "\n".join(message for _, message in messages)
        self.assertIn("【买单】", text)
        self.assertIn("【卖单】", text)
        self.assertIn("【最近成交】", text)
        self.assertIn("B000002", text)
        self.assertIn("S000001", text)
        self.assertIn("T000001", text)
        self.assertIn("原订单 S000003", text)
        self.assertIn("你的报价 1200.00", text)
        self.assertNotIn("S000005", text)
        self.assertNotIn("别人的卡", text)

        self.handle("user", "我的订单", event_id=event_id)
        self.assertEqual(len(self.feishu.private), private_count + len(messages))

        self.feishu.fail_private.add("user")
        self.handle("user", "我的订单")
        self.assertIn("我的订单私信发送失败", self.feishu.replies[-1][1])
        self.assertNotIn("B000002", self.feishu.replies[-1][1])

    def test_open_order_limit_reply_does_not_create_order(self):
        config = replace(
            self.bot.config,
            max_open_orders=1,
            database_path=Path(self.tempdir.name) / "open-limit.db",
        )
        bot = FleaSwapBot(config, self.feishu, self.clock)
        try:
            bot.handle_text("first", "chat", "seller", "卖方", "元旦卡 1000 出", "m1")
            event_id = "open-limit-event"
            bot.handle_text(
                event_id, "chat", "buyer", "买方", "其他卡 1500 收", "m2"
            )
            self.assertIn("最大存量 1 笔", self.feishu.replies[-1][1])
            self.assertEqual(len(bot.repository.list_open_orders("chat")), 1)
            reply_count = len(self.feishu.replies)
            bot.handle_text(
                event_id, "chat", "buyer", "买方", "其他卡 1500 收", "m3"
            )
            self.assertEqual(len(self.feishu.replies), reply_count)
        finally:
            bot.stop()

    def test_sdk_event_payload_reaches_order_flow(self):
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(self.bot.handle_event)
            .build()
        )
        payload = {
            "schema": "2.0",
            "header": {
                "event_id": "sdk-event-1",
                "event_type": "im.message.receive_v1",
            },
            "event": {
                "sender": {
                    "sender_id": {"open_id": "seller"},
                    "sender_type": "user",
                },
                "message": {
                    "message_id": "sdk-message-1",
                    "chat_id": "chat",
                    "chat_type": "group",
                    "message_type": "text",
                    "content": json.dumps(
                        {"text": "@_user_1 元旦卡 1470 出"}, ensure_ascii=False
                    ),
                    "mentions": [
                        {
                            "key": "@_user_1",
                            "id": {"open_id": "bot"},
                            "name": "跳蚤交易所",
                        }
                    ],
                },
            },
        }
        request = lark.RawRequest()
        request.uri = "/"
        request.headers = {}
        request.body = json.dumps(payload, ensure_ascii=False).encode()
        response = handler.do(request)
        self.assertEqual(response.status_code, 200)
        self.bot.message_pool.join()
        orders = self.bot.repository.list_open_orders("chat")
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].order_no, "S000001")
        self.assertEqual(orders[0].user_display_name, "昵称-seller")

    def test_toml_configuration_drives_matching_and_limit_messages(self):
        config_path = Path(self.tempdir.name) / "custom.toml"
        config_path.write_text(
            """
[feishu]
app_id = "app"
group_chat_id = "chat"
[matching]
price_threshold = "5"
deal_price_mode = "midpoint"
[orders]
ttl_hours = 1
max_buy_orders_per_user = 1
max_sell_orders_per_user = 0
[database]
path = "custom.db"
[logging]
level = "INFO"
""",
            encoding="utf-8",
        )
        config = Config.load(config_path, {"FEISHU_APP_SECRET": "secret"})
        bot = FleaSwapBot(config, self.feishu, self.clock)
        try:
            bot.handle_text("sell", "chat", "seller", "卖方", "元旦卡 1496 出", "m1")
            bot.handle_text("buy", "chat", "buyer", "买方", "元旦卡 1500 收", "m2")
            self.assertIn("撮合成功", self.feishu.replies[-1][1])
            bot.handle_text("limit", "chat", "buyer", "买方", "其他卡 1500 收", "m3")
            self.assertIn("最近 1 小时", self.feishu.replies[-1][1])
        finally:
            bot.stop()

    def test_message_pool_burst_preserves_matching_and_notification_consistency(self):
        contexts = []
        for index in range(20):
            contexts.extend(
                [
                    IncomingMessage(
                        f"sell-{index}", "chat", f"seller-{index}", "卖方", "福利卡 1000 卖", f"ms-{index}"
                    ),
                    IncomingMessage(
                        f"buy-{index}", "chat", f"buyer-{index}", "买方", "福利卡 1000 买", f"mb-{index}"
                    ),
                ]
            )
        for context in contexts:
            self.assertTrue(self.bot._submit_message(context))
        self.bot._submit_message(contexts[0])
        self.bot.message_pool.join()

        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])
        with self.bot.repository.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 20)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM notification_tasks WHERE notification_type='TRADE_MATCHED'"
                ).fetchone()[0],
                40,
            )

    def test_background_workers_start_and_stop_with_recovery(self):
        self.handle("user", "元旦卡 1500 收")
        self.clock.advance(hours=72)
        self.bot.start_background()
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])
        deadline = time.monotonic() + 3
        while not self.feishu.cards and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len(self.feishu.cards), 1)
        self.bot.stop()

    def test_invalid_event_does_not_create_order_or_repeat_reply(self):
        event_id = self.handle("user", "随便聊聊")
        self.assertIn("无法识别报价", self.feishu.replies[-1][1])
        reply_count = len(self.feishu.replies)
        self.handle("user", "随便聊聊", event_id=event_id)
        self.assertEqual(len(self.feishu.replies), reply_count)
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])

    def test_ai_fallback_creates_quote_and_queries_my_orders(self):
        self.bot.ai_parser = FakeAI("过年卡 1110 卖", "我的订单")
        self.handle("user", "我要卖一个过年卡，价格1110")
        self.assertIn("S000001", self.feishu.replies[-1][1])
        self.assertIn("1110.00", self.feishu.replies[-1][1])

        query_event_id = self.handle("user", "帮我查一下我有多少订单")
        self.assertIn("S000001", self.feishu.private[-1][1])
        self.assertEqual(
            self.bot.ai_parser.calls,
            ["我要卖一个过年卡，价格1110", "帮我查一下我有多少订单"],
        )
        private_count = len(self.feishu.private)
        self.bot.ai_parser.results.append("我的订单")
        self.handle("user", "帮我查一下我有多少订单", event_id=query_event_id)
        self.assertEqual(len(self.feishu.private), private_count)

    def test_ai_is_not_called_for_standard_commands_or_when_disabled(self):
        self.assertIsNone(self.bot.ai_parser)
        self.bot.ai_parser = FakeAI("过年卡 1110 卖")
        self.handle("user", "过年卡 1110 卖")
        self.handle("user", "我的订单")
        self.assertEqual(self.bot.ai_parser.calls, [])

    def test_ai_parse_does_not_block_message_worker(self):
        started = threading.Event()
        release = threading.Event()

        class BlockingAI:
            def parse(self, text):
                started.set()
                release.wait(timeout=2)
                return "过年卡 1110 卖"

        self.bot.ai_parser = BlockingAI()
        deferred = self.bot.handle_text(
            "async-ai", "chat", "user", "昵称", "我要卖一个过年卡 1110", "m-ai"
        )
        self.assertTrue(deferred)
        self.assertTrue(started.wait(timeout=2))
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])
        release.set()
        self.bot.ai_pool.join()
        orders = self.bot.repository.list_open_orders("chat")
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].item_name, "过年卡")

    def test_ai_rejects_long_invalid_and_failed_responses(self):
        self.bot.ai_parser = FakeAI(None, RuntimeError("API unavailable"))
        self.handle("user", "我要卖一个过年卡" + "很长的描述" * 20)
        self.assertEqual(self.bot.ai_parser.calls, [])
        self.assertIn("无法识别报价", self.feishu.replies[-1][1])

        event_id = self.handle("user", "随便聊聊")
        self.assertEqual(self.bot.ai_parser.calls, ["随便聊聊"])
        self.assertIn("无法识别报价", self.feishu.replies[-1][1])
        reply_count = len(self.feishu.replies)
        self.bot.ai_parser.results.append(None)
        self.handle("user", "随便聊聊", event_id=event_id)
        self.assertEqual(len(self.feishu.replies), reply_count)

        self.handle("user", "帮我看看订单")
        self.assertIn("无法识别报价", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.repository.list_open_orders("chat"), [])

    def test_price_change_checks_ownership_and_deduplicates_event(self):
        self.handle("user", "元旦卡 1500 收")
        self.handle("other", "修改价格 B000001 1400")
        self.assertIn("只能修改自己", self.feishu.replies[-1][1])
        event_id = self.handle("user", "修改价格 b000001 1400")
        self.assertIn("改价成功", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.repository.get_order(1).price, Decimal("1400"))
        reply_count = len(self.feishu.replies)
        self.handle("user", "修改价格 B000001 1400", event_id=event_id)
        self.assertEqual(len(self.feishu.replies), reply_count)

    def test_search_filters_orders_and_replies_privately(self):
        self.handle("user", "元旦卡 1500 收")
        self.handle("other", "其他卡 1000 出")
        private_count = len(self.feishu.private)
        self.handle("user", "搜索 元旦卡 买 1400-1600")
        messages = self.feishu.private[private_count:]
        self.assertTrue(messages)
        text = "\n".join(message for _, message in messages)
        self.assertIn("物品：元旦卡", text)
        self.assertIn("方向：买", text)
        self.assertIn("B000001", text)
        self.assertNotIn("S000002", text)
        self.handle("user", "搜索 卖 1400-1600")
        self.assertIn("没有找到符合条件", self.feishu.private[-1][1])

    def test_ai_daily_limit_blocks_additional_calls(self):
        self.bot.config = replace(self.bot.config, ai_daily_limit=1)
        self.bot.ai_parser = FakeAI("过年卡 1110 卖", "我的订单")
        self.handle("user", "我要卖一个过年卡 1110")
        self.handle("user", "帮我查一下我的订单")
        self.assertIn("每天最多 1 次", self.feishu.replies[-1][1])
        self.assertEqual(self.bot.ai_parser.calls, ["我要卖一个过年卡 1110"])

    def test_ai_invalid_inputs_freeze_user_but_api_failure_does_not_count(self):
        self.bot.config = replace(
            self.bot.config,
            ai_daily_limit=10,
            ai_invalid_input_limit=1,
            ai_freeze_hours=2,
        )
        self.bot.ai_parser = FakeAI(RuntimeError("API unavailable"), None, None, None)
        self.handle("user", "第一次接口失败")
        self.handle("user", "第一次无效输入")
        self.assertNotIn("冻结", self.feishu.replies[-1][1])
        self.handle("user", "第二次无效输入")
        self.assertIn("冻结", self.feishu.replies[-1][1])
        self.handle("user", "冻结后的输入")
        self.assertIn("冻结", self.feishu.replies[-1][1])
        self.assertEqual(len(self.bot.ai_parser.calls), 3)

    def test_query_private_failure_never_posts_list_to_group(self):
        self.handle("user", "元旦卡 1500 收")
        self.feishu.fail_private.add("user")
        self.handle("user", "")
        self.assertIn("私信发送失败", self.feishu.replies[-1][1])
        self.assertNotIn("B000001", self.feishu.replies[-1][1])

    def test_private_retry_does_not_duplicate_trade_and_uses_fallback(self):
        self.handle("seller", "元旦卡 1470 出")
        self.handle("buyer", "元旦卡 1500 收")
        self.feishu.fail_private.add("seller")
        self.bot.notifier.process_pending()
        self.assertEqual(len(self.feishu.private), 1)
        for _ in range(4):
            self.clock.advance(seconds=300)
            self.bot.notifier.process_pending()
        self.assertEqual(len(self.feishu.fallbacks), 1)
        self.assertEqual(self.feishu.fallbacks[0]["trade_no"], "T000001")
        with self.bot.repository.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM notification_tasks WHERE status='SENT'"
                ).fetchone()[0],
                1,
            )


if __name__ == "__main__":
    unittest.main()
