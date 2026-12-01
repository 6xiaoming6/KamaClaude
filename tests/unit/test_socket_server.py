from __future__ import annotations

import asyncio
import socket
from unittest.mock import Mock

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus

from kama_claude.core.transport.ipc_broadcaster import IpcEventBroadcaster
from kama_claude.core.transport.socket_server import SocketServer


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# 功能：验证客户端断开后 SocketServer 清理该连接发送器的订阅
# 设计：用内联 MockBroadcaster 捕获 unsubscribe 调用并设置 asyncio.Event，避免 sleep 轮询；
#       等待 Event 而非断言调用次数，确保时序正确性而不依赖竞态假设
async def test_broadcaster_unsubscribe_called_on_disconnect() -> None:
    unsubscribed = asyncio.Event()

    class MockBroadcaster:
        def unsubscribe(self, sender: object) -> None:
            unsubscribed.set()

    port = _free_port()
    server = SocketServer("127.0.0.1", port, broadcaster=MockBroadcaster())  # type: ignore[arg-type]
    await server.start()

    try:
        async with connect(f"ws://127.0.0.1:{port}", proxy=None):
            pass

        await asyncio.wait_for(unsubscribed.wait(), timeout=2.0)
    finally:
        await server.stop()


# 功能：验证不传入 broadcaster 时 SocketServer 仍可正常启动和停止（backward-compatible 默认值）
# 设计：直接实例化 SocketServer(host, port)（无 broadcaster），start/stop 不抛异常即为通过；
#       回归测试确保新参数的默认值 None 不破坏现有调用方
async def test_no_broadcaster_server_starts_and_stops() -> None:
    port = _free_port()
    server = SocketServer("127.0.0.1", port)
    await server.start()
    await server.stop()


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(22, "peer reset (WinError 64)"),
        ConnectionAbortedError("peer aborted"),
        BrokenPipeError("peer closed"),
    ],
)
# 功能：验证客户端连接重置或中止时正常退出连接协程，并清理发送器和事件订阅
# 设计：在接收循环注入网络异常，模拟 Windows 断开行为，检查 Task 正常结束
async def test_connection_loss_is_handled_and_cleans_up(error: ConnectionError) -> None:
    broadcaster = IpcEventBroadcaster()
    server = SocketServer("127.0.0.1", 1, broadcaster=broadcaster)
    connection = Mock(spec=ServerConnection)

    async def read_with_subscription(conn):
        broadcaster.subscribe(server._senders[conn], ["*"])
        raise error

    server._read_loop = read_with_subscription

    task = asyncio.create_task(server._handle_connection(connection))
    await task

    assert task.exception() is None
    assert connection not in server._senders
    assert not broadcaster._subscriptions
    connection.close.assert_awaited_once_with(code=1001)


@pytest.mark.parametrize("error", [RuntimeError("bug"), asyncio.CancelledError()])
# 功能：验证连接处理不吞掉程序错误和取消信号，异常传播时仍清理连接
# 设计：对相同读取入口注入非网络异常，约束修复仅覆盖预期断线而非宽泛屏蔽错误
async def test_other_connection_errors_still_propagate(error: BaseException) -> None:
    broadcaster = IpcEventBroadcaster()
    server = SocketServer("127.0.0.1", 1, broadcaster=broadcaster)
    connection = Mock(spec=ServerConnection)

    async def read_with_subscription(conn):
        broadcaster.subscribe(server._senders[conn], ["*"])
        raise error

    server._read_loop = read_with_subscription

    with pytest.raises(type(error)):
        await server._handle_connection(connection)

    assert connection not in server._senders
    assert not broadcaster._subscriptions
    connection.close.assert_awaited_once_with(code=1001)


# 功能：仅接受原生客户端的握手。
# 设计：先用浏览器来源发起握手，再直接连接验证拒绝只影响该请求。
async def test_server_rejects_browser_origin() -> None:
    server = SocketServer("127.0.0.1", 0)
    await server.start()
    port = server._server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(InvalidStatus) as error:
            await connect(f"ws://127.0.0.1:{port}", origin="https://example.org", proxy=None)
        assert error.value.response.status_code == 403
        async with connect(f"ws://127.0.0.1:{port}", proxy=None) as connection:
            await connection.send(b'{"jsonrpc":"2.0","id":"r","method":"core.ping"}')
            with pytest.raises(ConnectionClosed) as closed:
                await asyncio.wait_for(connection.recv(), 2)
            assert closed.value.rcvd is not None and closed.value.rcvd.code == 1003
    finally:
        await server.stop()


# 功能：已被占用的端口会明确报告，Core 不误把现有服务接管。
# 设计：使用真实监听器占用端口，覆盖直接 bind 的错误分支。
async def test_start_reports_busy_port() -> None:
    listener = await asyncio.start_server(lambda *_: None, "127.0.0.1", 0)
    async with listener:
        port = listener.sockets[0].getsockname()[1]
        server = SocketServer("127.0.0.1", port)
        with pytest.raises(SystemExit, match="Core port is already in use"):
            await server.start()
