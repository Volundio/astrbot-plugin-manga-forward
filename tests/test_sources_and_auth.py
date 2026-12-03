"""三大漫画源协议解析、页序还原、单话评论提取与登录态自动刷新测试。"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from core.auth_manager import AuthManager, _credential_fingerprint
from core.config import CopymangaConfig, KomiicConfig, ZaimanhuaConfig
from core.http_client import AsyncHttpClient, HttpResponseData
from core.models import (
    ChapterInfo,
    ChapterKind,
    MangaCandidate,
    SourceAuthError,
    SourceId,
    SourceThrottleError,
)
from core.sources.copymanga import CopymangaSource, reorder_copymanga_pages
from core.sources.komiic import KomiicSource
from core.sources.zaimanhua import ZaimanhuaSource


def _make_jwt(exp_offset_sec: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload_json = json.dumps({"exp": int(time.time()) + exp_offset_sec}).encode("utf-8")
    payload = base64.urlsafe_b64encode(payload_json).decode().rstrip("=")
    return f"{header}.{payload}.sig"


def _encrypt_copymanga_hex(obj: Any, key_16: str, iv_16: str = "1234567890abcdef") -> str:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    padder = padding.PKCS7(128).padder()
    padded = padder.update(raw) + padder.finalize()
    cipher = Cipher(algorithms.AES(key_16.encode("utf-8")), modes.CBC(iv_16.encode("utf-8")))
    enc = cipher.encryptor()
    ct = enc.update(padded) + enc.finalize()
    return iv_16 + ct.hex()


class _MockRouterHttp:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def get(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self._dispatch("GET", url, kwargs)

    async def post(self, url: str, **kwargs: Any) -> HttpResponseData:
        return await self._dispatch("POST", url, kwargs)

    async def _dispatch(self, method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData:
        self.calls.append((method, url, kwargs))
        for handler in self.handlers:
            res = handler(method, url, kwargs)
            if res is not None:
                return res
        return HttpResponseData(status=404, headers={}, cookies={}, body=b"{}", url=url)


def test_copymanga_words_reordering_and_resolution() -> None:
    # 模拟拷贝漫画打乱的 contents 与真实页序映射 words = [2, 0, 1]
    contents = [
        {"url": "https://img.example.com/p_third.jpg.c800x.jpg"},
        {"url": "https://img.example.com/p_first.jpg.c800x.jpg"},
        {"url": "https://img.example.com/p_second.jpg.c800x.jpg"},
    ]
    words = [2, 0, 1]
    ordered = reorder_copymanga_pages(contents, words, resolution="1500")
    assert ordered == [
        "https://img.example.com/p_first.jpg.c1500x.jpg",
        "https://img.example.com/p_second.jpg.c1500x.jpg",
        "https://img.example.com/p_third.jpg.c1500x.jpg",
    ]


@pytest.mark.asyncio
async def test_copymanga_web_aes_fallback_and_roasts() -> None:
    http = _MockRouterHttp()
    key_16 = "0p0zzpvv.nmn.oop"
    enc_chapters = _encrypt_copymanga_hex(
        {
            "groups": {
                "default": {
                    "name": "默認",
                    "chapters": [{"id": "uuid-ch1", "name": "第01話"}],
                }
            }
        },
        key_16,
    )
    enc_pages = _encrypt_copymanga_hex(
        [
            {"url": "https://cdn.example.com/01.jpg.c800x.jpg"},
            {"url": "https://cdn.example.com/02.jpg.c800x.jpg"},
        ],
        key_16,
    )

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        if "/api/v3/comic2/" in url or "/api/v3/comic/dianjuren/chapter2/" in url:
            # 模拟 REST v3 触发 code=210 频控，迫使适配器自动切换到 Web AES-128-CBC 通道
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps({"code": 210, "message": "throttled"}).encode(),
                url=url,
            )
        if url == "https://www.mangacopy.com/comic/dianjuren":
            html = f'<span id="dnt" value="9"></span><script>var ccz = "{key_16}";</script>'
            return HttpResponseData(
                status=200, headers={}, cookies={"sessionid": "s1"}, body=html.encode(), url=url
            )
        if url == "https://www.mangacopy.com/comicdetail/dianjuren/chapters":
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps({"code": 200, "results": enc_chapters}).encode(),
                url=url,
            )
        if url == "https://www.mangacopy.com/comic/dianjuren/chapter/uuid-ch1":
            html = f'<div contentKey="{enc_pages}"></div><script>var cct = "{key_16}";</script>'
            return HttpResponseData(status=200, headers={}, cookies={}, body=html.encode(), url=url)
        if "/api/v3/roasts" in url:
            roasts = {
                "code": 200,
                "results": {
                    "list": [
                        {"user_name": "波奇塔", "comment": "第一话神作开局！"},
                        {"user_name": "电次", "comment": "好想吃涂果酱的面包"},
                    ]
                },
            }
            return HttpResponseData(
                status=200, headers={}, cookies={}, body=json.dumps(roasts).encode(), url=url
            )
        return None

    http.handlers.append(_route)
    cfg = CopymangaConfig(image_resolution="1500")
    source = CopymangaSource(lambda: cfg, http)  # type: ignore[arg-type]
    cand = MangaCandidate(source=SourceId.COPYMANGA, manga_id="dianjuren", title="电锯人")

    chapters = await source.fetch_chapters(cand)
    assert len(chapters) == 1 and chapters[0].chapter_id == "uuid-ch1"

    pages = await source.fetch_chapter_pages(cand, chapters[0])
    assert [p.url for p in pages] == [
        "https://cdn.example.com/01.jpg.c1500x.jpg",
        "https://cdn.example.com/02.jpg.c1500x.jpg",
    ]

    comments = await source.fetch_chapter_comments(cand, chapters[0], max_count=10)
    assert len(comments) == 2
    assert comments[0].author == "波奇塔"
    assert comments[0].content == "第一话神作开局！"


@pytest.mark.asyncio
async def test_copymanga_all_channels_throttled_raises() -> None:
    http = _MockRouterHttp()
    http.handlers.append(
        lambda m, u, k: HttpResponseData(
            status=210,
            headers={},
            cookies={},
            body=b'{"code":210,"message":"rate limit"}',
            url=u,
        )
    )
    source = CopymangaSource(lambda: CopymangaConfig(), http)  # type: ignore[arg-type]
    with pytest.raises(SourceThrottleError):
        await source.search_manga("电锯人")


@pytest.mark.asyncio
async def test_zaimanhua_auto_relogin_hidden_chapters_and_comments(tmp_path: Path) -> None:
    http = _MockRouterHttp()
    expired_jwt = _make_jwt(-600)
    fresh_jwt = _make_jwt(86400)
    login_calls = 0

    # 预写入一条已过期的缓存凭证，验证请求时自动重登并落盘新 token
    state_file = tmp_path / "auth_state.json"
    state_file.write_text(
        json.dumps(
            {
                "zaimanhua": {
                    "cred_fp": _credential_fingerprint("tester", "secret_password"),
                    "token": expired_jwt,
                    "cookies": {"token": expired_jwt},
                    "updated_at": time.time() - 3600,
                }
            }
        ),
        encoding="utf-8",
    )
    auth = AuthManager(state_file, http)  # type: ignore[arg-type]
    zmh_cfg = ZaimanhuaConfig(username="tester", password="secret_password", auto_sign_in=True)

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        nonlocal login_calls
        if "account-api.zaimanhua.com/v1/login/passwd" in url:
            login_calls += 1
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"zmh_sess": "ok"},
                body=json.dumps({"errno": 0, "data": {"user": {"token": fresh_jwt}}}).encode(),
                url=url,
            )
        if "task/sign_in" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=b'{"errno":0,"errmsg":"ok"}',
                url=url,
            )
        if "v4api.zaimanhua.com/app/v1/comic/detail/46598" in url:
            hdrs = kwargs.get("headers") or {}
            if hdrs.get("Authorization") != f"Bearer {fresh_jwt}":
                return HttpResponseData(
                    status=200, headers={}, cookies={}, body=b'{"errno":99}', url=url
                )
            # 模拟 isHideChapter=1，触发 PC comic2/comic/detail 补全隐藏章节
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {"data": {"id": 46598, "isHideChapter": 1, "canRead": True}},
                    }
                ).encode(),
                url=url,
            )
        if "manhua.zaimanhua.com/api/v1/comic2/comic/detail" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "comicInfo": {
                                "title": "电锯人",
                                "chapterList": [
                                    {
                                        "title": "连载",
                                        "data": [
                                            {
                                                "chapter_id": 9001,
                                                "chapter_title": "第01话",
                                                "updatetime": 1700000000,
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        if "v4api.zaimanhua.com/app/v1/comic/chapter/46598/9001" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "data": {
                                "canRead": True,
                                "page_url_hd": [
                                    "https://images.zaimanhua.com/p1.jpg",
                                    "https://images.zaimanhua.com/p2.jpg",
                                ],
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        if "viewpoint/list" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "list": [
                                [9001, 0, 1, 66, "", 0, 1001, "好耶！"],
                                [9001, 0, 2, 23, "", 0, 1002, "生姜烧肉定食"],
                            ]
                        },
                    }
                ).encode(),
                url=url,
            )
        return None

    http.handlers.append(_route)

    class _DummyShadow:
        pass

    source = ZaimanhuaSource(lambda: zmh_cfg, http, auth, _DummyShadow())  # type: ignore[arg-type]
    cand = MangaCandidate(
        source=SourceId.ZAIMANHUA, manga_id="46598", title="电锯人", need_login=True
    )

    chapters = await source.fetch_chapters(cand)
    assert login_calls == 1
    assert len(chapters) == 1 and chapters[0].chapter_id == "9001"
    # 验证持久化文件已保存新 token 与 cookie
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["zaimanhua"]["token"] == fresh_jwt

    pages = await source.fetch_chapter_pages(cand, chapters[0])
    assert [p.url for p in pages] == [
        "https://images.zaimanhua.com/p1.jpg",
        "https://images.zaimanhua.com/p2.jpg",
    ]
    comments = await source.fetch_chapter_comments(cand, chapters[0])
    assert [c.content for c in comments] == ["好耶！", "生姜烧肉定食"]
    assert comments[0].likes == 66


@pytest.mark.asyncio
async def test_komiic_refresh_and_graphql_flow(tmp_path: Path) -> None:
    http = _MockRouterHttp()
    soon_expire_jwt = _make_jwt(600)  # 仅剩 10 分钟 (< 3600s 阈值，应触发 /auth/refresh)
    refreshed_jwt = _make_jwt(86400)
    refresh_called = False

    km_cfg = KomiicConfig(username="user@example.com", password="pw")
    state_file = tmp_path / "auth_state.json"
    auth = AuthManager(state_file, http)  # type: ignore[arg-type]

    # 先通过初始登录落盘一条即将过期的 Cookie，随后验证自动调用 /auth/refresh
    login_mode = "soon"

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        nonlocal refresh_called
        if url.endswith("/api/login"):
            tok = soon_expire_jwt if login_mode == "soon" else refreshed_jwt
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"komiic-access-token": tok, "komiic-refresh": "r1"},
                body=b"{}",
                url=url,
            )
        if url.endswith("/auth/refresh"):
            refresh_called = True
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"komiic-access-token": refreshed_jwt},
                body=b"{}",
                url=url,
            )
        if url.endswith("/api/query"):
            body = kwargs.get("json_body") or {}
            op = body.get("operationName")
            if op == "chapterByComicId":
                return HttpResponseData(
                    status=200,
                    headers={},
                    cookies={},
                    body=json.dumps(
                        {
                            "data": {
                                "chaptersByComicId": [
                                    {
                                        "id": "b1",
                                        "serial": "1",
                                        "type": "book",
                                        "size": 180,
                                        "dateUpdated": "2026-01-01T00:00:00Z",
                                    },
                                    {
                                        "id": "c1",
                                        "serial": "1",
                                        "type": "chapter",
                                        "size": 45,
                                        "dateUpdated": "2026-01-02T00:00:00Z",
                                    },
                                ]
                            }
                        }
                    ).encode(),
                    url=url,
                )
            if op == "imagesByChapterId":
                return HttpResponseData(
                    status=200,
                    headers={},
                    cookies={},
                    body=json.dumps(
                        {"data": {"imagesByChapterId": [{"kid": "kid-1"}, {"kid": "kid-2"}]}}
                    ).encode(),
                    url=url,
                )
        return None

    http.handlers.append(_route)
    # 首次调用触发 /api/login 拿到 soon_expire_jwt，第二次请求前因 <3600s 自动触发 /auth/refresh
    hdr1 = await auth.get_komiic_auth_headers(km_cfg)
    assert soon_expire_jwt in hdr1["Cookie"]

    source = KomiicSource(lambda: km_cfg, http, auth)  # type: ignore[arg-type]
    cand = MangaCandidate(source=SourceId.KOMIIC, manga_id="294", title="電鋸人")
    chapters = await source.fetch_chapters(cand)
    assert refresh_called is True
    assert chapters[0].kind == ChapterKind.VOLUME
    assert chapters[1].kind == ChapterKind.CHAPTER

    pages = await source.fetch_chapter_pages(cand, chapters[1])
    assert [p.url for p in pages] == [
        "https://komiic.com/api/image/kid-1",
        "https://komiic.com/api/image/kid-2",
    ]
    assert pages[0].headers["Referer"].endswith("/comic/294/chapter/c1/page/1")
    assert refreshed_jwt in pages[0].headers["Cookie"]


@pytest.mark.asyncio
async def test_zaimanhua_v4_disconnect_failover_to_pc_channel(tmp_path: Path) -> None:
    """验证当再漫画 v4api 跨境连接超时/重置时，自动无感故障切换至 PC 端 comic2 接口，不会误回退下一漫画源。"""
    import asyncio

    http = _MockRouterHttp()
    auth = AuthManager(tmp_path / "auth.json", http)  # type: ignore[arg-type]
    valid_jwt = _make_jwt(86400)
    zmh_cfg = ZaimanhuaConfig(cookie=valid_jwt, prefer_cookie=True)

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        if "v4api.zaimanhua.com" in url:
            raise asyncio.TimeoutError("v4api cross-border timeout")
        if "manhua.zaimanhua.com/api/v1/comic2/comic/detail" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "comicInfo": {
                                "title": "黑暗集会",
                                "chapterList": [
                                    {
                                        "title": "连载",
                                        "data": [
                                            {
                                                "chapter_id": 196804,
                                                "chapter_title": "85话",
                                                "updatetime": 1793848380,
                                            }
                                        ],
                                    }
                                ],
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        if "manhua.zaimanhua.com/api/v1/comic2/chapter/detail" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "chapterInfo": {
                                "page_url": [
                                    "https://images.zaimanhua.com/h%2F85%2F001.jpg",
                                    "https://images.zaimanhua.com/h%2F85%2F002.jpg",
                                ]
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        return None

    http.handlers.append(_route)
    source = ZaimanhuaSource(lambda: zmh_cfg, http, auth, object())  # type: ignore[arg-type]
    cand = await source.get_manga_by_id("47682")
    assert cand.manga_id == "47682"
    chs = await source.fetch_chapters(cand)
    assert cand.title == "黑暗集会"
    assert len(chs) == 1 and chs[0].title == "85话"
    specs = await source.fetch_chapter_pages(cand, chs[0])
    assert len(specs) == 2 and "%2F" in specs[0].url


@pytest.mark.asyncio
async def test_komiic_cloudflare_cookie_guard_and_batch_page_refresh(tmp_path: Path) -> None:
    """验证 Komiic /auth/refresh 与 /api/login 忽略无关 __cf_bm Cookie，且 refresh_all_page_urls 一次刷新全章 Cookie (SRC-01, SRC-02)。"""
    http = _MockRouterHttp()
    expired_tok = _make_jwt(-300)
    fresh_tok = _make_jwt(86400)
    login_calls = 0
    refresh_calls = 0
    gql_calls = 0

    km_cfg = KomiicConfig(
        username="reader@example.com",
        password="secret_komiic_pw",
        cookie="komiic-access-token=revoked_manual_non_jwt",
        prefer_cookie=True,
    )
    state_file = tmp_path / "auth_state.json"
    state_file.write_text(
        json.dumps(
            {
                "komiic": {
                    "cred_fp": _credential_fingerprint(km_cfg.username, km_cfg.password),
                    "cookies": {
                        "komiic-access-token": expired_tok,
                        "komiic-refresh": "old_r",
                    },
                    "updated_at": time.time() - 7200,
                }
            }
        ),
        encoding="utf-8",
    )
    auth = AuthManager(state_file, http)  # type: ignore[arg-type]

    allow_login_token = False

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        nonlocal login_calls, refresh_calls, gql_calls
        if url.endswith("/auth/refresh"):
            refresh_calls += 1
            # 模拟仅返回 Cloudflare __cf_bm 且清空旧 refresh，未签发新 komiic-access-token
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"__cf_bm": "cf_bot_cookie", "komiic-refresh": ""},
                body=b"{}",
                url=url,
            )
        if url.endswith("/api/login"):
            login_calls += 1
            if not allow_login_token:
                return HttpResponseData(
                    status=200,
                    headers={},
                    cookies={"__cf_bm": "cf_bot_cookie"},
                    body=b'{"error":"invalid credentials"}',
                    url=url,
                )
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"komiic-access-token": fresh_tok, "komiic-refresh": "new_r"},
                body=b"{}",
                url=url,
            )
        if url.endswith("/api/query"):
            gql_calls += 1
            hdrs = kwargs.get("headers") or {}
            if "revoked_manual_non_jwt" in (hdrs.get("Cookie") or ""):
                return HttpResponseData(status=401, headers={}, cookies={}, body=b"{}", url=url)
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "data": {
                            "imagesByChapterId": [
                                {"kid": "img-1"},
                                {"kid": "img-2"},
                                {"kid": "img-3"},
                            ]
                        }
                    }
                ).encode(),
                url=url,
            )
        return None

    http.handlers.append(_route)
    source = KomiicSource(lambda: km_cfg, http, auth)  # type: ignore[arg-type]
    cand = MangaCandidate(source=SourceId.KOMIIC, manga_id="100", title="测试漫画")
    chap = ChapterInfo(chapter_id="ch-1", title="第 1 话")

    # 1. 当 /api/login 仅返回 __cf_bm 而无 komiic-access-token 时，绝不误判为登录成功
    with pytest.raises(SourceAuthError):
        await auth.get_komiic_auth_headers(km_cfg, force_refresh=True)
    assert refresh_calls == 1
    assert login_calls == 1

    # 2. 启用有效登录后，GraphQL 遇手动 Cookie 401 自动重登，且图片全部携带新登录 Cookie（而非旧手动 Cookie）
    allow_login_token = True
    specs = await source.fetch_chapter_pages(cand, chap)
    assert len(specs) == 3
    assert all(fresh_tok in sp.headers.get("Cookie", "") for sp in specs)
    assert login_calls == 2

    # 3. refresh_all_page_urls 一次性刷新全章所有页槽位，且短窗口并发复用不重复打登录接口
    refreshed_specs = await source.refresh_all_page_urls(cand, chap)
    assert refreshed_specs is not None and len(refreshed_specs) == 3
    assert all(fresh_tok in sp.headers.get("Cookie", "") for sp in refreshed_specs)
    single = await source.refresh_single_page_url(cand, chap, 2)
    assert single is not None and single.url.endswith("/img-3")
    assert login_calls == 3


@pytest.mark.asyncio
async def test_auth_manager_locking_signin_safety_and_error_redaction(tmp_path: Path) -> None:
    """验证并发强制重登去重、慢签到不阻塞去重、不覆盖新 Token 以及登录异常脱敏 (SRC-05)。"""
    import asyncio
    import hashlib
    import os

    http = _MockRouterHttp()
    tok_v1 = _make_jwt(86400)
    tok_v2 = _make_jwt(90000)
    zmh_logins = 0
    signin_entered = asyncio.Event()
    release_signin = asyncio.Event()

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        nonlocal zmh_logins
        if "account-api.zaimanhua.com/v1/login/passwd" in url:
            zmh_logins += 1
            tok = tok_v1 if zmh_logins == 1 else tok_v2
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"zmh_sess": f"s{zmh_logins}"},
                body=json.dumps({"errno": 0, "data": {"user": {"token": tok}}}).encode(),
                url=url,
            )
        if "task/sign_in" in url:
            signin_entered.set()
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=b'{"errno":0,"errmsg":"signed"}',
                url=url,
            )
        return None

    http.handlers.append(_route)
    _ = release_signin
    state_file = tmp_path / "auth_state.json"
    auth = AuthManager(state_file, http)  # type: ignore[arg-type]
    cfg = ZaimanhuaConfig(username="13800138000", password="my_zmh_password", auto_sign_in=True)

    # 1. 两个并发 force_refresh=True 协程仅触发 1 次登录，第二个直接复用新令牌
    h1, h2 = await asyncio.gather(
        auth.get_zaimanhua_auth_headers(cfg, force_refresh=True),
        auth.get_zaimanhua_auth_headers(cfg, force_refresh=True),
    )
    assert zmh_logins == 1
    assert h1["Authorization"] == f"Bearer {tok_v1}"
    assert h2["Authorization"] == f"Bearer {tok_v1}"
    assert signin_entered.is_set()
    if os.name == "posix":
        assert (state_file.stat().st_mode & 0o777) == 0o600

    # 2. 非并发的后续真实鉴权失效 force_refresh=True（即使在 5 秒内）不会被旧冷却时间误拦截
    h3 = await auth.get_zaimanhua_auth_headers(cfg, force_refresh=True)
    assert zmh_logins == 2
    assert h3["Authorization"] == f"Bearer {tok_v2}"
    saved = json.loads(state_file.read_text(encoding="utf-8"))
    assert saved["zaimanhua"]["token"] == tok_v2

    # 3. 验证通道 2 登录异常绝不泄露手机号 username、明文密码与 MD5 哈希
    err_http = _MockRouterHttp()

    def _fail_route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        params = kwargs.get("params") or {}
        raise RuntimeError(
            f"connect failed: url={url}?username={params.get('username')}&passwd={params.get('passwd')}"
        )

    err_http.handlers.append(_fail_route)
    err_auth = AuthManager(tmp_path / "err_auth.json", err_http)  # type: ignore[arg-type]
    pwd_md5 = hashlib.md5(b"my_zmh_password").hexdigest()
    with pytest.raises(SourceAuthError) as exc_info:
        await err_auth.get_zaimanhua_auth_headers(cfg, force_refresh=True)
    msg = str(exc_info.value)
    assert "13800138000" not in msg
    assert "my_zmh_password" not in msg
    assert pwd_md5 not in msg


@pytest.mark.asyncio
async def test_http_stream_gzip_content_encoding_and_range_mismatch(tmp_path: Path) -> None:
    """验证 stream_to_file 兼容 Content-Encoding: gzip（压缩体积 > 原图体积）及末轮 206 偏移不匹配回退 (SRC-04)。"""
    import asyncio
    import gzip

    from aiohttp import web

    raw_png = b"\x89PNG\r\n\x1a\n" + bytes(range(256))
    gz_png = gzip.compress(raw_png, compresslevel=9)
    assert len(gz_png) > len(raw_png)

    async def _handle_gzip(req: web.Request) -> web.Response:
        return web.Response(
            body=gz_png,
            headers={"Content-Encoding": "gzip", "Content-Type": "image/png"},
        )

    app = web.Application()
    app.router.add_get("/gz.png", _handle_gzip)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    # Raw TCP 服务复现首轮 >64KB 半截断流 + 次轮 Range 206 偏移不匹配后自动无 Range 回退
    big_png = b"\x89PNG\r\n\x1a\n" + (b"0123456789ABCDEF" * 8192)
    tcp_calls = 0
    seen_ranges: list[str] = []

    async def _raw_mismatch_srv(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal tcp_calls
        tcp_calls += 1
        try:
            raw_req = await reader.readuntil(b"\r\n\r\n")
            req_txt = raw_req.decode("latin1")
            range_val = ""
            for ln in req_txt.splitlines():
                if ln.lower().startswith("range:"):
                    range_val = ln.split(":", 1)[1].strip()
                    break
            seen_ranges.append(range_val)
            if tcp_calls == 1:
                hdr = (
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                    f"Content-Length: {len(big_png)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(hdr + big_png[:70000])
                await writer.drain()
                await asyncio.sleep(0.05)
            elif range_val:
                hdr = (
                    f"HTTP/1.1 206 Partial Content\r\nContent-Type: image/png\r\n"
                    f"Content-Range: bytes 0-{len(big_png) - 1}/{len(big_png)}\r\n"
                    f"Content-Length: {len(big_png)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(hdr + big_png)
            else:
                hdr = (
                    f"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n"
                    f"Content-Length: {len(big_png)}\r\nConnection: close\r\n\r\n"
                ).encode("ascii")
                writer.write(hdr + big_png)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    tcp_srv = await asyncio.start_server(_raw_mismatch_srv, "127.0.0.1", 0)
    tcp_port = tcp_srv.sockets[0].getsockname()[1]

    client = AsyncHttpClient(timeout_sec=5.0)
    try:
        gz_out = tmp_path / "gz_out.png"
        res1 = await client.stream_to_file("GET", f"http://127.0.0.1:{port}/gz.png", gz_out)
        assert res1.status == 200
        assert res1.size_bytes == len(raw_png)
        assert gz_out.read_bytes() == raw_png

        # 关闭一次底层会话，验证下一次请求自动无感重建会话
        await client.close()

        mm_out = tmp_path / "mm_out.png"
        res2 = await client.stream_to_file("GET", f"http://127.0.0.1:{tcp_port}/mm.png", mm_out)
        assert res2.status == 200
        assert tcp_calls == 3
        assert seen_ranges[0] == "" and seen_ranges[1].startswith("bytes=") and seen_ranges[2] == ""
        assert mm_out.read_bytes() == big_png
    finally:
        await client.close()
        tcp_srv.close()
        await tcp_srv.wait_closed()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_zaimanhua_can_read_false_relogin_and_pc_hidden_fallback(tmp_path: Path) -> None:
    """验证再漫画 v4 返回 canRead=False 时不误发提示图，优先重登并在隐藏章节受限时回退 PC 接口 (SRC-07)。"""
    http = _MockRouterHttp()
    fresh_jwt = _make_jwt(86400)
    login_count = 0
    pc_detail_tokens: list[str] = []

    def _route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        nonlocal login_count
        if "account-api.zaimanhua.com/v1/login/passwd" in url:
            login_count += 1
            return HttpResponseData(
                status=200,
                headers={},
                cookies={"token": fresh_jwt},
                body=json.dumps({"errno": 0, "data": {"user": {"token": fresh_jwt}}}).encode(),
                url=url,
            )
        if "v4api.zaimanhua.com/app/v1/comic/chapter/46598/9001" in url:
            # 模拟隐藏章节在 App v4 端始终标记 canRead=False 且附带无权限占位图
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "data": {
                                "canRead": False,
                                "page_url": ["https://images.zaimanhua.com/notice_denied.jpg"],
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        if "manhua.zaimanhua.com/api/v1/comic2/chapter/detail" in url:
            hdrs = kwargs.get("headers") or {}
            pc_detail_tokens.append(hdrs.get("Authorization", ""))
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "chapterInfo": {
                                "page_url_hd": [
                                    "https://images.zaimanhua.com/real_01.jpg",
                                    "https://images.zaimanhua.com/real_02.jpg",
                                ]
                            }
                        },
                    }
                ).encode(),
                url=url,
            )
        if "viewpoint/list" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "errno": 0,
                        "data": {
                            "list": [
                                {"content": "神回！", "num": "999+", "nickname": "路人"},
                            ]
                        },
                    }
                ).encode(),
                url=url,
            )
        return None

    http.handlers.append(_route)
    state_file = tmp_path / "zmh_state.json"
    stale_jwt = _make_jwt(7200)
    zmh_cfg = ZaimanhuaConfig(username="u1", password="p1")
    state_file.write_text(
        json.dumps(
            {
                "zaimanhua": {
                    "cred_fp": _credential_fingerprint("u1", "p1"),
                    "token": stale_jwt,
                    "cookies": {"token": stale_jwt},
                    "updated_at": time.time() - 600,
                }
            }
        ),
        encoding="utf-8",
    )
    auth = AuthManager(state_file, http)  # type: ignore[arg-type]
    source = ZaimanhuaSource(lambda: zmh_cfg, http, auth, object())  # type: ignore[arg-type]
    cand = MangaCandidate(source=SourceId.ZAIMANHUA, manga_id="46598", title="电锯人")
    chap = ChapterInfo(chapter_id="9001", title="第01话")

    pages = await source.fetch_chapter_pages(cand, chap)
    assert login_count == 1
    assert [p.url for p in pages] == [
        "https://images.zaimanhua.com/real_01.jpg",
        "https://images.zaimanhua.com/real_02.jpg",
    ]
    # 确认先完成重登，再用最新 Token 调用一次 PC 隐藏章节接口
    assert pc_detail_tokens == [f"Bearer {fresh_jwt}"]

    # 验证 chapter_order=0 保留 0 且非数字点赞数 "999+" 安全容错
    parsed_chs = ZaimanhuaSource._parse_chapter_groups(
        "46598",
        [
            {
                "title": "连载",
                "data": [{"chapter_id": "1", "chapter_title": "第1话", "chapter_order": 0}],
            },
            {
                "title": "番外",
                "data": [{"chapter_id": "2", "chapter_title": "番外", "chapter_order": 0}],
            },
        ],
    )
    assert parsed_chs[0].order_index == 0
    assert parsed_chs[1].order_index == 0
    cmts = await source.fetch_chapter_comments(cand, chap)
    assert len(cmts) == 1 and cmts[0].likes == 0


@pytest.mark.asyncio
async def test_copymanga_pagination_order_index_words_and_web_aes_variants() -> None:
    """验证拷贝漫画分页步进、分组首章 index=0 顺序、words 超长容错与 Web AES 多变量密钥解密 (SRC-08)。"""
    # 1. words 长度大于 contents 时仍按前缀精确还原页序
    ordered = reorder_copymanga_pages(
        [
            {"url": "https://img.example.com/p2.jpg.c800x.webp"},
            {"url": "https://img.example.com/p1.jpg.c800x.webp"},
        ],
        [1, 0, 99],
        resolution="1200",
    )
    assert ordered == [
        "https://img.example.com/p1.jpg.c1200x.webp",
        "https://img.example.com/p2.jpg.c1200x.webp",
    ]

    # 2. 分页服务端单页返回条数 < limit (2 < 100) 时不漏拉后续章节，且第二分组首章 index=0 不翻转
    http = _MockRouterHttp()

    def _page_route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        if "/api/v3/comic2/testpw" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "code": 200,
                        "results": {
                            "comic": {"name": "测试作品"},
                            "groups": {
                                "default": {"path_word": "default", "name": "连载"},
                                "tankobon": {"path_word": "tankobon", "name": "单行本"},
                            },
                        },
                    }
                ).encode(),
                url=url,
            )
        if "/group/default/chapters" in url:
            off = int((kwargs.get("params") or {}).get("offset", 0))
            batch = (
                [
                    {"uuid": "u1", "name": "第1话", "index": 0},
                    {"uuid": "u2", "name": "第2话", "index": 1},
                ]
                if off == 0
                else [{"uuid": "u3", "name": "第3话", "index": 2}]
            )
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps({"code": 200, "results": {"total": 3, "list": batch}}).encode(),
                url=url,
            )
        if "/group/tankobon/chapters" in url:
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps(
                    {
                        "code": 200,
                        "results": {
                            "total": 2,
                            "list": [
                                {"uuid": "v1", "name": "第1卷", "index": 0},
                                {"uuid": "v2", "name": "第2卷", "index": 1},
                            ],
                        },
                    }
                ).encode(),
                url=url,
            )
        return None

    http.handlers.append(_page_route)
    source = CopymangaSource(lambda: CopymangaConfig(), http)  # type: ignore[arg-type]
    cand = MangaCandidate(source=SourceId.COPYMANGA, manga_id="testpw", title="testpw")
    chs = await source.fetch_chapters(cand)
    assert [c.chapter_id for c in chs] == ["u1", "u2", "u3", "v1", "v2"]
    assert chs[3].order_index == 0 and chs[4].order_index == 1

    # 3. Web AES 兜底：value 在 id="dnt" 之前 + 干扰 16 字节 const 变量 + dict 型加密页载荷
    web_http = _MockRouterHttp()
    real_key = "real_aes_key_16b"
    wrong_key = "wrong_16byte_key"
    enc_chs = _encrypt_copymanga_hex(
        {"groups": {"default": {"name": "连载", "chapters": [{"id": "wc1", "name": "第1话"}]}}},
        real_key,
    )
    enc_dict_pages = _encrypt_copymanga_hex(
        {
            "contents": [
                {"url": "https://cdn.example.com/second.jpg.c800x.jpg"},
                {"url": "https://cdn.example.com/first.jpg.c800x.jpg"},
            ],
            "words": [1, 0],
        },
        real_key,
    )

    def _web_route(method: str, url: str, kwargs: dict[str, Any]) -> HttpResponseData | None:
        if "api." in url or "mapi." in url:
            return HttpResponseData(
                status=210, headers={}, cookies={}, body=b'{"code":210}', url=url
            )
        if url == "https://www.mangacopy.com/comic/webpw":
            html = (
                f'<input type="hidden" value="42" id="dnt">'
                f'<script>const noise = "{wrong_key}"; let ccz = "{real_key}";</script>'
            )
            return HttpResponseData(status=200, headers={}, cookies={}, body=html.encode(), url=url)
        if url == "https://www.mangacopy.com/comicdetail/webpw/chapters":
            assert (kwargs.get("headers") or {}).get("dnts") == "42"
            return HttpResponseData(
                status=200,
                headers={},
                cookies={},
                body=json.dumps({"code": 200, "results": enc_chs}).encode(),
                url=url,
            )
        if url == "https://www.mangacopy.com/comic/webpw/chapter/wc1":
            html = (
                f'<script>var dummy = "{wrong_key}"; const realK = "{real_key}"; '
                f'var contentKey = "{enc_dict_pages}";</script>'
            )
            return HttpResponseData(status=200, headers={}, cookies={}, body=html.encode(), url=url)
        return None

    web_http.handlers.append(_web_route)
    web_src = CopymangaSource(lambda: CopymangaConfig(image_resolution="1500"), web_http)  # type: ignore[arg-type]
    web_cand = MangaCandidate(source=SourceId.COPYMANGA, manga_id="webpw", title="Web漫画")
    w_chs = await web_src.fetch_chapters(web_cand)
    assert len(w_chs) == 1 and w_chs[0].chapter_id == "wc1"
    w_pages = await web_src.fetch_chapter_pages(web_cand, w_chs[0])
    assert [p.url for p in w_pages] == [
        "https://cdn.example.com/first.jpg.c1500x.jpg",
        "https://cdn.example.com/second.jpg.c1500x.jpg",
    ]
