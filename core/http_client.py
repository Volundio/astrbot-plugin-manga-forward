"""异步 HTTP 客户端封装（基于 aiohttp，支持流式落盘防内存溢出、超时、代理与压缩容错）。"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import os
import ssl
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any

import aiohttp

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# 二进制流落盘必须显式以二进制模式打开文件描述符：Windows CRT 下 os.open() 默认
# 是文本模式（_O_TEXT），os.write() 会把字节流中的 0x0A 改写为 0x0D 0x0A，导致
# JPEG/WebP 等图片字节级损坏；POSIX 平台无 O_BINARY，补 0 保持行为不变。
O_BINARY = getattr(os, "O_BINARY", 0)


@dataclass(slots=True)
class HttpResponseData:
    """轻量级异步响应快照（用于小型 JSON/HTML 接口，脱离连接生命周期）。"""

    status: int
    headers: dict[str, str]
    cookies: dict[str, str]
    body: bytes
    url: str

    def text(self, encoding: str = "utf-8") -> str:
        raw = self.body
        if len(raw) >= 3 and raw[0] == 0x1F and raw[1] == 0x8B and raw[2] == 0x08:
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        return raw.decode(encoding, errors="replace")

    def json(self) -> Any:
        txt = self.text("utf-8").lstrip("\ufeff").strip()
        return json.loads(txt)


@dataclass(slots=True)
class HttpStreamResult:
    """64KB 分块流式直写磁盘结果（不在内存中缓存完整图片字节，杜绝大图并发 OOM）。"""

    status: int
    headers: dict[str, str]
    size_bytes: int
    head_bytes: bytes
    error_preview: str = ""


def _extract_set_cookies(resp: aiohttp.ClientResponse) -> dict[str, str]:
    extracted: dict[str, str] = {}
    for k, morsel in resp.cookies.items():
        extracted[k] = morsel.value
    raw_headers = resp.headers.getall("Set-Cookie", [])
    for raw_sc in raw_headers:
        sc = SimpleCookie()
        try:
            sc.load(raw_sc)
            for k, morsel in sc.items():
                extracted[k] = morsel.value
        except Exception:
            first_pair = raw_sc.split(";", 1)[0].strip()
            if "=" in first_pair:
                ck, cv = first_pair.split("=", 1)
                extracted[ck.strip()] = cv.strip()
    return extracted


def _prepare_part_file_sync(dest_path: Path, part_path: Path) -> None:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        part_path.unlink(missing_ok=True)


def _unlink_quiet_sync(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


class AsyncHttpClient:
    """插件级共享异步 HTTP 会话管理器。"""

    def __init__(
        self,
        *,
        timeout_sec: float = 20.0,
        proxy: str = "",
        verify_ssl: bool = True,
    ) -> None:
        self._timeout_sec = max(5.0, float(timeout_sec))
        self._proxy = (proxy or "").strip() or None
        self._verify_ssl = verify_ssl
        self._session: aiohttp.ClientSession | None = None
        self._lock = asyncio.Lock()

    def update_settings(self, *, timeout_sec: float, proxy: str) -> None:
        self._timeout_sec = max(5.0, float(timeout_sec))
        self._proxy = (proxy or "").strip() or None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is not None and not self._session.closed:
            return self._session
        async with self._lock:
            if self._session is not None and not self._session.closed:
                return self._session
            ssl_ctx: ssl.SSLContext | bool = True
            if not self._verify_ssl:
                ssl_ctx = False
            connector = aiohttp.TCPConnector(
                limit=48,
                limit_per_host=20,
                ttl_dns_cache=300,
                keepalive_timeout=15.0,
                ssl=ssl_ctx,
            )
            self._session = aiohttp.ClientSession(
                connector=connector,
                cookie_jar=aiohttp.DummyCookieJar(),
                headers={"User-Agent": DEFAULT_USER_AGENT},
            )
            return self._session

    async def close(self) -> None:
        async with self._lock:
            if self._session is not None and not self._session.closed:
                await self._session.close()
            self._session = None

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        form_data: dict[str, str] | None = None,
        timeout_sec: float | None = None,
        max_bytes: int = 16 * 1024 * 1024,
        allow_ssl_Disable_retry: bool = False,
    ) -> HttpResponseData:
        eff_timeout = aiohttp.ClientTimeout(
            total=max(1.0, float(timeout_sec)) if timeout_sec is not None else self._timeout_sec
        )
        merged_headers = {"User-Agent": DEFAULT_USER_AGENT}
        if headers:
            merged_headers.update(headers)

        async def _do_call(
            ssl_param: bool | None, *, force_close: bool = False
        ) -> HttpResponseData:
            session = await self._get_session()
            req_headers = dict(merged_headers)
            if force_close:
                req_headers["Connection"] = "close"
            kwargs: dict[str, Any] = {
                "headers": req_headers,
                "params": params,
                "json": json_body,
                "data": form_data,
                "timeout": eff_timeout,
                "proxy": self._proxy,
            }
            if ssl_param is not None:
                kwargs["ssl"] = ssl_param

            async with session.request(method.upper(), url, **kwargs) as resp:
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"响应体积超出上限 ({total} > {max_bytes} bytes): {url}")
                    chunks.append(chunk)
                body = b"".join(chunks)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                cookies = _extract_set_cookies(resp)
                return HttpResponseData(
                    status=resp.status,
                    headers=resp_headers,
                    cookies=cookies,
                    body=body,
                    url=str(resp.url),
                )

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                return await _do_call(None, force_close=(attempt > 0))
            except aiohttp.ClientConnectorCertificateError as exc:
                if allow_ssl_Disable_retry:
                    return await _do_call(False, force_close=(attempt > 0))
                raise exc
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.3 * (attempt + 1))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    async def stream_to_file(
        self,
        method: str,
        url: str,
        dest_path: Path,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        timeout_sec: float | None = None,
        max_bytes: int = 18 * 1024 * 1024,
    ) -> HttpStreamResult:
        """按 64KB 分块流式直写磁盘，并在遭遇 CDN 回源截断 (`ContentLengthError`) 时自动发起 HTTP 206 断点续传。"""
        base_t = max(5.0, float(timeout_sec if timeout_sec is not None else self._timeout_sec))
        eff_timeout = aiohttp.ClientTimeout(
            total=max(60.0, base_t * 3),
            sock_connect=min(15.0, base_t),
            sock_read=base_t,
        )
        base_headers = {"User-Agent": DEFAULT_USER_AGENT}
        if headers:
            base_headers.update(headers)

        upper_method = method.upper()
        allow_range_resume = upper_method == "GET" and json_body is None
        max_segments = 4 if allow_range_resume else 1

        part_path = dest_path.with_suffix(dest_path.suffix + ".part")
        await asyncio.to_thread(_prepare_part_file_sync, dest_path, part_path)

        head_buf = bytearray()
        total_written = 0
        expected_total: int | None = None
        last_headers: dict[str, str] = {}
        did_range_mismatch_fallback = False

        try:
            seg_idx = 0
            while seg_idx < max_segments:
                session = await self._get_session()
                req_headers = dict(base_headers)
                if seg_idx > 0:
                    # 发生中途断流后强制新建干净 TCP 连接，若已有落盘字节则携带 Range 断点续传
                    req_headers["Connection"] = "close"
                    if allow_range_resume and total_written > 0:
                        req_headers["Range"] = f"bytes={total_written}-"

                current_is_encoded = False
                try:
                    async with session.request(
                        upper_method,
                        url,
                        headers=req_headers,
                        json=json_body,
                        timeout=eff_timeout,
                        proxy=self._proxy,
                    ) as resp:
                        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                        last_headers = resp_headers
                        content_enc = (resp_headers.get("content-encoding") or "").strip().lower()
                        current_is_encoded = content_enc not in ("", "identity")

                        if resp.status == 206 and total_written > 0:
                            cr = resp_headers.get("content-range") or ""
                            if current_is_encoded or not cr.startswith(f"bytes {total_written}-"):
                                # 边缘节点返回了压缩流或不匹配的 Range 偏移，安全回退为从头全量覆盖重写
                                total_written = 0
                                head_buf.clear()
                                expected_total = None
                                if not did_range_mismatch_fallback:
                                    did_range_mismatch_fallback = True
                                else:
                                    seg_idx += 1
                                continue
                            if expected_total is None and "/" in cr:
                                total_part = cr.rsplit("/", 1)[-1].strip()
                                if total_part.isdigit():
                                    cr_total = int(total_part)
                                    if cr_total > max_bytes:
                                        raise ValueError(
                                            f"远端声明文件体积超限 ({cr_total} > {max_bytes} bytes)"
                                        )
                                    expected_total = cr_total
                            open_flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | O_BINARY
                        elif resp.status == 200:
                            expected_total = None
                            cl_str = resp_headers.get("content-length") or ""
                            if not current_is_encoded and cl_str.isdigit():
                                cl_val = int(cl_str)
                                if cl_val > max_bytes:
                                    raise ValueError(
                                        f"远端声明文件体积超限 ({cl_val} > {max_bytes} bytes)"
                                    )
                                expected_total = cl_val
                            total_written = 0
                            head_buf.clear()
                            open_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | O_BINARY
                        else:
                            err_buf = bytearray()
                            async for chunk in resp.content.iter_chunked(4096):
                                err_buf.extend(chunk)
                                if len(err_buf) >= 512:
                                    break
                            preview = bytes(err_buf[:256]).decode("utf-8", errors="replace")
                            await asyncio.to_thread(_unlink_quiet_sync, part_path)
                            return HttpStreamResult(
                                status=resp.status,
                                headers=resp_headers,
                                size_bytes=0,
                                head_bytes=b"",
                                error_preview=preview,
                            )

                        fd = await asyncio.to_thread(os.open, str(part_path), open_flags, 0o644)
                        try:
                            async for chunk in resp.content.iter_chunked(65536):
                                if not chunk:
                                    continue
                                if len(head_buf) < 32:
                                    need = 32 - len(head_buf)
                                    head_buf.extend(chunk[:need])
                                total_written += len(chunk)
                                if total_written > max_bytes:
                                    raise ValueError(
                                        f"流式下载体积超出安全上限 ({total_written} > {max_bytes} bytes)"
                                    )
                                await asyncio.to_thread(os.write, fd, chunk)
                        finally:
                            await asyncio.to_thread(os.close, fd)

                        if expected_total is not None and total_written < expected_total:
                            raise aiohttp.ClientPayloadError(
                                f"响应字节未完整接收 ({total_written}/{expected_total} bytes)"
                            )

                        await asyncio.to_thread(os.replace, part_path, dest_path)
                        return HttpStreamResult(
                            status=200,
                            headers=last_headers,
                            size_bytes=total_written,
                            head_bytes=bytes(head_buf),
                        )
                except (
                    aiohttp.ClientPayloadError,
                    aiohttp.ServerDisconnectedError,
                    asyncio.TimeoutError,
                ):
                    if current_is_encoded:
                        total_written = 0
                        head_buf.clear()
                        expected_total = None
                    if seg_idx + 1 < max_segments:
                        seg_idx += 1
                        await asyncio.sleep(0.25 * seg_idx)
                        continue
                    raise
        except BaseException:
            try:
                await asyncio.to_thread(_unlink_quiet_sync, part_path)
            except BaseException:
                _unlink_quiet_sync(part_path)
            raise

        await asyncio.to_thread(_unlink_quiet_sync, part_path)
        raise aiohttp.ClientPayloadError(f"流式断点续传未能在上限轮次内完成: {url}")

    async def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        timeout_sec: float | None = None,
        max_bytes: int = 16 * 1024 * 1024,
    ) -> HttpResponseData:
        return await self.request(
            "GET",
            url,
            headers=headers,
            params=params,
            timeout_sec=timeout_sec,
            max_bytes=max_bytes,
        )

    async def post(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        form_data: dict[str, str] | None = None,
        timeout_sec: float | None = None,
    ) -> HttpResponseData:
        return await self.request(
            "POST",
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            form_data=form_data,
            timeout_sec=timeout_sec,
        )
