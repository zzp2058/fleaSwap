"""组装应用并处理飞书消息事件。"""

from __future__ import annotations

import json
import logging
import threading
from dataclasses import dataclass, replace

import lark_oapi as lark

from .config import Config
from .domain.models import Side
from .domain.parser import (
    INVALID_QUOTE_MESSAGE,
    parse_order_command,
    parse_price_change_command,
    parse_quote,
    parse_search_command,
)
from .integrations.feishu_service import FeishuService
from .integrations.openai_service import OpenAICommandParser
from .presentation.renderer import (
    render_ai_daily_limit_message,
    render_ai_frozen_message,
    render_cancel_all_result,
    render_cancel_result,
    render_direct_deal_result,
    render_limit_message,
    render_my_orders,
    render_open_limit_message,
    render_order_list,
    render_order_result,
    render_price_change_result,
    render_search_results,
)
from .services.expiry import ExpiryService
from .services.market import MarketService
from .services.notifier import Notifier
from .services.order_query import OrderQuery
from .services.order_sheet import OrderSheetService
from .services.worker_pool import WorkerPool
from .storage.repository import Clock, Repository, system_clock


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IncomingMessage:
    event_id: str
    chat_id: str
    user_open_id: str
    user_display_name: str
    text: str
    message_id: str


class FleaSwapBot:
    def __init__(self, config: Config, feishu: FeishuService, clock: Clock = system_clock):
        self.config = config
        self.feishu = feishu
        self.repository = Repository(config.database_path, clock)
        self.expiry = ExpiryService(
            self.repository,
            self._on_expired,
            config.expiry_scan_interval_seconds,
        )
        self.notifier = Notifier(
            self.repository,
            feishu,
            config.notification_max_attempts,
            config.notification_retry_base_seconds,
            config.notification_retry_max_seconds,
            config.notification_poll_interval_seconds,
        )
        self.order_sheet = OrderSheetService(
            self.repository, feishu, config.sheet_refresh_interval_seconds
        )
        self.market = MarketService(
            self.repository,
            feishu,
            config.match_price_threshold,
            config.max_buy_orders_per_user,
            config.max_sell_orders_per_user,
            config.order_ttl_hours,
            config.market_refresh_debounce_seconds,
            order_sheet=self.order_sheet,
        )
        self.order_query = OrderQuery(self.repository, self.expiry)
        self.ai_parser = OpenAICommandParser(config) if config.ai_enabled else None
        self.message_pool = WorkerPool[IncomingMessage](
            "消息", config.message_queue_size, config.message_workers, self._process_message
        )
        self.ai_pool = WorkerPool[IncomingMessage](
            "AI", config.ai_queue_size, config.ai_workers, self._process_ai
        )
        self._inflight_lock = threading.Lock()
        self._inflight_events: set[str] = set()
        self._metrics_stop = threading.Event()
        self._metrics_worker: threading.Thread | None = None

    def _on_expired(self) -> None:
        self.notifier.wake()
        self.market.request_refresh(self.config.group_chat_id)

    def _reply_limit(self, message_id: str, side: Side) -> None:
        maximum = (
            self.config.max_buy_orders_per_user
            if side is Side.BUY
            else self.config.max_sell_orders_per_user
        )
        self.feishu.reply_text(
            message_id,
            render_limit_message(maximum, side, self.config.order_ttl_hours),
        )

    def handle_text(
        self,
        event_id: str,
        chat_id: str,
        user_open_id: str,
        user_display_name: str,
        text: str,
        message_id: str,
        _allow_ai: bool = True,
    ) -> bool | None:
        context = IncomingMessage(
            event_id,
            chat_id,
            user_open_id,
            user_display_name,
            text,
            message_id,
        )
        return self._handle_text(context, _allow_ai)

    def _handle_text(self, context: IncomingMessage, _allow_ai: bool = True) -> bool | None:
        event_id = context.event_id
        chat_id = context.chat_id
        user_open_id = context.user_open_id
        user_display_name = context.user_display_name
        text = context.text
        message_id = context.message_id
        if chat_id != self.config.group_chat_id or self.repository.event_processed(event_id):
            return
        text = text.strip()
        if not text:
            if not self.repository.record_event(event_id, "query"):
                return
            try:
                orders = self.order_query.current_orders(chat_id)
                sheet_url = self.order_sheet.url(chat_id)
                for message in render_order_list(
                    orders,
                    self.repository.now(),
                    self.config.order_list_max_chars,
                    self.config.order_ttl_hours,
                    sheet_url=sheet_url,
                    max_orders_per_side=self.config.order_list_max_orders_per_side,
                ):
                    self.feishu.send_text(user_open_id, message)
            except Exception:
                logger.exception("订单清单私信发送失败")
                self.feishu.reply_text(
                    message_id,
                    "订单清单私信发送失败，请检查与机器人的会话或联系管理员",
                )
            return

        if text == "我的订单":
            if not self.repository.record_event(event_id, "my_orders"):
                return
            try:
                orders = self.order_query.current_user_orders(chat_id, user_open_id)
                trades = self.repository.recent_user_trades(
                    chat_id, user_open_id, self.config.order_list_max_orders_per_side
                )
                for message in render_my_orders(
                    orders,
                    trades,
                    user_open_id,
                    self.repository.now(),
                    self.config.order_list_max_chars,
                    self.config.order_list_max_orders_per_side,
                ):
                    self.feishu.send_text(user_open_id, message)
            except Exception:
                logger.exception("我的订单私信发送失败")
                self.feishu.reply_text(
                    message_id,
                    "我的订单私信发送失败，请检查与机器人的会话或联系管理员",
                )
            return

        if text == "撤销所有订单":
            result = self.repository.cancel_all_orders(event_id, chat_id, user_open_id)
            if result.duplicate:
                return
            self.feishu.reply_text(
                message_id, render_cancel_all_result(result.cancelled_count)
            )
            if result.cancelled_count:
                self.market.request_refresh(chat_id)
            return

        command = parse_order_command(text)
        if command:
            action, order_no = command
            if action == "撤销":
                result = self.repository.cancel_order(
                    event_id, chat_id, user_open_id, order_no
                )
                if result.duplicate:
                    return
                self.feishu.reply_text(message_id, render_cancel_result(result, order_no))
                if result.kind == "cancelled":
                    self.market.request_refresh(chat_id)
                return

            result = self.repository.take_order(
                event_id=event_id,
                chat_id=chat_id,
                user_open_id=user_open_id,
                user_display_name=user_display_name,
                order_no=order_no,
                max_buy_orders=self.config.max_buy_orders_per_user,
                max_sell_orders=self.config.max_sell_orders_per_user,
                order_ttl_hours=self.config.order_ttl_hours,
            )
            if result.duplicate:
                return
            if result.kind == "limit":
                taker_side = Side.SELL if result.order.side is Side.BUY else Side.BUY
                self._reply_limit(message_id, taker_side)
                return
            self.feishu.reply_text(
                message_id, render_direct_deal_result(result, order_no)
            )
            if result.kind == "matched":
                self.notifier.wake()
                self.market.request_refresh(chat_id)
            return

        try:
            price_change = parse_price_change_command(text)
            search = parse_search_command(text)
            quote = (
                parse_quote(text, self.config.max_message_length)
                if price_change is None and search is None
                else None
            )
        except ValueError:
            if (
                _allow_ai
                and self.ai_parser
                and len(text) <= self.config.ai_max_input_length
            ):
                if self.ai_pool.submit(context):
                    return True
                if self.repository.record_event(event_id, "ai_busy"):
                    self.feishu.reply_text(
                        message_id, "AI 解析当前繁忙，请稍后重试或直接使用标准命令。"
                    )
                return False
            if self.repository.record_event(event_id, "invalid"):
                self.feishu.reply_text(message_id, INVALID_QUOTE_MESSAGE)
            return False

        if price_change:
            result = self.repository.change_price(
                event_id=event_id,
                chat_id=chat_id,
                user_open_id=user_open_id,
                order_no=price_change.order_no,
                price=price_change.price,
                threshold=self.config.match_price_threshold,
                deal_price_mode=self.config.deal_price_mode,
            )
            if result.duplicate:
                return
            self.feishu.reply_text(
                message_id,
                render_price_change_result(result, price_change.order_no),
            )
            if result.kind in {"price_updated", "matched"}:
                if result.kind == "matched":
                    self.notifier.wake()
                self.market.request_refresh(chat_id)
            return

        if search:
            if not self.repository.record_event(event_id, "search"):
                return
            try:
                orders = self.order_query.search(chat_id, search)
                sheet_url = self.order_sheet.url(chat_id)
                for message in render_search_results(
                    orders,
                    search,
                    self.repository.now(),
                    self.config.order_list_max_chars,
                    sheet_url=sheet_url,
                    max_orders_per_side=self.config.order_list_max_orders_per_side,
                ):
                    self.feishu.send_text(user_open_id, message)
            except Exception:
                logger.exception("订单搜索私信发送失败")
                self.feishu.reply_text(
                    message_id,
                    "订单搜索私信发送失败，请检查与机器人的会话或联系管理员",
                )
            return

        result = self.repository.create_order(
            event_id=event_id,
            chat_id=chat_id,
            user_open_id=user_open_id,
            user_display_name=user_display_name,
            item_name=quote.item_name,
            side=quote.side,
            price=quote.price,
            max_buy_orders=self.config.max_buy_orders_per_user,
            threshold=self.config.match_price_threshold,
            deal_price_mode=self.config.deal_price_mode,
            max_sell_orders=self.config.max_sell_orders_per_user,
            order_ttl_hours=self.config.order_ttl_hours,
            max_open_orders=self.config.max_open_orders,
        )
        if result.duplicate:
            return
        if result.kind == "limit":
            self._reply_limit(message_id, quote.side)
            return
        if result.kind == "open_limit":
            self.feishu.reply_text(
                message_id, render_open_limit_message(self.config.max_open_orders)
            )
            return
        self.feishu.reply_text(message_id, render_order_result(result))
        if result.kind == "open":
            self.expiry.schedule(result.order)
        else:
            self.notifier.wake()
        self.market.request_refresh(chat_id)

    def _submit_message(self, context: IncomingMessage) -> bool:
        with self._inflight_lock:
            if context.event_id in self._inflight_events:
                return False
            self._inflight_events.add(context.event_id)
        if self.message_pool.submit(context):
            return True
        self._finish_event(context.event_id)
        return False

    def _finish_event(self, event_id: str) -> None:
        with self._inflight_lock:
            self._inflight_events.discard(event_id)

    def _process_message(self, context: IncomingMessage) -> None:
        deferred = False
        try:
            deferred = self._handle_text(context) is True
        finally:
            if not deferred:
                self._finish_event(context.event_id)

    def _process_ai(self, context: IncomingMessage) -> bool:
        api_failed = False
        try:
            status, frozen_until = self.repository.consume_ai_usage(
                context.user_open_id, self.config.ai_daily_limit
            )
            if status != "allowed":
                if self.repository.record_event(context.event_id, f"ai_{status}"):
                    message = (
                        render_ai_frozen_message(frozen_until)
                        if status == "frozen"
                        else render_ai_daily_limit_message(self.config.ai_daily_limit)
                    )
                    self.feishu.reply_text(context.message_id, message)
                return True
            try:
                command = self.ai_parser.parse(context.text)
            except Exception:
                logger.exception("AI 命令解析失败")
                command = None
                api_failed = True
            if command is not None:
                self._handle_text(replace(context, text=command), _allow_ai=False)
                return True
            reply_message = INVALID_QUOTE_MESSAGE
            if not api_failed:
                frozen_until = self.repository.record_ai_invalid(
                    context.user_open_id,
                    self.config.ai_invalid_input_limit,
                    self.config.ai_freeze_hours,
                )
                if frozen_until:
                    reply_message += "\n" + render_ai_frozen_message(frozen_until)
            if self.repository.record_event(context.event_id, "invalid"):
                self.feishu.reply_text(context.message_id, reply_message)
            return not api_failed
        finally:
            self._finish_event(context.event_id)

    def handle_event(self, data) -> None:
        try:
            event_id = data.header.event_id
            message = data.event.message
            if (
                not event_id
                or message.chat_id != self.config.group_chat_id
                or message.message_type != "text"
                or data.event.sender.sender_type != "user"
            ):
                return
            mentions = message.mentions or []
            if not any(mention.name == self.config.bot_name for mention in mentions):
                return
            text = json.loads(message.content).get("text", "")
            for mention in mentions:
                if mention.key:
                    text = text.replace(mention.key, " ")
            open_id = data.event.sender.sender_id.open_id
            if not open_id:
                return
            context = IncomingMessage(
                event_id,
                message.chat_id,
                open_id,
                "",
                text,
                message.message_id,
            )
            self.feishu.resolve_display_name(
                message.chat_id,
                open_id,
                lambda name: self._submit_message(replace(context, user_display_name=name)),
            )
        except Exception:
            logger.exception("处理飞书消息事件失败")

    def start_processing(self) -> None:
        self.message_pool.start()
        self.ai_pool.start()

    def _log_metrics(self) -> None:
        message_backlog, message_capacity = self.message_pool.backlog
        ai_backlog, ai_capacity = self.ai_pool.backlog
        logger.info(
            "队列指标 消息=%d/%d AI=%d/%d",
            message_backlog,
            message_capacity,
            ai_backlog,
            ai_capacity,
        )
        for name, pool in (("消息", self.message_pool), ("AI", self.ai_pool)):
            stats = pool.drain_stats()
            total = stats["total"]
            if not total:
                continue
            logger.info(
                "%s处理指标 总数=%d 失败=%d 失败率=%.2f%% 平均耗时=%.1fms 最大耗时=%.1fms",
                name,
                total,
                stats["failed"],
                stats["failed"] / total * 100,
                stats["duration_seconds"] / total * 1000,
                stats["max_duration_seconds"] * 1000,
            )
        for operation, stats in self.feishu.drain_api_stats().items():
            total = stats["total"]
            logger.info(
                "飞书接口指标 api=%s 总数=%d 失败=%d 失败率=%.2f%% 限流=%d 平均耗时=%.1fms 最大耗时=%.1fms",
                operation,
                total,
                stats["failed"],
                stats["failed"] / total * 100,
                stats["limited"],
                stats["duration"] / total * 1000,
                stats["max"] * 1000,
            )

    def _metrics_loop(self) -> None:
        while not self._metrics_stop.wait(self.config.metrics_interval_seconds):
            self._log_metrics()

    def start_background(self) -> None:
        self.start_processing()
        self.feishu.start_display_names(self.config.group_chat_id)
        self.notifier.start()
        self.order_sheet.start(self.config.group_chat_id)
        self.market.start(self.config.group_chat_id)
        self.expiry.start()
        if not self._metrics_worker:
            self._metrics_stop.clear()
            self._metrics_worker = threading.Thread(
                target=self._metrics_loop, name="metrics", daemon=True
            )
            self._metrics_worker.start()

    def stop(self) -> None:
        self._metrics_stop.set()
        self.feishu.stop_display_names()
        self.message_pool.stop()
        self.ai_pool.stop()
        self.expiry.stop()
        self.market.stop()
        self.order_sheet.stop()
        self.notifier.stop()
        if self._metrics_worker and self._metrics_worker is not threading.current_thread():
            self._metrics_worker.join(timeout=2)
        self._metrics_worker = None

    def run(self) -> None:
        handler = (
            lark.EventDispatcherHandler.builder("", "", getattr(lark.LogLevel, self.config.log_level))
            .register_p2_im_message_receive_v1(self.handle_event)
            .build()
        )
        websocket = lark.ws.Client(
            self.config.app_id,
            self.config.app_secret,
            log_level=getattr(lark.LogLevel, self.config.log_level),
            event_handler=handler,
        )
        self.start_background()
        try:
            websocket.start()
        finally:
            self.stop()


def main() -> None:
    try:
        config = Config.load()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    logging.basicConfig(
        level=config.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    FleaSwapBot(config, FeishuService(config)).run()


if __name__ == "__main__":
    main()
