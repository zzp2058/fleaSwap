"""验证订单事务、限额、撮合、到期和通知持久化。"""

import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from app.domain.models import Side
from app.storage.repository import Repository


class MutableClock:
    def __init__(self):
        self.value = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, **kwargs):
        self.value += timedelta(**kwargs)


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.clock = MutableClock()
        self.repository = Repository(Path(self.tempdir.name) / "test.db", self.clock)
        self.sequence = 0

    def tearDown(self):
        self.tempdir.cleanup()

    def create(
        self, user="user", side=Side.BUY, price="1500", item="元旦卡", chat="chat",
        maximum=3, maxsell=0, ttl=72, threshold="50", maxopen=100
    ):
        self.sequence += 1
        return self.repository.create_order(
            f"event-{self.sequence}", chat, user, f"昵称-{user}", item, side,
            Decimal(price), maximum, Decimal(threshold), max_sell_orders=maxsell,
            order_ttl_hours=ttl, max_open_orders=maxopen
        )

    def order_count(self):
        with self.repository.read() as connection:
            return connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0]

    def test_create_sets_72_hour_expiry_and_deduplicates_event(self):
        result = self.create()
        self.assertEqual(result.kind, "open")
        self.assertEqual(result.order.order_no, "B000001")
        self.assertEqual(result.order.expires_at - result.order.created_at, timedelta(hours=72))
        duplicate = self.repository.create_order(
            "event-1", "chat", "user", "昵称-user", "元旦卡", Side.BUY,
            Decimal("1500"), 3, Decimal("50")
        )
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(self.order_count(), 1)

    def test_strict_percentage_threshold_and_cross_price_matching(self):
        matched = self.create(user="seller", side=Side.SELL, price="1450.01", threshold="5")
        result = self.create(user="buyer", price="1500", threshold="5")
        self.assertEqual(matched.kind, "open")
        self.assertEqual(result.kind, "matched")
        self.assertEqual(result.trade.price_difference, Decimal("49.99"))

        self.create(user="seller-2", side=Side.SELL, price="1425", item="等于阈值", threshold="5")
        equal = self.create(user="buyer-2", price="1500", item="等于阈值", threshold="5")
        self.assertEqual(equal.kind, "open")

        self.create(user="seller-above", side=Side.SELL, price="1400", item="高于阈值", threshold="5")
        above = self.create(user="buyer-above", price="1500", item="高于阈值", threshold="5")
        self.assertEqual(above.kind, "open")

        self.create(user="seller-3", side=Side.SELL, price="1425.01", item="低于阈值", threshold="5")
        below = self.create(user="buyer-3", price="1500", item="低于阈值", threshold="5")
        self.assertEqual(below.kind, "matched")

        self.create(user="seller-4", side=Side.SELL, price="1500", item="反向卡", threshold="2")
        lower_buy = self.create(user="buyer-4", price="1480", item="反向卡", threshold="2")
        self.assertEqual(lower_buy.kind, "matched")

    def test_requires_same_item_opposite_side_and_different_user(self):
        self.create(user="seller", side=Side.SELL, item="物品A")
        different_item = self.create(user="buyer", item="物品B")
        self.assertEqual(different_item.kind, "open")
        same_side = self.create(user="buyer-2", side=Side.SELL, item="物品A")
        self.assertEqual(same_side.kind, "open")
        self.create(user="same", side=Side.SELL, item="自用卡")
        same_user = self.create(user="same", item="自用卡")
        self.assertEqual(same_user.kind, "open")

    def test_selects_smallest_difference_then_earliest_order(self):
        first = self.create(user="s1", side=Side.SELL, price="1490", item="候选卡")
        self.clock.advance(seconds=1)
        self.create(user="s2", side=Side.SELL, price="1480", item="候选卡")
        result = self.create(user="buyer", item="候选卡")
        self.assertEqual(result.trade.sell_order_id, first.order.id)

        earlier = self.create(user="s3", side=Side.SELL, price="1490", item="同价卡")
        self.clock.advance(seconds=1)
        self.create(user="s4", side=Side.SELL, price="1490", item="同价卡")
        tied = self.create(user="buyer-2", item="同价卡")
        self.assertEqual(tied.trade.sell_order_id, earlier.order.id)

    def test_midpoint_uses_decimal_rounding(self):
        self.create(user="seller", side=Side.SELL, price="1470.00")
        result = self.create(user="buyer", price="1500.01")
        self.assertEqual(result.trade.deal_price, Decimal("1485.01"))

    def test_buy_limit_counts_items_and_matched_orders(self):
        self.create(user="seller", side=Side.SELL, price="1500")
        matched = self.create(maximum=2)
        self.assertEqual(matched.kind, "matched")
        self.create(item="另一张卡", maximum=2)
        limited = self.create(item="第三张卡", maximum=2)
        self.assertEqual(limited.kind, "limit")
        self.assertEqual(self.order_count(), 3)
        sell = self.create(side=Side.SELL, maximum=2)
        self.assertEqual(sell.kind, "open")
        other_chat = self.create(chat="other", maximum=2)
        self.assertEqual(other_chat.kind, "open")

    def test_cancel_and_rolling_window_release_limit(self):
        first = self.create(maximum=1)
        self.assertEqual(self.create(maximum=1).kind, "limit")
        cancelled = self.repository.cancel_order(
            "cancel-1", "chat", "user", first.order.order_no
        )
        self.assertEqual(cancelled.kind, "cancelled")
        self.assertEqual(self.create(maximum=1).kind, "open")
        self.clock.advance(hours=72)
        self.assertEqual(self.create(maximum=1).kind, "open")
        forbidden = self.repository.cancel_order(
            "cancel-2", "chat", "other-user", first.order.order_no
        )
        self.assertEqual(forbidden.kind, "forbidden")

    def test_configurable_ttl_controls_expiry_and_limit_window(self):
        result = self.create(maximum=1, ttl=1)
        self.assertEqual(result.order.expires_at - result.order.created_at, timedelta(hours=1))
        self.assertEqual(self.create(maximum=1, ttl=1).kind, "limit")
        self.clock.advance(hours=1)
        self.assertEqual(self.create(maximum=1, ttl=1).kind, "open")
        self.assertEqual(self.repository.expire_orders(), 1)

    def test_optional_sell_limit(self):
        first = self.create(side=Side.SELL, maxsell=1)
        self.assertEqual(first.kind, "open")
        self.assertEqual(self.create(side=Side.SELL, maxsell=1).kind, "limit")
        cancelled = self.repository.cancel_order(
            "cancel-sell", "chat", "user", first.order.order_no
        )
        self.assertEqual(cancelled.kind, "cancelled")
        self.assertEqual(self.create(side=Side.SELL, maxsell=1).kind, "open")
        self.assertEqual(self.create(side=Side.SELL, maxsell=0).kind, "open")

    def test_open_order_limit_rejects_unmatched_but_allows_immediate_match(self):
        self.create(user="seller", side=Side.SELL, maxopen=1)
        rejected = self.create(user="buyer", item="其他卡", maxopen=1)
        self.assertEqual(rejected.kind, "open_limit")
        self.assertEqual(self.order_count(), 1)
        other_chat = self.create(user="buyer", item="其他卡", chat="other", maxopen=1)
        self.assertEqual(other_chat.kind, "open")

        matched = self.create(user="buyer", maxopen=1)
        self.assertEqual(matched.kind, "matched")
        self.assertEqual(self.repository.list_open_orders("chat"), [])

    def test_concurrent_orders_cannot_exceed_open_order_limit(self):
        barrier = threading.Barrier(5)
        results = []
        errors = []

        def worker(index):
            try:
                barrier.wait()
                results.append(self.create(user=f"user-{index}", item=f"卡{index}", maxopen=3).kind)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(results.count("open"), 3)
        self.assertEqual(results.count("open_limit"), 2)
        self.assertEqual(self.order_count(), 3)

    def test_concurrent_buyers_cannot_exceed_limit(self):
        barrier = threading.Barrier(5)
        results = []
        errors = []

        def worker(index):
            try:
                barrier.wait()
                results.append(self.create(user="same", item=f"卡{index}", maximum=3).kind)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(results.count("open"), 3)
        self.assertEqual(results.count("limit"), 2)

    def test_competing_buyers_only_match_once(self):
        self.create(user="seller", side=Side.SELL, price="1470")
        barrier = threading.Barrier(2)
        results = []

        def worker(user):
            barrier.wait()
            results.append(self.create(user=user))

        threads = [threading.Thread(target=worker, args=(f"buyer-{index}",)) for index in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([result.kind for result in results].count("matched"), 1)
        with self.repository.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)

    def test_cancel_order_checks_ownership_and_deduplicates_event(self):
        target = self.create()
        forbidden = self.repository.cancel_order(
            "cancel-other", "chat", "other", target.order.order_no
        )
        self.assertEqual(forbidden.kind, "forbidden")
        self.assertEqual(self.repository.get_order(target.order.id).status, "OPEN")
        missing = self.repository.cancel_order("cancel-missing", "chat", "user", "B999999")
        self.assertEqual(missing.kind, "not_found")

        cancelled = self.repository.cancel_order(
            "cancel-own", "chat", "user", target.order.order_no
        )
        self.assertEqual(cancelled.kind, "cancelled")
        self.assertEqual(cancelled.order.status, "CANCELLED")
        duplicate = self.repository.cancel_order(
            "cancel-own", "chat", "user", target.order.order_no
        )
        self.assertTrue(duplicate.duplicate)
        unavailable = self.repository.cancel_order(
            "cancel-again", "chat", "user", target.order.order_no
        )
        self.assertEqual(unavailable.kind, "unavailable")

    def test_cancel_all_only_cancels_own_open_orders_in_current_chat(self):
        self.create(item="卡1")
        self.create(item="卡2")
        self.create(user="other", item="卡3")
        self.create(chat="other-chat", item="卡4")
        result = self.repository.cancel_all_orders("cancel-all", "chat", "user")
        self.assertEqual(result.cancelled_count, 2)
        remaining = self.repository.list_all_open_orders()
        self.assertEqual({order.user_open_id for order in remaining}, {"other", "user"})
        self.assertEqual({order.chat_id for order in remaining}, {"chat", "other-chat"})
        duplicate = self.repository.cancel_all_orders("cancel-all", "chat", "user")
        self.assertTrue(duplicate.duplicate)
        empty = self.repository.cancel_all_orders("cancel-all-empty", "chat", "user")
        self.assertEqual(empty.cancelled_count, 0)

    def test_take_order_matches_at_resting_price_and_notifies_both(self):
        target = self.create(user="seller", side=Side.SELL, price="1300")
        result = self.repository.take_order(
            "take-1", "chat", "buyer", "买方", target.order.order_no, 3
        )
        self.assertEqual(result.kind, "matched")
        self.assertEqual(result.order.status, "MATCHED")
        self.assertEqual(result.trade.deal_price, Decimal("1300.00"))
        self.assertEqual(result.trade.threshold_snapshot, Decimal("0"))
        self.assertEqual(result.trade.sell_order_id, target.order.id)
        taker = self.repository.get_order(result.trade.buy_order_id)
        self.assertEqual(taker.user_open_id, "buyer")
        self.assertEqual(taker.price, Decimal("1300"))
        self.assertEqual(taker.status, "MATCHED")
        with self.repository.read() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM notification_tasks WHERE notification_type='TRADE_MATCHED'"
                ).fetchone()[0],
                2,
            )
        duplicate = self.repository.take_order(
            "take-1", "chat", "buyer", "买方", target.order.order_no, 3
        )
        self.assertTrue(duplicate.duplicate)
        unavailable = self.repository.take_order(
            "take-2", "chat", "other", "其他", target.order.order_no, 3
        )
        self.assertEqual(unavailable.kind, "unavailable")
        self.assertEqual(self.order_count(), 2)

    def test_take_buy_order_creates_sell_side(self):
        target = self.create(user="buyer", side=Side.BUY, price="1400")
        result = self.repository.take_order(
            "take-buy", "chat", "seller", "卖方", target.order.order_no, 3
        )
        self.assertEqual(result.kind, "matched")
        self.assertEqual(result.trade.buy_order_id, target.order.id)
        taker = self.repository.get_order(result.trade.sell_order_id)
        self.assertEqual(taker.user_open_id, "seller")
        self.assertEqual(taker.side, Side.SELL)
        self.assertEqual(taker.status, "MATCHED")
        self.assertEqual(result.trade.deal_price, Decimal("1400.00"))

    def test_take_order_rejects_self_limit_and_expiry(self):
        own = self.create()
        own_result = self.repository.take_order(
            "take-own", "chat", "user", "自己", own.order.order_no, 3
        )
        self.assertEqual(own_result.kind, "own_order")
        target = self.create(user="seller", side=Side.SELL, item="其他卡")
        limited = self.repository.take_order(
            "take-limit", "chat", "user", "买方", target.order.order_no, 1
        )
        self.assertEqual(limited.kind, "limit")
        self.assertEqual(self.order_count(), 2)
        self.clock.advance(hours=72)
        expired = self.repository.take_order(
            "take-expired", "chat", "buyer", "买方", target.order.order_no, 3
        )
        self.assertEqual(expired.kind, "unavailable")

    def test_competing_takers_only_match_once(self):
        target = self.create(user="seller", side=Side.SELL)
        barrier = threading.Barrier(2)
        results = []

        def worker(user):
            barrier.wait()
            results.append(
                self.repository.take_order(
                    f"take-{user}", "chat", user, user, target.order.order_no, 3
                ).kind
            )

        threads = [threading.Thread(target=worker, args=(user,)) for user in ("b1", "b2")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count("matched"), 1)
        self.assertEqual(results.count("unavailable"), 1)
        self.assertEqual(self.order_count(), 2)
        with self.repository.read() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM trades").fetchone()[0], 1)

    def test_user_orders_and_recent_trades_are_scoped_and_limited(self):
        self.create(user="seller", side=Side.SELL, item="卡1")
        first = self.create(user="user", item="卡1")
        self.create(user="seller", side=Side.SELL, item="卡2")
        second = self.create(user="user", item="卡2")
        self.create(user="other-seller", side=Side.SELL, item="卡3")
        self.create(user="other-buyer", item="卡3")
        self.create(user="other-seller", side=Side.SELL, item="卡4", chat="other")
        self.create(user="user", item="卡4", chat="other")
        own_open = self.create(user="user", side=Side.SELL, item="待售卡")
        self.create(user="other", side=Side.SELL, item="他人卡")

        open_orders = self.repository.list_user_open_orders("chat", "user")
        self.assertEqual([order.order_no for order in open_orders], [own_open.order.order_no])
        trades = self.repository.recent_user_trades("chat", "user", 10)
        self.assertEqual([trade.id for trade in trades], [second.trade.id, first.trade.id])
        latest = self.repository.recent_user_trades("chat", "user", 1)
        self.assertEqual([trade.id for trade in latest], [second.trade.id])

    def test_expiry_deletes_once_and_queues_one_notification(self):
        result = self.create()
        self.clock.advance(hours=72, seconds=-1)
        self.assertEqual(self.repository.expire_orders(), 0)
        self.clock.advance(seconds=1)
        self.assertEqual(self.repository.expire_orders(), 1)
        self.assertIsNone(self.repository.get_order(result.order.id))
        self.assertEqual(self.repository.expire_orders(), 0)
        task = self.repository.claim_notification()
        self.assertEqual(task.notification_type, "ORDER_EXPIRED")
        self.assertEqual(task.payload["order_no"], result.order.order_no)
        self.assertIsNone(self.repository.claim_notification())
        duplicate = self.repository.create_order(
            "event-1", "chat", "user", "昵称-user", "元旦卡", Side.BUY,
            Decimal("1500"), 3, Decimal("50")
        )
        self.assertTrue(duplicate.duplicate)
        self.assertEqual(self.order_count(), 0)

    def test_matched_order_does_not_expire(self):
        self.create(user="seller", side=Side.SELL, price="1470")
        matched = self.create(user="buyer")
        self.clock.advance(hours=72)
        self.assertEqual(self.repository.expire_orders(), 0)
        self.assertEqual(self.repository.get_order(matched.order.id).status, "MATCHED")

    def test_change_price_enforces_ownership_and_rematches(self):
        target = self.create(user="buyer", price="1200", item="改价卡", threshold="5")
        self.create(user="seller", side=Side.SELL, price="1300", item="改价卡", threshold="5")
        forbidden = self.repository.change_price(
            "change-other", "chat", "other", target.order.order_no, Decimal("1280"), Decimal("5")
        )
        self.assertEqual(forbidden.kind, "forbidden")
        unchanged = self.repository.change_price(
            "change-same", "chat", "buyer", target.order.order_no, Decimal("1200"), Decimal("5")
        )
        self.assertEqual(unchanged.kind, "unchanged")
        result = self.repository.change_price(
            "change-own", "chat", "buyer", target.order.order_no, Decimal("1280"), Decimal("5")
        )
        self.assertEqual(result.kind, "matched")
        self.assertEqual(result.order.price, Decimal("1280"))
        self.assertEqual(result.trade.deal_price, Decimal("1290.00"))
        self.assertEqual(result.order.expires_at, target.order.expires_at)
        duplicate = self.repository.change_price(
            "change-own", "chat", "buyer", target.order.order_no, Decimal("1280"), Decimal("5")
        )
        self.assertTrue(duplicate.duplicate)
        unavailable = self.repository.change_price(
            "change-again", "chat", "buyer", target.order.order_no, Decimal("1290"), Decimal("5")
        )
        self.assertEqual(unavailable.kind, "unavailable")

    def test_ai_daily_limit_is_per_user_and_resets_on_local_date(self):
        self.assertEqual(self.repository.consume_ai_usage("user", 2)[0], "allowed")
        self.assertEqual(self.repository.consume_ai_usage("user", 2)[0], "allowed")
        self.assertEqual(self.repository.consume_ai_usage("user", 2)[0], "daily_limit")
        self.assertEqual(self.repository.consume_ai_usage("other", 2)[0], "allowed")
        self.clock.advance(days=1)
        self.assertEqual(self.repository.consume_ai_usage("user", 2)[0], "allowed")

    def test_ai_invalid_inputs_freeze_after_threshold_across_dates(self):
        for index in range(2):
            self.assertEqual(self.repository.consume_ai_usage("user", 10)[0], "allowed")
            self.assertIsNone(self.repository.record_ai_invalid("user", 2, 24))
        self.assertEqual(self.repository.consume_ai_usage("user", 10)[0], "allowed")
        frozen_until = self.repository.record_ai_invalid("user", 2, 24)
        self.assertIsNotNone(frozen_until)
        self.clock.advance(hours=12)
        status, until = self.repository.consume_ai_usage("user", 10)
        self.assertEqual(status, "frozen")
        self.assertEqual(until, frozen_until)
        self.clock.advance(hours=12)
        self.assertEqual(self.repository.consume_ai_usage("user", 10)[0], "allowed")

    def test_notification_retry_and_recovery(self):
        self.create()
        self.clock.advance(hours=72)
        self.repository.expire_orders()
        task = self.repository.claim_notification()
        self.assertEqual(task.attempt_count, 1)
        final = self.repository.fail_notification(task, "timeout", max_attempts=5)
        self.assertFalse(final)
        self.repository.recover_notifications()
        self.clock.advance(seconds=2)
        retry = self.repository.claim_notification()
        self.assertEqual(retry.id, task.id)
        self.assertEqual(retry.attempt_count, 2)
        self.repository.complete_notification(retry)
        self.assertIsNone(self.repository.claim_notification())


if __name__ == "__main__":
    unittest.main()
