"""封装飞书消息、电子表格、文档权限和群成员接口。"""

from __future__ import annotations

import json
import logging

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

    @staticmethod
    def _check_response(response) -> None:
        if not response.success():
            raise FeishuAPIError(f"飞书接口错误 {response.code}: {response.msg}")

    def reply_text(self, message_id: str, text: str) -> None:
        body = (
            ReplyMessageRequestBody.builder()
            .msg_type("text")
            .content(json.dumps({"text": text}, ensure_ascii=False))
            .build()
        )
        request = ReplyMessageRequest.builder().message_id(message_id).request_body(body).build()
        self._check_response(self.client.im.v1.message.reply(request))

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
        self._check_response(self.client.im.v1.message.create(request))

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
        response = self.client.sheets.v3.spreadsheet.create(request)
        self._check_response(response)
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
        response = self.client.sheets.v3.spreadsheet_sheet.query(query)
        self._check_response(response)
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
        self._check_response(self.client.drive.v1.permission_public.patch(request))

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
        self._check_response(self.client.request(request))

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
        response = self.client.im.v1.message.create(request)
        self._check_response(response)
        return response.data.message_id

    def update_card(self, message_id: str, text: str) -> None:
        body = PatchMessageRequestBody.builder().content(self._card_content(text)).build()
        request = PatchMessageRequest.builder().message_id(message_id).request_body(body).build()
        self._check_response(self.client.im.v1.message.patch(request))

    @staticmethod
    def _card_content(text: str) -> str:
        return json.dumps(
            {
                "config": {"wide_screen_mode": True},
                "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": text}}],
            },
            ensure_ascii=False,
        )

    def group_display_name(self, chat_id: str, open_id: str) -> str:
        key = (chat_id, open_id)
        if key in self._display_names:
            return self._display_names[key]
        page_token = None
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
                response = self.client.im.v1.chat_members.get(builder.build())
                self._check_response(response)
                for member in response.data.items or []:
                    if member.member_id == open_id and member.name:
                        self._display_names[key] = member.name
                        return member.name
                if not response.data.has_more:
                    break
                page_token = response.data.page_token
        except Exception:
            logger.warning("读取群昵称失败，使用匿名展示名", exc_info=True)
        name = f"用户{open_id[-6:]}"
        self._display_names[key] = name
        return name
