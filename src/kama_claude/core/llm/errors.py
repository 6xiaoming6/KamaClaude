from __future__ import annotations

import re
from typing import Any

_CONTEXT_CODES = {"context_length_exceeded", "context_window_exceeded", "prompt_too_long"}
_CONTEXT_MESSAGE = re.compile(
    r"maximum context (?:length|window)|"
    r"context (?:window|length) (?:(?:is|was|has been) )?exceeded|"
    r"exceed(?:s|ed)? (?:the |its )?(?:model's )?(?:maximum |max )?context (?:length|window)|"
    r"prompt (?:is )?too long",
    re.IGNORECASE,
)


class ContextWindowExceeded(Exception):
    def __init__(self, *, recoverable: bool = True) -> None:
        super().__init__("context_window_exceeded")
        self.recoverable = recoverable


def is_context_window_error(error: Exception) -> bool:
    if isinstance(error, ContextWindowExceeded):
        return True
    # 同样的 HTTP 400 也可能是 Schema 或工具参数错误，只匹配明确的超限信号。
    if getattr(error, "status_code", None) not in (400, 413, 422):
        return False
    body: Any = getattr(error, "body", None)
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        body = body["error"]
    if isinstance(body, dict):
        codes = (body.get("code"), body.get("type"))
        if any(isinstance(code, str) and code in _CONTEXT_CODES for code in codes):
            return True
        message = body.get("message")
        if isinstance(message, str):
            return bool(_CONTEXT_MESSAGE.search(message))
    return bool(_CONTEXT_MESSAGE.search(str(error)))
