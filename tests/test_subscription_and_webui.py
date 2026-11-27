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
