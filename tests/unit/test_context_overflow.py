from __future__ import annotations

import json
from pathlib import Path

import anthropic
import httpx
import pytest
from kama_claude.core.bus.events import LlmTokenEvent
from kama_claude.core.checkpoint.checkpoint import CheckpointError
from kama_claude.core.compact.compactor import Compactor
from kama_claude.core.compact.estimator import TokenEstimator, estimate_bytes
from kama_claude.core.compact.history import SUMMARY_MARKER
from kama_claude.core.config import CompactionConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.errors import ContextWindowExceeded, is_context_window_error
from kama_claude.core.llm.managed import ManagedProvider
from kama_claude.core.llm.types import LlmResponse, ToolCallBlock
from kama_claude.core.run_budget import RunBudget
from kama_claude.core.tools.base import BaseTool, ToolResult
from kama_claude.core.tools.registry import ToolRegistry

from tests.unit.loop_support import make_loop
from tests.unit.test_run_persistence import _binding
from tests.unit.test_run_protection import provider


def bad_request(message: str, code: str = "invalid_request_error") -> Exception:
    response = httpx.Response(400, request=httpx.Request("POST", "https://test.invalid/messages"))
    return anthropic.BadRequestError(
        message, response=response, body={"error": {"code": code, "message": message}},
    )


def overflow() -> Exception:
    return bad_request("prompt is too long: 15000 tokens > 10000 maximum")


@pytest.mark.parametrize(("message", "code", "matches"), [
    ("prompt is too long: 15000 tokens > 10000 maximum", "invalid_request_error", True),
    ("Invalid request", "context_length_exceeded", True),
    ("Invalid tool schema", "invalid_request_error", False),
    ("Request is too large", "invalid_request_error", False),
])
def test_context_overflow_classification(message: str, code: str, matches: bool) -> None:
    assert is_context_window_error(bad_request(message, code)) is matches


class ProbeTool(BaseTool):
    name = "probe"
    description = "Read some state"
    input_schema = {"type": "object"}

    def __init__(self) -> None:
        self.calls = 0

    async def invoke(self, params: dict[str, object]) -> ToolResult:
        self.calls += 1
        return ToolResult("latest tool result")


def build_run(tmp_path: Path, *responses, auto_threshold: float = 0.8, older_turns: int = 0):
    persistence = _binding(tmp_path)
    context = persistence.context
    context.run.system_prompt = "Frozen system"
    old_result = "EARLY LOG\n" + "x" * 32_000 + "\nEND OF OLD OUTPUT"
    context.messages = [
        {"role": "user", "content": "initial goal"},
        {"role": "assistant", "content": [{
            "type": "tool_use", "name": "probe", "id": "old-tool", "input": {},
        }]},
        {"role": "user", "content": [{
            "type": "tool_result", "tool_use_id": "old-tool", "content": old_result,
        }]},
        {"role": "user", "content": "CURRENT GOAL"},
    ]
    older = [
        message for i in range(older_turns)
        for message in (
            {"role": "user", "content": f"OLDER USER {i}"},
            {"role": "assistant", "content": f"OLDER REPLY {i}\n" + "x" * 4_000},
        )
    ]
    context.messages[:0] = older
    for message in context.messages:
        persistence.record_message(message["role"], message["content"])
    persistence.save()
    config = CompactionConfig(auto_threshold=auto_threshold)
    estimator = TokenEstimator()
    budget = RunBudget(context.run)
    bus = EventBus()
    events = []

    async def observe(event):
        events.append(event)

    bus.subscribe(observe)
    inner = provider(*responses)
    managed = ManagedProvider(inner, estimator, config, budget=budget, persistence=persistence)
    tool, registry = ProbeTool(), ToolRegistry()
    registry.register(tool)
    loop = make_loop(
        managed, registry, bus, context=context, compactor=Compactor(config, estimator),
        compaction=config, estimator=estimator, budget=budget, persistence=persistence,
        session_id=persistence.session.id, run_path=tmp_path / "run",
    )
    return loop, inner, tool, persistence, old_result, events


async def test_smaller_request_retries_at_same_step_without_rerunning_tools(tmp_path: Path) -> None:
    loop, inner, tool, persistence, old_result, events = build_run(
        tmp_path,
        LlmResponse("tool_use", tool_calls=[ToolCallBlock("recent-tool", "probe", {})]),
        overflow(),
        LlmResponse("end_turn", text="Earlier work is complete."),
        LlmResponse("end_turn", text="Done."),
    )
    await loop.run()
    first, rejected, summary, retried = [call.kwargs for call in inner.chat.await_args_list]
    assert (first["step"], rejected["step"], retried["step"]) == (1, 2, 2)
    assert rejected["run_id"] == retried["run_id"]
    assert rejected["system"] == retried["system"]
    assert rejected["tool_schemas"] == retried["tool_schemas"]
    assert tool.calls == 1
    assert summary["run_id"] == "compact"
    assert estimate_bytes(summary["messages"]) < estimate_bytes(rejected["messages"])
    summary_text = summary["messages"][-1]["content"]
    assert "CURRENT GOAL" not in summary_text and "END OF OLD OUTPUT" not in summary_text
    assert "Earlier tool result continued in" in summary_text
    archived, = (tmp_path / "run" / "outputs").glob("*.txt")
    assert archived.read_text(encoding="utf-8") == old_result
    assert "CURRENT GOAL" in json.dumps(retried["messages"])
    assert "recent-tool" in json.dumps(retried["messages"])
    assert estimate_bytes(retried["messages"]) < estimate_bytes(rejected["messages"])
    assert [event.step for event in events if event.type == "step.started"] == [1, 2]
    restored = persistence.store.checkpoints.load(persistence.session.id)
    assert restored.run is not None and restored.run.status == "success"
    assert restored.run.overflow_recovery_step == 2
    assert restored.messages[0]["content"].startswith(SUMMARY_MARKER)
    full = persistence.store.read_history(persistence.session.id)
    assert "END OF OLD OUTPUT" in json.dumps(full)
    assert SUMMARY_MARKER not in json.dumps(full)


@pytest.mark.parametrize(("responses", "count"), [
    ((overflow(), overflow(), overflow()), 3),
    ((overflow(), LlmResponse("end_turn", text="Short summary."), overflow()), 3),
])
async def test_overflow_stops_when_summary_or_retry_is_rejected(tmp_path, responses, count):
    loop, inner, _, persistence, _, events = build_run(tmp_path, *responses)
    await loop.run()
    assert inner.chat.await_count == count
    state = persistence.store.checkpoints.load(persistence.session.id).run
    assert state is not None and state.status == "interrupted"
    assert state.reason == "context_window_exceeded" and state.phase == "llm"
    assert state.step == state.overflow_recovery_step == 1
    if all(isinstance(response, Exception) for response in responses):
        event, = [event for event in events if event.type == "context.compaction_failed"]
        assert event.reason == "summary_input_too_large"


async def test_summary_overflow_removes_oldest_turn_and_retries_original_step(tmp_path: Path) -> None:
    loop, inner, _, persistence, _, events = build_run(
        tmp_path, overflow(), overflow(), LlmResponse("end_turn", text="Short summary."),
        LlmResponse("end_turn", text="Done."), older_turns=4,
    )
    await loop.run()
    original, summary1, summary2, retried = [call.kwargs for call in inner.chat.await_args_list]
    first_summary = summary1["messages"][-1]["content"]
    second_summary = summary2["messages"][-1]["content"]
    assert "OLDER USER 0" in first_summary and "OLDER USER 0" not in second_summary
    assert "OLDER USER 1" in second_summary and "2 oldest records were omitted" in second_summary
    assert estimate_bytes(summary2["messages"]) < estimate_bytes(summary1["messages"])
    assert original["step"] == retried["step"] == 1
    assert [event.step for event in events if event.type == "step.started"] == [1]
    assert persistence.context.run.status == "success"
    full = persistence.store.read_history(persistence.session.id)
    assert "OLDER USER 0" in json.dumps(full)


async def test_emergency_summary_is_limited_to_three_attempts(tmp_path: Path) -> None:
    loop, inner, _, persistence, _, _ = build_run(
        tmp_path, overflow(), overflow(), overflow(), overflow(), older_turns=6,
    )
    await loop.run()
    calls = [call.kwargs for call in inner.chat.await_args_list]
    assert len(calls) == 4
    summary_sizes = [estimate_bytes(call["messages"]) for call in calls if call["run_id"] == "compact"]
    assert len(summary_sizes) == 3 and summary_sizes[0] > summary_sizes[1] > summary_sizes[2]
    assert persistence.context.run.reason == "context_window_exceeded"
    assert persistence.context.messages[0]["content"] == "OLDER USER 0"


async def test_disabled_or_already_attempted_recovery_does_not_compact(tmp_path: Path) -> None:
    loop, inner, _, persistence, _, _ = build_run(
        tmp_path / "disabled", overflow(), auto_threshold=0,
    )
    await loop.run()
    assert inner.chat.await_count == 1 and persistence.context.run.overflow_recovery_step is None
    loop, inner, _, persistence, _, _ = build_run(tmp_path / "resumed", overflow())
    state = persistence.context.run
    state.step = state.overflow_recovery_step = 1
    state.phase = "llm"
    await loop.run()
    assert inner.chat.await_count == 1 and state.reason == "context_window_exceeded"


async def test_streamed_body_disables_overflow_recovery() -> None:
    async def late_error(**kwargs):
        await kwargs["bus"].publish(LlmTokenEvent(run_id="run", token="partial", ts="t"))
        raise overflow()

    inner = provider()
    inner.chat.side_effect = late_error
    managed = ManagedProvider(inner, TokenEstimator(), CompactionConfig())
    with pytest.raises(ContextWindowExceeded) as caught:
        await managed.chat([], [], EventBus(), "run")
    assert not caught.value.recoverable


async def test_recovery_checkpoint_failure_prevents_summary(tmp_path: Path, monkeypatch) -> None:
    loop, inner, _, persistence, _, _ = build_run(tmp_path, overflow())
    save = persistence.save

    def fail_recovery_save() -> None:
        if persistence.context.run.overflow_recovery_step is not None:
            raise CheckpointError("disk full")
        save()

    monkeypatch.setattr(persistence, "save", fail_recovery_save)
    with pytest.raises(CheckpointError, match="disk full"):
        await loop.run()
    assert inner.chat.await_count == 1
