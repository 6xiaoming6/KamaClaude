from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kama_claude.core.checkpoint.checkpoint import CheckpointError
from kama_claude.core.compact.budget import archive_tool_output
from kama_claude.core.compact.estimator import TokenCounter, TokenEstimator
from kama_claude.core.compact.history import (
    SUMMARY_ACK,
    SUMMARY_MARKER,
    is_user_request,
    split_history,
    validate_pairs,
)
from kama_claude.core.config import CompactionConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.errors import ContextWindowExceeded
from kama_claude.core.run_budget import BudgetExceeded

if TYPE_CHECKING:
    from kama_claude.core.llm.base import LLMProvider

logger = logging.getLogger(__name__)
_OVERFLOW_SUMMARY_ATTEMPTS = 3
_COMPACT_PROMPT = """Generate a historical handoff summary, not a new business answer.
Do not call any tools. Summarize ONLY the old records specified below; the recent
records will be retained verbatim and are supplied for understanding corrections.
Merge any earlier summary into ONE updated summary. Preserve user corrections,
constraints, evidence, failures and uncertainty; never present unknown outcomes as success.
Use these six Markdown sections:
## 1. Goal and constraints
## 2. Completed work and evidence
## 3. Current file state
## 4. Important decisions
## 5. Unfinished work and uncertain outcomes
## 6. Key paths and continuation entry points
Do not include credentials or raw chain of thought.
Use concise bullets and keep only facts needed to continue the task. Refer to file
paths and relevant locations instead of copying source files, logs or long command output.
Merge repeated facts; retain concrete constraints, evidence, blockers and next actions.
Complete all six sections and stop naturally; do not fill the available output budget.
"""


@dataclass
class CompactionResult:
    messages: list[dict[str, Any]]
    original_token_estimate: int
    remaining_token_estimate: int
    summary_text: str = ""
    summary_tokens: int = 0
    compacted: bool = False
    reason: str = ""
    applied_stages: list[str] = field(default_factory=list)
    llm_used: bool = False
    preserved_messages: int = 0


# 可读副本不是恢复来源；权威检查点已提交后，导出失败只记录日志。
def write_summary(directory: Path, summary: str) -> None:
    try:
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S_%f")
        (directory / f"summary_{stamp}.md").write_text(summary, encoding="utf-8")
    except OSError:
        logger.exception("cannot export summary after checkpoint commit")


def _overflow_records(
    old: list[dict[str, Any]], outputs_dir: Path | None,
) -> list[dict[str, Any]]:
    # 应急摘要使用临时文本投影，不会把旧工具调用重放给 API。
    records = []
    for message in old:
        content = message.get("content")
        if isinstance(content, list):
            blocks = []
            for block in content:
                kind = block.get("type")
                if kind in ("thinking", "redacted_thinking"):
                    continue
                if kind == "image":
                    blocks.append({"type": "text", "text": "[Image omitted from summary input]"})
                    continue
                if kind == "tool_result":
                    body = block.get("content", "")
                    if isinstance(body, list):
                        body = json.dumps([
                            part for part in body if part.get("type") in ("text", "tool_reference")
                        ], ensure_ascii=False)
                    if isinstance(body, str) and len(body) > 1024:
                        location = "conversation history"
                        if outputs_dir is not None:
                            location = str(archive_tool_output(
                                str(block.get("tool_use_id", "")), body, outputs_dir,
                            ))
                        body = body[:1024] + f"\n[Earlier tool result continued in {location}]"
                    block = {**block, "content": body}
                blocks.append(block)
            content = blocks
        records.append({"role": message["role"], "content": content})
    return records


def _overflow_summary_requests(
    records: list[dict[str, Any]], prefix: list[dict[str, Any]], instruction: str,
) -> Iterator[list[dict[str, Any]]]:
    original_count = len(records)
    for _ in range(_OVERFLOW_SUMMARY_ATTEMPTS):
        if not records:
            return
        # 被省略的早期记录仍在完整会话历史里，摘要不能把它们当作已核实的内容。
        omitted = original_count - len(records)
        content = (
            instruction
            + "\nAll records below are old. Recent originals are kept outside this request. "
            + f"{omitted} oldest records were omitted to fit; do not infer their contents. "
            + "Preserve archive paths that matter for continuing the task."
            + "\nOLD RECORDS:\n"
            + json.dumps(records, ensure_ascii=False, separators=(",", ":"))
        )
        yield [*prefix, {"role": "user", "content": content}]
        records = _without_oldest_exchange(records)


def _without_oldest_exchange(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # 优先移除一个完整轮次，单轮过长时保留其目标，只移除最旧的完整工具交互。
    next_turn = next((i for i in range(1, len(records)) if is_user_request(records[i])), None)
    if next_turn is not None:
        return records[next_turn:]
    replies = [i for i, record in enumerate(records) if record["role"] == "assistant"]
    if replies:
        next_reply = replies[1] if len(replies) > 1 else len(records)
        return [*records[:replies[0]], *records[next_reply:]]
    return []


class Compactor:
    # 只生成候选，不改 Context、不保存检查点、不重新整理旧工具结果。
    def __init__(
        self, config: CompactionConfig | None = None, estimator: TokenEstimator | None = None,
    ) -> None:
        self._config = config or CompactionConfig()
        self._estimator = estimator or TokenEstimator()

    async def prepare_context(
        self, messages: list[dict[str, Any]], provider: LLMProvider | None = None, *,
        system: str = "", tool_schemas: list[dict[str, Any]] | None = None,
        context_messages: list[dict[str, Any]] | None = None,
        focus: str = "", manual: bool = False,
        provider_factory: Callable[[], LLMProvider] | None = None,
    ) -> CompactionResult:
        schemas = tool_schemas or []
        prefix = context_messages or []
        request = [*prefix, *messages]
        counter = self._estimator.select(system, request, schemas)
        before = counter.raw_request(system, request, schemas)
        result = CompactionResult(messages, before, before)
        threshold = self._config.auto_threshold or (0.8 if manual else 0.0)
        if not threshold:
            result.reason = "auto_disabled"
            return result
        trigger = int(self._config.context_window_tokens * threshold)
        if counter.request(system, request, schemas) < trigger:
            result.reason = "below_threshold"
            return result
        # 延迟创建 SDK，未达阈值时 /compact 无需凭证或模型请求。
        if provider is None and provider_factory is not None:
            try:
                provider = provider_factory()
            except (CheckpointError, BudgetExceeded):
                raise
            except (Exception, SystemExit):
                logger.exception("cannot create summary provider")
                result.reason = "provider_unavailable"
                return result
        if provider is None:
            result.reason = "provider_unavailable"
            return result
        return await self.compact_messages(
            messages, provider, focus, system=system, tool_schemas=schemas,
            context_messages=prefix, counter=counter,
        )

    # 摘要请求复用原请求前缀，仅追加指令；原消息不会被 JSON 重新包装。
    async def compact_messages(
        self, messages: list[dict[str, Any]], provider: LLMProvider, focus: str = "", *,
        system: str = "", tool_schemas: list[dict[str, Any]] | None = None,
        context_messages: list[dict[str, Any]] | None = None,
        counter: TokenCounter | None = None,
        overflow: bool = False,
        outputs_dir: Path | None = None,
    ) -> CompactionResult:
        schemas = tool_schemas or []
        prefix = context_messages or []
        request = [*prefix, *messages]
        counter = counter or self._estimator.select(system, request, schemas)
        before = counter.raw_request(system, request, schemas)
        unchanged = CompactionResult(messages, before, before)
        if not validate_pairs(messages):
            unchanged.reason = "incomplete_tool_batch"
            return unchanged
        native_names = {str(s["name"]) for s in schemas if s.get("defer_loading")}
        # 固定前缀按真实估算占用扣除，近期额度不能挤掉摘要和下一次输出空间。
        fixed_tokens = counter.raw_request(system, prefix, schemas)
        recent_budget = min(
            self._config.recent_token_budget,
            self._config.input_limit - fixed_tokens - self._config.summary_max_tokens,
        )
        if recent_budget <= 0:
            unchanged.reason = "required_context_too_large"
            return unchanged
        try:
            old, recent = split_history(
                messages, self._config.keep_recent_turns, recent_budget,
                counter, mcp_names=native_names, require_old=overflow,
            )
        except ValueError as exc:
            unchanged.reason = str(exc)
            return unchanged
        if not old:
            unchanged.reason = "no_old_history"
            return unchanged
        if counter.raw_request(system, [*prefix, *recent], schemas) >= self._config.input_limit:
            unchanged.reason = "required_context_too_large"
            return unchanged
        # old 可能排除了保留的当前请求：用原始消息序号准确指明范围。
        old_ids = {id(message) for message in old}
        ranges = [str(i + 1) for i, message in enumerate(messages) if id(message) in old_ids]
        # 目标长度是软约束，与 API 强制截断线分开；小额度配置也保留收尾余量。
        target_tokens = self._config.summary_target_for(counter.count(old))
        instruction = (
            _COMPACT_PROMPT + f"\nAim for about {target_tokens} tokens or fewer; "
            "this is a soft target. Use more only to preserve essential continuation facts."
        )
        if not overflow:
            instruction += "\nOLD record numbers (1-based, excluding automatic context): "
            instruction += ", ".join(ranges)
        if focus.strip():
            instruction += "\nUser focus: " + focus.strip()
        summary_requests: Iterator[list[dict[str, Any]]] = iter([
            [*request, {"role": "user", "content": instruction}],
        ])
        summary_limit = self._config.summary_input_limit
        if overflow:
            try:
                records = _overflow_records(old, outputs_dir)
            except OSError:
                logger.exception("cannot archive old output for overflow recovery")
                unchanged.reason = "overflow_archive_failed"
                return unchanged
            summary_requests = _overflow_summary_requests(records, prefix, instruction)
            # 本地曾低估真实用量，压缩请求必须明显小于刚被拒绝的请求。
            summary_limit = min(summary_limit, int(before * 0.9))
        for summary_request in summary_requests:
            summary_counter = self._estimator.select(
                system, summary_request, schemas, kind="summary",
            )
            if summary_counter.request(system, summary_request, schemas) > summary_limit:
                unchanged.reason = "summary_input_too_large"
                continue
            unchanged.llm_used = True
            try:
                response = await provider.chat(
                    messages=summary_request, tool_schemas=schemas, bus=EventBus(),
                    run_id="compact", step=0, system=system,
                    max_output_tokens=self._config.summary_max_tokens,
                )
            except (CheckpointError, BudgetExceeded):
                raise
            except ContextWindowExceeded:
                unchanged.reason = "summary_input_too_large"
                continue
            except Exception:
                logger.exception("summary request failed; preserving original history")
                unchanged.reason = "summary_request_failed"
                return unchanged
            break
        else:
            return unchanged
        summary = response.text.strip()
        tokens = max(counter.count(summary), response.usage.output_tokens if response.usage else 0)
        if response.stop_reason != "end_turn" or response.tool_calls:
            unchanged.reason = "summary_incomplete"
        elif not summary:
            unchanged.reason = "empty_summary"
        elif tokens > self._config.summary_max_tokens:
            unchanged.reason = "summary_too_large"
        else:
            candidate = [
                {"role": "user", "content": SUMMARY_MARKER + "\n" + summary},
                {"role": "assistant", "content": SUMMARY_ACK},
                *deepcopy(recent),
            ]
            # Anthropic thinking 绑定原前缀；只移除本次重写的工作投影，完整历史不动。
            if self._estimator.provider == "anthropic":
                for message in candidate:
                    if isinstance(message.get("content"), list):
                        message["content"] = [
                            block for block in message["content"]
                            if block.get("type") not in ("thinking", "redacted_thinking")
                        ]
                candidate = [m for m in candidate if m.get("content")]
            after = counter.raw_request(system, [*prefix, *candidate], schemas)
            if not validate_pairs(candidate):
                unchanged.reason = "incomplete_tool_batch"
            elif after > before * 0.9:
                unchanged.reason = "insufficient_reduction"
            elif after > self._config.input_limit:
                unchanged.reason = "context_budget_exceeded"
            else:
                return CompactionResult(
                    candidate, before, after, summary, tokens, True,
                    applied_stages=["llm_summary"], llm_used=True,
                    preserved_messages=len(recent),
                )
        return unchanged
