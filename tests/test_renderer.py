"""验证订单清单分组、排序、拆分与隐私展示。"""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from app.domain.models import Order, Side, Trade
from app.domain.parser import SearchQuery
from app.presentation.renderer import (
    render_market,
    render_my_orders,
    render_order_list,
    render_search_results,
)


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def order(order_id, item, side, price, name="用户"):
    return Order(
        id=order_id,
        order_no=f"{side.prefix}{order_id:06d}",
        chat_id="chat",
        user_open_id=f"private-{order_id}",
        user_display_name=name,
        item_name=item,
        side=side,
        price=Decimal(price),
        status="OPEN",
        created_at=NOW,
        expires_at=NOW + timedelta(hours=72),
        updated_at=NOW,
    )


def trade(trade_id, item, buyer="private-1", seller="private-2"):
    return Trade(
        id=trade_id,
        trade_no=f"T{trade_id:06d}",
        item_name=item,
        buy_order_id=10,
        sell_order_id=20,
        buyer_open_id=buyer,
        seller_open_id=seller,
        buy_price=Decimal("1500"),
        sell_price=Decimal("1470"),
        price_difference=Decimal("30"),
        threshold_snapshot=Decimal("10"),
        deal_price=Decimal("1485"),
        created_at=NOW,
    )


class RendererTests(unittest.TestCase):
    def test_empty_list(self):
        self.assertIn("没有进行中", render_order_list([], NOW)[0])

    def test_separates_sides_sorts_and_hides_open_ids(self):
        messages = render_order_list(
            [
                order(1, "元旦卡", Side.BUY, "1480", "低买"),
                order(2, "元旦卡", Side.BUY, "1500", "高买"),
                order(3, "元旦卡", Side.SELL, "1490", "高卖"),
                order(4, "元旦卡", Side.SELL, "1470", "低卖"),
            ],
            NOW,
        )
        text = "\n".join(messages)
        self.assertLess(text.index("【买单】"), text.index("【卖单】"))
        self.assertLess(text.index("高买"), text.index("低买"))
        self.assertLess(text.index("低卖"), text.index("高卖"))
        self.assertIn("B000002｜元旦卡｜1500.00", text)
        self.assertNotIn("private-", text)
        self.assertIn("剩余 72:00:00", text)

    def test_sheet_link_is_at_top_of_every_list_page(self):
        messages = render_order_list(
            [order(1, "元旦卡", Side.BUY, "1500")],
            NOW,
            sheet_url="https://example.test/orders",
        )
        self.assertTrue(messages[0].startswith("实时订单表格：https://example.test/orders\n"))

    def test_my_orders_shows_all_open_orders_and_trade_perspective(self):
        orders = [
            order(1, "买品1", Side.BUY, "1500"),
            order(2, "买品2", Side.BUY, "1490"),
            order(3, "卖品", Side.SELL, "1470"),
        ]
        text = "\n".join(
            render_my_orders(orders, [trade(1, "成交品")], "private-1", NOW, recent_trade_limit=1)
        )
        self.assertLess(text.index("【买单】"), text.index("【卖单】"))
        self.assertLess(text.index("【卖单】"), text.index("【最近成交】"))
        self.assertIn("B000001", text)
        self.assertIn("B000002", text)
        self.assertIn("S000003", text)
        self.assertIn("T000001｜原订单 B000010｜成交品｜买", text)
        self.assertIn("你的报价 1500.00", text)
        self.assertIn("参考成交价 1485.00", text)
        self.assertIn("最近成交单最多显示 1 笔", text)

    def test_search_results_show_filters_and_empty_state(self):
        query = SearchQuery("元旦卡", Side.BUY, Decimal("1000"), Decimal("1500"))
        text = render_search_results([], query, NOW)[0]
        self.assertIn("物品：元旦卡", text)
        self.assertIn("方向：买", text)
        self.assertIn("价格：1000.00-1500.00", text)
        self.assertIn("没有找到符合条件", text)

    def test_market_displays_percentage_threshold(self):
        text = render_market([], [], Decimal("10"), 3)
        self.assertIn("价差阈值：10.00%", text)
        self.assertIn("价差百分比小于 10.00%", text)
        self.assertNotIn("价差阈值：10.00 元", text)

    def test_order_lifetime_is_rendered_from_configuration(self):
        text = render_order_list([order(1, "元旦卡", Side.BUY, "1500")], NOW, ttl_hours=24)[0]
        self.assertIn("24 小时", text)
        self.assertNotIn("72 小时后自动删除", text)

    def test_limits_each_side_and_links_to_full_sheet(self):
        orders = [order(index, f"物品{index}", Side.BUY, "1500") for index in range(1, 5)]
        orders += [order(index + 10, f"卖品{index}", Side.SELL, "1400") for index in range(1, 5)]
        messages = render_order_list(
            orders,
            NOW,
            max_chars=300,
            max_orders_per_side=2,
            sheet_url="https://example.test/orders",
        )
        text = "\n".join(messages)
        self.assertGreater(len(messages), 1)
        for item_order in orders[:2] + orders[4:6]:
            self.assertEqual(text.count(item_order.order_no), 1)
        for item_order in orders[2:4] + orders[6:]:
            self.assertNotIn(item_order.order_no, text)
        self.assertTrue(text.endswith("完整实时订单请查看表格：https://example.test/orders"))


if __name__ == "__main__":
    unittest.main()
