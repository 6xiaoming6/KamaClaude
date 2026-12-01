from __future__ import annotations

from pathlib import Path

import pytest

from kama_claude.core.compact import budget
from kama_claude.core.compact.budget import preview_tool_output, truncate_tool_results
from kama_claude.core.tools.files import MAX_OUTPUT_BYTES, MAX_OUTPUT_LINES


def _make_tool_result_msg(content: str) -> dict:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "id1", "content": content}],
    }


@pytest.mark.parametrize(
    "text",
    ["x" * MAX_OUTPUT_BYTES, "x\n" * MAX_OUTPUT_LINES, ""],
    ids=["byte-limit", "line-limit", "empty"],
)
def test_tool_result_at_limit_is_untouched(text: str) -> None:
    messages = [_make_tool_result_msg(text)]
    assert truncate_tool_results(messages) == messages


def test_line_limit_keeps_only_the_prefix_and_reports_omission() -> None:
    text = "y\r\n" * MAX_OUTPUT_LINES + "TAIL"
    result = truncate_tool_results([_make_tool_result_msg(text)])[0]["content"][0]["content"]
    prefix = "y\r\n" * (MAX_OUTPUT_LINES - 1)
    assert result.startswith(prefix + "[kama: tool output truncated")
    assert result.endswith("2 lines, 7 bytes omitted]")
    assert len(result.splitlines()) == MAX_OUTPUT_LINES
    assert "TAIL" not in result


def test_byte_limit_uses_utf8_and_reserves_space_for_notice(tmp_path: Path) -> None:
    text = "中" * 20_000 + "\nTAIL"
    result = preview_tool_output(text, "id1", tmp_path)
    prefix, marker = result.split("\n", 1)
    omitted_bytes = len(text.encode("utf-8")) - len(prefix.encode("utf-8"))
    assert text.startswith(prefix) and prefix and "\ufffd" not in prefix
    assert marker.endswith(f"1 lines, {omitted_bytes} bytes omitted]")
    assert 0 <= MAX_OUTPUT_BYTES - len(result.encode("utf-8")) <= 6
    assert "TAIL" not in result


def test_other_messages_and_blocks_are_not_truncated() -> None:
    text = "a" * 60_000
    messages = [
        {"role": "assistant", "content": text},
        {"role": "user", "content": [{"type": "text", "text": text}]},
    ]
    assert truncate_tool_results(messages) == messages


def test_multiple_tool_results_independent() -> None:
    msg = _make_tool_result_msg("x" * 60_000)
    msg["content"].insert(0, {"type": "tool_result", "tool_use_id": "short", "content": "short"})
    blocks = truncate_tool_results([msg])[0]["content"]
    assert blocks[0]["content"] == "short"
    assert "bytes omitted" in blocks[1]["content"]


def test_estimate_counts_unicode_system_and_schemas() -> None:
    from kama_claude.core.compact.budget import estimate_request, estimate_tokens

    assert estimate_tokens("中" * 400) > estimate_tokens("x" * 400) * 3
    base = estimate_request("", [], [])
    assert estimate_request("约定" * 400, [], []) > base + 700
    assert estimate_request("", [], [{"description": "工具" * 400}]) > base + 700


# 归档保留完整 UTF-8 正文及 CRLF，重复处理不会覆盖原文。
def test_archive_is_lossless_and_idempotent(tmp_path: Path) -> None:
    text = "HEAD\r\n" + "中" * 20_000 + "\r\nERROR AT END"
    original = [_make_tool_result_msg(text)]
    first = truncate_tool_results(original, outputs_dir=tmp_path)
    preview = first[0]["content"][0]["content"]
    assert preview.startswith("HEAD\r\n") and "ERROR AT END" not in preview
    archived = list(tmp_path.glob("*.txt"))
    assert len(archived) == 1 and archived[0].read_bytes() == text.encode("utf-8")
    assert str(archived[0]) in preview
    assert truncate_tool_results(first, outputs_dir=tmp_path) == first
    assert archived[0].read_bytes() == text.encode("utf-8")
    assert original[0]["content"][0]["content"] == text


# 原子替换失败时保留原文及调用状态，不输出指向不存在文件的提示。
def test_archive_replace_failure_keeps_original(tmp_path: Path, monkeypatch) -> None:
    def fail_replace(*args) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(budget.os, "replace", fail_replace)
    messages = [_make_tool_result_msg("x" * 60_000)]
    with pytest.raises(OSError, match="disk full"):
        truncate_tool_results(messages, outputs_dir=tmp_path)
    assert messages[0]["content"][0]["content"] == "x" * 60_000
    assert not list(tmp_path.iterdir())


# 已保存的旧版头尾预览仍能识别；原文件丢失时不把预览归档为全文。
def test_legacy_preview_with_missing_archive_is_reported(tmp_path: Path) -> None:
    original = "中" * 24_000
    archive = budget.archive_tool_output("id1", original, tmp_path)
    old_marker = f"\n[kama: tool output truncated; full output: {archive}; 4000 chars omitted]\n"
    preview = original[:10_000] + old_marker + original[-10_000:]
    messages = [_make_tool_result_msg(preview)]
    assert truncate_tool_results(messages, outputs_dir=tmp_path) == messages
    archive.unlink()
    with pytest.raises(FileNotFoundError):
        truncate_tool_results(messages, outputs_dir=tmp_path)
    assert not list(tmp_path.glob("*.txt"))
