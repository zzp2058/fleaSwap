"""验证报价与订单命令解析及非法输入拒绝。"""

import unittest
from decimal import Decimal

from app.domain.parser import (
    parse_order_command,
    parse_price_change_command,
    parse_quote,
    parse_search_command,
)
from app.domain.models import Side


class ParserTests(unittest.TestCase):
    def test_valid_quotes(self):
        cases = {
            "元旦卡 1500 收": ("元旦卡", Decimal("1500"), Side.BUY),
            "元旦卡 1500 买": ("元旦卡", Decimal("1500"), Side.BUY),
            "元旦卡 1499.50 出": ("元旦卡", Decimal("1499.50"), Side.SELL),
            " 元旦卡 1500 卖 ": ("元旦卡", Decimal("1500"), Side.SELL),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                quote = parse_quote(text)
                self.assertEqual((quote.item_name, quote.price, quote.side), expected)

    def test_order_commands(self):
        self.assertEqual(parse_order_command("撤销 B000123"), ("撤销", "B000123"))
        self.assertEqual(parse_order_command("成交  s000456"), ("成交", "S000456"))
        for text in ("撤销", "成交", "撤销所有订单", "撤销 X000123", "成交 B12x"):
            with self.subTest(text=text):
                self.assertIsNone(parse_order_command(text))

    def test_price_change_command(self):
        result = parse_price_change_command("修改价格 s000123 1499.50")
        self.assertEqual(result.order_no, "S000123")
        self.assertEqual(result.price, Decimal("1499.50"))
        self.assertIsNone(parse_price_change_command("元旦卡 1500 买"))
        for text in ("修改价格", "修改价格 X000123 100", "修改价格 B000001 0"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_price_change_command(text)

    def test_search_command_supports_optional_combined_filters(self):
        self.assertEqual(parse_search_command("搜索").item_name, None)
        self.assertEqual(parse_search_command("搜索 元旦卡").item_name, "元旦卡")
        self.assertEqual(parse_search_command("搜索 买").side, Side.BUY)
        query = parse_search_command("搜索 卖 1000.50-1500 元旦卡")
        self.assertEqual(query.item_name, "元旦卡")
        self.assertEqual(query.side, Side.SELL)
        self.assertEqual(query.min_price, Decimal("1000.50"))
        self.assertEqual(query.max_price, Decimal("1500"))
        self.assertIsNone(parse_search_command("元旦卡 1500 买"))
        for text in ("搜索 1500-1000", "搜索 0-0", "搜索 物品1 物品2", "搜索 买 卖"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_search_command(text)

    def test_invalid_quotes(self):
        cases = [
            "元旦卡 收 1500",
            "元旦 卡 1500 收",
            "元旦卡 -1500 收",
            "元旦卡 0 收",
            "元旦卡 1500",
            "元旦卡 一千五 收",
            "元旦卡 1.234 收",
            "普通聊天",
            "元旦卡 1500 收 多余",
            "x" * 201,
        ]
        for text in cases:
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_quote(text)


if __name__ == "__main__":
    unittest.main()
