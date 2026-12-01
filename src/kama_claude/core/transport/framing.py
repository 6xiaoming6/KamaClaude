from pydantic import BaseModel

MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class MessageTooLargeError(ConnectionError):
    pass


# 每条 WebSocket 文本消息承载一个 JSON，按 UTF-8 正文字节限长。
def encode_message(message: BaseModel, limit: int = MAX_MESSAGE_BYTES) -> bytes:
    payload = message.model_dump_json().encode("utf-8")
    if len(payload) > limit:
        raise MessageTooLargeError(f"IPC message exceeds {limit} bytes")
    return payload
