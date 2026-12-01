from __future__ import annotations

import asyncio
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from kama_claude.core.app import CoreApp
from kama_claude.core.config import KamaConfig
from kama_claude.core.events.bus import EventBus
from kama_claude.core.llm.types import ToolCallBlock
from kama_claude.core.permissions.manager import PermissionManager
from kama_claude.core.runner import AgentRunner
from kama_claude.core.session.manager import SessionManager
from kama_claude.core.session.store import SessionStore
from kama_claude.core.tools.builtin.read_file import ReadFileTool
from kama_claude.core.tools.builtin.write_file import WriteFileTool
from kama_claude.core.tools.invocation import invoke_tool
from kama_claude.core.tools.registry import ToolRegistry
from kama_claude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from kama_claude.core.transport.socket_client import IpcError, SocketClient
from kama_claude.core.transport.socket_server import SocketServer


# 功能：验证真实 WebSocket 上的文件审批选项，以及重连后仍能批准原请求
# 设计：复用真实 handler、广播器和文件工具，检查非法回答不消费请求及断线不取消调用
@pytest.mark.parametrize("internal_write", [False, True])
async def test_file_approval_over_websocket_and_reconnect(
    tmp_path: Path, free_port: int, internal_write: bool,
) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    archive = (root if internal_write else tmp_path) / "outputs.txt"
    archive.write_text("archived result", encoding="utf-8")
    app = CoreApp()
    manager = PermissionManager(timeout_s=5)
    app._permission_manager = manager
    broadcaster = IpcEventBroadcaster()
    bus = EventBus()
    bus.subscribe(broadcaster.handle)
    sessions = SessionManager(
        SessionStore(tmp_path / "sessions"), lambda: AgentRunner(KamaConfig(), bus=bus), bus,
        permission_manager=manager,
    )
    session = await sessions.create("chat")
    app._sessions, app._broadcaster = sessions, broadcaster
    server = SocketServer("127.0.0.1", free_port, broadcaster=broadcaster)
    server.register("permission.respond", app._permission_respond_handler, control=True)
    server.register("session.open", app._session_open_handler)
    await server.start()
    client = SocketClient("127.0.0.1", free_port)
    await client.connect()
    reader = asyncio.create_task(client.run_event_loop())
    registry = ToolRegistry()
    registry.register(WriteFileTool(root) if internal_write else ReadFileTool(root))
    choices = ["allow_once", "deny_once", "always_allow"] if internal_write else ["allow_once", "deny_once"]
    requested: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()

    # 收集经 WebSocket 发送的审批事件。
    async def event_received(event: dict[str, Any]) -> None:
        if event["type"] == "permission.requested" and not requested.done():
            requested.set_result(event)

    client.on_event(event_received)
    tool_task: asyncio.Task[Any] | None = None
    try:
        await client.send_command("session.open", {"session_id": session.id})
        call = ToolCallBlock(
            id="file-call", name="write_file" if internal_write else "read_file",
            input={"path": "./outputs.txt", "content": "updated"} if internal_write else {"path": str(archive)},
        )
        tool_task = asyncio.create_task(invoke_tool(
            registry, call,
            bus, "run-one", permission_manager=manager, session_id=session.id,
        ))
        event = await asyncio.wait_for(requested, 3)
        assert event["resolved_path"] == str(archive)
        assert event["allowed_decisions"] == choices
        for session_id, run_id in (("other", "run-one"), (session.id, "other")):
            with pytest.raises(IpcError) as wrong_owner:
                await client.send_command("permission.respond", {
                    "request_id": event["request_id"], "decision": "allow_once",
                    "session_id": session_id, "run_id": run_id,
                })
            assert wrong_owner.value.code == -32602
        assert len(manager.pending_for_session(session.id)) == 1
        with pytest.raises(IpcError) as invalid:
            await client.send_command("permission.respond", {
                "request_id": event["request_id"],
                "decision": "always_deny" if internal_write else "always_allow",
                "session_id": session.id, "run_id": "run-one",
            })
        assert invalid.value.code == -32602
        assert not tool_task.done()
        await client.close()
        await reader
        client = SocketClient("127.0.0.1", free_port)
        await client.connect()
        reader = asyncio.create_task(client.run_event_loop())
        snapshot = await client.send_command("session.open", {"session_id": session.id})
        pending = snapshot["pending_permissions"][0]
        assert pending["resolved_path"] == str(archive)
        assert pending["allowed_decisions"] == choices
        assert pending["request_id"] == event["request_id"]
        await client.send_command("permission.respond", {
            "request_id": pending["request_id"],
            "decision": "always_allow" if internal_write else "allow_once",
            "session_id": session.id, "run_id": "run-one",
        })
        result = await asyncio.wait_for(tool_task, 3)
        if internal_write:
            assert not result.is_error
            assert archive.read_text(encoding="utf-8") == "updated"
            assert len(manager._file_grants) == 1
            # 同一目标的下一次调用复用授权，没有新增等待对象。
            repeated = await asyncio.wait_for(invoke_tool(
                registry, call, bus, "run-two", permission_manager=manager, session_id=session.id,
            ), 3)
            assert not repeated.is_error and not manager._pending
            manager.cancel_session(session.id)
            assert not manager._file_grants
        else:
            assert result.content.endswith("1 | archived result")
        assert manager._session_grants == {}
        with pytest.raises(IpcError) as replay:
            await client.send_command("permission.respond", {
                "request_id": pending["request_id"], "decision": "allow_once",
                "session_id": session.id, "run_id": "run-one",
            })
        assert replay.value.code == -32602
    finally:
        if tool_task is not None and not tool_task.done():
            tool_task.cancel()
            with suppress(asyncio.CancelledError):
                await tool_task
        await client.close()
        await reader
        await server.stop()
