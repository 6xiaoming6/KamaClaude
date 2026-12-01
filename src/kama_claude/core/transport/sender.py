from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

from kama_claude.core.transport.framing import MAX_MESSAGE_BYTES

log = logging.getLogger(__name__)


@dataclass
class _Message:
    data: bytes
    completion: asyncio.Future[None] | None = None


class ConnectionSender:
    # 每条连接只有一个发送任务，积压额度包含正在发送的消息。
    def __init__(
        self, connection: ServerConnection, *, max_messages: int = 128,
        max_bytes: int = MAX_MESSAGE_BYTES, send_timeout: float = 5.0,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        if max_messages <= 0 or max_bytes <= 0 or send_timeout <= 0:
            raise ValueError("sender limits must be positive")
        self.connection = connection
        self._max_messages, self._max_bytes = max_messages, max_bytes
        self._send_timeout = send_timeout
        self._on_failure = on_failure
        self._queue: asyncio.Queue[_Message] = asyncio.Queue()
        self._messages = 0
        self._bytes = 0
        self._current: _Message | None = None
        self._failure: ConnectionError | None = None
        self._accepting = True
        self._close_started = False
        self._dropped = 0
        self._close_lock = asyncio.Lock()
        self._task = asyncio.create_task(self._run(), name="ipc-sender")
        self._task.add_done_callback(self._observe)

    @property
    def closed(self) -> bool:
        return not self._accepting

    @staticmethod
    def _observe(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    # 广播只负责入队，绝不等待网络或空闲位置。
    def enqueue(self, data: bytes) -> None:
        self._put(_Message(data))

    # RPC 与回放等待发送完成，取消等待不会改变其他消息的顺序。
    async def send(self, data: bytes) -> None:
        completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        try:
            self._put(_Message(data, completion))
            await completion
        finally:
            if not completion.done():
                completion.cancel()
            elif not completion.cancelled():
                completion.exception()

    # 入队前同时检查消息数量和正文总字节数。
    def _put(self, message: _Message) -> None:
        if self.closed:
            raise self._failure or ConnectionError("connection sender is closing")
        if (self._messages >= self._max_messages
                or self._bytes + len(message.data) > self._max_bytes):
            error = ConnectionError("client send queue limit exceeded")
            self.abort(error)
            raise error
        self._messages += 1
        self._bytes += len(message.data)
        self._queue.put_nowait(message)

    # 发送已堵塞时直接结束底层连接，让等待者和接收循环立即退出。
    def abort(self, error: ConnectionError) -> None:
        if self._failure is not None:
            return
        self._failure, self._accepting = error, False
        if self._current is not None:
            self._dropped += 1
            self._fail_message(self._current, error)
        while not self._queue.empty():
            message = self._queue.get_nowait()
            self._fail_message(message, error)
            self._release(message)
            self._dropped += 1
        self.connection.transport.abort()
        if self._on_failure is not None:
            try:
                self._on_failure()
            except Exception:
                log.exception("cannot clean up failed connection subscription")
        if self._task is not asyncio.current_task():
            self._task.cancel()
        log.warning("IPC sender closed: %s; discarded=%d", error, self._dropped)

    @staticmethod
    def _fail_message(message: _Message, error: ConnectionError) -> None:
        if message.completion is not None and not message.completion.done():
            message.completion.set_exception(error)

    # 仅在消息离开队列或发送结束后归还额度。
    def _release(self, message: _Message) -> None:
        self._messages -= 1
        self._bytes -= len(message.data)
        self._queue.task_done()

    # 将已编码的 UTF-8 字节按 WebSocket 文本消息发送。
    async def _run(self) -> None:
        while True:
            message = await self._queue.get()
            self._current = message
            try:
                async with asyncio.timeout(self._send_timeout):
                    await self.connection.send(message.data, text=True)
                if message.completion is not None and not message.completion.done():
                    message.completion.set_result(None)
            except asyncio.CancelledError:
                if self._accepting:
                    self.abort(ConnectionError("connection sender cancelled"))
                raise
            except Exception as exc:
                reason = "client send timed out" if isinstance(exc, TimeoutError) else str(exc)
                self.abort(ConnectionError(reason))
                return
            finally:
                self._current = None
                self._release(message)

    # 正常关闭先尝试排空；超时主动丢弃并失败等待，不能无限卡住 Core 退出。
    async def close(self, timeout: float = 2.0) -> None:
        async with self._close_lock:
            self._accepting = False
            try:
                async with asyncio.timeout(timeout):
                    await self._queue.join()
            except TimeoutError:
                self.abort(ConnectionError("sender shutdown timed out"))
            except asyncio.CancelledError:
                self.abort(ConnectionError("sender shutdown cancelled"))
                raise
            finally:
                self._task.cancel()
                done, pending = await asyncio.wait({self._task}, timeout=timeout)
                if pending:
                    log.warning("IPC sender did not finish cancellation")
                    self._task.cancel()
                for task in done:
                    self._observe(task)
                if self._failure is None and not self._close_started:
                    self._close_started = True
                    try:
                        async with asyncio.timeout(timeout):
                            with suppress(ConnectionClosed, OSError):
                                await self.connection.close(code=1001)
                    except TimeoutError:
                        self.abort(ConnectionError("connection close timed out"))
                    except asyncio.CancelledError:
                        self.abort(ConnectionError("connection close cancelled"))
                        raise
