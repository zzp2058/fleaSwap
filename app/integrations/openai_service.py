"""通过 OpenAI 兼容接口将自然语言转换为现有标准命令。"""

from __future__ import annotations

import json
import logging
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ..config import Config
from ..domain.parser import (
    parse_order_command,
    parse_price_change_command,
    parse_quote,
    parse_search_command,
)


logger = logging.getLogger(__name__)


class OpenAICommandParser:
    def __init__(self, config: Config):
        self.config = config

    def parse(self, text: str) -> str | None:
        if len(text) > self.config.ai_max_input_length:
            return None
        prefix = f"@{self.config.bot_name}"
        prompt = (
            f"你是{self.config.bot_name}命令转换器。将用户输入转换为一条标准命令，只输出命令，"
            "不要解释或使用 Markdown。支持以下格式：\n"
            f"{prefix} 物品名称 价格 买\n"
            f"{prefix} 物品名称 价格 卖\n"
            f"{prefix} 我的订单\n"
            f"{prefix} 撤销 B000001\n"
            f"{prefix} 撤销所有订单\n"
            f"{prefix} 成交 S000001\n"
            f"{prefix} 修改价格 B000001 1200\n"
            f"{prefix} 搜索 元旦卡 买 1000-1500\n"
            f"{prefix}（查询全群订单）\n"
            "收和买都表示买，出和卖都表示卖。物品名称不能包含空格，价格最多两位小数。"
            "无法确定用户意图或缺少必要信息时只输出 INVALID。"
        )
        request = Request(
            self.config.ai_url,
            data=json.dumps(
                {
                    "model": self.config.ai_model,
                    "messages": [
                        {"role": "system", "content": prompt},
                        {"role": "user", "content": text},
                    ],
                    "temperature": 0,
                    "max_tokens": 80,
                },
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.config.ai_api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.config.ai_timeout_seconds) as response:
                payload = json.loads(response.read())
            content = payload["choices"][0]["message"]["content"]
        except HTTPError as exc:
            if exc.code == 429:
                logger.warning("AI 接口限流 model=%s", self.config.ai_model)
            raise RuntimeError("OpenAI 接口未返回有效响应") from exc
        except (URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError) as exc:
            raise RuntimeError("OpenAI 接口未返回有效响应") from exc
        if not isinstance(content, str):
            return None
        return self._validate(content.strip())

    def _validate(self, content: str) -> str | None:
        prefix = f"@{self.config.bot_name}"
        if content != prefix and not content.startswith(f"{prefix} "):
            return None
        command = content[len(prefix) :].strip()
        if not command or command in {"我的订单", "撤销所有订单"}:
            return command
        if parse_order_command(command):
            return command
        try:
            if parse_price_change_command(command) or parse_search_command(command):
                return command
            parse_quote(command)
        except ValueError:
            return None
        return command
