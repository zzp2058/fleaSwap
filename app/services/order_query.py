"""清理到期订单后查询全群、本人或符合筛选条件的有效订单。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..domain.models import Order
from ..domain.parser import SearchQuery
from ..storage.repository import Repository


if TYPE_CHECKING:
    from .expiry import ExpiryService


class OrderQuery:
    def __init__(self, repository: Repository, expiry: ExpiryService):
        self.repository = repository
        self.expiry = expiry

    def current_orders(self, chat_id: str) -> list[Order]:
        self.expiry.scan()
        return self.repository.list_open_orders(chat_id)

    def current_user_orders(self, chat_id: str, user_open_id: str) -> list[Order]:
        self.expiry.scan()
        return self.repository.list_user_open_orders(chat_id, user_open_id)

    def search(self, chat_id: str, query: SearchQuery) -> list[Order]:
        orders = self.current_orders(chat_id)
        return [
            order
            for order in orders
            if (query.item_name is None or order.item_name == query.item_name)
            and (query.side is None or order.side is query.side)
            and (query.min_price is None or order.price >= query.min_price)
            and (query.max_price is None or order.price <= query.max_price)
        ]
