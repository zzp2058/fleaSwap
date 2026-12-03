"""验证 OpenAI 兼容请求、标准命令校验和输入长度限制。"""

import json
import unittest
from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch
from urllib.error import HTTPError

from app.config import Config
from app.integrations.openai_service import OpenAICommandParser


class OpenAICommandParserTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            app_id="app",
            app_secret="secret",
            group_chat_id="chat",
            match_price_threshold=Decimal("10"),
            max_buy_orders_per_user=3,
            ai_enabled=True,
            ai_url="https://ai.example.test/v1/chat/completions",
            ai_api_key="test-key",
            ai_model="test-model",
        )
        self.parser = OpenAICommandParser(self.config)

    @patch("app.integrations.openai_service.urlopen")
    def test_request_and_standardized_quote(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(
            {"choices": [{"message": {"content": "@跳蚤交易所 过年卡 1110 卖"}}]}
        ).encode()
        self.assertEqual(self.parser.parse("我要卖一个过年卡 1110"), "过年卡 1110 卖")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, self.config.ai_url)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 10)
        body = json.loads(request.data)
        self.assertEqual(body["model"], "test-model")
        self.assertEqual(body["messages"][1]["content"], "我要卖一个过年卡 1110")

    @patch("app.integrations.openai_service.urlopen")
    def test_supported_commands_and_invalid_output(self, urlopen):
        cases = {
            "@跳蚤交易所": "",
            "@跳蚤交易所 我的订单": "我的订单",
            "@跳蚤交易所 撤销所有订单": "撤销所有订单",
            "@跳蚤交易所 撤销 s000001": "撤销 s000001",
            "@跳蚤交易所 成交 B000002": "成交 B000002",
            "@跳蚤交易所 修改价格 B000002 1200": "修改价格 B000002 1200",
            "@跳蚤交易所 搜索 元旦卡 买 1000-1500": "搜索 元旦卡 买 1000-1500",
            "INVALID": None,
            "@跳蚤交易所 过年卡": None,
            "过年卡 1110 卖": None,
            "@跳蚤交易所 删除所有订单": None,
        }
        for content, expected in cases.items():
            with self.subTest(content=content):
                urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(
                    {"choices": [{"message": {"content": content}}]}
                ).encode()
                self.assertEqual(self.parser.parse("自然语言"), expected)

    @patch("app.integrations.openai_service.urlopen")
    def test_input_over_configured_length_does_not_call_api(self, urlopen):
        self.parser = OpenAICommandParser(replace(self.config, ai_max_input_length=3))
        self.assertIsNone(self.parser.parse("四个字符"))
        urlopen.assert_not_called()

    @patch("app.integrations.openai_service.urlopen")
    def test_rate_limit_is_logged(self, urlopen):
        urlopen.side_effect = HTTPError("https://ai.example.test", 429, "limited", None, None)
        with self.assertLogs("app.integrations.openai_service", level="WARNING") as logs:
            with self.assertRaisesRegex(RuntimeError, "有效响应"):
                self.parser.parse("自然语言")
        self.assertIn("AI 接口限流", logs.output[0])

    @patch("app.integrations.openai_service.urlopen")
    def test_malformed_response_raises_controlled_error(self, urlopen):
        urlopen.return_value.__enter__.return_value.read.return_value = b"{}"
        with self.assertRaisesRegex(RuntimeError, "有效响应"):
            self.parser.parse("自然语言")


if __name__ == "__main__":
    unittest.main()
