from __future__ import annotations

import asyncio
import json
import subprocess

from websockets.asyncio.client import ClientConnection, connect


# 发送一条 JSON-RPC 请求并返回响应对象
async def _send_recv(
    connection: ClientConnection,
    method: str,
    params: dict,
    req_id: str = "1",
) -> dict:
    req = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
    await connection.send(json.dumps(req))
    return json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))


# 功能：验证 daemon 暴露 session.create、session.get_history、session.close 三个 S4 IPC 命令
# 设计：不触发 session.send_message，避免真实 LLM 依赖；只验证 CoreApp handler 注册、协议序列化和 session 状态持久化
async def test_session_create_history_close_over_ipc(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    async with connect(f"ws://127.0.0.1:{free_port}", proxy=None) as connection:
        created = await _send_recv(
            connection, "session.create", {"mode": "chat", "title": "ipc test"}, req_id="create",
        )
        assert "result" in created, created
        session_id = created["result"]["session_id"]
        assert created["result"]["status"] == "active"

        history = await _send_recv(
            connection, "session.get_history", {"session_id": session_id}, req_id="history",
        )
        assert history["result"]["messages"] == []

        closed = await _send_recv(
            connection, "session.close", {"session_id": session_id}, req_id="close",
        )
        assert closed["result"]["status"] == "closed"
