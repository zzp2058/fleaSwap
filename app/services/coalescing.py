"""以单线程合并重复刷新请求，避免慢接口调用相互重叠。"""

from __future__ import annotations

import logging
import threading
from typing import Callable


logger = logging.getLogger(__name__)


class CoalescingWorker:
    def __init__(
        self,
        name: str,
        refresh: Callable[[str], None],
        interval_seconds: float | None = None,
        debounce_seconds: float = 0,
    ):
        self.name = name
        self.refresh = refresh
        self.interval_seconds = interval_seconds
        self.debounce_seconds = debounce_seconds
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._periodic_key: str | None = None

    def request(self, key: str) -> None:
        if self._stop.is_set():
            return
        with self._lock:
            self._pending.add(key)
        self._wake.set()

    def start(self, initial_key: str, periodic: bool = False) -> None:
        if self._worker:
            self.request(initial_key)
            return
        self._stop.clear()
        self._periodic_key = initial_key if periodic else None
        self._worker = threading.Thread(target=self._run, name=self.name, daemon=True)
        self._worker.start()
        self.request(initial_key)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.interval_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            if self.debounce_seconds and self._stop.wait(self.debounce_seconds):
                break
            self._wake.clear()
            with self._lock:
                pending = set(self._pending)
                self._pending.clear()
            if self._periodic_key is not None:
                pending.add(self._periodic_key)
            for key in pending:
                try:
                    self.refresh(key)
                except Exception:
                    logger.exception("%s刷新异常", self.name)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker and self._worker is not threading.current_thread():
            self._worker.join(timeout=2)
        self._worker = None
