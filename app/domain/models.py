"""定义订单、成交与通知等核心数据结构。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any


class Side(str, Enum):
    BUY = "BUY"
    SELL = "SELL"

    @property
    def label(self) -> str:
        return "买" if self is Side.BUY else "卖"

    @property
    def prefix(self) -> str:
        return "B" if self is Side.BUY else "S"


@dataclass(frozen=True)
class Order:
    id: int
    order_no: str
    chat_id: str
    user_open_id: str
    user_display_name: str
    item_name: str
    side: Side
    price: Decimal
    status: str
    created_at: datetime
    expires_at: datetime
    updated_at: datetime
    matched_trade_id: int | None = None


@dataclass(frozen=True)
class Trade:
    id: int
    trade_no: str
    item_name: str
    buy_order_id: int
    sell_order_id: int
    buyer_open_id: str
    seller_open_id: str
    buy_price: Decimal
    sell_price: Decimal
    price_difference: Decimal
    threshold_snapshot: Decimal
    deal_price: Decimal
    created_at: datetime


@dataclass(frozen=True)
class OrderResult:
    kind: str
    order: Order | None = None
    trade: Trade | None = None
    duplicate: bool = False
    cancelled_count: int = 0


@dataclass(frozen=True)
class OrderSheet:
    chat_id: str
    spreadsheet_token: str
    buy_sheet_id: str
    sell_sheet_id: str | None
    url: str
    last_row_count: int
    share_configured: bool


@dataclass(frozen=True)
class NotificationTask:
    id: int
    dedup_key: str
    notification_type: str
    recipient_open_id: str
    payload: dict[str, Any]
    status: str
    attempt_count: int
