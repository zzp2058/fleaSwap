"""提供可配置滚动窗口与买卖单限额判断。"""

from datetime import datetime, timedelta


def rolling_window_start(now: datetime, window_hours: int = 72) -> datetime:
    return now - timedelta(hours=window_hours)


def limit_reached(current_count: int, maximum: int) -> bool:
    return current_count >= maximum
