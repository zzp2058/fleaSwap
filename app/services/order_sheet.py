"""创建只读共享的飞书买卖分表并同步订单、列宽和标题样式。"""

from __future__ import annotations

import logging
import threading
import unicodedata

from ..domain.models import OrderSheet, Side
from ..integrations.feishu_service import FeishuService
from ..presentation.renderer import render_order_sheet
from ..storage.repository import Repository


logger = logging.getLogger(__name__)


class OrderSheetService:
    def __init__(
        self,
        repository: Repository,
        feishu: FeishuService,
        refresh_interval_seconds: float = 60,
    ):
        self.repository = repository
        self.feishu = feishu
        self.refresh_interval_seconds = refresh_interval_seconds
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._styled_sheets: set[tuple[str, str]] = set()
        self._column_widths: dict[tuple[str, str], list[int]] = {}

    def sync(self, chat_id: str) -> str | None:
        with self._lock:
            try:
                sheet = self._ensure_sheet(chat_id)
            except Exception:
                logger.exception("订单表格初始化或只读分享配置失败")
                return None
            try:
                orders = self.repository.list_open_orders(chat_id)
                now = self.repository.now()
                buy_rows = render_order_sheet(
                    [order for order in orders if order.side is Side.BUY], now
                )
                sell_rows = render_order_sheet(
                    [order for order in orders if order.side is Side.SELL], now
                )
                self._write_worksheet(sheet, sheet.buy_sheet_id, buy_rows)
                self._write_worksheet(sheet, sheet.sell_sheet_id, sell_rows)
                self.repository.update_order_sheet_rows(
                    chat_id, max(len(buy_rows), len(sell_rows))
                )
            except Exception:
                logger.exception("订单表格同步失败")
            return sheet.url

    def _ensure_sheet(self, chat_id: str) -> OrderSheet:
        sheet = self.repository.get_order_sheet(chat_id)
        if sheet is None:
            token, sheet_id, url = self.feishu.create_order_sheet("跳蚤交易所 · 实时订单")
            self.repository.save_order_sheet(chat_id, token, sheet_id, url)
            sheet = self.repository.get_order_sheet(chat_id)
        if sheet is None:
            raise RuntimeError("订单表格元数据保存失败")
        if not sheet.share_configured:
            self.feishu.set_order_sheet_readonly(sheet.spreadsheet_token)
            self.repository.mark_order_sheet_shared(chat_id)
            sheet = self.repository.get_order_sheet(chat_id)
        if sheet and sheet.sell_sheet_id is None:
            buy_sheet_id, sell_sheet_id = self.feishu.configure_order_worksheets(
                sheet.spreadsheet_token, sheet.buy_sheet_id
            )
            self.repository.update_order_sheet_ids(chat_id, buy_sheet_id, sell_sheet_id)
            sheet = self.repository.get_order_sheet(chat_id)
        if sheet is None or sheet.sell_sheet_id is None:
            raise RuntimeError("买单和卖单工作表元数据保存失败")
        return sheet

    def _write_worksheet(
        self, sheet: OrderSheet, sheet_id: str, rows: list[list[str]]
    ) -> None:
        write_rows = list(rows)
        if sheet.last_row_count > len(rows):
            write_rows.extend(
                [[""] * len(rows[0])] * (sheet.last_row_count - len(rows))
            )
        self.feishu.write_sheet_values(
            sheet.spreadsheet_token,
            f"{sheet_id}!A1:G{len(write_rows)}",
            write_rows,
        )
        key = (sheet.spreadsheet_token, sheet_id)
        if key not in self._styled_sheets:
            self.feishu.set_sheet_header_style(sheet.spreadsheet_token, sheet_id)
            self._styled_sheets.add(key)
        widths = self._column_widths_for(rows)
        if self._column_widths.get(key) != widths:
            for column, width in enumerate(widths, 1):
                self.feishu.set_sheet_column_width(
                    sheet.spreadsheet_token, sheet_id, column, width
                )
            self._column_widths[key] = widths

    @staticmethod
    def _column_widths_for(rows: list[list[str]]) -> list[int]:
        widths = []
        for column in range(len(rows[0])):
            content_width = max(
                sum(
                    2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
                    for character in row[column]
                )
                for row in rows
            )
            widths.append(max(80, content_width * 8 + 24))
        return widths

    def start(self, chat_id: str) -> None:
        if self._worker:
            return
        self._worker = threading.Thread(
            target=self._run, args=(chat_id,), name="order-sheet", daemon=True
        )
        self._worker.start()

    def _run(self, chat_id: str) -> None:
        while not self._stop.wait(self.refresh_interval_seconds):
            self.sync(chat_id)

    def stop(self) -> None:
        self._stop.set()
        if self._worker and self._worker is not threading.current_thread():
            self._worker.join(timeout=2)
