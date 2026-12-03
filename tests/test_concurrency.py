"""验证有界工作池、刷新合并和群昵称异步缓存。"""

import threading
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace

from app.config import Config
from app.integrations.feishu_service import FeishuService
from app.services.coalescing import CoalescingWorker
from app.services.worker_pool import WorkerPool


def wait_until(predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class WorkerPoolTests(unittest.TestCase):
    def test_queue_is_bounded_and_stats_are_collected(self):
        pool = WorkerPool("测试", 1, 1, lambda item: None)
        self.assertTrue(pool.submit("first"))
        self.assertFalse(pool.submit("second"))
        pool.start()
        pool.join()
        pool.stop()
        self.assertEqual(pool.drain_stats()["total"], 1)

    def test_fixed_workers_run_tasks_in_parallel(self):
        lock = threading.Lock()
        both_started = threading.Event()
        release = threading.Event()
        active = 0
        maximum = 0

        def handle(item):
            nonlocal active, maximum
            with lock:
                active += 1
                maximum = max(maximum, active)
                if active == 2:
                    both_started.set()
            release.wait(timeout=2)
            with lock:
                active -= 1

        pool = WorkerPool("测试", 2, 2, handle)
        self.assertTrue(pool.submit(1))
        self.assertTrue(pool.submit(2))
        pool.start()
        self.assertTrue(both_started.wait(timeout=2))
        release.set()
        pool.join()
        pool.stop()
        self.assertEqual(maximum, 2)


class CoalescingWorkerTests(unittest.TestCase):
    def test_refresh_is_single_flight_and_pending_requests_are_merged(self):
        lock = threading.Lock()
        first_started = threading.Event()
        release = threading.Event()
        calls = 0
        active = 0
        maximum = 0

        def refresh(key):
            nonlocal calls, active, maximum
            with lock:
                calls += 1
                current = calls
                active += 1
                maximum = max(maximum, active)
            if current == 1:
                first_started.set()
                release.wait(timeout=2)
            with lock:
                active -= 1

        worker = CoalescingWorker("测试", refresh)
        worker.start("chat")
        self.assertTrue(first_started.wait(timeout=2))
        for _ in range(10):
            worker.request("chat")
        release.set()
        self.assertTrue(wait_until(lambda: calls == 2))
        worker.stop()
        self.assertEqual(calls, 2)
        self.assertEqual(maximum, 1)


class FakeChatMembers:
    def __init__(self):
        self.members = [("u1", "张三")]
        self.calls = 0
        self.fail_on_second_page = False

    def get(self, request):
        self.calls += 1
        if self.fail_on_second_page and self.calls == 2:
            raise RuntimeError("second page failed")
        return SimpleNamespace(
            success=lambda: True,
            code=0,
            msg="ok",
            data=SimpleNamespace(
                items=[
                    SimpleNamespace(member_id=open_id, name=name)
                    for open_id, name in self.members
                ],
                has_more=self.fail_on_second_page,
                page_token="next" if self.fail_on_second_page else None,
            ),
        )


class DisplayNameCacheTests(unittest.TestCase):
    @staticmethod
    def create_service():
        service = FeishuService(
            Config(
                app_id="app",
                app_secret="secret",
                group_chat_id="chat",
                match_price_threshold=Decimal("50"),
                max_buy_orders_per_user=3,
                display_name_refresh_seconds=3600,
            )
        )
        chat_members = FakeChatMembers()
        service.client = SimpleNamespace(
            im=SimpleNamespace(v1=SimpleNamespace(chat_members=chat_members))
        )
        return service, chat_members

    def test_misses_wait_for_one_full_refresh_and_then_use_cache(self):
        service, chat_members = self.create_service()
        service.start_display_names("chat")
        try:
            self.assertTrue(
                wait_until(lambda: service._display_names.get(("chat", "u1")) == "张三")
            )
            cached = []
            service.resolve_display_name("chat", "u1", cached.append)
            self.assertEqual(cached, ["张三"])
            self.assertEqual(chat_members.calls, 1)

            chat_members.members.extend([("u2", "李四"), ("u3", "王五")])
            resolved = []
            service.resolve_display_name("chat", "u2", resolved.append)
            service.resolve_display_name("chat", "u3", resolved.append)
            self.assertEqual(resolved, [])
            self.assertTrue(wait_until(lambda: len(resolved) == 2))
            self.assertCountEqual(resolved, ["李四", "王五"])
            self.assertEqual(chat_members.calls, 2)
        finally:
            service.stop_display_names()

    def test_failed_page_does_not_replace_complete_cache(self):
        service, chat_members = self.create_service()
        service._refresh_display_names("chat")
        self.assertEqual(service._display_names[("chat", "u1")], "张三")

        chat_members.members = [("u2", "李四")]
        chat_members.fail_on_second_page = True
        resolved = []
        service.resolve_display_name("chat", "u2", resolved.append)
        service._refresh_display_names("chat")
        self.assertEqual(service._display_names[("chat", "u1")], "张三")
        self.assertTrue(resolved[0].startswith("用户"))


if __name__ == "__main__":
    unittest.main()
