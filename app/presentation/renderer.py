"""生成订单清单、盘口及各类通知文案。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from ..domain.models import NotificationTask, Order, OrderResult, Side, Trade
from ..domain.parser import SearchQuery


LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")
ORDER_LIST_HEADER = "跳蚤交易所 · 当前有效订单"


def format_price(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def local_time(value: datetime) -> datetime:
    return value.astimezone(LOCAL_TIMEZONE)


def remaining_time(order: Order, now: datetime) -> str:
    seconds = max(0, int((order.expires_at - now).total_seconds()))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def render_order_sheet(orders: list[Order], now: datetime) -> list[list[str]]:
    rows = [["订单ID", "物品名称", "买/卖", "价格", "下单人", "剩余时间", "到期时间"]]
    sorted_orders = sorted(orders, key=lambda order: (order.expires_at, order.id))
    for order in sorted_orders:
        rows.append(
            [
                order.order_no,
                order.item_name,
                order.side.label,
                format_price(order.price),
                order.user_display_name,
                remaining_time(order, now),
                f"{local_time(order.expires_at):%Y-%m-%d %H:%M:%S}",
            ]
        )
    return rows


def render_order_result(result: OrderResult) -> str:
    order = result.order
    if order is None:
        raise ValueError("订单结果缺少订单")
    if result.kind == "matched":
        return (
            "撮合成功\n"
            f"订单号：{order.order_no}\n"
            f"成交号：{result.trade.trade_no}\n"
            f"物品：{order.item_name}\n"
            f"参考成交价：{format_price(result.trade.deal_price)}\n"
            "双方将收到私信通知，请自行确认后续交付方式。"
        )
    return (
        "报价成功\n"
        f"订单号：{order.order_no}\n"
        f"物品：{order.item_name}\n"
        f"方向：{order.side.label}\n"
        f"报价：{format_price(order.price)}\n"
        "状态：待成交"
    )


def render_cancel_result(result: OrderResult, order_no: str) -> str:
    if result.kind == "cancelled":
        return f"撤单成功\n订单号：{order_no}\n物品：{result.order.item_name}\n状态：已取消"
    if result.kind == "forbidden":
        return "只能撤销自己的订单。"
    if result.kind == "unavailable":
        return f"订单 {order_no} 已成交、已取消或已到期，无法撤销。"
    return f"未找到订单 {order_no}，请确认订单号是否正确。"


def render_cancel_all_result(count: int) -> str:
    if count:
        return f"已撤销你的 {count} 笔待成交订单。"
    return "你当前没有可撤销的待成交订单。"


def render_price_change_result(result: OrderResult, order_no: str) -> str:
    if result.kind == "matched":
        return (
            "改价成功并撮合成交\n"
            f"订单号：{order_no}\n"
            f"成交号：{result.trade.trade_no}\n"
            f"物品：{result.order.item_name}\n"
            f"新价格：{format_price(result.order.price)}\n"
            f"参考成交价：{format_price(result.trade.deal_price)}\n"
            "双方将收到私信通知，请自行确认后续交付方式。"
        )
    if result.kind == "price_updated":
        return (
            "改价成功\n"
            f"订单号：{order_no}\n"
            f"物品：{result.order.item_name}\n"
            f"新价格：{format_price(result.order.price)}\n"
            "订单到期时间不变，已重新参与撮合。"
        )
    if result.kind == "unchanged":
        return f"订单 {order_no} 当前已经是该价格，无需修改。"
    if result.kind == "forbidden":
        return "只能修改自己订单的价格。"
    if result.kind == "unavailable":
        return f"订单 {order_no} 已成交、已取消或已到期，无法修改价格。"
    return f"未找到订单 {order_no}，请确认订单号是否正确。"


def render_direct_deal_result(result: OrderResult, order_no: str) -> str:
    if result.kind == "matched":
        return (
            "成交成功\n"
            f"订单号：{order_no}\n"
            f"成交号：{result.trade.trade_no}\n"
            f"物品：{result.trade.item_name}\n"
            f"参考成交价：{format_price(result.trade.deal_price)}\n"
            "双方将收到已成交私信，请自行确认后续交付方式。"
        )
    if result.kind == "own_order":
        return "不能成交自己的订单。"
    if result.kind == "unavailable":
        return f"订单 {order_no} 已成交、已取消或已到期，无法直接成交。"
    return f"未找到订单 {order_no}，请确认订单号是否正确。"


def render_ai_daily_limit_message(limit: int) -> str:
    return f"你今天的 AI 解析次数已用完（每天最多 {limit} 次），请使用标准命令或明天再试。"


def render_ai_frozen_message(frozen_until: datetime) -> str:
    return (
        f"因无效输入过多，你的 AI 解析权限已冻结至 "
        f"{local_time(frozen_until):%Y-%m-%d %H:%M:%S}，期间仍可使用标准命令。"
    )


def render_open_limit_message(maximum: int) -> str:
    return (
        "本次报价未受理\n"
        f"当前群有效待成交订单已达到最大存量 {maximum} 笔。\n"
        "请等待订单成交、撤销或到期后再试；能立即撮合的报价不受此限制。"
    )


def render_limit_message(
    maximum: int, side: Side = Side.BUY, ttl_hours: int = 72
) -> str:
    direction = side.label
    other_direction = "出售" if side is Side.BUY else "收购"
    return (
        f"本次{direction}单未受理\n"
        f"你在本群最近 {ttl_hours} 小时内计入限额的{direction}单已达到 {maximum} 笔。\n"
        f"为避免集中{'收购' if side is Side.BUY else '出售'}，当前不能继续新增{direction}单。\n"
        f"已成交和待成交{direction}单均计入限额；取消待成交{direction}单，"
        f"或等待较早订单创建满 {ttl_hours} 小时后可释放名额。\n"
        f"{other_direction}和订单查询不受影响。"
    )


def render_order_list(
    orders: list[Order],
    now: datetime,
    max_chars: int = 2500,
    ttl_hours: int = 72,
    sheet_url: str | None = None,
    max_orders_per_side: int = 10,
) -> list[str]:
    table_hint = (
        f"完整实时订单请查看表格：{sheet_url}"
        if sheet_url
        else "完整实时订单请查看实时表格。"
    )
    if not orders:
        message = (
            "当前群内没有进行中的买单或卖单。\n"
            "下单格式：@跳蚤交易所 元旦卡 1500 收\n\n"
            f"{table_hint}"
        )
        return [f"实时订单表格：{sheet_url}\n\n{message}" if sheet_url else message]

    header = f"{ORDER_LIST_HEADER}\n查询时间：{local_time(now):%H:%M}"
    if sheet_url:
        header = f"实时订单表格：{sheet_url}\n{header}"
    blocks = _order_side_blocks(orders, now, max_orders_per_side)
    footer = (
        f"订单在创建 {ttl_hours} 小时后自动删除。下单格式：@跳蚤交易所 元旦卡 1500 收\n"
        f"买单和卖单各最多显示 {max_orders_per_side} 项，{table_hint}"
    )
    return _paginate_order_blocks(header, blocks, footer, max_chars)


def render_search_results(
    orders: list[Order],
    query: SearchQuery,
    now: datetime,
    max_chars: int = 2500,
    sheet_url: str | None = None,
    max_orders_per_side: int = 10,
) -> list[str]:
    conditions = []
    if query.item_name:
        conditions.append(f"物品：{query.item_name}")
    if query.side:
        conditions.append(f"方向：{query.side.label}")
    if query.min_price is not None:
        conditions.append(
            f"价格：{format_price(query.min_price)}-{format_price(query.max_price)}"
        )
    header = (
        f"跳蚤交易所 · 订单搜索\n筛选条件：{'，'.join(conditions) or '全部有效订单'}\n"
        f"查询时间：{local_time(now):%H:%M}"
    )
    if sheet_url:
        header = f"实时订单表格：{sheet_url}\n{header}"
    table_hint = (
        f"完整实时订单请查看表格：{sheet_url}"
        if sheet_url
        else "完整实时订单请查看实时表格。"
    )
    if not orders:
        return [f"{header}\n\n没有找到符合条件的有效订单。\n\n{table_hint}"]
    footer = (
        f"买单和卖单各最多显示 {max_orders_per_side} 项，{table_hint}\n"
        "搜索格式：搜索 [物品] [买/卖] [最低价]-[最高价]，条件均可省略。"
    )
    return _paginate_order_blocks(
        header,
        _order_side_blocks(orders, now, max_orders_per_side),
        footer,
        max_chars,
    )


def render_my_orders(
    orders: list[Order],
    trades: list[Trade],
    user_open_id: str,
    now: datetime,
    max_chars: int = 2500,
    recent_trade_limit: int = 10,
) -> list[str]:
    header = f"跳蚤交易所 · 我的订单\n查询时间：{local_time(now):%H:%M}"
    blocks = _order_side_blocks(orders, now)
    trade_lines = ["【最近成交】"]
    if not trades:
        trade_lines.append("当前无成交记录")
    for index, trade in enumerate(trades, 1):
        is_buyer = trade.buyer_open_id == user_open_id
        order_id = trade.buy_order_id if is_buyer else trade.sell_order_id
        order_no = f"{'B' if is_buyer else 'S'}{order_id:06d}"
        own_price = trade.buy_price if is_buyer else trade.sell_price
        trade_lines.append(
            f"{index}. {trade.trade_no}｜原订单 {order_no}｜{trade.item_name}｜"
            f"{'买' if is_buyer else '卖'}｜你的报价 {format_price(own_price)}｜"
            f"参考成交价 {format_price(trade.deal_price)}｜"
            f"{local_time(trade.created_at):%Y-%m-%d %H:%M:%S}"
        )
    blocks.append("\n".join(trade_lines))
    return _paginate_order_blocks(
        header,
        blocks,
        f"最近成交单最多显示 {recent_trade_limit} 笔。",
        max_chars,
    )


def _order_side_blocks(
    orders: list[Order], now: datetime, max_orders_per_side: int | None = None
) -> list[str]:
    blocks = []
    for side in (Side.BUY, Side.SELL):
        side_orders = sorted(
            (order for order in orders if order.side is side),
            key=lambda order: (
                -order.price if side is Side.BUY else order.price,
                order.created_at,
                order.id,
            ),
        )
        lines = ["【买单】" if side is Side.BUY else "【卖单】"]
        if not side_orders:
            lines.append("当前无有效订单")
        for index, order in enumerate(side_orders[:max_orders_per_side], 1):
            lines.append(
                f"{index}. {order.order_no}｜{order.item_name}｜{format_price(order.price)}｜"
                f"{order.user_display_name}｜剩余 {remaining_time(order, now)}"
            )
        blocks.append("\n".join(lines))
    return blocks


def _paginate_order_blocks(
    header: str, blocks: list[str], footer: str, max_chars: int
) -> list[str]:
    messages = []
    current = header
    for block in blocks:
        parts = _split_block(block, max_chars - len(header) - 2)
        for part in parts:
            if len(current) + len(part) + 2 > max_chars and current != header:
                messages.append(current)
                current = header
            current += "\n\n" + part
    messages.append(current)
    if len(messages[-1]) + len(footer) + 2 <= max_chars:
        messages[-1] += "\n\n" + footer
    else:
        messages.append(footer)
    return messages


def _split_block(block: str, max_chars: int) -> list[str]:
    if len(block) <= max_chars:
        return [block]
    parts = []
    current = ""
    for line in block.splitlines():
        if current and len(current) + len(line) + 1 > max_chars:
            parts.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        parts.append(current)
    return parts


def render_notification(task: NotificationTask) -> str:
    payload = task.payload
    if task.notification_type == "ORDER_EXPIRED":
        retention_hours = int(
            (
                datetime.fromisoformat(payload["expires_at"])
                - datetime.fromisoformat(payload["created_at"])
            ).total_seconds()
            // 3600
        )
        return (
            "跳蚤交易所 · 订单已到期\n\n"
            f"订单号：{payload['order_no']}\n"
            f"物品：{payload['item_name']}\n"
            f"方向：{'买' if payload['side'] == 'BUY' else '卖'}\n"
            f"报价：{format_price(Decimal(payload['price']))}\n"
            f"创建时间：{_payload_time(payload['created_at'])}\n"
            f"到期时间：{_payload_time(payload['expires_at'])}\n\n"
            f"该订单已保留 {retention_hours} 小时并自动删除，不再参与撮合。\n"
            "如需继续交易，请重新报价。"
        )
    return (
        "福利交易已成交\n\n"
        f"成交号：{payload['trade_no']}\n"
        f"物品：{payload['item_name']}\n"
        f"你的报价：{format_price(Decimal(payload['own_price']))}\n"
        f"对方报价：{format_price(Decimal(payload['other_price']))}\n"
        f"参考成交价：{format_price(Decimal(payload['deal_price']))}\n"
        f"对方群昵称：{payload['other_display_name']}\n"
        f"撮合时间：{_payload_time(payload['created_at'])}\n\n"
        "请双方自行确认交付方式。本机器人不处理支付、付款或物品交付。"
    )


def _payload_time(value: str) -> str:
    return f"{local_time(datetime.fromisoformat(value)):%Y-%m-%d %H:%M:%S}"


def render_market(
    orders: list[Order],
    trades: list[Trade],
    threshold: Decimal,
    max_buy_orders: int,
    max_sell_orders: int = 0,
    order_ttl_hours: int = 72,
) -> str:
    lines = [
        "福利跳蚤市场 · 实时盘口",
        f"价差阈值：{format_price(threshold)}%（价差百分比小于 {format_price(threshold)}% 才可成交）",
        f"买单上限：每用户每群每 {order_ttl_hours} 小时 {max_buy_orders} 笔（待成交＋已成交）",
        (
            f"卖单上限：每用户每群每 {order_ttl_hours} 小时 {max_sell_orders} 笔（待成交＋已成交）"
            if max_sell_orders > 0
            else "卖单上限：不限"
        ),
    ]
    grouped: dict[str, list[Order]] = defaultdict(list)
    for order in orders:
        grouped[order.item_name].append(order)
    if not grouped:
        lines.extend(["", "当前暂无有效报价"])
    for item_name in sorted(grouped):
        item_orders = grouped[item_name]
        buys = [order for order in item_orders if order.side is Side.BUY]
        sells = [order for order in item_orders if order.side is Side.SELL]
        lines.extend(["", f"物品：{item_name}"])
        lines.append(f"最高买价：{format_price(max(o.price for o in buys))}" if buys else "最高买价：—")
        lines.append(f"最低卖价：{format_price(min(o.price for o in sells))}" if sells else "最低卖价：—")
        lines.append(f"待成交买单：{len(buys)} 笔")
        lines.append(f"待成交卖单：{len(sells)} 笔")
        latest = next((trade for trade in trades if trade.item_name == item_name), None)
        if latest:
            lines.append(
                f"最近成交：{format_price(latest.deal_price)} · {local_time(latest.created_at):%H:%M}"
            )
    lines.extend(["", "下单格式：@跳蚤交易所 元旦卡 1500 收"])
    return "\n".join(lines)
