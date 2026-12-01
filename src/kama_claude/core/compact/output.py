from __future__ import annotations

from pathlib import Path

from kama_claude.core.compact.budget import preview_tool_output
from kama_claude.core.tools.base import ToolResult


class ToolOutputPreparer:
    # 仅在工具结果入口处理一次；不扫描或重新裁剪已进入工作历史的旧结果。
    def __init__(self, run_path: Path | None) -> None:
        self._outputs = run_path / "outputs" if run_path is not None else None

    def prepare(self, tool_id: str, result: ToolResult) -> str | list[dict[str, object]]:
        content = result.message_content()
        if result.preserve_in_context:
            return content
        preview = preview_tool_output(result.content, tool_id, self._outputs)
        if isinstance(content, str):
            return preview
        # message_content 将正文放在第一块，后续图片与工具引用保持原样。
        content[0]["text"] = preview
        return content
