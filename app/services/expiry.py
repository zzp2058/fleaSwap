"""调度订单到期处理并在重启后恢复扫描。"""

from __future__ import annotations

import logging
import threading
from typing import Callable

from ..domain.models import Order
from ..storage.repository import Repository


logger = logging.getLogger(__name__)


class ExpiryService:
    def __init__(
        self,
        repository: Repository,
        on_expired: Callable[[], None] | None = None,
        scan_interval_seconds: float = 60,
    ):
        self.repository = repository
        self.on_expired = on_expired or (lambda: None)
        self.scan_interval_seconds = scan_interval_seconds
        self._timers: dict[int, threading.Timer] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._scanner: threading.Thread | None = None

    def scan(self) -> int:
        count = self.repository.expire_orders()
        if count:
            logger.info("到期扫描删除 %s 笔订单", count)
            self.on_expired()
        return count

    def schedule(self, order: Order) -> None:
        if order.status != "OPEN":
            return
        delay = max(0, (order.expires_at - self.repository.now()).total_seconds())
        timer = threading.Timer(delay, self._on_timer, args=(order.id,))
        timer.daemon = True
        with self._lock:
            previous = self._timers.pop(order.id, None)
            if previous:
                previous.cancel()
            if self._stop.is_set():
                timer.cancel()
                return
            self._timers[order.id] = timer
        timer.start()

    def _on_timer(self, order_id: int) -> None:
        with self._lock:
            self._timers.pop(order_id, None)
        self.scan()

    def start(self) -> None:
        self.scan()
        for order in self.repository.list_all_open_orders():
            self.schedule(order)
        self._scanner = threading.Thread(target=self._scan_loop, name="order-expiry", daemon=True)
        self._scanner.start()

    def _scan_loop(self) -> None:
        while not self._stop.wait(self.scan_interval_seconds):
            try:
                self.scan()
            except Exception:
                logger.exception("订单到期补偿扫描失败")

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()
        if self._scanner and self._scanner is not threading.current_thread():
            self._scanner.join(timeout=2)
