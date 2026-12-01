#!/usr/bin/env python3
"""Generate WIRE_PROTOCOL.md from pydantic models in kama_claude.core.bus."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from kama_claude.core.bus.commands import (
    AgentRunCommand,
    AgentRunResult,
    CoreShutdownCommand,
    CoreShutdownResult,
    EventSubscribeCommand,
    EventSubscribeResult,
    PermissionRespondCommand,
    PermissionRespondResult,
    PingCommand,
    PongResult,
    SessionCloseCommand,
    SessionCloseResult,
    SessionCompactCommand,
    SessionCompactResult,
    SessionCreateCommand,
    SessionCreateResult,
    SessionGetHistoryCommand,
    SessionGetHistoryResult,
    SessionInterruptCommand,
    SessionInterruptResult,
    SessionListCommand,
    SessionListResult,
    SessionOpenCommand,
    SessionOpenResult,
    SessionResumeCommand,
    SessionResumeResult,
    SessionSendMessageCommand,
    SessionSendMessageResult,
    SessionSetPermissionModeCommand,
    SessionSetPermissionModeResult,
)
from kama_claude.core.bus.envelope import EventPushEnvelope
from kama_claude.core.bus.events import (
    ContextCompactedEvent,
    ContextCompactionFailedEvent,
    ContextCompactionStartedEvent,
    CoreStartedEvent,
    LlmModelSelectedEvent,
    LlmTokenEvent,
    LlmUsageEvent,
    LogLineEvent,
    PermissionDeniedEvent,
    PermissionGrantedEvent,
    PermissionRequestedEvent,
    RunFinishedEvent,
    RunInterruptedEvent,
    RunResumedEvent,
    RunStartedEvent,
    SessionClosedEvent,
    SessionCreatedEvent,
    SessionMessageReceivedEvent,
    SessionPermissionModeChangedEvent,
    SessionResumedEvent,
    SessionWaitingForInputEvent,
    StepFinishedEvent,
    StepStartedEvent,
    SubagentFinishedEvent,
    SubagentStartedEvent,
    ToolCallFailedEvent,
    ToolCallFinishedEvent,
    ToolCallStartedEvent,
)

_OUTPUT_PATH = Path(__file__).parent.parent / "WIRE_PROTOCOL.md"


# 从 pydantic 模型生成一个带字段表、JSON Schema 和可选示例的 Markdown 小节
def _model_section(name: str, model: type, example: dict | None = None) -> str:  # type: ignore[type-arg]
    schema = model.model_json_schema()  # type: ignore[attr-defined]
    props = schema.get("properties", {})
    required: set[str] = set(schema.get("required", []))

    table = ""
    if props:
        table = "\n| Field | Type | Required |\n|---|---|---|\n"
        for field_name, field_info in props.items():
            ftype = field_info.get("type", "object")
            if "anyOf" in field_info:
                ftype = " | ".join(t.get("type", "?") for t in field_info["anyOf"])
            req = "yes" if field_name in required else "no"
            table += f"| `{field_name}` | `{ftype}` | {req} |\n"

    schema_block = f"\n```json\n{json.dumps(schema, indent=2)}\n```\n"

    example_block = ""
    if example:
        example_block = f"\n**Example:**\n\n```json\n{json.dumps(example, indent=2)}\n```\n"

    return f"### {name}\n{table}{schema_block}{example_block}"


# 生成完整的 WIRE_PROTOCOL.md 文档字符串
def generate() -> str:
    run_id = "20260516-100000-abc123"
    ts = "2026-05-16T10:00:00.001Z"

    ping_req_example = {
        "jsonrpc": "2.0",
        "id": "u-1",
        "method": "core.ping",
        "params": {"client": "cli/0.0.1"},
    }
    pong_resp_example = {
        "jsonrpc": "2.0",
        "id": "u-1",
        "result": {
            "server_version": "0.2.0",
            "uptime_ms": 12,
            "received_at": ts,
            "pid": 1234,
        },
    }
    agent_run_req_example = {
        "jsonrpc": "2.0",
        "id": "u-2",
        "method": "agent.run",
        "params": {"goal": "总结 README.md 的主要章节"},
    }
    agent_run_resp_example = {
        "jsonrpc": "2.0",
        "id": "u-2",
        "result": {"run_id": run_id},
    }
    subscribe_req_example = {
        "jsonrpc": "2.0",
        "id": "u-3",
        "method": "event.subscribe",
        "params": {
            "topics": ["run.*", "step.*", "tool.*", "llm.token"],
            "scope": "global",
            "replay_from_run": None,
        },
    }
    subscribe_resp_example = {
        "jsonrpc": "2.0",
        "id": "u-3",
        "result": {"subscription_id": "sub-abc123", "replayed_count": 0},
    }
    session_id = "sess-abc123def456"
    session_create_req_example = {
        "jsonrpc": "2.0",
        "id": "u-4",
        "method": "session.create",
        "params": {"mode": "chat", "title": ""},
    }
    session_create_resp_example = {
        "jsonrpc": "2.0",
        "id": "u-4",
        "result": {"session_id": session_id, "status": "active"},
    }
    session_send_req_example = {
        "jsonrpc": "2.0",
        "id": "u-5",
        "method": "session.send_message",
        "params": {"session_id": session_id, "content": "总结 README.md"},
    }
    session_send_resp_example = {
        "jsonrpc": "2.0",
        "id": "u-5",
        "result": {"run_id": run_id},
    }
    event_push_example = {
        "kind": "event",
        "event": {
            "type": "step.started",
            "run_id": run_id,
            "step": 1,
            "ts": ts,
        },
    }

    sections = [
        "# Wire Protocol\n\n",
        "> Generated by `scripts/gen_protocol_doc.py`. **Do not edit manually.**\n\n",
        "## Transport\n\n",
        "- Native clients connect to `ws://127.0.0.1:7437/` "
        "(override via `KAMA_HOST` / `KAMA_PORT`). Handshakes with `Origin` are rejected.\n",
        "- Each WebSocket text message carries one UTF-8 JSON object. "
        "Binary messages close the connection with code `1003`.\n",
        "- Commands use JSON-RPC 2.0 (client → server); Events use `kind=event` envelope (server → client)\n\n",
        "## Commands\n\n",
        "All commands are sent as JSON-RPC 2.0 requests and routed by `method`.\n\n",
        _model_section("PingCommand", PingCommand, ping_req_example),
        "\n",
        _model_section("PongResult", PongResult, pong_resp_example),
        "\n",
        _model_section("CoreShutdownCommand", CoreShutdownCommand),
        "\n",
        _model_section("CoreShutdownResult", CoreShutdownResult),
        "\n",
        _model_section("AgentRunCommand", AgentRunCommand, agent_run_req_example),
        "\n",
        _model_section("AgentRunResult", AgentRunResult, agent_run_resp_example),
        "\n",
        _model_section("EventSubscribeCommand", EventSubscribeCommand, subscribe_req_example),
        "\n",
        _model_section("EventSubscribeResult", EventSubscribeResult, subscribe_resp_example),
        "\n",
        _model_section("SessionCreateCommand", SessionCreateCommand, session_create_req_example),
        "\n",
        _model_section("SessionCreateResult", SessionCreateResult, session_create_resp_example),
        "\n",
        _model_section("SessionSendMessageCommand", SessionSendMessageCommand, session_send_req_example),
        "\n",
        _model_section("SessionSendMessageResult", SessionSendMessageResult, session_send_resp_example),
        "\n",
        _model_section("SessionGetHistoryCommand", SessionGetHistoryCommand),
        "\n",
        _model_section("SessionGetHistoryResult", SessionGetHistoryResult),
        "\n",
        _model_section("SessionCompactCommand", SessionCompactCommand),
        _model_section("SessionCompactResult", SessionCompactResult),
        _model_section("SessionCloseCommand", SessionCloseCommand),
        "\n",
        _model_section("SessionCloseResult", SessionCloseResult),
        _model_section("SessionInterruptCommand", SessionInterruptCommand),
        _model_section("SessionInterruptResult", SessionInterruptResult),
        "\nsession.interrupt requests a graceful stop: the current model/tool call finishes "
        "and its result is committed before stopping; pending tools do not start. Waiting "
        "approval is interrupted without executing the tool. The session and recovery "
        "position are retained. Optional run_id rejects stale requests (-32031). "
        "wait=false returns status=stopping immediately; run.interrupted confirms the saved "
        "stop. wait=true waits for cleanup. No forced tool cancellation is performed. "
        "session.close still requires an idle/stopped Run; closing an interrupted Run "
        "records matching results for unexecuted tools and ends that session.\n\n",
        _model_section("SessionListCommand", SessionListCommand),
        _model_section("SessionListResult", SessionListResult),
        _model_section("SessionOpenCommand", SessionOpenCommand),
        _model_section("SessionOpenResult", SessionOpenResult),
        "\nHistory is paged: session.open returns the first page plus next_cursor and "
        "history_end. Fetch session.get_history with that cursor, the same history_end, "
        "and include_metadata=true until next_cursor is null. The fixed end excludes "
        "messages appended after the open snapshot; apply buffered events after event_seq. "
        "Pages target 1 MiB or 200 messages without splitting a message. IPC messages are "
        "limited to 64 MiB of UTF-8. Oversized outgoing RPC responses return -32033 with "
        "the request ID; oversized outgoing client requests fail locally with -32033. "
        "An oversized incoming WebSocket message closes the connection with code 1009 "
        "and fails pending requests.\n\n",
        _model_section("SessionResumeCommand", SessionResumeCommand),
        _model_section("SessionResumeResult", SessionResumeResult),
        _model_section("SessionSetPermissionModeCommand", SessionSetPermissionModeCommand),
        _model_section("SessionSetPermissionModeResult", SessionSetPermissionModeResult),
        "\nPermission mode is per session and in memory only: ask (existing approvals), "
        "approve (ask for high-risk/opaque commands and external file writes), full "
        "(skip prompts). Explicit denials apply in every mode. Mode changes affect future "
        "calls, never answer pending approvals, and are broadcast to session subscribers. "
        "session.open returns the current mode; Core restart resets it to ask.\n\n",
        _model_section("PermissionRespondCommand", PermissionRespondCommand),
        _model_section("PermissionRespondResult", PermissionRespondResult),
        "\n## Request Admission and Connection Sending\n\n",
        "Requests are validated and admitted before a handler Task is created. Ordinary "
        "limits are 8 per connection and 64 globally; core.ping, core.shutdown, permission.respond, "
        "session.interrupt and session.set_permission_mode "
        "have separate limits of 2 per connection and 8 globally. Full capacity returns "
        "-32034 Server busy without creating waiting Tasks. Quotas include response sending. "
        "Shutdown rejects new ordinary work with -32035 Server shutting down while "
        "existing connections can still process control requests during Run cleanup.\n\n",
        "Responses, live events and replay share one FIFO ConnectionSender per connection. "
        "Live publication enqueues; RPC and replay wait for their send to finish. "
        "The queue allows 128 messages and 64 MiB of payload including in-flight messages. "
        "Queue overflow, a 5-second send timeout or write failure closes that connection "
        "and fails send waiters. Other connections and Core-owned Runs continue. "
        "Trace stage=queued records enqueueing; stage=written records completion of WebSocket send. "
        "Changing subscriptions does not close the Sender. Pending requests, Sender drain "
        "and connection close each use 2-second shutdown waits.\n\n",
        "\n## Server Push\n\n",
        "Events pushed from daemon to subscribed clients over the same WebSocket connection.\n\n",
        "Session-scoped pushes include session_id and event_seq inside event. "
        "SessionOpenResult.event_seq is the snapshot watermark; sequence numbers reset "
        "on Core restart and are not a durable event log.\n\n",
        _model_section("EventPushEnvelope", EventPushEnvelope, event_push_example),
        "\n## IPC Events\n\n",
        "Events sent over the IPC socket (daemon → client).\n\n",
        _model_section("ContextCompactionStartedEvent", ContextCompactionStartedEvent),
        _model_section("ContextCompactionFailedEvent", ContextCompactionFailedEvent),
        _model_section("ContextCompactedEvent", ContextCompactedEvent),
        _model_section("PermissionRequestedEvent", PermissionRequestedEvent),
        _model_section("PermissionGrantedEvent", PermissionGrantedEvent),
        _model_section("PermissionDeniedEvent", PermissionDeniedEvent),
        _model_section("SubagentStartedEvent", SubagentStartedEvent),
        _model_section("SubagentFinishedEvent", SubagentFinishedEvent),
        _model_section("CoreStartedEvent", CoreStartedEvent),
        "\n## Run Events\n\n",
        "Events written to `runs/<run_id>/events.jsonl` and forwarded over IPC to subscribed clients.\n\n",
        _model_section("RunStartedEvent", RunStartedEvent,
            {"type": "run.started", "run_id": run_id, "goal": "总结 README.md", "ts": ts}),
        "\n",
        _model_section("RunFinishedEvent", RunFinishedEvent, {
            "type": "run.finished", "run_id": run_id,
            "status": "success", "reason": None, "steps": 2, "ts": ts}),
        "\n",
        _model_section("RunInterruptedEvent", RunInterruptedEvent),
        _model_section("RunResumedEvent", RunResumedEvent),
        _model_section("StepStartedEvent", StepStartedEvent,
            {"type": "step.started", "run_id": run_id, "step": 1, "ts": ts}),
        "\n",
        _model_section("StepFinishedEvent", StepFinishedEvent,
            {"type": "step.finished", "run_id": run_id, "step": 1, "ts": ts}),
        "\n",
        _model_section("ToolCallStartedEvent", ToolCallStartedEvent,
            {"type": "tool.call_started", "run_id": run_id, "tool_use_id": "toolu_01",
             "tool_name": "read_file", "params": {"path": "README.md"}, "ts": ts}),
        "\n",
        _model_section("ToolCallFinishedEvent", ToolCallFinishedEvent,
            {"type": "tool.call_finished", "run_id": run_id, "tool_use_id": "toolu_01",
             "tool_name": "read_file", "elapsed_ms": 3, "ts": ts}),
        "\n",
        _model_section("ToolCallFailedEvent", ToolCallFailedEvent,
            {"type": "tool.call_failed", "run_id": run_id, "tool_use_id": "toolu_02",
             "tool_name": "read_file", "error_class": "runtime_error",
             "error_message": "file not found", "elapsed_ms": 1, "attempt": 1, "ts": ts}),
        "\n",
        _model_section("LlmModelSelectedEvent", LlmModelSelectedEvent,
            {"type": "llm.model_selected", "run_id": run_id,
             "model": "claude-sonnet-4-6", "strategy": "static", "ts": ts}),
        "\n",
        _model_section("LlmTokenEvent", LlmTokenEvent,
            {"type": "llm.token", "run_id": run_id, "token": "The ", "ts": ts}),
        "\n",
        _model_section("LlmUsageEvent", LlmUsageEvent,
            {"type": "llm.usage", "run_id": run_id, "input_tokens": 512, "output_tokens": 48,
             "cache_read_input_tokens": 490, "cache_creation_input_tokens": 0, "ts": ts}),
        "\n",
        _model_section("LogLineEvent", LogLineEvent,
            {"type": "log.line", "run_id": run_id, "level": "INFO",
             "source": "kama_claude.core.loop", "message": "step 1 started", "ts": ts}),
        "\n## Session Events\n\n",
        _model_section("SessionCreatedEvent", SessionCreatedEvent,
            {"type": "session.created", "session_id": session_id, "mode": "chat", "ts": ts}),
        "\n",
        _model_section("SessionMessageReceivedEvent", SessionMessageReceivedEvent,
            {"type": "session.message_received", "session_id": session_id,
             "content": "总结 README.md", "ts": ts}),
        "\n",
        _model_section("SessionWaitingForInputEvent", SessionWaitingForInputEvent,
            {"type": "session.waiting_for_input", "session_id": session_id,
             "last_run_id": run_id, "ts": ts}),
        "\n",
        _model_section("SessionResumedEvent", SessionResumedEvent,
            {"type": "session.resumed", "session_id": session_id, "ts": ts}),
        "\n",
        _model_section("SessionClosedEvent", SessionClosedEvent,
            {"type": "session.closed", "session_id": session_id, "ts": ts}),
        _model_section("SessionPermissionModeChangedEvent", SessionPermissionModeChangedEvent),
        "\n## Error Codes\n\n",
        "| Code | Name | Meaning |\n",
        "|------|------|---------|\n",
        "| -32700 | Parse Error | Invalid JSON received |\n",
        "| -32600 | Invalid Request | Missing required JSON-RPC fields |\n",
        "| -32601 | Method Not Found | Unknown method |\n",
        "| -32602 | Invalid Params | Parameter validation failed |\n",
        "| -32603 | Internal Error | Handler raised an unhandled exception |\n",
        "| -32000 | Application Error | e.g. another run already in progress |\n",
        "| -32030 | Recovery Required | Explicit recovery decision or compatible state required |\n",
        "| -32031 | Recovery Conflict | Checkpoint revision changed; reopen session |\n",
        "| -32032 | Checkpoint Unavailable | Checkpoint could not be read or committed |\n",
    ]
    return "".join(sections)


# 解析命令行参数，写出或校验 WIRE_PROTOCOL.md
def main() -> None:
    parser = argparse.ArgumentParser(description="Generate WIRE_PROTOCOL.md")
    parser.add_argument("--check", action="store_true", help="Verify file matches generated output")
    parser.add_argument("--output", default=str(_OUTPUT_PATH))
    args = parser.parse_args()

    content = generate()

    if args.check:
        output_path = Path(args.output)
        if not output_path.exists():
            print(f"ERROR: {output_path} not found — run: make docs", file=sys.stderr)
            sys.exit(1)
        if output_path.read_text(encoding="utf-8") != content:
            print(f"ERROR: {output_path} out of sync with code — run: make docs", file=sys.stderr)
            sys.exit(1)
        print(f"OK: {output_path} is up to date.")
    else:
        output_path = Path(args.output)
        output_path.write_text(content, encoding="utf-8")
        print(f"Generated {output_path}")


if __name__ == "__main__":
    main()
