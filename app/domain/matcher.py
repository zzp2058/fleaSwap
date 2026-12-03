"""执行订单匹配、候选排序和参考成交价计算。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

from .models import Order, Side


def price_difference(buy_price: Decimal, sell_price: Decimal) -> Decimal:
    return abs(buy_price - sell_price)


def price_difference_percentage(buy_price: Decimal, sell_price: Decimal) -> Decimal:
    return price_difference(buy_price, sell_price) / max(buy_price, sell_price) * 100


def can_match(new_order: Order, candidate: Order, threshold: Decimal, now: datetime) -> bool:
    if new_order.id == candidate.id or new_order.user_open_id == candidate.user_open_id:
        return False
    if new_order.chat_id != candidate.chat_id or new_order.item_name != candidate.item_name:
        return False
    if new_order.side == candidate.side:
        return False
    if new_order.status != "OPEN" or candidate.status != "OPEN":
        return False
    if new_order.expires_at <= now or candidate.expires_at <= now:
        return False
    buy, sell = (new_order, candidate) if new_order.side is Side.BUY else (candidate, new_order)
    return price_difference_percentage(buy.price, sell.price) < threshold


def select_match(
    new_order: Order, candidates: list[Order], threshold: Decimal, now: datetime
) -> Order | None:
    eligible = [order for order in candidates if can_match(new_order, order, threshold, now)]
    if not eligible:
        return None
    new_is_buy = new_order.side is Side.BUY
    return min(
        eligible,
        key=lambda order: (
            price_difference(
                new_order.price if new_is_buy else order.price,
                order.price if new_is_buy else new_order.price,
            ),
            order.created_at,
            order.id,
        ),
    )


def calculate_deal_price(
    buy: Order, sell: Order, mode: str, new_order_id: int
) -> Decimal:
    if mode == "buy":
        price = buy.price
    elif mode == "sell":
        price = sell.price
    elif mode == "resting":
        price = sell.price if buy.id == new_order_id else buy.price
    else:
        price = (buy.price + sell.price) / 2
    return price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
