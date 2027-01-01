"""stream_to_file 落盘必须以二进制模式打开文件描述符。

Windows CRT 下 os.open() 缺少 os.O_BINARY 时默认文本模式，os.write() 会把
字节流中的 0x0A 改写为 0x0D 0x0A，导致 JPEG/WebP 图片字节级损坏（issue #1）。
本测试验证：落盘内容与响应字节逐位一致，且 os.open 标志始终携带 O_BINARY。
"""

import asyncio
import os
from pathlib import Path

import pytest

from core.http_client import AsyncHttpClient

# 构造带大量 0x0A 的伪 JPEG 字节流（SOI/APP0 头 + 嵌入换行的量化表段）
PAYLOAD = bytes([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10]) + bytes(range(256)) * 4


class _FakeContent:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, size: int):
        for i in range(0, len(self._data), size):
            yield self._data[i : i + size]


class _FakeResponse:
    def __init__(self, data: bytes) -> None:
        self.status = 200
        self.headers = {"Content-Length": str(len(data))}
        self.content = _FakeContent(data)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def request(self, *args, **kwargs):
        return _FakeResponse(self._data)

    @property
    def closed(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_stream_to_file_preserves_bytes_and_opens_binary(tmp_path: Path) -> None:
    client = AsyncHttpClient()
    dest = tmp_path / "page.jpg"

    captured_flags: list[int] = []
    real_open = os.open

    def spy_open(path, flags, mode=0o666, **kwargs):
        captured_flags.append(flags)
        return real_open(path, flags, mode, **kwargs)

    original_session = client._session
    original_lock = client._lock
    client._session = _FakeSession(PAYLOAD)  # type: ignore[assignment]
    client._lock = asyncio.Lock()
    try:
        import unittest.mock as mock

        with mock.patch("os.open", side_effect=spy_open):
            result = await client.stream_to_file("GET", "https://example.test/img.jpg", dest)
    finally:
        client._session = original_session
        client._lock = original_lock

    assert result.status == 200
    assert result.size_bytes == len(PAYLOAD)
    assert result.head_bytes == PAYLOAD[:32]

    written = dest.read_bytes()
    # 落盘内容必须逐字节一致：0x0A 不得被改写为 0x0D 0x0A
    assert written == PAYLOAD
    assert b"\x0d\x0a" not in written

    # 无论平台如何，文件描述符都必须以二进制模式打开
    assert captured_flags, "os.open 未被调用"
    binary_flag = getattr(os, "O_BINARY", 0)
    for flags in captured_flags:
        assert flags & binary_flag == binary_flag or binary_flag == 0
        assert flags & os.O_WRONLY
