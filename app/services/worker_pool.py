"""用有界队列和固定线程池执行耗时任务并汇总运行指标。"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Callable, Generic, TypeVar


logger = logging.getLogger(__name__)
T = TypeVar("T")


class WorkerPool(Generic[T]):
    def __init__(
        self,
        name: str,
        queue_size: int,
        worker_count: int,
        handler: Callable[[T], bool | None],
    ):
        self.name = name
        self.handler = handler
        self.worker_count = worker_count
        self.queue: queue.Queue[T] = queue.Queue(maxsize=queue_size)
        self._workers: list[threading.Thread] = []
        self._stop = threading.Event()
        self._stats_lock = threading.Lock()
        self._total = 0
        self._failed = 0
        self._duration_seconds = 0.0
        self._max_duration_seconds = 0.0

    @property
    def backlog(self) -> tuple[int, int]:
        return self.queue.qsize(), self.queue.maxsize

    def submit(self, item: T) -> bool:
        if self._stop.is_set():
            return False
        try:
            self.queue.put_nowait(item)
            return True
        except queue.Full:
            backlog, capacity = self.backlog
            logger.warning("%s队列已满，任务未受理 队列=%d/%d", self.name, backlog, capacity)
            return False

    def start(self) -> None:
        if self._workers:
            return
        self._stop.clear()
        for index in range(self.worker_count):
            worker = threading.Thread(
                target=self._run,
                name=f"{self.name}-{index + 1}",
                daemon=True,
            )
            self._workers.append(worker)
            worker.start()

    def join(self) -> None:
        self.queue.join()

    def drain_stats(self) -> dict[str, float | int]:
        with self._stats_lock:
            stats = {
                "total": self._total,
                "failed": self._failed,
                "duration_seconds": self._duration_seconds,
                "max_duration_seconds": self._max_duration_seconds,
            }
            self._total = 0
            self._failed = 0
            self._duration_seconds = 0.0
            self._max_duration_seconds = 0.0
            return stats

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            started = time.perf_counter()
            succeeded = True
            try:
                succeeded = self.handler(item) is not False
            except Exception:
                succeeded = False
                logger.exception("%s任务处理异常", self.name)
            finally:
                elapsed = time.perf_counter() - started
                self._record(succeeded, elapsed)
                self.queue.task_done()
            backlog, capacity = self.backlog
            log = logger.info if succeeded else logger.warning
            log(
                "%s任务%s 耗时=%.1fms 队列=%d/%d",
                self.name,
                "完成" if succeeded else "失败",
                elapsed * 1000,
                backlog,
                capacity,
            )

    def _record(self, succeeded: bool, elapsed: float) -> None:
        with self._stats_lock:
            self._total += 1
            self._failed += 0 if succeeded else 1
            self._duration_seconds += elapsed
            self._max_duration_seconds = max(self._max_duration_seconds, elapsed)

    def stop(self) -> None:
        self._stop.set()
        for worker in self._workers:
            if worker is not threading.current_thread():
                worker.join(timeout=2)
        self._workers.clear()
