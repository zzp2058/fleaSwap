"""读取并校验 TOML 配置及飞书密钥。"""

from __future__ import annotations

import math
import os
import tomllib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping


_MISSING = object()


@dataclass(frozen=True)
class Config:
    app_id: str
    app_secret: str
    group_chat_id: str
    match_price_threshold: Decimal
    max_buy_orders_per_user: int
    bot_name: str = "跳蚤交易所"
    max_sell_orders_per_user: int = 0
    max_open_orders: int = 100
    order_ttl_hours: int = 72
    deal_price_mode: str = "midpoint"
    database_path: Path = Path("data/flea.db")
    log_level: str = "INFO"
    metrics_interval_seconds: float = 60
    display_name_refresh_seconds: float = 300
    message_queue_size: int = 500
    message_workers: int = 4
    ai_queue_size: int = 100
    ai_workers: int = 2
    max_message_length: int = 200
    notification_max_attempts: int = 5
    notification_retry_base_seconds: float = 2
    notification_retry_max_seconds: float = 300
    notification_poll_interval_seconds: float = 1
    expiry_scan_interval_seconds: float = 60
    market_refresh_debounce_seconds: float = 1
    sheet_refresh_interval_seconds: float = 60
    order_list_max_chars: int = 2500
    order_list_max_orders_per_side: int = 10
    ai_enabled: bool = False
    ai_url: str = "https://api.openai.com/v1/chat/completions"
    ai_api_key: str = ""
    ai_model: str = "gpt-4o-mini"
    ai_max_input_length: int = 50
    ai_daily_limit: int = 20
    ai_invalid_input_limit: int = 5
    ai_freeze_hours: int = 24
    ai_timeout_seconds: float = 10

    @classmethod
    def load(
        cls, path: str | Path = "config.toml", env: Mapping[str, str] | None = None
    ) -> "Config":
        config_path = Path(path)
        values = os.environ if env is None else env
        try:
            with config_path.open("rb") as file:
                data = tomllib.load(file)
        except FileNotFoundError as exc:
            raise ValueError(f"配置文件不存在：{config_path}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"TOML 配置格式错误：{exc}") from exc

        app_secret = values.get("FEISHU_APP_SECRET", "").strip()
        if not app_secret:
            raise ValueError("缺少必填环境变量：FEISHU_APP_SECRET")

        database_value = _string(data, "database", "path")
        database_path = Path(database_value)
        if not database_path.is_absolute():
            database_path = config_path.parent / database_path

        deal_price_mode = _string(data, "matching", "deal_price_mode")
        if deal_price_mode not in {"midpoint", "buy", "sell", "resting"}:
            raise ValueError("matching.deal_price_mode 仅支持 midpoint、buy、sell、resting")
        log_level = _string(data, "logging", "level").upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("logging.level 配置无效")
        ai_enabled = _boolean(data, "ai", "enabled", False)
        ai_url = _optional_string(data, "ai", "url", "https://api.openai.com/v1/chat/completions")
        ai_api_key = _optional_string(data, "ai", "api_key")
        ai_model = _optional_string(data, "ai", "model", "gpt-4o-mini")
        if ai_enabled and not all((ai_url, ai_api_key, ai_model)):
            raise ValueError("启用 AI 时，ai.url、ai.api_key、ai.model 均必须是非空字符串")

        return cls(
            app_id=_string(data, "feishu", "app_id"),
            app_secret=app_secret,
            group_chat_id=_string(data, "feishu", "group_chat_id"),
            bot_name=_string(data, "feishu", "bot_name", "跳蚤交易所"),
            match_price_threshold=_decimal(data, "matching", "price_threshold"),
            max_buy_orders_per_user=_integer(data, "orders", "max_buy_orders_per_user"),
            max_sell_orders_per_user=_integer(
                data, "orders", "max_sell_orders_per_user", 0, minimum=0
            ),
            max_open_orders=_integer(data, "orders", "max_open_orders", 100),
            order_ttl_hours=_integer(data, "orders", "ttl_hours", 72),
            deal_price_mode=deal_price_mode,
            database_path=database_path,
            log_level=log_level,
            metrics_interval_seconds=_number(data, "logging", "metrics_interval_seconds", 60),
            display_name_refresh_seconds=_number(
                data, "feishu", "display_name_refresh_seconds", 300
            ),
            message_queue_size=_integer(data, "concurrency", "message_queue_size", 500),
            message_workers=_integer(data, "concurrency", "message_workers", 4),
            ai_queue_size=_integer(data, "concurrency", "ai_queue_size", 100),
            ai_workers=_integer(data, "concurrency", "ai_workers", 2),
            max_message_length=_integer(data, "orders", "max_message_length", 200),
            notification_max_attempts=_integer(data, "notifications", "max_attempts", 5),
            notification_retry_base_seconds=_number(
                data, "notifications", "retry_base_seconds", 2
            ),
            notification_retry_max_seconds=_number(
                data, "notifications", "retry_max_seconds", 300
            ),
            notification_poll_interval_seconds=_number(
                data, "notifications", "poll_interval_seconds", 1
            ),
            expiry_scan_interval_seconds=_number(data, "expiry", "scan_interval_seconds", 60),
            market_refresh_debounce_seconds=_number(
                data, "market", "refresh_debounce_seconds", 1
            ),
            sheet_refresh_interval_seconds=_number(
                data, "sheet", "refresh_interval_seconds", 60
            ),
            order_list_max_chars=_integer(data, "order_list", "max_chars", 2500),
            order_list_max_orders_per_side=_integer(
                data, "order_list", "max_orders_per_side", 10
            ),
            ai_enabled=ai_enabled,
            ai_url=ai_url,
            ai_api_key=ai_api_key,
            ai_model=ai_model,
            ai_max_input_length=_integer(data, "ai", "max_input_length", 50),
            ai_daily_limit=_integer(data, "ai", "daily_limit", 20),
            ai_invalid_input_limit=_integer(data, "ai", "invalid_input_limit", 5),
            ai_freeze_hours=_integer(data, "ai", "freeze_hours", 24),
            ai_timeout_seconds=_number(data, "ai", "timeout_seconds", 10),
        )


def _value(data: dict[str, Any], section: str, key: str, default: Any = _MISSING) -> Any:
    table = data.get(section)
    if not isinstance(table, dict):
        if default is not _MISSING:
            return default
        raise ValueError(f"缺少配置分组：[{section}]")
    value = table.get(key, default)
    if value is _MISSING:
        raise ValueError(f"缺少配置项：{section}.{key}")
    return value


def _string(data: dict[str, Any], section: str, key: str, default: Any = _MISSING) -> str:
    value = _value(data, section, key, default)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{section}.{key} 必须是非空字符串")
    return value.strip()


def _optional_string(
    data: dict[str, Any], section: str, key: str, default: str = ""
) -> str:
    value = _value(data, section, key, default)
    if not isinstance(value, str):
        raise ValueError(f"{section}.{key} 必须是字符串")
    return value.strip()


def _boolean(data: dict[str, Any], section: str, key: str, default: Any = _MISSING) -> bool:
    value = _value(data, section, key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{section}.{key} 必须是布尔值")
    return value


def _integer(
    data: dict[str, Any], section: str, key: str, default: Any = _MISSING, minimum: int = 1
) -> int:
    value = _value(data, section, key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{section}.{key} 必须是大于等于 {minimum} 的整数")
    return value


def _number(data: dict[str, Any], section: str, key: str, default: Any = _MISSING) -> float:
    value = _value(data, section, key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{section}.{key} 必须是正数")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{section}.{key} 必须是正数")
    return number


def _decimal(data: dict[str, Any], section: str, key: str) -> Decimal:
    value = _value(data, section, key)
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f"{section}.{key} 必须是正数")
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"{section}.{key} 必须是正数") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{section}.{key} 必须是正数")
    return number
