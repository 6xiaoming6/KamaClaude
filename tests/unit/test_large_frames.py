from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from kama_claude.core.bus.envelope import MESSAGE_TOO_LARGE, HandlerError, JsonRpcSuccess
from kama_claude.core.bus.events import RunStartedEvent
from kama_claude.core.transport import ipc_broadcaster, socket_client, socket_server
from kama_claude.core.transport.framing import MessageTooLargeError, encode_message
from kama_claude.core.transport.sender import ConnectionSender
from kama_claude.core.transport.socket_client import IpcError, SocketClient
from kama_claude.core.transport.socket_server import SocketServer


@pytest.fixture
def small_frames(monkeypatch):
    monkeypatch.setattr(socket_client, "_MAX_MESSAGE_BYTES", 256)
    monkeypatch.setattr(socket_server, "_MAX_MESSAGE_BYTES", 256)


async def start_server() -> tuple[SocketServer, int]:
    server = SocketServer("127.0.0.1", 0)

    async def ping(params):
        return {"ok": True}

    server.register("ping", ping)
    await server.start()
    return server, server._server.sockets[0].getsockname()[1]


@pytest.mark.parametrize("fragmented", [True, False])
# 功能：超限消息关闭对应连接，其他客户端仍可使用 Core。
# 设计：对完整消息和跨帧消息分别发送超限文本，验证限制按消息而非单帧计算。
async def test_server_rejects_oversized_message_and_still_serves_others(small_frames, fragmented):
    server, port = await start_server()
    errors = []
    loop = asyncio.get_running_loop()
    original = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, error: errors.append(error))
    try:
        async with connect(f"ws://127.0.0.1:{port}", proxy=None) as connection:
            with pytest.raises(ConnectionClosed) as exc:
                await connection.send(["x" * 150, "x" * 150] if fragmented else "x" * 300)
                await asyncio.wait_for(connection.recv(), 2)
            assert exc.value.rcvd is not None and exc.value.rcvd.code == 1009
        client = SocketClient("127.0.0.1", port)
        await client.connect()
        receiver = asyncio.create_task(client.run_event_loop())
        try:
            assert await asyncio.wait_for(client.send_command("ping", {}), 2) == {"ok": True}
        finally:
            await client.close()
            await receiver
        assert not errors
    finally:
        await server.stop()
        loop.set_exception_handler(original)


@pytest.mark.parametrize("error_response", [False, True])
async def test_server_returns_correlated_error_for_oversized_response(small_frames, error_response):
    server, port = await start_server()

    async def large(params):
        if error_response:
            raise HandlerError(-32100, "中" * 300)
        return {"data": "中" * 300}

    server.register("large", large)
    client = SocketClient("127.0.0.1", port)
    await client.connect()
    receiver = asyncio.create_task(client.run_event_loop())
    try:
        with pytest.raises(IpcError) as exc:
            await asyncio.wait_for(client.send_command("large", {}), 2)
        assert exc.value.code == MESSAGE_TOO_LARGE
        assert await asyncio.wait_for(client.send_command("ping", {}), 2) == {"ok": True}
        assert not client._pending
    finally:
        await client.close()
        await receiver
        await server.stop()


async def test_local_oversized_request_does_not_send_or_break_connection(small_frames):
    server, port = await start_server()
    client = SocketClient("127.0.0.1", port)
    await client.connect()
    receiver = asyncio.create_task(client.run_event_loop())
    try:
        with pytest.raises(IpcError) as exc:
            await client.send_command("ping", {"data": "中" * 100})
        assert exc.value.code == MESSAGE_TOO_LARGE and not client._pending
        assert await asyncio.wait_for(client.send_command("ping", {}), 2) == {"ok": True}
    finally:
        await client.close()
        await receiver
        await server.stop()


# 功能：客户端收到超限消息后及时结束所有 RPC 等待。
# 设计：假 Core 发送完整或分片文本，随后保持连接直到客户端发出关闭帧。
@pytest.mark.parametrize("fragmented", [True, False])
async def test_client_fails_all_waiters_on_oversized_response_without_waiting_for_eof(
    small_frames, fragmented,
):
    disconnected = asyncio.Event()

    async def handle(connection):
        requests = [json.loads(await connection.recv()) for _ in range(2)]
        payload = json.dumps({
            "jsonrpc": "2.0", "id": requests[0]["id"], "result": {"data": "x" * 500},
        })
        if fragmented:
            await connection.send([payload[i:i + 200] for i in range(0, len(payload), 200)])
        else:
            await connection.send(payload)
        await connection.wait_closed()
        disconnected.set()

    server = await serve(handle, "127.0.0.1", 0)
    async with server:
        client = SocketClient("127.0.0.1", server.sockets[0].getsockname()[1])
        await client.connect()
        receiver = asyncio.create_task(client.run_event_loop())
        results = await asyncio.wait_for(asyncio.gather(
            client.send_command("one", {}), client.send_command("two", {}),
            return_exceptions=True,
        ), 2)
        assert all(isinstance(result, MessageTooLargeError) for result in results)
        await asyncio.wait_for(receiver, 2)
        await asyncio.wait_for(disconnected.wait(), 2)
        assert not client._pending and client._connection is None


async def test_oversized_push_closes_only_matching_subscriber(monkeypatch):
    monkeypatch.setattr(ipc_broadcaster, "encode_message", lambda msg: encode_message(msg, 256))
    broadcaster = ipc_broadcaster.IpcEventBroadcaster()
    connection = Mock(spec=ServerConnection)
    connection.transport = Mock()
    other = Mock(spec=ServerConnection)
    sender = ConnectionSender(connection)
    other_sender = ConnectionSender(other)
    broadcaster.subscribe(sender, ["run.*"])
    broadcaster.subscribe(other_sender, ["tool.*"])
    await broadcaster.handle(RunStartedEvent(run_id="r", goal="x" * 300, ts="t"))
    connection.transport.abort.assert_called_once_with()
    connection.send.assert_not_called()
    assert [sub.sender for sub in broadcaster._subscriptions] == [other_sender]
    await sender.close()
    await other_sender.close()


def test_frame_limit_counts_encoded_utf8_bytes():
    response = JsonRpcSuccess(id="r", result="中" * 80)
    assert len(response.model_dump_json()) < 256
    with pytest.raises(MessageTooLargeError):
        encode_message(response, 256)


async def test_unrepresentable_response_id_closes_connection_without_unhandled_exception(small_frames):
    server = SocketServer("127.0.0.1", 0)
    connection = Mock(spec=ServerConnection)
    connection.transport = Mock()
    sender = ConnectionSender(connection)
    server._senders[connection] = sender
    await server._send(connection, JsonRpcSuccess(id="x" * 300, result={}))
    await sender.close()
    connection.transport.abort.assert_called_once_with()
    connection.send.assert_not_called()
