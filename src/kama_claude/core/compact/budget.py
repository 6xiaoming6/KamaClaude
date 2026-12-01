from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from kama_claude.core.tools.files import MAX_OUTPUT_BYTES, MAX_OUTPUT_LINES

_OUTPUT_MARKER = "[kama: tool output truncated; full output: "
ARCHIVED_RESULT_MARKER = "[kama: archived tool result] "


# 按 JSON 内容保守估算 token，中文等非 ASCII 字符不套用字符数除以四
def estimate_tokens(value: Any) -> int:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    ascii_count = sum(ord(char) < 128 for char in text)
    return math.ceil(ascii_count / 4) + len(text) - ascii_count


# 将系统提示、消息和工具定义一起计入本次请求预算
def estimate_request(
    system: str, messages: list[dict[str, Any]], tool_schemas: list[dict[str, Any]],
) -> int:
    return estimate_tokens({"system": system, "messages": messages, "tools": tool_schemas}) + (
        16 + 8 * len(messages) + 8 * len(tool_schemas)
    )


# 全文落盘成功后才允许把短版本放进上下文，已有归档不覆盖
def _archive_output(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.read_bytes() != text.encode("utf-8"):
            raise OSError(f"archived tool output changed: {path}")
        return
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="",
            dir=path.parent, prefix=".output-", delete=False,
        ) as file:
            temporary = file.name
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and os.path.exists(temporary):
            os.unlink(temporary)


# 根据调用 ID 与全文生成归档位置，重复整理复用相同全文。
def archive_tool_output(tool_id: str, text: str, outputs_dir: Path) -> Path:
    digest = hashlib.sha256((tool_id + "\0" + text).encode("utf-8")).hexdigest()
    path = outputs_dir.resolve() / f"{digest}.txt"
    _archive_output(path, text)
    return path


# 核对归档短记录或旧头尾预览，返回真实全文；原始正文返回 None
def read_archived_output(text: str, tool_id: str) -> tuple[str, Path] | None:
    if text.startswith(ARCHIVED_RESULT_MARKER):
        try:
            record = json.loads(text[len(ARCHIVED_RESULT_MARKER):])
        except ValueError:
            return None
        if not isinstance(record, dict) or record.get("call") != tool_id:
            return None
        if not isinstance(record.get("path"), str):
            return None
        path = Path(record["path"])
        if not re.fullmatch(r"[0-9a-f]{64}\.txt", path.name):
            return None
        original = path.read_bytes().decode("utf-8")
        digest = hashlib.sha256((tool_id + "\0" + original).encode("utf-8")).hexdigest()
        if digest != path.stem:
            raise OSError(f"archived tool output changed: {path}")
        return original, path
    pattern = re.escape(_OUTPUT_MARKER) + r"(.+); (\d+) chars omitted\]"
    for match in re.finditer(pattern, text):
        path = Path(match.group(1))
        if not re.fullmatch(r"[0-9a-f]{64}\.txt", path.name):
            continue
        # 引用的全文丢失就明确报错，不把预览再次归档成所谓全文
        original = path.read_bytes().decode("utf-8")
        digest = hashlib.sha256((tool_id + "\0" + original).encode("utf-8")).hexdigest()
        if digest != path.stem:
            continue
        head = text[:match.start()].removesuffix("\n")
        tail = text[match.end():].removeprefix("\n")
        kept = len(head) + len(tail)
        if (
            len(head) == (kept + 1) // 2 and len(tail) == kept // 2
            and head == original[:len(head)]
            and tail == (original[-len(tail):] if tail else "")
            and len(original) - kept == int(match.group(2))
        ):
            return original, path
    return None


# 先归档，再为末尾提示预留一行和字节空间；裁剪后的正文始终是原文前缀。
def preview_tool_output(
    text: str, tool_id: str, outputs_dir: Path | None, *, from_history: bool = False,
) -> str:
    raw = text.encode("utf-8")
    total_lines = text.count("\n") + int(bool(text) and not text.endswith("\n"))
    if len(raw) <= MAX_OUTPUT_BYTES and total_lines <= MAX_OUTPUT_LINES:
        return text
    if from_history and read_archived_output(text, tool_id) is not None:
        return text
    if outputs_dir is not None:
        location = str(archive_tool_output(tool_id, text, outputs_dir))
    elif from_history:
        location = "original session history"
    else:
        raise OSError("tool output archive directory unavailable")

    marker = f"{_OUTPUT_MARKER}{location}; "
    # 用全文的计数预留空间，实际省略数量写在最后。
    reserved = f"\n{marker}{total_lines} lines, {len(raw)} bytes omitted]"
    byte_limit = MAX_OUTPUT_BYTES - len(reserved.encode("utf-8"))
    if byte_limit < 0:
        raise OSError("tool output archive path exceeds the preview budget")
    parts = raw[:byte_limit].split(b"\n", MAX_OUTPUT_LINES - 1)
    if len(parts) == MAX_OUTPUT_LINES:
        parts[-1] = b""  # 最后一行留给提示。
    prefix = b"\n".join(parts).decode("utf-8", errors="ignore").removesuffix("\r")
    kept_lines = prefix.count("\n") + int(bool(prefix) and not prefix.endswith("\n"))
    omitted_lines = total_lines - kept_lines
    omitted_bytes = len(raw) - len(prefix.encode("utf-8"))
    separator = "\n" if prefix and not prefix.endswith("\n") else ""
    return f"{prefix}{separator}{marker}{omitted_lines} lines, {omitted_bytes} bytes omitted]"


# 旧会话从完整历史导入时也使用同一规则，不改原消息。
def truncate_tool_results(
    messages: list[dict[str, Any]],
    *,
    outputs_dir: Path | None = None,
) -> list[dict[str, Any]]:
    result = []
    for msg in messages:
        content = msg.get("content")
        if msg.get("role") != "user" or not isinstance(content, list):
            result.append(msg)
            continue
        blocks = []
        for block in content:
            text = block.get("content")
            if block.get("type") == "tool_result" and isinstance(text, str):
                preview = preview_tool_output(
                    text, str(block.get("tool_use_id", "")), outputs_dir, from_history=True,
                )
                if preview != text:
                    block = {**block, "content": preview}
            blocks.append(block)
        result.append({**msg, "content": blocks})
    return result
