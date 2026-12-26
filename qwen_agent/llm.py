"""Клиент Qwen (DashScope, OpenAI-совместимый endpoint).

Поддерживает:
  * Alibaba Cloud DashScope (https://dashscope.aliyuncs.com/compatible-mode/v1)
  * любой совместимый шлюз (vLLM, Ollama c openai-мостом, ModelScope и т.п.)
  * стриминг текста и потоковую сборку tool_calls
Без внешних зависимостей — только urllib из stdlib.
"""

from __future__ import annotations

import json
import os
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-max"

_CONFIG_LOADED = False


def load_config_env() -> None:
    """Загружает ~/.config/qwen-agent/env (ключи API), если файл существует.

    Переменные окружения, заданные пользователем, имеют приоритет над файлом.
    Вызывается автоматически при старте приложения.
    """
    global _CONFIG_LOADED
    if _CONFIG_LOADED:
        return
    _CONFIG_LOADED = True
    path = os.path.expanduser(os.environ.get("QWEN_AGENT_ENV",
                                             "~/.config/qwen-agent/env"))
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[len("export "):]
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip().strip("'\"")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass  # конфиг опционален


def _api_key() -> str:
    load_config_env()
    return (
        os.environ.get("QWEN_API_KEY")
        or os.environ.get("DASHSCOPE_API_KEY")
        or ""
    )


@dataclass
class ToolCall:
    """Один вызов инструмента из ответа модели."""
    id: str
    name: str
    arguments: str  # raw JSON string

    def args_dict(self) -> dict[str, Any]:
        try:
            return json.loads(self.arguments or "{}")
        except json.JSONDecodeError:
            return {}


@dataclass
class ChatResponse:
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = ""


class QwenClient:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        temperature: float = 0.3,
        timeout: int = 120,
    ) -> None:
        self.model = model
        load_config_env()  # ~/.config/qwen-agent/env (QWEN_BASE_URL/QWEN_MODEL/ключ)
        self.api_key = api_key or _api_key()
        self.base_url = (base_url or os.environ.get("QWEN_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.temperature = temperature
        self.timeout = timeout

    # ------------------------------------------------------------------ #

    def _request(self, payload: dict[str, Any], stream: bool):
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
                "Accept": "text/event-stream" if stream else "application/json",
            },
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=self.timeout)

    # ------------------------------------------------------------------ #

    def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: Optional[list[dict[str, Any]]] = None,
        on_delta: Optional[Callable[[str], None]] = None,
    ) -> ChatResponse:
        """Стриминговый запрос. Возвращает собранный ответ целиком."""
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["parallel_tool_calls"] = True

        resp = self._request(payload, stream=True)

        content_parts: list[str] = []
        # собираем tool_calls по индексам (стриминг отдаёт их кусками)
        tc_acc: dict[int, dict[str, str]] = {}
        finish_reason = ""

        for raw in resp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[len("data:"):].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            choices = chunk.get("choices") or []
            if not choices:
                continue
            ch = choices[0]
            delta = ch.get("delta") or {}
            if ch.get("finish_reason"):
                finish_reason = ch["finish_reason"]
            text = delta.get("content")
            if text:
                content_parts.append(text)
                if on_delta:
                    on_delta(text)
            for tcd in delta.get("tool_calls") or []:
                idx = tcd.get("index", 0)
                slot = tc_acc.setdefault(idx, {"id": "", "name": "", "args": ""})
                if tcd.get("id"):
                    slot["id"] = tcd["id"]
                fn = tcd.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]

        tool_calls = [
            ToolCall(id=s["id"] or f"call_{i}", name=s["name"], arguments=s["args"])
            for i, s in sorted(tc_acc.items())
            if s["name"]
        ]
        return ChatResponse(
            content="".join(content_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason or ("tool_calls" if tool_calls else "stop"),
        )

    def complete(self, prompt: str, system: str = "") -> str:
        """Одноразовый неструмируемый запрос (для фоновых задач, например
        авто-анализа ошибок)."""
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        msgs.append({"role": "user", "content": prompt})
        return self.chat_stream(msgs).content
