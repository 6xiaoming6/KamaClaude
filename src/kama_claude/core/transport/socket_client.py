from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidURI

from kama_claude.core.bus.envelope import MESSAGE_TOO_LARGE, JsonRpcRequest
from kama_claude.core.transport.framing import (
    MAX_MESSAGE_BYTES,
    MessageTooLargeError,
    encode_message,
)

type EventHandler = Callable[[dict[str, Any]], Awaitable[None]]

_MAX_MESSAGE_BYTES = MAX_MESSAGE_BYTES


# 库拒绝超限消息时用关闭码通知，接收方可能还拿不到 JSON-RPC ID。
def _connection_error(exc: ConnectionClosed) -> ConnectionError:
    if any(close is not None and close.code == 1009 for close in (exc.sent, exc.rcvd)):
        return MessageTooLargeError(f"IPC message exceeds the {_MAX_MESSAGE_BYTES}-byte limit")
    return ConnectionError(f"Core disconnected: {exc}")


class IpcError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


class SocketClient:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._connection: ClientConnection | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._event_handlers: list[EventHandler] = []

    # 建立到 Core 的 WebSocket 直连，IPv6 地址需要方括号。
    async def connect(self) -> None:
        host = self._host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        try:
            self._connection = await connect(
                f"ws://{host}:{self._port}/", proxy=None, compression=None,
                max_size=_MAX_MESSAGE_BYTES, close_timeout=1.0,
            )
        except (InvalidHandshake, InvalidURI) as exc:
            raise ConnectionError(
                f"Cannot open Core WebSocket at {host}:{self._port}: {exc}"
            ) from exc

    # 结束等待中的命令，再完成 WebSocket 关闭握手。
    async def close(self) -> None:
        connection, self._connection = self._connection, None
        self._fail_pending(ConnectionError("Core disconnected"))
        if connection is not None:
            await connection.close()

    # 注册服务器推送事件的回调，可多次调用以添加多个 handler
    def on_event(self, handler: EventHandler) -> None:
        self._event_handlers.append(handler)

    # 发送 JSON-RPC 命令并等待响应，成功返回 result dict，失败抛出 IpcError
    async def send_command(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        connection = self._connection
        if connection is None:
            raise RuntimeError("not connected — call connect() first")
        # 生成该请求的rpc_id
        req_id = str(uuid.uuid4())
        request = JsonRpcRequest(id=req_id, method=method, params=params)
        # 本地就能确认超限，不先发送，也不留下等待响应的 Future。
        try:
            payload = encode_message(request, _MAX_MESSAGE_BYTES)
        except MessageTooLargeError as exc:
            raise IpcError(MESSAGE_TOO_LARGE, str(exc)) from exc
        # 创建futrue等待服务端响应
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        try:
            await connection.send(payload, text=True)
            # 服务端按请求 ID 填入 Future 后，这次命令才返回
            return await fut
        except ConnectionClosed as exc:
            raise _connection_error(exc) from exc
        finally:
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                fut.exception()  # 写入失败与接收断线同时发生时，也回收 Future 的异常。

    # 持续读取服务器消息，分发 RPC 响应到 pending future 或事件到 event handler
    async def run_event_loop(self) -> None:
        connection = self._connection
        if connection is None:
            raise RuntimeError("not connected — call connect() first")
        failure: ConnectionError = ConnectionError("Core disconnected")
        try:
            async for message in connection:
                if isinstance(message, bytes):
                    failure = ConnectionError("Core sent a binary message instead of JSON text")
                    await connection.close(code=1003, reason="Expected a JSON text message")
                    break
                await self._dispatch(message)
        except ConnectionClosed as exc:
            failure = _connection_error(exc)
        finally:
            if self._connection is connection:
                self._fail_pending(failure)
                await self.close()

    def _fail_pending(self, error: ConnectionError) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(error)
        self._pending.clear()

    # 将完整 JSON 消息路由到 RPC 等待者或事件回调。
    async def _dispatch(self, message: str) -> None:
        try:
            msg = json.loads(message)
        except json.JSONDecodeError:
            return
        if not isinstance(msg, dict):
            return
        # 如果拿到的是请求的响应
        if "jsonrpc" in msg:
            # 拿到对应请求的id，更新_pending里面对应请求的状态
            req_id: str | None = msg.get("id")
            if req_id and req_id in self._pending:
                fut = self._pending.pop(req_id)
                if not fut.done():
                    if "error" in msg:
                        err = msg["error"]
                        fut.set_exception(
                            IpcError(err.get("code", -1), err.get("message", "unknown"))
                        )
                    else:
                        fut.set_result(msg.get("result") or {})
        # 如果拿到的是事件推送，就广播事件，cli客户端中订阅的handler就能看到事件
        elif msg.get("kind") == "event":
            event_data: dict[str, Any] = msg.get("event", {})
            for handler in self._event_handlers:
                await handler(event_data)
