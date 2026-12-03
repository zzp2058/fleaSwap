"""解析并校验群成员的报价和订单命令。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .models import Side


PRICE_PATTERN = r"\d+(?:\.\d{1,2})?"
QUOTE_PATTERN = re.compile(rf"^\s*(\S+)\s+({PRICE_PATTERN})\s+(收|买|出|卖)\s*$")
ORDER_COMMAND_PATTERN = re.compile(r"^(撤销|成交)\s+([BSbs]\d+)$")
PRICE_CHANGE_PATTERN = re.compile(rf"^修改价格\s+([BSbs]\d+)\s+({PRICE_PATTERN})$")
PRICE_RANGE_PATTERN = re.compile(rf"^({PRICE_PATTERN})-({PRICE_PATTERN})$")
INVALID_QUOTE_MESSAGE = (
    "无法识别报价，请使用：物品名称 价格 买卖\n"
    "例如：元旦卡 1500 收\n"
    "说明：收/买表示购买，出/卖表示出售；物品名称不能包含空格。\n"
    "支持命令：撤销 [订单号]、撤销所有订单、成交 [订单号]、"
    "修改价格 [订单号] [价格]、搜索 [物品] [买/卖] [最低价]-[最高价]。"
)


@dataclass(frozen=True)
class Quote:
    item_name: str
    price: Decimal
    side: Side


@dataclass(frozen=True)
class PriceChange:
    order_no: str
    price: Decimal


@dataclass(frozen=True)
class SearchQuery:
    item_name: str | None = None
    side: Side | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None


def parse_order_command(text: str) -> tuple[str, str] | None:
    match = ORDER_COMMAND_PATTERN.fullmatch(text)
    if not match:
        return None
    return match.group(1), match.group(2).upper()


def parse_price_change_command(text: str) -> PriceChange | None:
    if text != "修改价格" and not text.startswith("修改价格 "):
        return None
    match = PRICE_CHANGE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(INVALID_QUOTE_MESSAGE)
    price = Decimal(match.group(2))
    if price <= 0:
        raise ValueError(INVALID_QUOTE_MESSAGE)
    return PriceChange(match.group(1).upper(), price)


def parse_search_command(text: str) -> SearchQuery | None:
    tokens = text.split()
    if not tokens or tokens[0] != "搜索":
        return None
    item_name = None
    side = None
    price_range = None
    for token in tokens[1:]:
        if token in {"收", "买", "出", "卖"}:
            if side is not None:
                raise ValueError(INVALID_QUOTE_MESSAGE)
            side = Side.BUY if token in {"收", "买"} else Side.SELL
            continue
        match = PRICE_RANGE_PATTERN.fullmatch(token)
        if match:
            if price_range is not None:
                raise ValueError(INVALID_QUOTE_MESSAGE)
            price_range = (Decimal(match.group(1)), Decimal(match.group(2)))
            continue
        if item_name is not None:
            raise ValueError(INVALID_QUOTE_MESSAGE)
        item_name = token
    if price_range:
        min_price, max_price = price_range
        if max_price <= 0 or min_price > max_price:
            raise ValueError(INVALID_QUOTE_MESSAGE)
    else:
        min_price = max_price = None
    return SearchQuery(item_name, side, min_price, max_price)


def parse_quote(text: str, max_length: int = 200) -> Quote:
    if len(text) > max_length:
        raise ValueError(INVALID_QUOTE_MESSAGE)
    match = QUOTE_PATTERN.fullmatch(text)
    if not match:
        raise ValueError(INVALID_QUOTE_MESSAGE)
    price = Decimal(match.group(2))
    if price <= 0:
        raise ValueError(INVALID_QUOTE_MESSAGE)
    return Quote(
        item_name=match.group(1),
        price=price,
        side=Side.BUY if match.group(3) in {"收", "买"} else Side.SELL,
    )
