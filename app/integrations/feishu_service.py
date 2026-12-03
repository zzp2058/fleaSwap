"""封装飞书接口、异步群昵称缓存和接口运行指标。"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable

import lark_oapi as lark
from lark_oapi.api.drive.v1 import PatchPermissionPublicRequest, PermissionPublicRequest
from lark_oapi.api.im.v1 import (
    CreateMessageRequest,
    CreateMessageRequestBody,
    GetChatMembersRequest,
    PatchMessageRequest,
    PatchMessageRequestBody,
    ReplyMessageRequest,
    ReplyMessageRequestBody,
)
from lark_oapi.api.sheets.v3 import (
    CreateSpreadsheetRequest,
    QuerySpreadsheetSheetRequest,
    Spreadsheet as SpreadsheetBody,
)

from ..config import Config


logger = logging.getLogger(__name__)


class FeishuAPIError(RuntimeError):
    pass


class FeishuService:
    def __init__(self, config: Config):
        self.config = config
        self.client = (
            lark.Client.builder()
            .app_id(config.app_id)
            .app_secret(config.app_secret)
            .log_level(getattr(lark.LogLevel, config.log_level))
            .build()
        )
        self._display_names: dict[tuple[str, str], str] = {}
        self._display_name_waiters: dict[
            tuple[str, str], list[Callable[[str], None]]
        ] = {}
        self._display_name_lock = threading.Lock()
        self._display_name_wake = threading.Event()
        self._display_name_stop = threading.Event()
        self._display_name_worker: threading.Thread | None = None
        self.display_name_refresh_seconds = config.display_name_refresh_seconds
        self._api_lock = threading.Lock()
        self._api_stats: dict[str, dict[str, float | int]] = {}

    @staticmethod
    def _check_response(response) -> None:
        if not response.success():
            raise FeishuAPIError(f"飞书接口错误 {response.code}: {response.msg}")

    def _call(self, operation: str, request: Callable[[], object]):
        started = time.perf_counter()
        try:
            response = request()
        except Exception:
            self._record_api(operation, started, failed=True)
            raise
        limited = response.code in {429, 99991400} or any(
            text in str(response.msg).lower() for text in ("rate limit", "too many", "频率")
        )
        self._record_api(operation, started, failed=not response.success(), limited=limited)
        if limited:
            logger.warning("飞书接口限流 api=%s code=%s msg=%s", operation, response.code, response.msg)
        self._check_response(response)
        return response

    def _record_api(
        self, operation: str, started: float, failed: bool, limited: bool = False
    ) -> None:
        elapsed = time.perf_counter() - started
        with self._api_lock:
            stats = self._api_stats.setdefault(
                operation,
                {"total": 0, "failed": 0, "limited": 0, "duration": 0.0, "max": 0.0},
            )
            stats["total"] += 1
            stats["failed"] += int(failed)
            stats["limited"] += int(limited)
            stats["duration"] += elapsed
            stats["max"] = max(stats["max"], elapsed)

    def drain_api_stats(self) -> dict[str, dict[str, float | int]]:
        with self._api_lock:
            stats = self._api_stats
            self._api_stats = {}
            return stats

    def reply_text(self, message_id: str, text: str) -> None:
        body = (
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        self._call("message.reply", lambda: self.client.im.v1.message.reply(request))

    def send_text(self, open_id: str, text: str) -> None:
        self._send_text(open_id, "open_id", text)

    def _send_text(self, receive_id: str, receive_id_type: str, text: str) -> None:
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(receive_id)
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        request = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(body)
            .build()
        )
        self._call("message.create", lambda: self.client.im.v1.message.create(request))

    def send_trade_fallback(self, payload: dict) -> None:
        buyer = payload["buyer_open_id"]
        seller = payload["seller_open_id"]
        text = (
            f"成交私信发送失败，<at user_id=\"{buyer}\"></at> "
            f"<at user_id=\"{seller}\"></at> 请检查与机器人的会话。\n"
            f"成交号：{payload['trade_no']}，物品：{payload['item_name']}。"
        )
        self._send_text(payload["chat_id"], "chat_id", text)

    def create_order_sheet(self, title: str) -> tuple[str, str, str]:
        body = SpreadsheetBody.builder().title(title).build()
        request = CreateSpreadsheetRequest.builder().request_body(body).build()
        response = self._call(
            "spreadsheet.create", lambda: self.client.sheets.v3.spreadsheet.create(request)
        )
        spreadsheet = response.data.spreadsheet
        token = spreadsheet.spreadsheet_token
        url = spreadsheet.url
        if not token or not url:
            raise FeishuAPIError("创建电子表格后未返回 token 或链接")

        sheets = self._query_worksheets(token)
        if not sheets or not sheets[0].sheet_id:
            raise FeishuAPIError("电子表格中没有可用工作表")
        return token, sheets[0].sheet_id, url

    def _query_worksheets(self, spreadsheet_token: str):
        query = QuerySpreadsheetSheetRequest.builder().spreadsheet_token(
            spreadsheet_token
        ).build()
        response = self._call(
            "spreadsheet_sheet.query",
            lambda: self.client.sheets.v3.spreadsheet_sheet.query(query),
        )
        return response.data.sheets or []

    def configure_order_worksheets(
        self, spreadsheet_token: str, buy_sheet_id: str
    ) -> tuple[str, str]:
        sheets = self._query_worksheets(spreadsheet_token)
        by_id = {sheet.sheet_id: sheet for sheet in sheets}
        if buy_sheet_id not in by_id:
            raise FeishuAPIError("找不到原订单工作表")
        requests = []
        if by_id[buy_sheet_id].title != "买单":
            requests.append(
                {
                    "updateSheet": {
                        "properties": {"sheetId": buy_sheet_id, "title": "买单"},
                        "fields": "title",
                    }
                }
            )
        if not any(sheet.title == "卖单" for sheet in sheets):
            requests.append({"addSheet": {"properties": {"title": "卖单", "index": 1}}})
        if requests:
            self._sheet_v2_request(
                lark.HttpMethod.POST,
                spreadsheet_token,
                "sheets_batch_update",
                {"requests": requests},
            )
        sheets = self._query_worksheets(spreadsheet_token)
        buy = next(sheet for sheet in sheets if sheet.sheet_id == buy_sheet_id)
        sell = next((sheet for sheet in sheets if sheet.title == "卖单"), None)
        if buy.title != "买单" or not sell or not sell.sheet_id:
            raise FeishuAPIError("买单和卖单工作表创建失败")
        return buy_sheet_id, sell.sheet_id

    def set_order_sheet_readonly(self, spreadsheet_token: str) -> None:
        body = (
            PermissionPublicRequest.builder()
            .external_access(False)
            .link_share_entity("tenant_readable")
            .build()
        )
        request = (
            PatchPermissionPublicRequest.builder()
            .token(spreadsheet_token)
            .type("sheet")
            .request_body(body)
            .build()
        )
        self._call(
            "permission_public.patch",
            lambda: self.client.drive.v1.permission_public.patch(request),
        )

    def _sheet_v2_request(
        self, method, spreadsheet_token: str, endpoint: str, body: dict
    ) -> None:
        request = (
            lark.BaseRequest.builder()
            .http_method(method)
            .uri(f"/open-apis/sheets/v2/spreadsheets/:spreadsheetToken/{endpoint}")
            .token_types({lark.AccessTokenType.TENANT})
            .paths({"spreadsheetToken": spreadsheet_token})
            .headers({"Content-Type": "application/json; charset=utf-8"})
            .body(body)
            .build()
        )
        self._call(f"sheet.{endpoint}", lambda: self.client.request(request))

    def write_sheet_values(
        self, spreadsheet_token: str, cell_range: str, values: list[list[str]]
    ) -> None:
        self._sheet_v2_request(
            lark.HttpMethod.PUT,
            spreadsheet_token,
            "values",
            {"valueRange": {"range": cell_range, "values": values}},
        )

    def set_sheet_header_style(self, spreadsheet_token: str, sheet_id: str) -> None:
        self._sheet_v2_request(
            lark.HttpMethod.PUT,
            spreadsheet_token,
            "styles_batch_update",
            {
                "data": [
                    {
                        "ranges": [f"{sheet_id}!A1:G1"],
                        "style": {"backColor": "#D9D9D9"},
                    }
                ]
            },
        )

    def set_sheet_column_width(
        self, spreadsheet_token: str, sheet_id: str, column: int, width: int
    ) -> None:
        self._sheet_v2_request(
            lark.HttpMethod.PUT,
            spreadsheet_token,
            "dimension_range",
            {
                "dimension": {
                    "sheetId": sheet_id,
                    "majorDimension": "COLUMNS",
                    "startIndex": column,
                    "endIndex": column,
                },
                "dimensionProperties": {"visible": True, "fixedSize": width},
            },
        )

    def create_card(self, chat_id: str, text: str) -> str:
        body = (
            CreateMessageRequestBody.builder()
            .receive_id(chat_id)
            .msg_type("interactive")
            .content(self._card_content(text))
            .build()
        )
        request = (
            CreateMessageRequest.builder().receive_id_type("chat_id").request_body(body).build()
        )
        response = self._call(
            "message.create_card", lambda: self.client.im.v1.message.create(request)
        )
        return response.data.message_id

    def update_card(self, message_id: str, text: str) -> None:
        body = PatchMessageRequestBody.builder().content(self._card_content(text)).build()
        request = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        self._call("message.patch", lambda: self.client.im.v1.message.patch(request))

    @staticmethod
    def _card_content(text: str) -> str:
        return json.dumps(
            {
                "config": {"wide_screen_mode": True},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
            },
            ensure_ascii=False,
        )

    def resolve_display_name(
        self, chat_id: str, open_id: str, callback: Callable[[str], None]
    ) -> None:
        key = (chat_id, open_id)
        with self._display_name_lock:
            name = self._display_names.get(key)
            if name is None:
                self._display_name_waiters.setdefault(key, []).append(callback)
                self._display_name_wake.set()
                return
        callback(name)

    def start_display_names(self, chat_id: str) -> None:
        if self._display_name_worker:
            return
        self._display_name_stop.clear()
        self._display_name_worker = threading.Thread(
            target=self._display_name_loop,
            args=(chat_id,),
            name="display-names",
            daemon=True,
        )
        self._display_name_worker.start()
        self._display_name_wake.set()

    def _display_name_loop(self, chat_id: str) -> None:
        while not self._display_name_stop.is_set():
            self._display_name_wake.wait(self.display_name_refresh_seconds)
            self._display_name_wake.clear()
            if self._display_name_stop.is_set():
                break
            self._refresh_display_names(chat_id)

    def _refresh_display_names(self, chat_id: str) -> None:
        started = time.perf_counter()
        names: dict[tuple[str, str], str] = {}
        page_token = None
        succeeded = False
        try:
            while True:
                builder = (
                    GetChatMembersRequest.builder()
                    .chat_id(chat_id)
                    .member_id_type("open_id")
                    .page_size(100)
                )
                if page_token:
                    builder.page_token(page_token)
                response = self._call(
                    "chat_members.get",
                    lambda: self.client.im.v1.chat_members.get(builder.build()),
                )
                for member in response.data.items or []:
                    if member.member_id and member.name:
                        names[(chat_id, member.member_id)] = member.name
                if not response.data.has_more:
                    break
                page_token = response.data.page_token
            succeeded = True
        except Exception:
            logger.exception("全量刷新群昵称失败，等待中的消息使用匿名展示名")

        with self._display_name_lock:
            if succeeded:
                self._display_names = {
                    key: value for key, value in self._display_names.items() if key[0] != chat_id
                }
                self._display_names.update(names)
            waiters = self._display_name_waiters
            self._display_name_waiters = {}
            for key in waiters:
                name = self._display_names.get(key) or f"用户{key[1][-6:]}"
                self._display_names[key] = name
        logger.info(
            "群昵称刷新%s 人数=%d 等待消息=%d 耗时=%.1fms",
            "完成" if succeeded else "失败",
            len(names),
            len(waiters),
            (time.perf_counter() - started) * 1000,
        )
        for key, callbacks in waiters.items():
            for callback in callbacks:
                try:
                    callback(self._display_names[key])
                except Exception:
                    logger.exception("昵称缓存回调处理失败")

    def stop_display_names(self) -> None:
        self._display_name_stop.set()
        self._display_name_wake.set()
        if (
            self._display_name_worker
            and self._display_name_worker is not threading.current_thread()
        ):
            self._display_name_worker.join(timeout=2)
        self._display_name_worker = None
