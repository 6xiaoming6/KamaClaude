from __future__ import annotations

import asyncio
import json
import subprocess

from websockets.asyncio.client import connect


# 功能：验证真实 daemon 响应 core.ping 命令并返回包含版本、uptime、时间戳的 PongResult
# 设计：通过 WebSocket 直接发送 JSON-RPC，验证 WebSocket 消息和协议字段。
async def test_ping_returns_pong(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    req = {
        "jsonrpc": "2.0",
        "id": "test-1",
        "method": "core.ping",
        "params": {"client": "test/0.0.1"},
    }
    async with connect(f"ws://127.0.0.1:{free_port}", proxy=None) as connection:
        await connection.send(json.dumps(req, indent=2))
        resp = json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))
    assert resp["jsonrpc"] == "2.0"
    assert resp["id"] == "test-1"
    assert "result" in resp
    assert resp["result"]["server_version"] == "0.0.1"
    assert resp["result"]["uptime_ms"] >= 0
    assert "received_at" in resp["result"]


# 功能：验证调用未注册方法时 daemon 返回 METHOD_NOT_FOUND 错误码（-32601）
# 设计：检查精确的 JSON-RPC 错误码，确认 SocketServer 的路由失败路径符合 JSON-RPC 2.0 规范
async def test_unknown_method_returns_error(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    req = {
        "jsonrpc": "2.0",
        "id": "test-2",
        "method": "core.nonexistent",
        "params": {},
    }
    async with connect(f"ws://127.0.0.1:{free_port}", proxy=None) as connection:
        await connection.send(json.dumps(req))
        resp = json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))
    assert "error" in resp
    assert resp["error"]["code"] == -32601  # METHOD_NOT_FOUND


# 功能：验证发送非 JSON 数据时 daemon 返回 PARSE_ERROR（-32700）并不崩溃
# 设计：发送格式错误的文本后继续用原连接 ping，确认错误只影响该请求。
async def test_invalid_json_returns_error(
    running_daemon: subprocess.Popen[bytes],
    free_port: int,
) -> None:
    async with connect(f"ws://127.0.0.1:{free_port}", proxy=None) as connection:
        await connection.send("not valid json")
        resp = json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))
        assert resp["error"]["code"] == -32700  # PARSE_ERROR
        await connection.send("[]")
        invalid = json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))
        assert invalid["error"]["code"] == -32600  # INVALID_REQUEST
        await connection.send('{"jsonrpc":"2.0","id":"after","method":"core.ping"}')
        pong = json.loads(await asyncio.wait_for(connection.recv(), timeout=5.0))
        assert pong["id"] == "after" and "result" in pong
