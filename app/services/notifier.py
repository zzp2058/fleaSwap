"""发送持久化通知并处理失败重试与兜底。"""

from __future__ import annotations

import logging
import threading

from ..integrations.feishu_service import FeishuService
from ..presentation.renderer import render_notification
from ..storage.repository import Repository


logger = logging.getLogger(__name__)


class Notifier:
    def __init__(
        self,
        repository: Repository,
        feishu: FeishuService,
        max_attempts: int = 5,
        retry_base_seconds: float = 2,
        retry_max_seconds: float = 300,
        poll_interval_seconds: float = 1,
    ):
        self.repository = repository
        self.feishu = feishu
        self.max_attempts = max_attempts
        self.retry_base_seconds = retry_base_seconds
        self.retry_max_seconds = retry_max_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None

    def wake(self) -> None:
        self._wake.set()

    def process_pending(self) -> int:
        processed = 0
        while True:
            task = self.repository.claim_notification()
            if not task:
                return processed
            try:
                self.feishu.send_text(task.recipient_open_id, render_notification(task))
            except Exception as exc:
                final_failure = self.repository.fail_notification(
                    task,
                    str(exc),
                    self.max_attempts,
                    self.retry_base_seconds,
                    self.retry_max_seconds,
                )
                logger.warning("通知任务 %s 发送失败：%s", task.id, exc)
                if final_failure:
                    self._handle_final_failure(task)
            else:
                self.repository.complete_notification(task)
            processed += 1

    def _handle_final_failure(self, task) -> None:
        if task.notification_type == "TRADE_MATCHED":
            try:
                self.feishu.send_trade_fallback(task.payload)
            except Exception:
                logger.exception("成交群内兜底提醒失败，任务 %s", task.id)
        logger.error("通知任务 %s 已达最大重试次数", task.id)

    def start(self) -> None:
        self.repository.recover_notifications()
        self._worker = threading.Thread(target=self._run, name="notifier", daemon=True)
        self._worker.start()
        self.wake()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=self.poll_interval_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                self.process_pending()
            except Exception:
                logger.exception("通知后台任务异常")

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._worker and self._worker is not threading.current_thread():
            self._worker.join(timeout=2)
