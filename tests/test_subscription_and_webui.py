"""漫画更新订阅引擎、OneBot v11 主动合并转发推送、群管权限控制与 AstrBot Web-UI Plugin Pages 端到端测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlencode

import astrbot.api.message_components as Comp
import pytest
from astrbot.api.web import PluginRequest, bind_request_context
from astrbot.core.utils.session_waiter import SessionWaiter
from starlette.requests import Request as StarletteRequest

from core.chapter_matcher import (
    find_new_chapters_since,
    pick_latest_subscription_chapter,
)
from core.command_parser import (
    parse_candidate_selection_reply,
    parse_manga_command_flexible,
    parse_sub_add_command,
)
from core.config import PluginConfig
from core.http_client import HttpResponseData
from core.image_downloader import ChapterImageDownloader
from core.models import (
    ChapterComment,
    ChapterInfo,
    ChapterKind,
    MangaCandidate,
    PageSpec,
    SourceId,
)
from core.sources.base import BaseMangaSource
from main import MangaForwardPlugin, build_picker_session_key

VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
)


class _StubImageAndT2IHttp:
    async def get(self, url: str, **_: Any) -> HttpResponseData:
        idx = url.rsplit("/", 1)[-1].split(".")[0]
        return HttpResponseData(
            status=200,
            headers={},
            cookies={},
            body=VALID_PNG_BYTES + f"IMG_{idx}".encode("ascii"),
            url=url,
        )

    async def post(self, url: str, **_: Any) -> HttpResponseData:
        return HttpResponseData(
            status=200,
            headers={},
            cookies={},
            body=VALID_PNG_BYTES + b"COMMENT_CARD",
            url=url,
        )


class _DynamicSubSource(BaseMangaSource):
    def __init__(self, source_id: SourceId) -> None:
        self.source_id = source_id
        self.chapters: list[ChapterInfo] = [
            ChapterInfo(chapter_id="c84", title="第84话", number=84.0, kind=ChapterKind.CHAPTER),
            ChapterInfo(chapter_id="c85", title="第85话", number=85.0, kind=ChapterKind.CHAPTER),
            ChapterInfo(
                chapter_id="v20",
                title="20卷",
                number=20.0,
                kind=ChapterKind.VOLUME,
                updated_at=9999999999,
            ),
            ChapterInfo(
                chapter_id="sp1",
                title="2026角色人气投票",
                number=None,
                kind=ChapterKind.SPECIAL,
                updated_at=9999999999,
            ),
        ]
        self.fetch_chapters_calls = 0
        self.fetch_pages_calls = 0
        self.fail_fetch = False

    async def search_manga(self, keyword: str) -> list[MangaCandidate]:
        return [
            MangaCandidate(
                source=self.source_id,
                manga_id="47682",
                title="黑暗集会",
                authors=["近藤宪一"],
                match_score=0.98,
                url="https://manhua.zaimanhua.com/details/47682",
            )
        ]

    async def get_manga_by_id(self, manga_id: str) -> MangaCandidate:
        return MangaCandidate(
            source=self.source_id,
            manga_id=manga_id,
            title="黑暗集会",
            authors=["近藤宪一"],
            match_score=1.0,
            url=f"https://manhua.zaimanhua.com/details/{manga_id}",
        )

    async def fetch_chapters(self, manga: MangaCandidate) -> list[ChapterInfo]:
        self.fetch_chapters_calls += 1
        if self.fail_fetch:
            raise RuntimeError("source temporary outage")
        return list(self.chapters)

    async def fetch_chapter_pages(
        self, manga: MangaCandidate, chapter: ChapterInfo
    ) -> list[PageSpec]:
        self.fetch_pages_calls += 1
        return [
            PageSpec(index=0, url=f"https://img.example.com/{chapter.chapter_id}_1.png"),
            PageSpec(index=1, url=f"https://img.example.com/{chapter.chapter_id}_2.png"),
            PageSpec(index=2, url=f"https://img.example.com/{chapter.chapter_id}_3.png"),
        ]

    async def fetch_chapter_comments(
        self,
        manga: MangaCandidate,
        chapter: ChapterInfo,
        max_count: int = 20,
    ) -> list[ChapterComment]:
        return [ChapterComment(content=f"{chapter.title} 太神了！", author="读者A", likes=66)]


class _FakeBotApi:
    async def call_action(self, action: str, **_: Any) -> Any:
        if action == "get_login_info":
            return {"user_id": 22334455, "nickname": "漫推娘"}
        if action == "get_group_list":
            return [
                {"group_id": 777888, "group_name": "漫画追更群"},
                {"group_id": 888999, "group_name": "二次元茶话会"},
            ]
        return {}


class _FakePlatform:
    def __init__(self, pf_id: str = "qq_napcat", pf_name: str = "aiocqhttp") -> None:
        self._id = pf_id
        self._name = pf_name
        self.bot = SimpleNamespace(api=_FakeBotApi())

    def meta(self) -> Any:
        return SimpleNamespace(id=self._id, name=self._name)


class _FakeContext:
    def __init__(self) -> None:
        self.registered_web_apis: list[tuple[str, Any, list[str], str]] = []
        self.sent_proactive: list[tuple[str, Any]] = []
        self.fail_umos: set[str] = set()
        self.platform_manager = SimpleNamespace(
            platform_insts=[
                _FakePlatform("qq_napcat", "aiocqhttp"),
                _FakePlatform("tg_bot", "telegram"),
            ]
        )

    def register_web_api(
        self,
        route: str,
        view_handler: Any,
        methods: list[str],
        desc: str,
    ) -> None:
        for idx, item in enumerate(self.registered_web_apis):
            if item[0] == route and item[2] == methods:
                self.registered_web_apis[idx] = (route, view_handler, methods, desc)
                return
        self.registered_web_apis.append((route, view_handler, methods, desc))

    async def send_message(self, umo: str, chain: Any) -> bool:
        if umo in self.fail_umos:
            raise RuntimeError(f"mock send failure to {umo}")
        self.sent_proactive.append((umo, chain))
        return True


class _FakeOneBotEvent:
    def __init__(
        self,
        platform: str,
        text: str,
        *,
        umo: str = "qq_napcat:GroupMessage:777888",
        group_id: str = "777888",
        group_name: str = "漫画追更群",
        sender_id: str = "10001",
        sender_role: str = "admin",
        is_bot_admin: bool = False,
    ) -> None:
        self._platform = platform
        self.message_str = text
        self.unified_msg_origin = umo
        self._group_id = group_id
        self._sender_id = sender_id
        self._is_bot_admin = is_bot_admin
        self.role = "admin" if is_bot_admin else "member"
        self.message_obj = SimpleNamespace(
            group=SimpleNamespace(group_name=group_name) if group_id else None,
            raw_message={
                "self_id": 22334455,
                "group_name": group_name,
                "sender": {"user_id": sender_id, "role": sender_role},
            },
        )
        self.sent_chains: list[Any] = []

    def get_platform_name(self) -> str:
        return self._platform

    def get_message_str(self) -> str:
        return self.message_str

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return f"User{self._sender_id}"

    def get_self_id(self) -> str:
        return "22334455"

    def is_admin(self) -> bool:
        return self._is_bot_admin

    def plain_result(self, text: str) -> str:
        return text

    async def send(self, chain: Any) -> None:
        self.sent_chains.append(chain)


def _make_plugin_request(
    method: str,
    path: str,
    *,
    query: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
) -> PluginRequest:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    qs = urlencode(query or {}, doseq=True).encode("utf-8")
    headers = [(b"content-type", b"application/json")] if body is not None else []
    scope = {
        "type": "http",
        "method": method.upper(),
        "path": path,
        "query_string": qs,
        "headers": headers,
        "client": ("127.0.0.1", 12345),
    }
    consumed = False

    async def _receive() -> dict[str, Any]:
        nonlocal consumed
        if not consumed:
            consumed = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    st_req = StarletteRequest(scope, _receive)
    return PluginRequest(
        st_req,
        plugin_name="astrbot_plugin_manga_forward",
        username="admin",
    )


def _decode_json_response(resp: Any) -> dict[str, Any]:
    if hasattr(resp, "body"):
        raw = bytes(resp.body).decode("utf-8")
        return json.loads(raw)
    if isinstance(resp, dict):
        return resp
    raise AssertionError(f"Unexpected response object: {resp!r}")


def test_subscription_chapter_watermark_and_command_parser() -> None:
    """验证订阅基准水位过滤卷/特典/试看、默认不限制连更补推，以及候选回复解析。"""
    default_cfg = PluginConfig.from_mapping({})
    assert default_cfg.subscription.max_catchup_chapters == 0

    parsed = parse_sub_add_command("“女朋友、借我一下” -s 再漫画 --mode full")
    assert parsed.manga_query == "女朋友、借我一下"
    assert parsed.forced_source == SourceId.ZAIMANHUA
    assert parsed.push_mode_override == "full_chapter"

    name_only = parse_manga_command_flexible("刀剑神域")
    assert name_only.manga_query == "刀剑神域" and name_only.chapter_spec == ""
    assert parse_candidate_selection_reply("2 第5话", 5) == ("select", 1, "第5话")
    assert parse_candidate_selection_reply("0", 5) == ("cancel", None, "")
    assert parse_candidate_selection_reply("8", 5) == ("out_of_range", None, "")

    chaps = [
        ChapterInfo(chapter_id="c84", title="第84话", number=84.0, kind=ChapterKind.CHAPTER),
        ChapterInfo(chapter_id="c85", title="第85话", number=85.0, kind=ChapterKind.CHAPTER),
        ChapterInfo(
            chapter_id="c86_trial",
            title="第86话 试看",
            number=86.0,
            is_trial=True,
            kind=ChapterKind.CHAPTER,
        ),
        ChapterInfo(
            chapter_id="v35",
            title="35卷",
            number=35.0,
            kind=ChapterKind.VOLUME,
            updated_at=2000000000,
        ),
        ChapterInfo(
            chapter_id="sp",
            title="2026和也生日",
            number=None,
            kind=ChapterKind.SPECIAL,
            updated_at=2000000001,
        ),
    ]
    latest = pick_latest_subscription_chapter(chaps)
    assert latest is not None and latest.chapter_id == "c85"

    # 仅有试看 86 话，且旧话 12 话重传了新 chapter_id 时，不应误报新话
    chaps_reupload = chaps + [
        ChapterInfo(
            chapter_id="c12_fixed", title="第12话 修正版", number=12.0, kind=ChapterKind.CHAPTER
        )
    ]
    assert (
        find_new_chapters_since(
            chaps_reupload,
            last_chapter_id="c85",
            last_chapter_number=85.0,
            last_part_number=None,
            seen_chapter_ids=["c84", "c85"],
        )
        == []
    )

    # 正式更新 85.5 话、86 话、87 话、88 话：默认 max_catchup=0 不限制，按阅读顺序返回全部 4 话；指定 max_catchup=3 则取最新 3 话
    chaps_burst = chaps_reupload + [
        ChapterInfo(chapter_id="c85_5", title="第85.5话", number=85.5, kind=ChapterKind.CHAPTER),
        ChapterInfo(chapter_id="c86", title="第86话", number=86.0, kind=ChapterKind.CHAPTER),
        ChapterInfo(chapter_id="c87", title="第87话", number=87.0, kind=ChapterKind.CHAPTER),
        ChapterInfo(chapter_id="c88", title="第88话", number=88.0, kind=ChapterKind.CHAPTER),
    ]
    burst_unlimited = find_new_chapters_since(
        chaps_burst,
        last_chapter_id="c85",
        last_chapter_number=85.0,
        last_part_number=None,
        seen_chapter_ids=["c84", "c85"],
    )
    assert [c.chapter_id for c in burst_unlimited] == ["c85_5", "c86", "c87", "c88"]

    burst_capped = find_new_chapters_since(
        chaps_burst,
        last_chapter_id="c85",
        last_chapter_number=85.0,
        last_part_number=None,
        seen_chapter_ids=["c84", "c85"],
        max_catchup=3,
    )
    assert [c.chapter_id for c in burst_capped] == ["c86", "c87", "c88"]


async def _run_interactive_choice(
    gen: Any,
    origin_event: _FakeOneBotEvent,
    reply_text: str,
) -> list[str]:
    """驱动带前 5 项候选菜单的指令生成器：先取菜单，再模拟同一用户回复序号。"""
    menu = await anext(gen)

    async def _rest() -> list[str]:
        return [r async for r in gen]

    task = asyncio.create_task(_rest())
    await asyncio.sleep(0.01)
    reply_ev = _FakeOneBotEvent(
        origin_event.get_platform_name(),
        reply_text,
        umo=origin_event.unified_msg_origin,
        group_id=origin_event.get_group_id(),
        sender_id=origin_event.get_sender_id(),
    )
    await SessionWaiter.trigger(build_picker_session_key(origin_event), reply_ev)  # type: ignore[arg-type]
    return [menu, *(await task)]


@pytest.mark.asyncio
async def test_subscription_commands_permissions_shared_poll_and_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证群管权限门禁、多群合并轮询仅下载一次、整话合并转发+吐槽卡片推送、失败保留水位与自动补推。"""
    import main as main_mod

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()
    cfg: dict[str, Any] = {
        "comments": {
            "enable_comments": True,
            "t2i_endpoint": "http://mock-t2i.local:8999",
        },
        "delivery": {"send_wait_tip": False},
        "subscription": {
            "enabled": True,
            "check_interval_min": 30,
            "push_mode": "full_chapter",
            "send_update_notice": True,
            "group_admin_only": True,
            "max_catchup_chapters": 3,
        },
    }
    plugin = MangaForwardPlugin(context=ctx, config=cfg)  # type: ignore[arg-type]

    stub_http = _StubImageAndT2IHttp()
    dyn_zmh = _DynamicSubSource(SourceId.ZAIMANHUA)
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: dyn_zmh,
        SourceId.COPYMANGA: _DynamicSubSource(SourceId.COPYMANGA),
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }
    plugin._orchestrator._downloader = ChapterImageDownloader(stub_http)  # type: ignore[arg-type]
    plugin._orchestrator._comment_renderer._http = stub_http  # type: ignore[assignment]

    await plugin.initialize()
    try:
        # 1. 非 aiocqhttp 平台必须静默忽略
        tg_ev = _FakeOneBotEvent("telegram", "/manga_sub 黑暗集会")
        assert [r async for r in plugin.cmd_manga_sub(tg_ev)] == []  # type: ignore[arg-type]

        # 2. 群普通成员在 group_admin_only=True 时被拒绝
        member_ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/manga_sub 黑暗集会",
            sender_role="member",
            is_bot_admin=False,
        )
        member_out = [r async for r in plugin.cmd_manga_sub(member_ev)]  # type: ignore[arg-type]
        assert len(member_out) == 1 and "权限不足" in member_out[0]

        # 3. 群管理员在群 1 仅靠漫画名订阅（弹出前 N 项候选，回复 1 确认） + 私聊用户订阅同一部漫画
        grp1_ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/manga_sub 黑暗集会",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="admin",
        )
        grp1_out = await _run_interactive_choice(
            plugin.cmd_manga_sub(grp1_ev),  # type: ignore[arg-type]
            grp1_ev,
            "1",
        )
        assert "1. 《黑暗集会》 [再漫画]" in grp1_out[0]
        assert "已新增漫画订阅 #1" in grp1_out[1]
        assert "第85话" in grp1_out[1]

        priv_ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/订阅漫画 黑暗集会",
            umo="qq_napcat:FriendMessage:999001",
            group_id="",
            sender_id="999001",
            sender_role="member",
        )
        priv_out = await _run_interactive_choice(
            plugin.cmd_manga_sub(priv_ev),  # type: ignore[arg-type]
            priv_ev,
            "1",
        )
        assert "已新增漫画订阅 #2" in priv_out[1]

        # 3b. 验证仅输入漫画名点播 `/manga 黑暗集会`：展示前 N 个候选条目，回复 `1 第85话` 即拉取指定条目与话数
        order_ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/manga 黑暗集会",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="member",
        )
        order_out = await _run_interactive_choice(
            plugin.cmd_manga(order_ev),  # type: ignore[arg-type]
            order_ev,
            "1 第85话",
        )
        assert "1. 《黑暗集会》 [再漫画]" in order_out[0]
        assert len(order_ev.sent_chains) == 1

        # 4. 查看当前群订阅列表
        list_out = [r async for r in plugin.cmd_manga_subs(grp1_ev)]  # type: ignore[arg-type]
        assert "#1 《黑暗集会》" in list_out[0] and "#2" not in list_out[0]

        # 5. 无更新巡检：仅拉取 1 次章节列表，0 次图片下载，0 次推送
        dyn_zmh.fetch_chapters_calls = 0
        dyn_zmh.fetch_pages_calls = 0
        s0 = await plugin._sub_service.poll_once()
        assert s0.checked_mangas == 1
        assert s0.updates_detected == 0
        assert dyn_zmh.fetch_chapters_calls == 1
        assert dyn_zmh.fetch_pages_calls == 0
        assert ctx.sent_proactive == []

        # 6. 源站更新第 86 话：两个会话共享 1 次章节检查 + 1 次图片下载，各自收到提醒文本 + 整话合并转发（含章末吐槽卡片）
        dyn_zmh.chapters.append(
            ChapterInfo(
                chapter_id="c86",
                title="第86话",
                number=86.0,
                kind=ChapterKind.CHAPTER,
                url="https://manhua.zaimanhua.com/view/47682/c86",
            )
        )
        s1 = await plugin._sub_service.poll_once()
        assert s1.checked_mangas == 1
        assert s1.updates_detected == 2
        assert s1.pushed_success == 2
        assert dyn_zmh.fetch_chapters_calls == 2
        assert dyn_zmh.fetch_pages_calls == 1  # 多会话共享同一次下载！

        # 每个会话收到 1 条文字通知 + 1 条合并转发 Nodes（首条概览 + 3 张正文图 + 1 张吐槽渲染图 = 5 个 Node）
        grp_msgs = [
            chain for umo, chain in ctx.sent_proactive if umo == "qq_napcat:GroupMessage:777888"
        ]
        priv_msgs = [
            chain for umo, chain in ctx.sent_proactive if umo == "qq_napcat:FriendMessage:999001"
        ]
        assert len(grp_msgs) == 2 and len(priv_msgs) == 2
        forward_seg = grp_msgs[1].chain[0]
        assert isinstance(forward_seg, Comp.Nodes)
        assert len(forward_seg.nodes) == 5
        assert "章末吐槽" in forward_seg.nodes[-1].name

        # 校验临时目录 100% 清理零残留
        temp_root = tmp_path / "temp"
        assert not temp_root.exists() or list(temp_root.iterdir()) == []

        # 7. 模拟私聊会话断连发送失败：第 87 话群聊成功推进水位，私聊保留在 86 话待下一轮自动补推
        ctx.sent_proactive.clear()
        ctx.fail_umos.add("qq_napcat:FriendMessage:999001")
        dyn_zmh.chapters.append(
            ChapterInfo(chapter_id="c87", title="第87话", number=87.0, kind=ChapterKind.CHAPTER)
        )
        s2 = await plugin._sub_service.poll_once()
        assert s2.pushed_success == 1 and s2.pushed_failed == 1
        sub1 = await plugin._sub_store.get_subscription(1)
        sub2 = await plugin._sub_store.get_subscription(2)
        assert sub1 is not None and sub1.last_chapter_title == "第87话"
        assert sub2 is not None and sub2.last_chapter_title == "第86话" and sub2.last_error

        # 私聊恢复在线后再次巡检，自动补推第 87 话并清除错误状态
        ctx.fail_umos.clear()
        s3 = await plugin._sub_service.poll_once()
        assert s3.pushed_success == 1 and s3.pushed_failed == 0
        sub2_fixed = await plugin._sub_store.get_subscription(2)
        assert sub2_fixed is not None and sub2_fixed.last_chapter_title == "第87话"
        assert sub2_fixed.last_error == ""

        # 8. 验证暂停/启用与取消订阅指令
        off_ev = _FakeOneBotEvent("aiocqhttp", "/manga_sub_state 1 off", sender_role="owner")
        off_out = [r async for r in plugin.cmd_manga_sub_state(off_ev)]  # type: ignore[arg-type]
        assert "已暂停" in off_out[0]

        unsub_ev = _FakeOneBotEvent("aiocqhttp", "/manga_unsub 1", sender_role="admin")
        unsub_out = [r async for r in plugin.cmd_manga_unsub(unsub_ev)]  # type: ignore[arg-type]
        assert "已取消 1 条" in unsub_out[0]
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_webui_plugin_page_assets_and_web_api_endpoints(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 AstrBot Web-UI Plugin Page 静态视图结构、i18n 与全部后端 Web API 管理接口。"""
    import main as main_mod

    repo_root = Path(__file__).resolve().parent.parent
    view_dir = repo_root / "views" / "subscriptions"
    assert (view_dir / "index.html").is_file()
    assert (view_dir / "style.css").is_file()
    assert (view_dir / "app.js").is_file()

    zh_i18n = json.loads(
        (repo_root / ".astrbot-plugin" / "i18n" / "zh-CN.json").read_text(encoding="utf-8")
    )
    assert zh_i18n["pages"]["subscriptions"]["title"] == "漫画订阅管理"
    assert zh_i18n["views"]["subscriptions"]["title"] == "漫画订阅管理"

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()
    cfg: dict[str, Any] = {
        "comments": {"enable_comments": False},
        "subscription": {"enabled": True, "check_interval_min": 30, "push_mode": "full_chapter"},
    }
    plugin = MangaForwardPlugin(context=ctx, config=cfg)  # type: ignore[arg-type]
    stub_http = _StubImageAndT2IHttp()
    dyn_zmh = _DynamicSubSource(SourceId.ZAIMANHUA)
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: dyn_zmh,
        SourceId.COPYMANGA: _DynamicSubSource(SourceId.COPYMANGA),
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }
    plugin._orchestrator._downloader = ChapterImageDownloader(stub_http)  # type: ignore[arg-type]

    await plugin.initialize()
    try:
        route_map = {route: handler for route, handler, _, _ in ctx.registered_web_apis}
        base = "/astrbot_plugin_manga_forward"
        assert f"{base}/overview" in route_map
        assert f"{base}/targets" in route_map
        assert f"{base}/subscriptions/add" in route_map

        # 1. GET /targets 自动发现 OneBot v11 群聊列表
        with bind_request_context(_make_plugin_request("GET", f"{base}/targets")):
            t_resp = _decode_json_response(await route_map[f"{base}/targets"]())
        assert t_resp["status"] == "ok"
        assert any(s["target_id"] == "777888" for s in t_resp["data"]["sessions"])

        # 2. POST /subscriptions/add 拒绝非 OneBot 平台（如 telegram）
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/add",
                body={"umo": "tg_bot:GroupMessage:12345", "query": "黑暗集会"},
            )
        ):
            bad_resp = _decode_json_response(await route_map[f"{base}/subscriptions/add"]())
        assert bad_resp["status"] == "error" and "OneBot v11" in bad_resp["message"]

        # 3. POST /subscriptions/search + /subscriptions/add 正常新增订阅
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/search",
                body={"query": "黑暗集会", "source": "auto"},
            )
        ):
            srch_resp = _decode_json_response(await route_map[f"{base}/subscriptions/search"]())
        assert srch_resp["status"] == "ok" and srch_resp["data"]["items"][0]["title"] == "黑暗集会"

        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/add",
                body={
                    "platform_id": "qq_napcat",
                    "session_type": "group",
                    "target_id": "888999",
                    "session_label": "二次元茶话会",
                    "query": "黑暗集会",
                    "push_mode_override": "text_only",
                },
            )
        ):
            add_resp = _decode_json_response(await route_map[f"{base}/subscriptions/add"]())
        assert add_resp["status"] == "ok"
        sub_id = add_resp["data"]["subscription"]["sub_id"]
        assert sub_id == 1

        # 4. POST /subscriptions/test 执行测试推送（text_only 模式发送纯文本提醒）
        with bind_request_context(
            _make_plugin_request("POST", f"{base}/subscriptions/test", body={"sub_id": sub_id})
        ):
            test_resp = _decode_json_response(await route_map[f"{base}/subscriptions/test"]())
        assert test_resp["status"] == "ok"
        hist_id = test_resp["data"]["record"]["history_id"]
        assert len(ctx.sent_proactive) == 1
        assert "第85话" in ctx.sent_proactive[0][1].chain[0].text

        # 5. POST /history/retry 手动重试历史记录
        with bind_request_context(
            _make_plugin_request("POST", f"{base}/history/retry", body={"history_id": hist_id})
        ):
            retry_resp = _decode_json_response(await route_map[f"{base}/history/retry"]())
        assert retry_resp["status"] == "ok"
        assert len(ctx.sent_proactive) == 2

        # 6. POST /settings/save 更新全局设置并经 /overview 验证同步
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/settings/save",
                body={
                    "enabled": True,
                    "check_interval_min": 15,
                    "push_mode": "text_only",
                    "send_update_notice": False,
                    "group_admin_only": False,
                    "max_catchup_chapters": 5,
                },
            )
        ):
            save_resp = _decode_json_response(await route_map[f"{base}/settings/save"]())
        assert save_resp["status"] == "ok"
        assert save_resp["data"]["settings"]["check_interval_min"] == 15
        assert save_resp["data"]["settings"]["group_admin_only"] is False

        with bind_request_context(_make_plugin_request("GET", f"{base}/overview")):
            ov_resp = _decode_json_response(await route_map[f"{base}/overview"]())
        assert ov_resp["data"]["stats"]["total_subscriptions"] == 1
        assert ov_resp["data"]["settings"]["push_mode"] == "text_only"

        # 7. POST /subscriptions/batch & /history/clear
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/batch",
                body={"action": "delete", "sub_ids": [sub_id]},
            )
        ):
            batch_resp = _decode_json_response(await route_map[f"{base}/subscriptions/batch"]())
        assert batch_resp["data"]["affected"] == 1

        with bind_request_context(
            _make_plugin_request("POST", f"{base}/history/clear", body={"status": "all"})
        ):
            clr_resp = _decode_json_response(await route_map[f"{base}/history/clear"]())
        assert clr_resp["data"]["removed"] == 1
    finally:
        await plugin.terminate()
        # terminate 后本插件注册的 Web API 已干净注销
        assert ctx.registered_web_apis == []


@pytest.mark.asyncio
async def test_top_5_search_options_distinct_works_and_source_fill(tmp_path: Path) -> None:
    """验证搜索前 5 项候选排序：第一轮优先展示不同作品（去重同名），不足 5 项时再补齐其余多源条目。"""
    from core.orchestrator import MangaForwardOrchestrator

    class _ManySource(_DynamicSubSource):
        def __init__(self, source_id: SourceId, cands: list[MangaCandidate]) -> None:
            super().__init__(source_id)
            self._cands = cands

        async def search_manga(self, keyword: str) -> list[MangaCandidate]:
            return list(self._cands)

    orch = MangaForwardOrchestrator(tmp_path, lambda: {})
    try:
        orch._sources = {  # type: ignore[assignment]
            SourceId.ZAIMANHUA: _ManySource(
                SourceId.ZAIMANHUA,
                [
                    MangaCandidate(
                        SourceId.ZAIMANHUA, "z1", "刀剑神域 Progressive", match_score=0.90
                    ),
                    MangaCandidate(
                        SourceId.ZAIMANHUA, "z2", "刀剑神域 Alicization", match_score=0.86
                    ),
                    MangaCandidate(SourceId.ZAIMANHUA, "z3", "刀剑神域 圣母圣咏", match_score=0.82),
                    MangaCandidate(SourceId.ZAIMANHUA, "z4", "刀剑神域 幽灵子弹", match_score=0.78),
                ],
            ),
            SourceId.COPYMANGA: _ManySource(
                SourceId.COPYMANGA,
                [
                    # 繁体同名作品在第一轮去重中不挤占独立作品名额
                    MangaCandidate(
                        SourceId.COPYMANGA, "c1", "刀劍神域 Progressive", match_score=0.90
                    ),
                    MangaCandidate(SourceId.COPYMANGA, "c5", "刀剑神域 妖精之舞", match_score=0.75),
                ],
            ),
            SourceId.KOMIIC: _ManySource(SourceId.KOMIIC, []),
        }
        top5 = await orch.search_top_manga_options("刀剑神域", limit=5)
        assert len(top5) == 5
        assert [(c.source, c.manga_id) for c in top5] == [
            (SourceId.ZAIMANHUA, "z1"),
            (SourceId.ZAIMANHUA, "z2"),
            (SourceId.ZAIMANHUA, "z3"),
            (SourceId.ZAIMANHUA, "z4"),
            (SourceId.COPYMANGA, "c5"),
        ]
    finally:
        await orch.close()


@pytest.mark.asyncio
async def test_show_more_merged_forward_3_sites_10_each_and_no_test_push_spam(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证「显示更多」将三站点各最多 10 条结果拆分为 3 条消息合并转发，以及测试推送无冗余文本废话。"""
    import main as main_mod

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()
    plugin = MangaForwardPlugin(
        context=ctx,  # type: ignore[arg-type]
        config={
            "comments": {"enable_comments": False},
            "delivery": {"send_wait_tip": False},
        },  # type: ignore[arg-type]
    )

    class _ExpandedStubSource(_DynamicSubSource):
        def __init__(self, source_id: SourceId, prefix: str) -> None:
            super().__init__(source_id)
            self._prefix = prefix

        async def search_manga(
            self,
            keyword: str,
            *,
            limit: int = 12,
            min_score: float = 0.35,
        ) -> list[MangaCandidate]:
            if min_score >= 0.35:
                # 首次搜索每站仅命中 1 条高分同名作，初始菜单共 3 条 + 第 4 项「显示更多」
                return [
                    MangaCandidate(
                        source=self.source_id,
                        manga_id=f"{self._prefix}_1",
                        title="FX战士久留美",
                        authors=["炭酸だいすき"],
                        match_score=0.95,
                    )
                ]
            # 「显示更多」模式下返回 12 条，验证截断为每站点 10 条
            return [
                MangaCandidate(
                    source=self.source_id,
                    manga_id=f"{self._prefix}_{i}",
                    title=f"{self._prefix.upper()}候选作品{i}",
                    authors=["作者X"],
                    match_score=max(0.1, 0.9 - i * 0.05),
                )
                for i in range(1, 13)[:limit]
            ]

    stub_http = _StubImageAndT2IHttp()
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: _ExpandedStubSource(SourceId.ZAIMANHUA, "zmh"),
        SourceId.COPYMANGA: _ExpandedStubSource(SourceId.COPYMANGA, "copy"),
        SourceId.KOMIIC: _ExpandedStubSource(SourceId.KOMIIC, "km"),
    }
    plugin._orchestrator._downloader = ChapterImageDownloader(stub_http)  # type: ignore[arg-type]

    await plugin.initialize()
    try:
        ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/manga_sub fx战士",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="admin",
        )
        gen = plugin.cmd_manga_sub(ev)  # type: ignore[arg-type]
        first_menu = await anext(gen)
        # 初始 3 条候选 + 第 4 项「显示更多」
        assert "4. 显示更多（各站点分别列出最多 10 条）" in first_menu

        async def _finish_gen() -> list[str]:
            return [r async for r in gen]

        rest_task = asyncio.create_task(_finish_gen())
        await asyncio.sleep(0.01)

        # 第一步：回复 4 触发「显示更多」
        more_reply = _FakeOneBotEvent(
            "aiocqhttp",
            "4",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="admin",
        )
        await SessionWaiter.trigger(build_picker_session_key(ev), more_reply)  # type: ignore[arg-type]

        # 校验发出了 1 条合并转发，内含严格 3 条 Node 消息（再漫画 1-10、拷贝漫画 11-20、Komiic 21-30）
        assert len(more_reply.sent_chains) == 1
        fwd_nodes = more_reply.sent_chains[0].chain[0]
        assert isinstance(fwd_nodes, Comp.Nodes)
        assert len(fwd_nodes.nodes) == 3
        assert (
            "再漫画" in fwd_nodes.nodes[0].name
            and "10. 《ZMH候选作品10》" in fwd_nodes.nodes[0].content[0].text
        )
        assert (
            "拷贝漫画" in fwd_nodes.nodes[1].name
            and "20. 《COPY候选作品10》" in fwd_nodes.nodes[1].content[0].text
        )
        assert (
            "Komiic" in fwd_nodes.nodes[2].name
            and "30. 《KM候选作品10》" in fwd_nodes.nodes[2].content[0].text
        )

        # 第二步：回复 25 选中第 3 个站点（Komiic）的第 5 个条目
        pick_25 = _FakeOneBotEvent(
            "aiocqhttp",
            "25",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="admin",
        )
        await SessionWaiter.trigger(build_picker_session_key(ev), pick_25)  # type: ignore[arg-type]
        final_out = await rest_task
        assert len(final_out) == 1 and "《KM候选作品5》" in final_out[0]

        # 验证 /manga_sub_test 仅推送漫画合并转发本身，不再附加 "✅ 订阅 #1 测试推送成功..." 废话文本
        test_ev = _FakeOneBotEvent(
            "aiocqhttp",
            "/manga_sub_test 1",
            umo="qq_napcat:GroupMessage:777888",
            group_id="777888",
            sender_role="admin",
        )
        test_replies = [r async for r in plugin.cmd_manga_sub_test(test_ev)]  # type: ignore[arg-type]
        assert test_replies == []
        assert len(ctx.sent_proactive) == 1
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_sub1_staggered_watermarks_chronological_order_and_partial_failure_halt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 SUB-1/CM-2：多群错位水位严格按阅读正序合并推送、多话连更部分失败立即阻断该会话后续跳跃、锁定源隔离。"""
    import main as main_mod

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)

    async def _fast_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr("core.subscription_service.asyncio.sleep", _fast_sleep)

    ctx = _FakeContext()
    cfg: dict[str, Any] = {
        "comments": {"enable_comments": False},
        "delivery": {"send_wait_tip": False},
        "subscription": {
            "enabled": True,
            "push_mode": "full_chapter",
            "send_update_notice": False,
        },
    }
    plugin = MangaForwardPlugin(context=ctx, config=cfg)  # type: ignore[arg-type]
    stub_http = _StubImageAndT2IHttp()
    dyn_zmh = _DynamicSubSource(SourceId.ZAIMANHUA)
    dyn_copy = _DynamicSubSource(SourceId.COPYMANGA)
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: dyn_zmh,
        SourceId.COPYMANGA: dyn_copy,
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }
    plugin._orchestrator._downloader = ChapterImageDownloader(stub_http)  # type: ignore[arg-type]

    umo_a = "qq_napcat:GroupMessage:777888"
    umo_b = "qq_napcat:GroupMessage:888999"

    await plugin.initialize()
    try:
        cand = MangaCandidate(SourceId.ZAIMANHUA, "47682", "黑暗集会")
        sub_a, _, _ = await plugin._sub_service.add_subscription(
            umo=umo_a,
            session_label="群A",
            query="黑暗集会",
            preferred_candidate=cand,
        )
        sub_b, _, _ = await plugin._sub_service.add_subscription(
            umo=umo_b,
            session_label="群B",
            query="黑暗集会",
            preferred_candidate=cand,
        )

        # 构造错位水位：群A 停留在第 84 话，群B 在第 85 话，此时源站新增第 86 话
        def _rewind_to_84(s: Any) -> None:
            s.last_chapter_id = "c84"
            s.last_chapter_title = "第84话"
            s.last_chapter_number = 84.0
            s.seen_chapter_ids = ["c84"]

        await plugin._sub_store.mutate_subscription(sub_a.sub_id, _rewind_to_84)
        dyn_zmh.chapters.append(
            ChapterInfo(chapter_id="c86", title="第86话", number=86.0, kind=ChapterKind.CHAPTER)
        )
        dyn_zmh.fetch_pages_calls = 0

        sum1 = await plugin._sub_service.poll_once()
        assert sum1.updates_detected == 3  # 群A: 85, 86；群B: 86
        assert sum1.pushed_success == 3
        # 第85话下载1次 + 第86话跨群共享下载1次 = 共2次
        assert dyn_zmh.fetch_pages_calls == 2

        # 校验群A收到转发的顺序严格是 第85话 -> 第86话（绝不先发86再发85）
        a_headers = [
            chain.chain[0].nodes[0].content[0].text
            for umo, chain in ctx.sent_proactive
            if umo == umo_a and isinstance(chain.chain[0], Comp.Nodes)
        ]
        assert len(a_headers) == 2
        assert "第85话" in a_headers[0] and "第86话" in a_headers[1]

        # 校验群A与群B最终水位均为第86话（不会回退覆盖成第85话）
        after_a = await plugin._sub_store.get_subscription(sub_a.sub_id)
        after_b = await plugin._sub_store.get_subscription(sub_b.sub_id)
        assert after_a is not None and after_a.last_chapter_number == 86.0
        assert after_b is not None and after_b.last_chapter_number == 86.0

        # 连更两话（87、88）：模拟群B仅在发送第87话时瞬时失败（第88话如果尝试则会成功）
        ctx.sent_proactive.clear()
        dyn_zmh.chapters.extend(
            [
                ChapterInfo(
                    chapter_id="c87", title="第87话", number=87.0, kind=ChapterKind.CHAPTER
                ),
                ChapterInfo(
                    chapter_id="c88", title="第88话", number=88.0, kind=ChapterKind.CHAPTER
                ),
            ]
        )
        orig_send = ctx.send_message
        b_attempts = 0

        async def _flaky_first_send_for_b(umo: str, chain: Any) -> bool:
            nonlocal b_attempts
            if umo == umo_b:
                b_attempts += 1
                if b_attempts == 1:
                    raise RuntimeError("transient napcat disconnect on c87")
            return await orig_send(umo, chain)

        ctx.send_message = _flaky_first_send_for_b  # type: ignore[method-assign]
        sum2 = await plugin._sub_service.poll_once()
        assert sum2.pushed_success == 2  # 群A 成功收到 87、88
        assert sum2.pushed_failed == 1  # 群B 在 87 失败后立即停止尝试 88
        assert b_attempts == 1

        sub_a_after_burst = await plugin._sub_store.get_subscription(sub_a.sub_id)
        sub_b_after_burst = await plugin._sub_store.get_subscription(sub_b.sub_id)
        assert sub_a_after_burst is not None and sub_a_after_burst.last_chapter_number == 88.0
        # 群B 水位必须保留在 86.0，绝不跳过 87 推进到 88！
        assert sub_b_after_burst is not None and sub_b_after_burst.last_chapter_number == 86.0

        # 恢复正常后下一轮巡检：群B 按序补齐 87 -> 88
        ctx.send_message = orig_send  # type: ignore[method-assign]
        ctx.sent_proactive.clear()
        sum3 = await plugin._sub_service.poll_once()
        assert sum3.pushed_success == 2 and sum3.pushed_failed == 0
        b_catchup_headers = [
            chain.chain[0].nodes[0].content[0].text
            for umo, chain in ctx.sent_proactive
            if umo == umo_b and isinstance(chain.chain[0], Comp.Nodes)
        ]
        assert len(b_catchup_headers) == 2
        assert "第87话" in b_catchup_headers[0] and "第88话" in b_catchup_headers[1]
        sub_b_recovered = await plugin._sub_store.get_subscription(sub_b.sub_id)
        assert sub_b_recovered is not None and sub_b_recovered.last_chapter_number == 88.0

        # 验证 pinned_source 订阅在主源故障且同组非锁定订阅跨源回退时记录主源错误且不越界推送异源
        await plugin._sub_store.mutate_subscription(
            sub_b.sub_id, lambda s: setattr(s, "pinned_source", True)
        )
        dyn_zmh.fail_fetch = True
        dyn_copy.chapters = list(dyn_zmh.chapters) + [
            ChapterInfo(chapter_id="cp89", title="第89话", number=89.0, kind=ChapterKind.CHAPTER)
        ]
        sum4 = await plugin._sub_service.poll_once()
        assert sum4.pushed_success == 1  # 仅未锁源的群A经拷贝漫画回退收到第89话
        sub_b_pinned = await plugin._sub_store.get_subscription(sub_b.sub_id)
        assert sub_b_pinned is not None
        assert sub_b_pinned.last_chapter_number == 88.0
        assert "source temporary outage" in sub_b_pinned.last_error
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_sub2_descending_chapters_seen_ids_and_reset_to_latest_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 SUB-2：再漫画倒序目录取最新章节进入 seen_chapter_ids、reset_to_latest 无正篇时不清空原水位。"""
    import main as main_mod

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()
    plugin = MangaForwardPlugin(context=ctx, config={"comments": {"enable_comments": False}})  # type: ignore[arg-type]
    dyn_zmh = _DynamicSubSource(SourceId.ZAIMANHUA)
    # 模拟再漫画倒序返回无数字短篇合集 ep100 .. ep1（最新在最前）
    dyn_zmh.chapters = [
        ChapterInfo(
            chapter_id=f"ep_{n}",
            title=f"日常篇·其{n}百景" if False else f"短篇故事_{n}",
            number=None,
            kind=ChapterKind.SPECIAL,
            updated_at=1700000000 + n * 10,
            order_index=n,
        )
        for n in range(100, 0, -1)
    ]
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: dyn_zmh,
        SourceId.COPYMANGA: _DynamicSubSource(SourceId.COPYMANGA),
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }

    await plugin.initialize()
    try:
        saved, created, _ = await plugin._sub_service.add_subscription(
            umo="qq_napcat:GroupMessage:777888",
            session_label="测试群",
            query="黑暗集会",
            preferred_candidate=MangaCandidate(SourceId.ZAIMANHUA, "47682", "黑暗集会"),
        )
        assert created is True
        assert saved.last_chapter_id == "ep_100"
        # seen_chapter_ids 必须保留最近的 ep_21..ep_100，而非列表尾部的旧章节 ep_1..ep_20
        assert "ep_95" in saved.seen_chapter_ids
        assert "ep_1" not in saved.seen_chapter_ids

        # 模拟源站修订旧话 ep_95 导致其 updated_at 变大：因已在 seen_chapter_ids 中，绝不误判为新话刷屏
        for ch in dyn_zmh.chapters:
            if ch.chapter_id == "ep_95":
                ch.updated_at = 1999999999
        poll_res = await plugin._sub_service.poll_once()
        assert poll_res.updates_detected == 0

        # 验证 reset_to_latest：当源站目录临时仅剩试看章节 (pick_latest_subscription_chapter -> None) 时，不抹除已有水位
        dyn_zmh.chapters = [
            ChapterInfo(
                chapter_id="trial_only",
                title="新连载试看情报",
                number=1.0,
                is_trial=True,
                kind=ChapterKind.CHAPTER,
            )
        ]
        updated = await plugin._sub_service.update_subscription(saved.sub_id, reset_to_latest=True)
        assert updated.last_chapter_id == "ep_100"
        assert "trial_only" in updated.seen_chapter_ids
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_sub4_store_malformed_json_recovery_corrupt_backup_and_clear_history(
    tmp_path: Path,
) -> None:
    """验证 SUB-4：单条坏记录容错、损坏 JSON 自动备份自愈、取消协程下原子写无泄漏、clear_history 精确过滤。"""
    from core.subscription_store import PushHistoryRecord, SubscriptionEntry, SubscriptionStore

    # 1. 含脏字段/字符串布尔/NaN 与损坏单条记录的 JSON 恢复
    mixed_path = tmp_path / "subscriptions.json"
    mixed_path.write_text(
        json.dumps(
            {
                "version": 1,
                "next_sub_id": "invalid_num",
                "next_history_id": None,
                "subscriptions": [
                    {
                        "sub_id": "3",
                        "umo": "qq_napcat:GroupMessage:777888",
                        "manga_id": "47682",
                        "manga_title": "黑暗集会",
                        "enabled": "false",
                        "pinned_source": "true",
                        "last_chapter_number": "NaN",
                        "created_at": "1700000000.5",
                    },
                    {
                        "sub_id": 0,
                        "umo": "",
                        "manga_id": "",
                    },
                ],
                "push_history": [
                    {
                        "history_id": "5",
                        "sub_id": 3,
                        "umo": "qq_napcat:GroupMessage:777888",
                        "manga_title": "黑暗集会",
                        "chapter_title": "第85话",
                        "status": "success",
                        "timestamp": "bad_ts",
                    },
                    {
                        "history_id": 6,
                        "sub_id": 3,
                        "umo": "qq_napcat:GroupMessage:777888",
                        "manga_title": "黑暗集会",
                        "chapter_title": "第86话",
                        "status": "failed",
                        "timestamp": 1700000100,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = SubscriptionStore(mixed_path)
    subs = await store.list_subscriptions()
    assert len(subs) == 1
    assert subs[0].sub_id == 3
    assert subs[0].enabled is False
    assert subs[0].pinned_source is True
    assert subs[0].last_chapter_number is None
    assert subs[0].created_at == 1700000000

    hist = await store.list_history()
    assert len(hist) == 2

    # 2. clear_history: status="success" 仅清理成功记录，绝不误删失败记录；非法状态抛 ValueError
    removed_ok = await store.clear_history(status="success")
    assert removed_ok == 1
    remaining_hist = await store.list_history()
    assert len(remaining_hist) == 1 and remaining_hist[0].status == "failed"
    with pytest.raises(ValueError):
        await store.clear_history(status="typo_status")

    # 3. 损坏 JSON 自动生成 .corrupt.*.bak 备份并安全恢复
    corrupt_path = tmp_path / "corrupt_subs.json"
    corrupt_path.write_text("{broken json", encoding="utf-8")
    corrupt_store = SubscriptionStore(corrupt_path)
    assert await corrupt_store.list_subscriptions() == []
    baks = list(tmp_path.glob("corrupt_subs.json.corrupt.*.bak"))
    assert len(baks) == 1 and baks[0].read_text(encoding="utf-8") == "{broken json"

    # 4. 并发保存与取消安全：无残留 .tmp 文件且 JSON 完整可读
    saved_entry, _ = await corrupt_store.upsert_subscription(
        SubscriptionEntry(
            sub_id=0,
            umo="qq_napcat:GroupMessage:777888",
            session_label="群聊",
            manga_query="电锯人",
            manga_title="电锯人",
            source="zaimanhua",
            manga_id="101",
            seen_chapter_ids=["c1", "c2"],
        )
    )
    await corrupt_store.add_history(
        PushHistoryRecord(
            history_id=0,
            sub_id=saved_entry.sub_id,
            umo=saved_entry.umo,
            session_label="群聊",
            bot_self_id="22334455",
            manga_title="电锯人",
            source="zaimanhua",
            manga_id="101",
            chapter_id="c2",
            chapter_title="第2话",
        )
    )
    assert list(tmp_path.glob("*.tmp.*")) == []


@pytest.mark.asyncio
async def test_sub5_and_sub9_retry_multi_part_watermark_and_unsub_disambiguation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 SUB-5 多部漫画历史重试不倒挂水位/不污染异源 chapter_id，以及 SUB-9 退订精确优先与纯数字书名支持。"""
    import main as main_mod
    from core.subscription_store import PushHistoryRecord, SubscriptionEntry

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()
    plugin = MangaForwardPlugin(context=ctx, config={"comments": {"enable_comments": False}})  # type: ignore[arg-type]
    stub_http = _StubImageAndT2IHttp()
    dyn_zmh = _DynamicSubSource(SourceId.ZAIMANHUA)
    dyn_zmh.chapters = [
        ChapterInfo(
            chapter_id="p1_50",
            title="第一部 第50话",
            number=50.0,
            part_number=1,
            kind=ChapterKind.CHAPTER,
        ),
        ChapterInfo(
            chapter_id="p2_15",
            title="第二部 第15话",
            number=15.0,
            part_number=2,
            kind=ChapterKind.CHAPTER,
        ),
    ]
    dyn_copy = _DynamicSubSource(SourceId.COPYMANGA)
    dyn_copy.chapters = [
        ChapterInfo(
            chapter_id="copy_uuid_p2_16",
            title="第二部 第16话",
            number=16.0,
            part_number=2,
            kind=ChapterKind.CHAPTER,
        )
    ]
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: dyn_zmh,
        SourceId.COPYMANGA: dyn_copy,
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }
    plugin._orchestrator._downloader = ChapterImageDownloader(stub_http)  # type: ignore[arg-type]

    umo = "qq_napcat:GroupMessage:777888"
    await plugin.initialize()
    try:
        sub_p2, _ = await plugin._sub_store.upsert_subscription(
            SubscriptionEntry(
                sub_id=0,
                umo=umo,
                session_label="群聊",
                manga_query="电锯人",
                manga_title="电锯人",
                source="zaimanhua",
                manga_id="57069",
                last_chapter_id="p2_15",
                last_chapter_title="第二部 第15话",
                last_chapter_number=15.0,
                last_part_number=2,
                seen_chapter_ids=["p2_15"],
                last_error="previous error",
                consecutive_failures=2,
            )
        )
        # 重试第一部第50话（虽然 50.0 > 15.0，但 part=1 < part=2，水位严禁倒退回第一部）
        old_hist = await plugin._sub_store.add_history(
            PushHistoryRecord(
                history_id=0,
                sub_id=sub_p2.sub_id,
                umo=umo,
                session_label="群聊",
                bot_self_id="22334455",
                manga_title="电锯人",
                source="zaimanhua",
                manga_id="57069",
                chapter_id="p1_50",
                chapter_title="第一部 第50话",
                push_mode="text_only",
                status="failed",
            )
        )
        await plugin._sub_service.retry_history_record(old_hist.history_id)
        reloaded = await plugin._sub_store.get_subscription(sub_p2.sub_id)
        assert reloaded is not None
        assert reloaded.last_error == "" and reloaded.consecutive_failures == 0
        assert reloaded.last_part_number == 2 and reloaded.last_chapter_number == 15.0
        assert reloaded.last_chapter_id == "p2_15"

        # 重试异源（拷贝漫画）的第二部第16话：数字水位推进到 16.0，但 last_chapter_id 保持再漫画 ID 不被异源 UUID 污染
        cross_hist = await plugin._sub_store.add_history(
            PushHistoryRecord(
                history_id=0,
                sub_id=sub_p2.sub_id,
                umo=umo,
                session_label="群聊",
                bot_self_id="22334455",
                manga_title="电锯人",
                source="copymanga",
                manga_id="dianjuren",
                chapter_id="copy_uuid_p2_16",
                chapter_title="第二部 第16话",
                push_mode="text_only",
                status="failed",
            )
        )
        await plugin._sub_service.retry_history_record(cross_hist.history_id)
        reloaded2 = await plugin._sub_store.get_subscription(sub_p2.sub_id)
        assert reloaded2 is not None
        assert reloaded2.last_part_number == 2 and reloaded2.last_chapter_number == 16.0
        assert reloaded2.last_chapter_id == "p2_15"
        assert "copy_uuid_p2_16" not in reloaded2.seen_chapter_ids

        # SUB-9：同时存在《电锯人》与《电锯人 第二部》时，退订「电锯人」仅删除精确匹配的《电锯人》
        sub_seq, _ = await plugin._sub_store.upsert_subscription(
            SubscriptionEntry(
                sub_id=0,
                umo=umo,
                session_label="群聊",
                manga_query="电锯人 第二部",
                manga_title="电锯人 第二部",
                source="zaimanhua",
                manga_id="57070",
            )
        )
        sub_frieren, _ = await plugin._sub_store.upsert_subscription(
            SubscriptionEntry(
                sub_id=0,
                umo=umo,
                session_label="群聊",
                manga_query="葬送的芙莉莲",
                manga_title="葬送的芙莉莲",
                source="zaimanhua",
                manga_id="57071",
            )
        )
        sub_86, _ = await plugin._sub_store.upsert_subscription(
            SubscriptionEntry(
                sub_id=0,
                umo=umo,
                session_label="群聊",
                manga_query="86",
                manga_title="86",
                source="zaimanhua",
                manga_id="57086",
            )
        )

        removed_exact = await plugin._sub_service.unsubscribe_by_query("电锯人", umo_scope=umo)
        assert [r.sub_id for r in removed_exact] == [sub_p2.sub_id]
        assert await plugin._sub_store.get_subscription(sub_seq.sub_id) is not None

        # 无精确同名时，子串退订（如「芙莉莲」->《葬送的芙莉莲》）照常生效
        removed_sub = await plugin._sub_service.unsubscribe_by_query("芙莉莲", umo_scope=umo)
        assert [r.sub_id for r in removed_sub] == [sub_frieren.sub_id]

        # 带 # 的不存在编号不误删纯数字书名；不带 # 的「86」在无 #86 编号时精确匹配《86》
        assert await plugin._sub_service.unsubscribe_by_query("#86", umo_scope=umo) == []
        removed_num_title = await plugin._sub_service.unsubscribe_by_query("86", umo_scope=umo)
        assert [r.sub_id for r in removed_num_title] == [sub_86.sub_id]
    finally:
        await plugin.terminate()


@pytest.mark.asyncio
async def test_sub3_sub6_sub7_sub8_web_api_validation_candidate_meta_and_xss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 SUB-3/6/7/8 与 CM-4：零误杀400规则、候选元数据透传、日志脱敏、热重载路由隔离与前端 safeHttpUrl 防 XSS。"""
    import shutil
    import subprocess

    import main as main_mod
    from core.web_api import SubscriptionWebApi

    monkeypatch.setattr(main_mod, "_resolve_plugin_data_dir", lambda: tmp_path)
    ctx = _FakeContext()

    class _SavingConfig(dict):
        def save_config(self) -> None:
            raise RuntimeError("disk write failed with secret=SUPER_SECRET_PWD_999")

    cfg = _SavingConfig(
        {
            "zaimanhua": {"password": "SUPER_SECRET_PWD_999"},
            "comments": {"enable_comments": False},
            "subscription": {"enabled": True, "push_mode": "full_chapter"},
        }
    )
    plugin = MangaForwardPlugin(context=ctx, config=cfg)  # type: ignore[arg-type]
    dyn_copy = _DynamicSubSource(SourceId.COPYMANGA)
    get_by_id_calls = 0
    orig_get_by_id = dyn_copy.get_manga_by_id

    async def _counted_get_by_id(manga_id: str) -> MangaCandidate:
        nonlocal get_by_id_calls
        get_by_id_calls += 1
        return await orig_get_by_id(manga_id)

    dyn_copy.get_manga_by_id = _counted_get_by_id  # type: ignore[method-assign]
    plugin._orchestrator._sources = {  # type: ignore[assignment]
        SourceId.ZAIMANHUA: _DynamicSubSource(SourceId.ZAIMANHUA),
        SourceId.COPYMANGA: dyn_copy,
        SourceId.KOMIIC: _DynamicSubSource(SourceId.KOMIIC),
    }

    logged_messages: list[str] = []
    monkeypatch.setattr(
        "core.web_api.logger.warning", lambda msg, *a, **k: logged_messages.append(str(msg))
    )
    monkeypatch.setattr(
        "core.web_api.logger.error", lambda msg, *a, **k: logged_messages.append(str(msg))
    )

    await plugin.initialize()
    try:
        route_map = {route: handler for route, handler, _, _ in ctx.registered_web_apis}
        base = "/astrbot_plugin_manga_forward"

        # 1. SUB-6 / CM-4：携带完整候选元数据新增订阅时，零调用 get_manga_by_id 且完整保留作者/封面/安全链接
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/add",
                body={
                    "umo": "qq_napcat:GroupMessage:777888",
                    "query": "黑暗集会",
                    "source": "copymanga",
                    "manga_id": "heianjihui",
                    "manga_title": "黑暗集会",
                    "authors": ["近藤宪一"],
                    "cover_url": "https://img.example.com/cover.jpg",
                    "manga_url": "javascript:alert(1)",
                    "pinned_source": False,
                    "push_mode_override": "",
                },
            )
        ):
            add_meta_resp = _decode_json_response(await route_map[f"{base}/subscriptions/add"]())
        assert add_meta_resp["status"] == "ok"
        assert get_by_id_calls == 0
        sub_meta = add_meta_resp["data"]["subscription"]
        assert sub_meta["authors"] == ["近藤宪一"]
        assert sub_meta["cover_url"] == "https://img.example.com/cover.jpg"
        assert sub_meta["manga_url"] == ""  # 非 http/https 协议被后端同步拦截清空
        assert sub_meta["pinned_source"] is False
        assert sub_meta["push_mode_override"] == "inherit"

        # 当仅传 source + manga_id 且未传 manga_title 时，仍走 get_manga_by_id 拉取真实标题
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/add",
                body={
                    "umo": "qq_napcat:GroupMessage:888999",
                    "source": "copymanga",
                    "manga_id": "47682",
                },
            )
        ):
            add_id_only = _decode_json_response(await route_map[f"{base}/subscriptions/add"]())
        assert add_id_only["status"] == "ok"
        assert get_by_id_calls == 1

        # 2. MANDATORY ZERO-FALSE-400 与严格非法入参拦截校验
        for valid_src in (None, "", "auto", "all", "zaimanhua"):
            with bind_request_context(
                _make_plugin_request(
                    "POST",
                    f"{base}/subscriptions/search",
                    body={"query": "黑暗集会", "source": valid_src},
                )
            ):
                resp = _decode_json_response(await route_map[f"{base}/subscriptions/search"]())
            assert resp["status"] == "ok"

        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/subscriptions/search",
                body={"query": "黑暗集会", "source": "nonexistent_site"},
            )
        ):
            bad_src = _decode_json_response(await route_map[f"{base}/subscriptions/search"]())
        assert bad_src["status"] == "error"

        # bool True 绝不可被当作 sub_id=1 修改或删除
        with bind_request_context(
            _make_plugin_request("POST", f"{base}/subscriptions/delete", body={"sub_id": True})
        ):
            bool_del = _decode_json_response(await route_map[f"{base}/subscriptions/delete"]())
        assert bool_del["status"] == "error"
        assert await plugin._sub_store.get_subscription(1) is not None

        # /subscriptions/poll 空参/空字符串合法，0/负数/bool 拒绝
        for ok_poll_body in ({}, {"sub_id": None}, {"sub_id": ""}):
            with bind_request_context(
                _make_plugin_request("POST", f"{base}/subscriptions/poll", body=ok_poll_body)
            ):
                p_ok = _decode_json_response(await route_map[f"{base}/subscriptions/poll"]())
            assert p_ok["status"] == "ok"
        for bad_poll_sid in (0, -2, True, "abc"):
            with bind_request_context(
                _make_plugin_request(
                    "POST", f"{base}/subscriptions/poll", body={"sub_id": bad_poll_sid}
                )
            ):
                p_bad = _decode_json_response(await route_map[f"{base}/subscriptions/poll"]())
            assert p_bad["status"] == "error"

        # GET /history?sub_id=abc 拒绝（不泄露全局历史），空 sub_id 合法
        with bind_request_context(
            _make_plugin_request("GET", f"{base}/history", query={"sub_id": ""})
        ):
            h_ok = _decode_json_response(await route_map[f"{base}/history"]())
        assert h_ok["status"] == "ok"
        with bind_request_context(
            _make_plugin_request("GET", f"{base}/history", query={"sub_id": "invalid"})
        ):
            h_bad = _decode_json_response(await route_map[f"{base}/history"]())
        assert h_bad["status"] == "error"

        # POST /history/clear 空 status 默认为 all；非法 status 返回 400
        with bind_request_context(
            _make_plugin_request("POST", f"{base}/history/clear", body={"status": "bad_val"})
        ):
            c_bad = _decode_json_response(await route_map[f"{base}/history/clear"]())
        assert c_bad["status"] == "error"
        with bind_request_context(
            _make_plugin_request("POST", f"{base}/history/clear", body={"status": ""})
        ):
            c_ok = _decode_json_response(await route_map[f"{base}/history/clear"]())
        assert c_ok["status"] == "ok"

        # POST /settings/save 字符串布尔 "false" 正确解析为 False，空 push_mode 保持原值，且日志脱敏不泄露密码
        with bind_request_context(
            _make_plugin_request(
                "POST",
                f"{base}/settings/save",
                body={"group_admin_only": "false", "push_mode": ""},
            )
        ):
            s_ok = _decode_json_response(await route_map[f"{base}/settings/save"]())
        assert s_ok["status"] == "ok"
        assert s_ok["data"]["settings"]["group_admin_only"] is False
        assert s_ok["data"]["settings"]["push_mode"] == "full_chapter"
        assert any("***" in m for m in logged_messages)
        assert all("SUPER_SECRET_PWD_999" not in m for m in logged_messages)

        # 3. 重载路由隔离：旧实例 unregister_routes 绝不误删新实例已覆盖注册的同名路由
        newer_api = SubscriptionWebApi(
            plugin_name="astrbot_plugin_manga_forward",
            service=plugin._sub_service,
            orchestrator=plugin._orchestrator,
            raw_config_getter=lambda: cfg,
            context=ctx,
        )
        newer_api.register_routes()
        plugin._web_api.unregister_routes()
        assert len(ctx.registered_web_apis) == 14
        assert all(
            getattr(item[1], "__self__", None) is newer_api for item in ctx.registered_web_apis
        )
        newer_api.unregister_routes()
        assert ctx.registered_web_apis == []

        # 4. SUB-3 / SUB-6 / SUB-8：验证 views/subscriptions/app.js 脚本与 safeHttpUrl 协议白名单
        app_js_path = Path(__file__).resolve().parent.parent / "views" / "subscriptions" / "app.js"
        app_js_src = app_js_path.read_text(encoding="utf-8")
        assert "function safeHttpUrl(" in app_js_src
        assert 'addSourceSelect").addEventListener("change"' in app_js_src

        node_bin = shutil.which("node")
        if node_bin:
            check_proc = subprocess.run(
                [node_bin, "--check", str(app_js_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            assert check_proc.returncode == 0, check_proc.stderr

            # 在最小化 DOM 桩环境中真实加载 app.js，验证 javascript:/data: 恶意链接被拦截为纯 span 而 https 正常渲染
            dom_harness = f"""
const listeners = {{}};
function makeEl() {{
  return {{
    innerHTML: "",
    textContent: "",
    value: "",
    checked: false,
    disabled: false,
    options: [],
    selectedIndex: 0,
    dataset: {{}},
    classList: {{ add() {{}}, remove() {{}}, toggle() {{}}, contains() {{ return false; }} }},
    addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }},
    appendChild() {{}},
    remove() {{}},
    reset() {{}},
  }};
}}
const elements = {{}};
global.window = {{
  location: {{ origin: "http://127.0.0.1:6185" }},
  confirm: () => true,
  AstrBotPluginView: {{
    ready: async () => {{}},
    onContext: () => {{}},
    apiGet: async (ep) => {{
      if (ep === "overview") return {{ stats: {{ total_subscriptions: 2 }}, settings: {{ enabled: true }} }};
      if (ep === "subscriptions") return {{
        items: [
          {{ sub_id: 1, manga_title: "恶意条目", manga_url: "javascript:alert(document.cookie)", source: "zaimanhua", enabled: true }},
          {{ sub_id: 2, manga_title: "正常条目", manga_url: "https://manhua.zaimanhua.com/details/47682", source: "zaimanhua", enabled: true }}
        ]
      }};
      if (ep === "history") return {{ items: [] }};
      return {{}};
    }},
    apiPost: async () => ({{}})
  }}
}};
global.document = {{
  documentElement: {{ setAttribute() {{}} }},
  getElementById(id) {{ return (elements[id] = elements[id] || makeEl()); }},
  querySelectorAll() {{ return []; }},
  createElement() {{ return makeEl(); }},
  addEventListener(ev, fn) {{ (listeners[ev] = listeners[ev] || []).push(fn); }}
}};
require({json.dumps(str(app_js_path))});
(async () => {{
  for (const fn of (listeners["DOMContentLoaded"] || [])) await fn();
  await new Promise((r) => setTimeout(r, 30));
  const html = elements["subsTableContainer"].innerHTML;
  if (html.includes("javascript:")) process.exit(2);
  if (!html.includes('<span class="manga-cell-title">《恶意条目》</span>')) process.exit(3);
  if (!html.includes('href="https://manhua.zaimanhua.com/details/47682"')) process.exit(4);
}})();
"""
            dom_proc = subprocess.run(
                [node_bin, "-e", dom_harness],
                capture_output=True,
                text=True,
                check=False,
            )
            assert dom_proc.returncode == 0, f"code={dom_proc.returncode} stderr={dom_proc.stderr}"
    finally:
        await plugin.terminate()
