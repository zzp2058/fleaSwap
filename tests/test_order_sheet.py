"""验证订单表格同步、只读权限、旧行清理和飞书接口请求。"""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.config import Config
from app.domain.models import Side
from app.integrations.feishu_service import FeishuAPIError, FeishuService
from app.services.order_sheet import OrderSheetService
from app.storage.repository import Repository, format_time


NOW = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)


class FakeSheetFeishu:
    def __init__(self):
        self.creations = []
        self.permissions = []
        self.writes = []
        self.configurations = []
        self.styles = []
        self.widths = []
        self.fail_write = False

    def create_order_sheet(self, title):
        self.creations.append(title)
        return "spreadsheet-token", "sheet-id", "https://example.test/orders"

    def set_order_sheet_readonly(self, spreadsheet_token):
        self.permissions.append(spreadsheet_token)

    def configure_order_worksheets(self, spreadsheet_token, buy_sheet_id):
        self.configurations.append((spreadsheet_token, buy_sheet_id))
        return buy_sheet_id, "sell-sheet-id"

    def write_sheet_values(self, spreadsheet_token, cell_range, values):
        if self.fail_write:
            raise RuntimeError("write blocked")
        self.writes.append((spreadsheet_token, cell_range, values))

    def set_sheet_header_style(self, spreadsheet_token, sheet_id):
        self.styles.append((spreadsheet_token, sheet_id))

    def set_sheet_column_width(self, spreadsheet_token, sheet_id, column, width):
        self.widths.append((spreadsheet_token, sheet_id, column, width))


class OrderSheetTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.repository = Repository(Path(self.tempdir.name) / "sheet.db", lambda: NOW)
        self.feishu = FakeSheetFeishu()
        self.service = OrderSheetService(self.repository, self.feishu)
        self.sequence = 0

    def tearDown(self):
        self.service.stop()
        self.tempdir.cleanup()

    def create(self, user, side, price, item="元旦卡"):
        self.sequence += 1
        return self.repository.create_order(
            f"event-{self.sequence}",
            "chat",
            user,
            f"昵称-{user}",
            item,
            side,
            Decimal(price),
            3,
            Decimal("50"),
        )

    def test_creates_once_reuses_metadata_and_writes_current_orders(self):
        self.create("seller", Side.SELL, "1000")
        self.create("buyer", Side.BUY, "2000")
        url = self.service.sync("chat")
        self.assertEqual(url, "https://example.test/orders")
        self.assertEqual(self.feishu.creations, ["跳蚤交易所 · 实时订单"])
        self.assertEqual(self.feishu.permissions, ["spreadsheet-token"])
        self.assertEqual(
            self.feishu.configurations, [("spreadsheet-token", "sheet-id")]
        )
        self.assertEqual(len(self.feishu.writes), 2)
        token, buy_range, buy_rows = self.feishu.writes[0]
        _, sell_range, sell_rows = self.feishu.writes[1]
        self.assertEqual(token, "spreadsheet-token")
        self.assertEqual(buy_range, "sheet-id!A1:G2")
        self.assertEqual(sell_range, "sell-sheet-id!A1:G2")
        header = ["订单ID", "物品名称", "买/卖", "价格", "下单人", "剩余时间", "到期时间"]
        self.assertEqual(buy_rows[0], header)
        self.assertEqual(sell_rows[0], header)
        self.assertEqual([row[0] for row in buy_rows[1:]], ["B000002"])
        self.assertEqual([row[0] for row in sell_rows[1:]], ["S000001"])
        flat_values = [cell for _, _, rows in self.feishu.writes for row in rows for cell in row]
        self.assertNotIn("seller", flat_values)
        self.assertNotIn("buyer", flat_values)
        self.assertIn("昵称-seller", flat_values)
        self.assertEqual(
            set(self.feishu.styles),
            {("spreadsheet-token", "sheet-id"), ("spreadsheet-token", "sell-sheet-id")},
        )
        self.assertEqual(len(self.feishu.widths), 14)

        restarted = OrderSheetService(self.repository, self.feishu)
        self.assertEqual(restarted.sync("chat"), url)
        self.assertEqual(len(self.feishu.creations), 1)
        self.assertEqual(len(self.feishu.permissions), 1)
        self.assertEqual(len(self.feishu.configurations), 1)

    def test_clears_removed_rows_and_keeps_link_when_write_fails(self):
        first = self.create("seller", Side.SELL, "1000")
        self.create("buyer", Side.BUY, "2000")
        self.service.sync("chat")
        self.repository.cancel_order("cancel", "chat", "seller", first.order.order_no)
        self.service.sync("chat")
        _, cell_range, rows = self.feishu.writes[-1]
        self.assertEqual(cell_range, "sell-sheet-id!A1:G2")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[-1], [""] * 7)
        self.assertEqual(self.repository.get_order_sheet("chat").last_row_count, 2)

        self.feishu.fail_write = True
        self.assertEqual(self.service.sync("chat"), "https://example.test/orders")
        self.assertEqual(self.repository.get_order_sheet("chat").last_row_count, 2)

    def test_sorts_each_side_by_expiry_and_expands_chinese_column(self):
        later = self.create("buyer-1", Side.BUY, "2000", "较长物品")
        earlier = self.create("buyer-2", Side.BUY, "2100", "这是一个非常长的物品名称")
        with self.repository.write() as connection:
            connection.execute(
                "UPDATE orders SET expires_at=? WHERE id=?",
                (format_time(NOW + timedelta(hours=100)), later.order.id),
            )
            connection.execute(
                "UPDATE orders SET expires_at=? WHERE id=?",
                (format_time(NOW + timedelta(hours=1)), earlier.order.id),
            )
        self.service.sync("chat")
        _, _, buy_rows = self.feishu.writes[0]
        self.assertEqual(
            [row[0] for row in buy_rows[1:]],
            [earlier.order.order_no, later.order.order_no],
        )
        buy_widths = [width for _, sheet_id, _, width in self.feishu.widths if sheet_id == "sheet-id"]
        sell_widths = [width for _, sheet_id, _, width in self.feishu.widths if sheet_id == "sell-sheet-id"]
        self.assertEqual(len(buy_widths), 7)
        self.assertGreater(buy_widths[1], 200)
        self.assertLess(sell_widths[1], buy_widths[1])

    def test_migrates_existing_single_sheet_metadata(self):
        path = Path(self.tempdir.name) / "old.db"
        connection = sqlite3.connect(path)
        connection.execute(
            """
            CREATE TABLE order_sheets (
                chat_id TEXT PRIMARY KEY,
                spreadsheet_token TEXT UNIQUE NOT NULL,
                sheet_id TEXT NOT NULL,
                url TEXT NOT NULL,
                last_row_count INTEGER NOT NULL DEFAULT 0,
                share_configured INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """
        )
        connection.execute(
            "INSERT INTO order_sheets VALUES ('chat', 'spreadsheet-token', 'old-sheet', ?, 4, 1, ?)",
            ("https://example.test/orders", format_time(NOW)),
        )
        connection.commit()
        connection.close()

        repository = Repository(path, lambda: NOW)
        migrated = repository.get_order_sheet("chat")
        self.assertEqual(migrated.buy_sheet_id, "old-sheet")
        self.assertIsNone(migrated.sell_sheet_id)
        service = OrderSheetService(repository, self.feishu)
        try:
            service.sync("chat")
        finally:
            service.stop()
        self.assertEqual(
            self.feishu.configurations, [("spreadsheet-token", "old-sheet")]
        )
        self.assertEqual(self.feishu.creations, [])
        self.assertEqual(repository.get_order_sheet("chat").sell_sheet_id, "sell-sheet-id")

    def test_query_renderer_places_sheet_link_first(self):
        from app.presentation.renderer import render_order_list

        message = render_order_list([], NOW, sheet_url="https://example.test/orders")[0]
        self.assertTrue(message.startswith("实时订单表格：https://example.test/orders\n\n"))


class FeishuSheetRequestTests(unittest.TestCase):
    def setUp(self):
        self.service = FeishuService(
            Config(
                app_id="app",
                app_secret="secret",
                group_chat_id="chat",
                match_price_threshold=Decimal("50"),
                max_buy_orders_per_user=3,
            )
        )
        self.client = Mock()
        self.service.client = self.client

    @staticmethod
    def response(data):
        response = Mock()
        response.success.return_value = True
        response.data = data
        return response

    def test_create_query_and_readonly_requests(self):
        create_response = self.response(
            SimpleNamespace(
                spreadsheet=SimpleNamespace(
                    spreadsheet_token="token", url="https://example.test/orders"
                )
            )
        )
        query_response = self.response(
            SimpleNamespace(sheets=[SimpleNamespace(sheet_id="sheet-id")])
        )
        self.client.sheets.v3.spreadsheet.create.return_value = create_response
        self.client.sheets.v3.spreadsheet_sheet.query.return_value = query_response
        result = self.service.create_order_sheet("实时订单")
        self.assertEqual(result, ("token", "sheet-id", "https://example.test/orders"))
        create_request = self.client.sheets.v3.spreadsheet.create.call_args.args[0]
        self.assertEqual(create_request.body.title, "实时订单")
        query_request = self.client.sheets.v3.spreadsheet_sheet.query.call_args.args[0]
        self.assertEqual(query_request.spreadsheet_token, "token")

        self.client.drive.v1.permission_public.patch.return_value = self.response(None)
        self.service.set_order_sheet_readonly("token")
        permission_request = self.client.drive.v1.permission_public.patch.call_args.args[0]
        self.assertEqual(permission_request.type, "sheet")
        self.assertEqual(permission_request.body.link_share_entity, "tenant_readable")
        self.assertFalse(permission_request.body.external_access)

    def test_rate_limit_and_failure_metrics(self):
        response = self.response(None)
        response.success.return_value = False
        response.code = 99991400
        response.msg = "request frequency limited"
        self.client.im.v1.message.reply.return_value = response
        with self.assertRaises(FeishuAPIError):
            self.service.reply_text("message", "text")
        stats = self.service.drain_api_stats()["message.reply"]
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["limited"], 1)

    def test_configures_buy_and_sell_worksheets(self):
        initial = self.response(
            SimpleNamespace(
                sheets=[SimpleNamespace(sheet_id="buy-id", title="Sheet1")]
            )
        )
        configured = self.response(
            SimpleNamespace(
                sheets=[
                    SimpleNamespace(sheet_id="buy-id", title="买单"),
                    SimpleNamespace(sheet_id="sell-id", title="卖单"),
                ]
            )
        )
        self.client.sheets.v3.spreadsheet_sheet.query.side_effect = [initial, configured]
        self.client.request.return_value = self.response(None)
        result = self.service.configure_order_worksheets("token", "buy-id")
        self.assertEqual(result, ("buy-id", "sell-id"))
        request = self.client.request.call_args.args[0]
        self.assertTrue(request.uri.endswith("/sheets_batch_update"))
        self.assertEqual(
            request.body,
            {
                "requests": [
                    {
                        "updateSheet": {
                            "properties": {"sheetId": "buy-id", "title": "买单"},
                            "fields": "title",
                        }
                    },
                    {"addSheet": {"properties": {"title": "卖单", "index": 1}}},
                ]
            },
        )

    def test_header_style_and_column_width_requests(self):
        self.client.request.return_value = self.response(None)
        self.service.set_sheet_header_style("token", "buy-id")
        style_request = self.client.request.call_args.args[0]
        self.assertTrue(style_request.uri.endswith("/styles_batch_update"))
        self.assertEqual(
            style_request.body["data"][0],
            {
                "ranges": ["buy-id!A1:G1"],
                "style": {"backColor": "#D9D9D9"},
            },
        )

        self.service.set_sheet_column_width("token", "buy-id", 2, 240)
        width_request = self.client.request.call_args.args[0]
        self.assertTrue(width_request.uri.endswith("/dimension_range"))
        self.assertEqual(
            width_request.body,
            {
                "dimension": {
                    "sheetId": "buy-id",
                    "majorDimension": "COLUMNS",
                    "startIndex": 2,
                    "endIndex": 2,
                },
                "dimensionProperties": {"visible": True, "fixedSize": 240},
            },
        )

    def test_write_values_request_uses_v2_range_and_matrix(self):
        self.client.request.return_value = self.response(None)
        values = [["订单ID", "物品名称"], ["B000001", "元旦卡"]]
        self.service.write_sheet_values("token", "sheet-id!A1:B2", values)
        request = self.client.request.call_args.args[0]
        self.assertEqual(request.http_method.name, "PUT")
        self.assertEqual(
            request.uri, "/open-apis/sheets/v2/spreadsheets/:spreadsheetToken/values"
        )
        self.assertEqual(request.paths, {"spreadsheetToken": "token"})
        self.assertEqual(request.body["valueRange"], {"range": "sheet-id!A1:B2", "values": values})


if __name__ == "__main__":
    unittest.main()
