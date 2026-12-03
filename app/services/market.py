"""合并刷新群内实时盘口卡片。"""

from __future__ import annotations

import logging
import threading
from decimal import Decimal

from ..integrations.feishu_service import FeishuService
from ..presentation.renderer import render_market
from ..storage.repository import Repository
from .order_sheet import OrderSheetService


logger = logging.getLogger(__name__)


class MarketService:
    def __init__(
        self,
        repository: Repository,
        feishu: FeishuService,
        threshold: Decimal,
        max_buy_orders: int,
        max_sell_orders: int = 0,
        order_ttl_hours: int = 72,
        refresh_debounce_seconds: float = 1,
        order_sheet: OrderSheetService | None = None,
    ):
        self.repository = repository
        self.feishu = feishu
        self.threshold = threshold
        self.max_buy_orders = max_buy_orders
        self.max_sell_orders = max_sell_orders
        self.order_ttl_hours = order_ttl_hours
        self.refresh_debounce_seconds = refresh_debounce_seconds
        self.order_sheet = order_sheet
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()

    def request_refresh(self, chat_id: str) -> None:
        with self._lock:
            if self._stop.is_set() or chat_id in self._timers:
                return
            timer = threading.Timer(self.refresh_debounce_seconds, self.refresh, args=(chat_id,))
            timer.daemon = True
            self._timers[chat_id] = timer
            timer.start()

    def refresh(self, chat_id: str) -> None:
        with self._lock:
            self._timers.pop(chat_id, None)
            if self._stop.is_set():
                return
        try:
            text = render_market(
                self.repository.list_open_orders(chat_id),
                self.repository.recent_trades(chat_id),
                self.threshold,
                self.max_buy_orders,
                self.max_sell_orders,
                self.order_ttl_hours,
            )
            message_id = self.repository.get_market_card(chat_id)
            if message_id:
                self.feishu.update_card(message_id, text)
            else:
                message_id = self.feishu.create_card(chat_id, text)
                self.repository.save_market_card(chat_id, message_id)
        except Exception:
            logger.exception("盘口卡片更新失败")
        if self.order_sheet:
            self.order_sheet.sync(chat_id)

    def start(self, chat_id: str) -> None:
        self.refresh(chat_id)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
