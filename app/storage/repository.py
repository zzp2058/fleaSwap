"""通过 SQLite 事务保存订单、成交、事件、通知、表格元数据和 AI 用量。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Iterator
from zoneinfo import ZoneInfo

from ..domain.limits import limit_reached, rolling_window_start
from ..domain.matcher import calculate_deal_price, price_difference, select_match
from ..domain.models import NotificationTask, Order, OrderResult, OrderSheet, Side, Trade


Clock = Callable[[], datetime]
AI_TIMEZONE = ZoneInfo("Asia/Shanghai")


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def format_time(value: datetime) -> str:
    return as_utc(value).isoformat(timespec="microseconds")


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value)


class Repository:
    def __init__(self, database_path: str | Path, clock: Clock = system_clock):
        self.database_path = str(database_path)
        self.clock = clock
        if self.database_path != ":memory:":
            Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            connection.executescript(schema)
            sheet_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(order_sheets)")
            }
            if "buy_sheet_id" not in sheet_columns:
                connection.execute(
                    "ALTER TABLE order_sheets RENAME COLUMN sheet_id TO buy_sheet_id"
                )
            if "sell_sheet_id" not in sheet_columns:
                connection.execute("ALTER TABLE order_sheets ADD COLUMN sell_sheet_id TEXT")

    def now(self) -> datetime:
        return as_utc(self.clock())

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            yield connection
        finally:
            connection.close()

    def _order_limit_reached(
        self,
        connection: sqlite3.Connection,
        chat_id: str,
        user_open_id: str,
        side: Side,
        maximum: int,
        now: datetime,
        order_ttl_hours: int,
    ) -> bool:
        if maximum <= 0:
            return False
        count = connection.execute(
            """
            SELECT COUNT(*) FROM orders
            WHERE chat_id=? AND user_open_id=? AND side=?
              AND status IN ('OPEN', 'MATCHED') AND created_at>?
            """,
            (
                chat_id,
                user_open_id,
                side.value,
                format_time(rolling_window_start(now, order_ttl_hours)),
            ),
        ).fetchone()[0]
        return limit_reached(count, maximum)

    def _insert_order(
        self,
        connection: sqlite3.Connection,
        chat_id: str,
        user_open_id: str,
        user_display_name: str,
        item_name: str,
        side: Side,
        price: Decimal,
        now: datetime,
        order_ttl_hours: int,
    ) -> Order:
        created_at = format_time(now)
        cursor = connection.execute(
            """
            INSERT INTO orders (
                chat_id, user_open_id, user_display_name, item_name, side, price,
                status, created_at, expires_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
            """,
            (
                chat_id,
                user_open_id,
                user_display_name,
                item_name,
                side.value,
                str(price),
                created_at,
                format_time(now + timedelta(hours=order_ttl_hours)),
                created_at,
            ),
        )
        order_id = cursor.lastrowid
        connection.execute(
            "UPDATE orders SET order_no=? WHERE id=?",
            (f"{side.prefix}{order_id:06d}", order_id),
        )
        return self._order_by_id(connection, order_id)

    def _execute_trade(
        self,
        connection: sqlite3.Connection,
        buy: Order,
        sell: Order,
        threshold: Decimal,
        deal_price: Decimal,
        now: datetime,
    ) -> Trade:
        created_at = format_time(now)
        cursor = connection.execute(
            """
            INSERT INTO trades (
                item_name, buy_order_id, sell_order_id, buyer_open_id,
                seller_open_id, buy_price, sell_price, price_difference,
                threshold_snapshot, deal_price, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                buy.item_name,
                buy.id,
                sell.id,
                buy.user_open_id,
                sell.user_open_id,
                str(buy.price),
                str(sell.price),
                str(price_difference(buy.price, sell.price)),
                str(threshold),
                str(deal_price),
                created_at,
            ),
        )
        trade_id = cursor.lastrowid
        connection.execute(
            "UPDATE trades SET trade_no=? WHERE id=?",
            (f"T{trade_id:06d}", trade_id),
        )
        for matched_order in (buy, sell):
            cursor = connection.execute(
                """
                UPDATE orders SET status='MATCHED', matched_trade_id=?, updated_at=?
                WHERE id=? AND status='OPEN'
                """,
                (trade_id, created_at, matched_order.id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("订单已被其他事务处理")
        self._queue_trade_notifications(connection, buy, sell, trade_id)
        return self._trade_by_id(connection, trade_id)

    def _existing_result(
        self, connection: sqlite3.Connection, event_id: str
    ) -> OrderResult | None:
        event = connection.execute(
            "SELECT result FROM processed_events WHERE event_id=?", (event_id,)
        ).fetchone()
        if not event:
            return None
        result = json.loads(event["result"]) if event["result"] else None
        return OrderResult(
            kind=result["kind"] if result else "processed",
            duplicate=True,
        )

    def create_order(
        self,
        event_id: str,
        chat_id: str,
        user_open_id: str,
        user_display_name: str,
        item_name: str,
        side: Side,
        price: Decimal,
        max_buy_orders: int,
        threshold: Decimal,
        deal_price_mode: str = "midpoint",
        max_sell_orders: int = 0,
        order_ttl_hours: int = 72,
        max_open_orders: int = 100,
    ) -> OrderResult:
        now = self.now()
        created_at = format_time(now)
        with self.write() as connection:
            existing = self._existing_result(connection, event_id)
            if existing:
                return existing

            order_limit = max_buy_orders if side is Side.BUY else max_sell_orders
            if self._order_limit_reached(
                connection, chat_id, user_open_id, side, order_limit, now, order_ttl_hours
            ):
                return self._save_result(connection, event_id, "limit")

            order = self._insert_order(
                connection,
                chat_id,
                user_open_id,
                user_display_name,
                item_name,
                side,
                price,
                now,
                order_ttl_hours,
            )
            trade = self._match_order(
                connection, order, threshold, deal_price_mode, now
            )
            if trade:
                order = self._order_by_id(connection, order.id)

            if trade is None:
                open_count = connection.execute(
                    """
                    SELECT COUNT(*) FROM orders
                    WHERE chat_id=? AND status='OPEN' AND expires_at>?
                    """,
                    (chat_id, created_at),
                ).fetchone()[0]
                if open_count > max_open_orders:
                    connection.execute("DELETE FROM orders WHERE id=?", (order.id,))
                    return self._save_result(connection, event_id, "open_limit")

            return self._save_result(
                connection,
                event_id,
                "matched" if trade else "open",
                order,
                trade,
            )

    def change_price(
        self,
        event_id: str,
        chat_id: str,
        user_open_id: str,
        order_no: str,
        price: Decimal,
        threshold: Decimal,
        deal_price_mode: str = "midpoint",
    ) -> OrderResult:
        now = self.now()
        with self.write() as connection:
            existing = self._existing_result(connection, event_id)
            if existing:
                return existing
            row = connection.execute(
                "SELECT * FROM orders WHERE order_no=? AND chat_id=?", (order_no, chat_id)
            ).fetchone()
            if not row:
                return self._save_result(connection, event_id, "not_found")
            order = self._order_from_row(row)
            if order.user_open_id != user_open_id:
                return self._save_result(connection, event_id, "forbidden", order)
            if order.status != "OPEN" or order.expires_at <= now:
                return self._save_result(connection, event_id, "unavailable", order)
            if order.price == price:
                return self._save_result(connection, event_id, "unchanged", order)
            connection.execute(
                "UPDATE orders SET price=?, updated_at=? WHERE id=? AND status='OPEN'",
                (str(price), format_time(now), order.id),
            )
            order = self._order_by_id(connection, order.id)
            trade = self._match_order(
                connection, order, threshold, deal_price_mode, now
            )
            if trade:
                order = self._order_by_id(connection, order.id)
            return self._save_result(
                connection,
                event_id,
                "matched" if trade else "price_updated",
                order,
                trade,
            )

    def _match_order(
        self,
        connection: sqlite3.Connection,
        order: Order,
        threshold: Decimal,
        deal_price_mode: str,
        now: datetime,
    ) -> Trade | None:
        candidates = [
            self._order_from_row(row)
            for row in connection.execute(
                """
                SELECT * FROM orders
                WHERE chat_id=? AND item_name=? AND side!=? AND status='OPEN'
                  AND expires_at>? AND user_open_id!=? AND id!=?
                """,
                (
                    order.chat_id,
                    order.item_name,
                    order.side.value,
                    format_time(now),
                    order.user_open_id,
                    order.id,
                ),
            ).fetchall()
        ]
        candidate = select_match(order, candidates, threshold, now)
        if not candidate:
            return None
        current_order = self._order_by_id(connection, order.id)
        current_candidate = self._order_by_id(connection, candidate.id)
        selected = select_match(current_order, [current_candidate], threshold, now)
        if selected is None:
            raise RuntimeError("订单状态在成交事务中发生变化")
        buy, sell = (
            (current_order, current_candidate)
            if current_order.side is Side.BUY
            else (current_candidate, current_order)
        )
        deal_price = calculate_deal_price(buy, sell, deal_price_mode, order.id)
        return self._execute_trade(connection, buy, sell, threshold, deal_price, now)

    def _queue_trade_notifications(
        self, connection: sqlite3.Connection, buy: Order, sell: Order, trade_id: int
    ) -> None:
        trade = self._trade_by_id(connection, trade_id)
        for recipient, own, other, role in (
            (buy.user_open_id, buy, sell, "buyer"),
            (sell.user_open_id, sell, buy, "seller"),
        ):
            payload = {
                "trade_id": trade.id,
                "trade_no": trade.trade_no,
                "chat_id": buy.chat_id,
                "item_name": trade.item_name,
                "own_price": str(own.price),
                "other_price": str(other.price),
                "deal_price": str(trade.deal_price),
                "other_display_name": other.user_display_name,
                "created_at": format_time(trade.created_at),
                "buyer_open_id": buy.user_open_id,
                "seller_open_id": sell.user_open_id,
                "role": role,
            }
            self._insert_notification(
                connection,
                f"TRADE_MATCHED:{trade_id}:{recipient}",
                "TRADE_MATCHED",
                recipient,
                payload,
            )

    def _insert_notification(
        self,
        connection: sqlite3.Connection,
        dedup_key: str,
        notification_type: str,
        recipient: str,
        payload: dict,
    ) -> None:
        connection.execute(
            """
            INSERT OR IGNORE INTO notification_tasks (
                dedup_key, notification_type, recipient_open_id, payload,
                status, attempt_count, next_attempt_at, created_at
            ) VALUES (?, ?, ?, ?, 'PENDING', 0, NULL, ?)
            """,
            (
                dedup_key,
                notification_type,
                recipient,
                json.dumps(payload, ensure_ascii=False),
                format_time(self.now()),
            ),
        )

    def _save_result(
        self,
        connection: sqlite3.Connection,
        event_id: str,
        kind: str,
        order: Order | None = None,
        trade: Trade | None = None,
        cancelled_count: int = 0,
    ) -> OrderResult:
        result = {
            "kind": kind,
            "order_id": order.id if order else None,
            "trade_id": trade.id if trade else None,
            "cancelled_count": cancelled_count,
        }
        self._record_event(connection, event_id, kind, result)
        return OrderResult(kind, order, trade, cancelled_count=cancelled_count)

    def _record_event(
        self, connection: sqlite3.Connection, event_id: str, status: str, result: dict
    ) -> None:
        connection.execute(
            """
            INSERT INTO processed_events(event_id, status, result, processed_at)
            VALUES (?, ?, ?, ?)
            """,
            (event_id, status, json.dumps(result), format_time(self.now())),
        )

    def record_event(self, event_id: str, status: str) -> bool:
        with self.write() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO processed_events(event_id, status, result, processed_at)
                VALUES (?, ?, NULL, ?)
                """,
                (event_id, status, format_time(self.now())),
            )
            return cursor.rowcount == 1

    def event_processed(self, event_id: str) -> bool:
        with self.read() as connection:
            return (
                connection.execute(
                    "SELECT 1 FROM processed_events WHERE event_id=?", (event_id,)
                ).fetchone()
                is not None
            )

    def consume_ai_usage(
        self, user_open_id: str, daily_limit: int
    ) -> tuple[str, datetime | None]:
        now = self.now()
        usage_date = now.astimezone(AI_TIMEZONE).date().isoformat()
        with self.write() as connection:
            row = connection.execute(
                "SELECT * FROM ai_usage WHERE user_open_id=?", (user_open_id,)
            ).fetchone()
            frozen_until = parse_time(row["frozen_until"]) if row and row["frozen_until"] else None
            if frozen_until and frozen_until > now:
                return "frozen", frozen_until
            same_date = bool(row and row["usage_date"] == usage_date)
            call_count = row["call_count"] if same_date else 0
            if call_count >= daily_limit:
                return "daily_limit", None
            invalid_count = row["invalid_count"] if same_date and not frozen_until else 0
            if row:
                connection.execute(
                    """
                    UPDATE ai_usage
                    SET usage_date=?, call_count=?, invalid_count=?, updated_at=?
                    WHERE user_open_id=?
                    """,
                    (
                        usage_date,
                        call_count + 1,
                        invalid_count,
                        format_time(now),
                        user_open_id,
                    ),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO ai_usage (
                        user_open_id, usage_date, call_count, invalid_count, updated_at
                    ) VALUES (?, ?, 1, 0, ?)
                    """,
                    (user_open_id, usage_date, format_time(now)),
                )
        return "allowed", None

    def record_ai_invalid(
        self, user_open_id: str, invalid_limit: int, freeze_hours: int
    ) -> datetime | None:
        now = self.now()
        usage_date = now.astimezone(AI_TIMEZONE).date().isoformat()
        with self.write() as connection:
            row = connection.execute(
                "SELECT * FROM ai_usage WHERE user_open_id=?", (user_open_id,)
            ).fetchone()
            invalid_count = (
                row["invalid_count"] + 1
                if row and row["usage_date"] == usage_date
                else 1
            )
            frozen_until = (
                now + timedelta(hours=freeze_hours)
                if invalid_count > invalid_limit
                else None
            )
            if row:
                connection.execute(
                    """
                    UPDATE ai_usage SET invalid_count=?, frozen_until=?, updated_at=?
                    WHERE user_open_id=?
                    """,
                    (
                        invalid_count,
                        format_time(frozen_until) if frozen_until else row["frozen_until"],
                        format_time(now),
                        user_open_id,
                    ),
                )
            else:
                connection.execute(
                    """
                    INSERT INTO ai_usage (
                        user_open_id, usage_date, invalid_count, frozen_until, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        user_open_id,
                        usage_date,
                        invalid_count,
                        format_time(frozen_until) if frozen_until else None,
                        format_time(now),
                    ),
                )
        return frozen_until

    def cancel_order(
        self, event_id: str, chat_id: str, user_open_id: str, order_no: str
    ) -> OrderResult:
        now = self.now()
        with self.write() as connection:
            existing = self._existing_result(connection, event_id)
            if existing:
                return existing
            row = connection.execute(
                "SELECT * FROM orders WHERE order_no=? AND chat_id=?", (order_no, chat_id)
            ).fetchone()
            if not row:
                return self._save_result(connection, event_id, "not_found")
            order = self._order_from_row(row)
            if order.user_open_id != user_open_id:
                return self._save_result(connection, event_id, "forbidden", order)
            if order.status != "OPEN" or order.expires_at <= now:
                return self._save_result(connection, event_id, "unavailable", order)
            connection.execute(
                """
                UPDATE orders SET status='CANCELLED', updated_at=?
                WHERE id=? AND user_open_id=? AND status='OPEN'
                """,
                (format_time(now), order.id, user_open_id),
            )
            cancelled = self._order_by_id(connection, order.id)
            return self._save_result(connection, event_id, "cancelled", cancelled)

    def cancel_all_orders(
        self, event_id: str, chat_id: str, user_open_id: str
    ) -> OrderResult:
        now = self.now()
        with self.write() as connection:
            existing = self._existing_result(connection, event_id)
            if existing:
                return existing
            cursor = connection.execute(
                """
                UPDATE orders SET status='CANCELLED', updated_at=?
                WHERE chat_id=? AND user_open_id=? AND status='OPEN' AND expires_at>?
                """,
                (format_time(now), chat_id, user_open_id, format_time(now)),
            )
            return self._save_result(
                connection, event_id, "cancelled_all", cancelled_count=cursor.rowcount
            )

    def take_order(
        self,
        event_id: str,
        chat_id: str,
        user_open_id: str,
        user_display_name: str,
        order_no: str,
        max_buy_orders: int,
        max_sell_orders: int = 0,
        order_ttl_hours: int = 72,
    ) -> OrderResult:
        now = self.now()
        with self.write() as connection:
            existing = self._existing_result(connection, event_id)
            if existing:
                return existing
            row = connection.execute(
                "SELECT * FROM orders WHERE order_no=? AND chat_id=?", (order_no, chat_id)
            ).fetchone()
            if not row:
                return self._save_result(connection, event_id, "not_found")
            target = self._order_from_row(row)
            if target.user_open_id == user_open_id:
                return self._save_result(connection, event_id, "own_order", target)
            if target.status != "OPEN" or target.expires_at <= now:
                return self._save_result(connection, event_id, "unavailable", target)

            taker_side = Side.SELL if target.side is Side.BUY else Side.BUY
            order_limit = max_buy_orders if taker_side is Side.BUY else max_sell_orders
            if self._order_limit_reached(
                connection,
                chat_id,
                user_open_id,
                taker_side,
                order_limit,
                now,
                order_ttl_hours,
            ):
                return self._save_result(connection, event_id, "limit", target)

            taker = self._insert_order(
                connection,
                chat_id,
                user_open_id,
                user_display_name,
                target.item_name,
                taker_side,
                target.price,
                now,
                order_ttl_hours,
            )
            buy, sell = (taker, target) if taker_side is Side.BUY else (target, taker)
            deal_price = calculate_deal_price(buy, sell, "resting", taker.id)
            trade = self._execute_trade(
                connection, buy, sell, Decimal("0"), deal_price, now
            )
            target = self._order_by_id(connection, target.id)
            return self._save_result(connection, event_id, "matched", target, trade)

    def get_order(self, order_id: int) -> Order | None:
        with self.read() as connection:
            row = connection.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            return self._order_from_row(row) if row else None

    def get_trade(self, trade_id: int) -> Trade | None:
        with self.read() as connection:
            return self._trade_by_id(connection, trade_id)

    def list_open_orders(self, chat_id: str) -> list[Order]:
        with self.read() as connection:
            return [
                self._order_from_row(row)
                for row in connection.execute(
                    """
                    SELECT * FROM orders
                    WHERE chat_id=? AND status='OPEN' AND expires_at>?
                    ORDER BY item_name, id
                    """,
                    (chat_id, format_time(self.now())),
                ).fetchall()
            ]

    def list_user_open_orders(self, chat_id: str, user_open_id: str) -> list[Order]:
        with self.read() as connection:
            return [
                self._order_from_row(row)
                for row in connection.execute(
                    """
                    SELECT * FROM orders
                    WHERE chat_id=? AND user_open_id=? AND status='OPEN' AND expires_at>?
                    ORDER BY id
                    """,
                    (chat_id, user_open_id, format_time(self.now())),
                ).fetchall()
            ]

    def list_all_open_orders(self) -> list[Order]:
        with self.read() as connection:
            return [
                self._order_from_row(row)
                for row in connection.execute(
                    "SELECT * FROM orders WHERE status='OPEN' AND expires_at>?",
                    (format_time(self.now()),),
                ).fetchall()
            ]

    def recent_trades(self, chat_id: str, limit: int = 20) -> list[Trade]:
        with self.read() as connection:
            return [
                self._trade_from_row(row)
                for row in connection.execute(
                    """
                    SELECT t.* FROM trades t
                    JOIN orders o ON o.id=t.buy_order_id
                    WHERE o.chat_id=? ORDER BY t.id DESC LIMIT ?
                    """,
                    (chat_id, limit),
                ).fetchall()
            ]

    def recent_user_trades(
        self, chat_id: str, user_open_id: str, limit: int
    ) -> list[Trade]:
        with self.read() as connection:
            return [
                self._trade_from_row(row)
                for row in connection.execute(
                    """
                    SELECT t.* FROM trades t
                    JOIN orders o ON o.id=t.buy_order_id
                    WHERE o.chat_id=? AND (t.buyer_open_id=? OR t.seller_open_id=?)
                    ORDER BY t.id DESC LIMIT ?
                    """,
                    (chat_id, user_open_id, user_open_id, limit),
                ).fetchall()
            ]

    def expire_orders(self) -> int:
        now = self.now()
        expired_count = 0
        with self.write() as connection:
            rows = connection.execute(
                "SELECT id FROM orders WHERE status='OPEN' AND expires_at<=?",
                (format_time(now),),
            ).fetchall()
            for row in rows:
                order_row = connection.execute(
                    "SELECT * FROM orders WHERE id=? AND status='OPEN'", (row["id"],)
                ).fetchone()
                if not order_row or parse_time(order_row["expires_at"]) > now:
                    continue
                order = self._order_from_row(order_row)
                payload = {
                    "order_no": order.order_no,
                    "item_name": order.item_name,
                    "side": order.side.value,
                    "price": str(order.price),
                    "created_at": format_time(order.created_at),
                    "expires_at": format_time(order.expires_at),
                }
                self._insert_notification(
                    connection,
                    f"ORDER_EXPIRED:{order.id}",
                    "ORDER_EXPIRED",
                    order.user_open_id,
                    payload,
                )
                connection.execute("DELETE FROM orders WHERE id=?", (order.id,))
                expired_count += 1
        return expired_count

    def recover_notifications(self) -> None:
        with self.write() as connection:
            connection.execute(
                "UPDATE notification_tasks SET status='PENDING' WHERE status='SENDING'"
            )

    def claim_notification(self) -> NotificationTask | None:
        now = format_time(self.now())
        with self.write() as connection:
            row = connection.execute(
                """
                SELECT * FROM notification_tasks
                WHERE status='PENDING'
                   OR (status='FAILED' AND next_attempt_at IS NOT NULL AND next_attempt_at<=?)
                ORDER BY id LIMIT 1
                """,
                (now,),
            ).fetchone()
            if not row:
                return None
            connection.execute(
                """
                UPDATE notification_tasks SET status='SENDING', attempt_count=attempt_count+1
                WHERE id=?
                """,
                (row["id"],),
            )
            updated = connection.execute(
                "SELECT * FROM notification_tasks WHERE id=?", (row["id"],)
            ).fetchone()
            return self._notification_from_row(updated)

    def complete_notification(self, task: NotificationTask) -> None:
        now = format_time(self.now())
        with self.write() as connection:
            connection.execute(
                """
                UPDATE notification_tasks SET status='SENT', sent_at=?, next_attempt_at=NULL
                WHERE id=?
                """,
                (now, task.id),
            )
            if task.notification_type == "TRADE_MATCHED":
                trade_id = task.payload["trade_id"]
                if task.payload["role"] == "buyer":
                    connection.execute(
                        "UPDATE trades SET buyer_notified_at=? WHERE id=?", (now, trade_id)
                    )
                else:
                    connection.execute(
                        "UPDATE trades SET seller_notified_at=? WHERE id=?", (now, trade_id)
                    )

    def fail_notification(
        self,
        task: NotificationTask,
        error: str,
        max_attempts: int = 5,
        retry_base_seconds: float = 2,
        retry_max_seconds: float = 300,
    ) -> bool:
        final_failure = task.attempt_count >= max_attempts
        next_attempt = None
        if not final_failure:
            delay = min(
                retry_max_seconds,
                retry_base_seconds * 2 ** min(task.attempt_count - 1, 8),
            )
            next_attempt = format_time(self.now() + timedelta(seconds=delay))
        with self.write() as connection:
            connection.execute(
                """
                UPDATE notification_tasks
                SET status='FAILED', next_attempt_at=?, last_error=? WHERE id=?
                """,
                (next_attempt, error[:2000], task.id),
            )
        return final_failure

    def get_order_sheet(self, chat_id: str) -> OrderSheet | None:
        with self.read() as connection:
            row = connection.execute(
                "SELECT * FROM order_sheets WHERE chat_id=?", (chat_id,)
            ).fetchone()
            if not row:
                return None
            return OrderSheet(
                chat_id=row["chat_id"],
                spreadsheet_token=row["spreadsheet_token"],
                buy_sheet_id=row["buy_sheet_id"],
                sell_sheet_id=row["sell_sheet_id"],
                url=row["url"],
                last_row_count=row["last_row_count"],
                share_configured=bool(row["share_configured"]),
            )

    def save_order_sheet(
        self, chat_id: str, spreadsheet_token: str, buy_sheet_id: str, url: str
    ) -> None:
        with self.write() as connection:
            connection.execute(
                """
                INSERT INTO order_sheets (
                    chat_id, spreadsheet_token, buy_sheet_id, sell_sheet_id, url,
                    last_row_count, share_configured, updated_at
                ) VALUES (?, ?, ?, NULL, ?, 0, 0, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    spreadsheet_token=excluded.spreadsheet_token,
                    buy_sheet_id=excluded.buy_sheet_id,
                    sell_sheet_id=NULL,
                    url=excluded.url,
                    last_row_count=0,
                    share_configured=0,
                    updated_at=excluded.updated_at
                """,
                (chat_id, spreadsheet_token, buy_sheet_id, url, format_time(self.now())),
            )

    def update_order_sheet_ids(
        self, chat_id: str, buy_sheet_id: str, sell_sheet_id: str
    ) -> None:
        with self.write() as connection:
            connection.execute(
                """
                UPDATE order_sheets SET buy_sheet_id=?, sell_sheet_id=?, updated_at=?
                WHERE chat_id=?
                """,
                (buy_sheet_id, sell_sheet_id, format_time(self.now()), chat_id),
            )

    def mark_order_sheet_shared(self, chat_id: str) -> None:
        with self.write() as connection:
            connection.execute(
                """
                UPDATE order_sheets SET share_configured=1, updated_at=? WHERE chat_id=?
                """,
                (format_time(self.now()), chat_id),
            )

    def update_order_sheet_rows(self, chat_id: str, row_count: int) -> None:
        with self.write() as connection:
            connection.execute(
                """
                UPDATE order_sheets SET last_row_count=?, updated_at=? WHERE chat_id=?
                """,
                (row_count, format_time(self.now()), chat_id),
            )

    def get_market_card(self, chat_id: str) -> str | None:
        with self.read() as connection:
            row = connection.execute(
                "SELECT message_id FROM market_cards WHERE chat_id=?", (chat_id,)
            ).fetchone()
            return row["message_id"] if row else None

    def save_market_card(self, chat_id: str, message_id: str) -> None:
        with self.write() as connection:
            connection.execute(
                """
                INSERT INTO market_cards(chat_id, message_id, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET message_id=excluded.message_id,
                    updated_at=excluded.updated_at
                """,
                (chat_id, message_id, format_time(self.now())),
            )

    def _order_by_id(self, connection: sqlite3.Connection, order_id: int) -> Order:
        row = connection.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            raise RuntimeError(f"订单不存在：{order_id}")
        return self._order_from_row(row)

    def _trade_by_id(self, connection: sqlite3.Connection, trade_id: int) -> Trade:
        row = connection.execute("SELECT * FROM trades WHERE id=?", (trade_id,)).fetchone()
        if not row:
            raise RuntimeError(f"成交记录不存在：{trade_id}")
        return self._trade_from_row(row)

    @staticmethod
    def _order_from_row(row: sqlite3.Row) -> Order:
        return Order(
            id=row["id"],
            order_no=row["order_no"],
            chat_id=row["chat_id"],
            user_open_id=row["user_open_id"],
            user_display_name=row["user_display_name"],
            item_name=row["item_name"],
            side=Side(row["side"]),
            price=Decimal(row["price"]),
            status=row["status"],
            created_at=parse_time(row["created_at"]),
            expires_at=parse_time(row["expires_at"]),
            updated_at=parse_time(row["updated_at"]),
            matched_trade_id=row["matched_trade_id"],
        )

    @staticmethod
    def _trade_from_row(row: sqlite3.Row) -> Trade:
        return Trade(
            id=row["id"],
            trade_no=row["trade_no"],
            item_name=row["item_name"],
            buy_order_id=row["buy_order_id"],
            sell_order_id=row["sell_order_id"],
            buyer_open_id=row["buyer_open_id"],
            seller_open_id=row["seller_open_id"],
            buy_price=Decimal(row["buy_price"]),
            sell_price=Decimal(row["sell_price"]),
            price_difference=Decimal(row["price_difference"]),
            threshold_snapshot=Decimal(row["threshold_snapshot"]),
            deal_price=Decimal(row["deal_price"]),
            created_at=parse_time(row["created_at"]),
        )

    @staticmethod
    def _notification_from_row(row: sqlite3.Row) -> NotificationTask:
        return NotificationTask(
            id=row["id"],
            dedup_key=row["dedup_key"],
            notification_type=row["notification_type"],
            recipient_open_id=row["recipient_open_id"],
            payload=json.loads(row["payload"]),
            status=row["status"],
            attempt_count=row["attempt_count"],
        )
