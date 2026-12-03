"""OneBot v11 (`aiocqhttp`) 合并转发消息构建、超长分批投递与等待提示撤回模块。

严格满足核心需求：
1. 仅针对 OneBot v11 (`aiocqhttp`) 平台生效；
2. 漫画正文每张图片独占一条合并转发节点消息 (`Node`)，严格保持 `1..N` 页码顺序；
3. 当推送源为再漫画或拷贝漫画时，在合并转发最末尾附上单话评论 / 章末吐槽节点；
4. 超多页或超大体积章节自动按序切分为多批合并转发，杜绝单包溢出失败。
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain

from .config import DeliveryConfig
from .models import (
    ChapterComment,
    DownloadedPage,
    MangaCandidate,
    ResolvedChapterBundle,
    SourceId,
)

SUPPORTED_PLATFORM = "aiocqhttp"


def is_onebot11_event(event: Any) -> bool:
    """判断事件是否来自 OneBot v11 (`aiocqhttp`) 适配器。"""
    get_pf = getattr(event, "get_platform_name", None)
    if callable(get_pf):
        try:
            return str(get_pf() or "").strip().lower() == SUPPORTED_PLATFORM
        except Exception:
            return False
    return False


def resolve_bot_uin(event: AstrMessageEvent) -> str:
    """提取合法纯数字 QQ 号作为合并转发节点 `uin`。"""
    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None)
    if raw is not None and callable(getattr(raw, "get", None)):
        raw_self = str(raw.get("self_id") or "").strip()
        if raw_self.isdigit() and raw_self != "0":
            return raw_self

    get_self_id = getattr(event, "get_self_id", None)
    if callable(get_self_id):
        sid = str(get_self_id() or "").strip()
        if sid.isdigit() and sid != "0":
            return sid

    sender_id = str(event.get_sender_id() or "").strip()
    if sender_id.isdigit() and sender_id != "0":
        return sender_id
    return "10000"


def _is_timeout_exception(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    detail = f"{type(exc).__name__}: {exc}".lower()
    return "timeout" in detail or "timed out" in detail


async def send_wait_tip(event: AstrMessageEvent, text: str) -> int | None:
    """通过 OneBot API 发送解析等待提示并返回 `message_id` 以便完成后撤回。"""
    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", bot) if bot is not None else None
    if api is not None and hasattr(api, "call_action"):
        called = False
        try:
            group_id = str(event.get_group_id() or "").strip()
            params: dict[str, Any] = {
                "message": [{"type": "text", "data": {"text": text}}],
            }
            raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
            if raw is not None and callable(getattr(raw, "get", None)) and raw.get("self_id"):
                params["self_id"] = raw["self_id"]

            if group_id and group_id.isdigit():
                params["group_id"] = int(group_id)
                called = True
                res = await api.call_action("send_group_msg", **params)
            else:
                sender = str(event.get_sender_id() or "").strip()
                if sender.isdigit():
                    params["user_id"] = int(sender)
                    called = True
                    res = await api.call_action("send_private_msg", **params)
                else:
                    res = None

            if called:
                if isinstance(res, dict) and res.get("message_id") is not None:
                    raw_mid = res["message_id"]
                    if not isinstance(raw_mid, bool):
                        with contextlib.suppress(TypeError, ValueError):
                            return int(raw_mid)
                return None
        except Exception as exc:
            if called and _is_timeout_exception(exc):
                logger.debug(f"经 OneBot call_action 发送等待提示等待回包超时，跳过重复发送：{exc}")
                return None
            logger.debug(f"经 OneBot call_action 发送等待提示失败，回退普通发送：{exc}")

    try:
        await event.send(MessageChain(chain=[Comp.Plain(text)]))
    except Exception:
        pass
    return None


async def recall_wait_tip(event: AstrMessageEvent, message_id: int | None) -> None:
    """静默撤回已发送的等待提示消息。"""
    if message_id is None:
        return
    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", bot) if bot is not None else None
    if api is None or not hasattr(api, "call_action"):
        return
    try:
        params: dict[str, Any] = {"message_id": message_id}
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if raw is not None and callable(getattr(raw, "get", None)) and raw.get("self_id"):
            params["self_id"] = raw["self_id"]
        await api.call_action("delete_msg", **params)
    except Exception:
        pass


def format_comments_text(
    comments: list[ChapterComment],
    source_display_name: str,
) -> str:
    """将再漫画/拷贝漫画的单话评论或章末吐槽格式化为易读文本块。"""
    if not comments:
        return ""
    lines = [f"💬 {source_display_name} · 章末吐槽 / 单话评论（精选 {len(comments)} 条）", ""]
    for idx, c in enumerate(comments, start=1):
        prefix = f"{idx}. "
        if c.author:
            body = f"@{c.author}：{c.content}"
        else:
            body = c.content
        if c.likes > 0:
            body = f"{body}  (👍{c.likes})"
        lines.append(f"{prefix}{body}")
    return "\n".join(lines)


def _split_pages_into_batches(
    pages: list[DownloadedPage],
    *,
    max_pages_per_batch: int,
    max_bytes_per_batch: int,
) -> list[list[DownloadedPage]]:
    """在严格保持 `0..N-1` 页码顺序的前提下，按最大页数与字节预算切分批次。"""
    ordered = sorted(pages, key=lambda p: p.index)
    batches: list[list[DownloadedPage]] = []
    cur_batch: list[DownloadedPage] = []
    cur_bytes = 0

    for page in ordered:
        p_bytes = max(0, page.size_bytes)
        exceed_count = len(cur_batch) >= max_pages_per_batch
        exceed_bytes = bool(cur_batch) and (cur_bytes + p_bytes > max_bytes_per_batch)
        if exceed_count or exceed_bytes:
            batches.append(cur_batch)
            cur_batch = []
            cur_bytes = 0
        cur_batch.append(page)
        cur_bytes += p_bytes

    if cur_batch:
        batches.append(cur_batch)
    return batches


def _format_missing_pages_notice(pages: list[DownloadedPage]) -> str:
    """汇总当前批次（或全话）经多次重试仍失败的页码提示文本。"""
    failed_nos = [p.index + 1 for p in pages if p.local_path is None or not p.local_path.exists()]
    if not failed_nos:
        return ""
    preview = "、".join(str(n) for n in failed_nos[:8])
    if len(failed_nos) > 8:
        preview = f"{preview} 等"
    return f"⚠️ 第 {preview} 页经多次重试仍加载失败（已在对应页码位置标注）"


def build_forward_node_batches(
    bundle: ResolvedChapterBundle,
    delivery_cfg: DeliveryConfig,
    *,
    bot_uin: str,
    batch_progress: tuple[int, int] | None = None,
) -> list[list[Comp.Node]]:
    """构建符合 OneBot v11 规范的合并转发批次。

    保证：
    - 每一张漫画图片严格对应一个独立 `Comp.Node`（一张图片一条消息）；
    - 所有图片节点严格按照原始页序 `1..N` 排列；
    - 再漫画或拷贝漫画存在单话评论/章末吐槽时，追加在最后一个批次的最末尾。
    """
    total_pages = len(bundle.downloaded_pages)
    max_pages = max(1, delivery_cfg.max_pages_per_forward)
    max_bytes = max(1, delivery_cfg.max_mb_per_forward) * 1024 * 1024

    page_batches = _split_pages_into_batches(
        bundle.downloaded_pages,
        max_pages_per_batch=max_pages,
        max_bytes_per_batch=max_bytes,
    )
    total_batches = len(page_batches)
    node_batches: list[list[Comp.Node]] = []

    manga_title = bundle.manga.title
    chap_title = bundle.chapter.title
    src_name = bundle.source.display_name
    chap_badge = (
        f" 〔批量 {batch_progress[0]}/{batch_progress[1]}〕"
        if (batch_progress is not None and batch_progress[1] > 1)
        else ""
    )

    for b_idx, p_batch in enumerate(page_batches, start=1):
        nodes: list[Comp.Node] = []

        if delivery_cfg.include_header_node:
            part_suffix = f"（第 {b_idx}/{total_batches} 部分）" if total_batches > 1 else ""
            header_lines = [
                f"📖 《{manga_title}》 {chap_title}{chap_badge}{part_suffix}",
                f"来源：{src_name}  |  本话共 {total_pages} 页",
            ]
            missing_tip = _format_missing_pages_notice(p_batch)
            if missing_tip:
                header_lines.append(missing_tip)
            if bundle.chapter.url:
                header_lines.append(f"🔗 {bundle.chapter.url}")
            nodes.append(
                Comp.Node(
                    uin=bot_uin,
                    name=src_name,
                    content=[Comp.Plain("\n".join(header_lines))],
                )
            )

        # 核心要求：每一页图片严格独占一条转发消息 Node，顺序 100% 与原话页码一致
        for page in p_batch:
            page_no = page.index + 1
            node_title = f"{manga_title} · {chap_title} ({page_no}/{total_pages})"
            if page.local_path is not None and page.local_path.exists():
                img_comp = (
                    Comp.Image.fromFileSystem(str(page.local_path))
                    if hasattr(Comp.Image, "fromFileSystem")
                    else Comp.Image(file=str(page.local_path))
                )
                nodes.append(
                    Comp.Node(
                        uin=bot_uin,
                        name=node_title,
                        content=[img_comp],
                    )
                )
            else:
                err_suffix = f"（{page.error}）" if page.error else ""
                nodes.append(
                    Comp.Node(
                        uin=bot_uin,
                        name=node_title,
                        content=[
                            Comp.Plain(
                                f"⚠️ 第 {page_no}/{total_pages} 页图片经多次重试仍加载失败{err_suffix}"
                            )
                        ],
                    )
                )

        # 在最后一个批次的最末尾附上单话评论 / 章末吐槽（优先发送 20 条/页的远程渲染图片节点）
        is_last_batch = b_idx == total_batches
        if is_last_batch and bundle.source.supports_comments:
            valid_comment_imgs = [
                p for p in bundle.comment_image_paths if p is not None and p.exists()
            ]
            if valid_comment_imgs:
                total_c_imgs = len(valid_comment_imgs)
                for c_idx, c_path in enumerate(valid_comment_imgs, start=1):
                    c_img_comp = (
                        Comp.Image.fromFileSystem(str(c_path))
                        if hasattr(Comp.Image, "fromFileSystem")
                        else Comp.Image(file=str(c_path))
                    )
                    c_node_name = (
                        f"{src_name} · 章末吐槽 ({c_idx}/{total_c_imgs})"
                        if total_c_imgs > 1
                        else f"{src_name} · 章末吐槽"
                    )
                    nodes.append(
                        Comp.Node(
                            uin=bot_uin,
                            name=c_node_name,
                            content=[c_img_comp],
                        )
                    )
            elif bundle.comments:
                comments_text = format_comments_text(bundle.comments, src_name)
                if comments_text:
                    nodes.append(
                        Comp.Node(
                            uin=bot_uin,
                            name=f"{src_name} · 章末吐槽",
                            content=[Comp.Plain(comments_text)],
                        )
                    )

        if nodes:
            node_batches.append(nodes)

    return node_batches


async def _unlink_files_safely(paths: list[Path]) -> None:
    if not paths:
        return

    def _rm() -> None:
        for p in paths:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    await asyncio.to_thread(_rm)


async def send_chapter_forward_batches(
    event: AstrMessageEvent,
    bundle: ResolvedChapterBundle,
    delivery_cfg: DeliveryConfig,
    *,
    batch_progress: tuple[int, int] | None = None,
) -> None:
    """逐批构建、发送合并转发并立即释放已发批次图片与内存，杜绝多批次 Base64 叠加内存溢出。"""
    bot_uin = resolve_bot_uin(event)
    await _dispatch_forward_batches(
        lambda chain: event.send(chain),
        bundle,
        delivery_cfg,
        bot_uin=bot_uin,
        batch_progress=batch_progress,
        unlink_after_send=True,
    )


async def _dispatch_forward_batches(
    send_chain: Callable[[MessageChain], Awaitable[Any]],
    bundle: ResolvedChapterBundle,
    delivery_cfg: DeliveryConfig,
    *,
    bot_uin: str,
    batch_progress: tuple[int, int] | None = None,
    unlink_after_send: bool = True,
    header_badge_override: str = "",
) -> None:
    """内部通用逐批合并转发投递引擎（同时支撑指令被动回复与订阅主动推送）。"""
    total_pages = len(bundle.downloaded_pages)
    max_pages = max(1, delivery_cfg.max_pages_per_forward)
    max_bytes = max(1, delivery_cfg.max_mb_per_forward) * 1024 * 1024

    page_batches = _split_pages_into_batches(
        bundle.downloaded_pages,
        max_pages_per_batch=max_pages,
        max_bytes_per_batch=max_bytes,
    )
    total_batches = len(page_batches)
    manga_title = bundle.manga.title
    chap_title = bundle.chapter.title
    src_name = bundle.source.display_name
    if header_badge_override:
        chap_badge = f" {header_badge_override}"
    elif batch_progress is not None and batch_progress[1] > 1:
        chap_badge = f" 〔批量 {batch_progress[0]}/{batch_progress[1]}〕"
    else:
        chap_badge = ""

    for b_idx, p_batch in enumerate(page_batches, start=1):
        is_last_batch = b_idx == total_batches
        single_bundle = ResolvedChapterBundle(
            source=bundle.source,
            manga=bundle.manga,
            chapter=bundle.chapter,
            downloaded_pages=p_batch,
            comments=bundle.comments if is_last_batch else [],
            comment_image_paths=bundle.comment_image_paths if is_last_batch else [],
        )
        nodes: list[Comp.Node] = []
        batch_files_to_free: list[Path] = []

        if delivery_cfg.include_header_node:
            part_suffix = f"（第 {b_idx}/{total_batches} 部分）" if total_batches > 1 else ""
            header_lines = [
                f"📖 《{manga_title}》 {chap_title}{chap_badge}{part_suffix}",
                f"来源：{src_name}  |  本话共 {total_pages} 页",
            ]
            missing_tip = _format_missing_pages_notice(p_batch)
            if missing_tip:
                header_lines.append(missing_tip)
            if bundle.chapter.url:
                header_lines.append(f"🔗 {bundle.chapter.url}")
            nodes.append(
                Comp.Node(
                    uin=bot_uin,
                    name=src_name,
                    content=[Comp.Plain("\n".join(header_lines))],
                )
            )

        for page in p_batch:
            page_no = page.index + 1
            node_title = f"{manga_title} · {chap_title} ({page_no}/{total_pages})"
            if page.local_path is not None and page.local_path.exists():
                batch_files_to_free.append(page.local_path)
                img_comp = (
                    Comp.Image.fromFileSystem(str(page.local_path))
                    if hasattr(Comp.Image, "fromFileSystem")
                    else Comp.Image(file=str(page.local_path))
                )
                nodes.append(
                    Comp.Node(
                        uin=bot_uin,
                        name=node_title,
                        content=[img_comp],
                    )
                )
            else:
                err_suffix = f"（{page.error}）" if page.error else ""
                nodes.append(
                    Comp.Node(
                        uin=bot_uin,
                        name=node_title,
                        content=[
                            Comp.Plain(
                                f"⚠️ 第 {page_no}/{total_pages} 页图片经多次重试仍加载失败{err_suffix}"
                            )
                        ],
                    )
                )

        if is_last_batch and single_bundle.source.supports_comments:
            valid_comment_imgs = [
                p for p in single_bundle.comment_image_paths if p is not None and p.exists()
            ]
            if valid_comment_imgs:
                total_c_imgs = len(valid_comment_imgs)
                for c_idx, c_path in enumerate(valid_comment_imgs, start=1):
                    batch_files_to_free.append(c_path)
                    c_img_comp = (
                        Comp.Image.fromFileSystem(str(c_path))
                        if hasattr(Comp.Image, "fromFileSystem")
                        else Comp.Image(file=str(c_path))
                    )
                    c_node_name = (
                        f"{src_name} · 章末吐槽 ({c_idx}/{total_c_imgs})"
                        if total_c_imgs > 1
                        else f"{src_name} · 章末吐槽"
                    )
                    nodes.append(
                        Comp.Node(
                            uin=bot_uin,
                            name=c_node_name,
                            content=[c_img_comp],
                        )
                    )
            elif single_bundle.comments:
                comments_text = format_comments_text(single_bundle.comments, src_name)
                if comments_text:
                    nodes.append(
                        Comp.Node(
                            uin=bot_uin,
                            name=f"{src_name} · 章末吐槽",
                            content=[Comp.Plain(comments_text)],
                        )
                    )

        try:
            await send_chain(MessageChain(chain=[Comp.Nodes(nodes)]))
        except Exception as exc:
            if _is_timeout_exception(exc):
                logger.warning(
                    f"合并转发批次 ({b_idx}/{total_batches}) 等待协议端回包超时，协议端后台继续上传中：{exc}"
                )
            else:
                raise
        finally:
            nodes.clear()
            if unlink_after_send:
                await _unlink_files_safely(batch_files_to_free)
            if total_batches > 1:
                gc.collect()

        if b_idx < total_batches:
            await asyncio.sleep(1.0)


def extract_session_metadata(event: AstrMessageEvent) -> tuple[str, str, str]:
    """从 OneBot v11 事件提取 `(umo, session_label, bot_self_id)`。"""
    raw_umo = str(getattr(event, "unified_msg_origin", "") or "").strip()
    bot_uin = resolve_bot_uin(event)

    group_id = ""
    get_gid = getattr(event, "get_group_id", None)
    if callable(get_gid):
        group_id = str(get_gid() or "").strip()

    sender_id = ""
    get_sid = getattr(event, "get_sender_id", None)
    if callable(get_sid):
        sender_id = str(get_sid() or "").strip()

    sender_name = ""
    get_sname = getattr(event, "get_sender_name", None)
    if callable(get_sname):
        sender_name = str(get_sname() or "").strip()

    group_name = ""
    msg_obj = getattr(event, "message_obj", None)
    grp_obj = getattr(msg_obj, "group", None)
    if grp_obj is not None:
        group_name = str(getattr(grp_obj, "group_name", "") or "").strip()
    if not group_name:
        raw_msg = getattr(msg_obj, "raw_message", None)
        if raw_msg is not None and callable(getattr(raw_msg, "get", None)):
            group_name = str(raw_msg.get("group_name") or "").strip()

    if not raw_umo:
        pf_id = SUPPORTED_PLATFORM
        if group_id:
            raw_umo = f"{pf_id}:GroupMessage:{group_id}"
        elif sender_id:
            raw_umo = f"{pf_id}:FriendMessage:{sender_id}"

    if group_id:
        label = (
            f"群聊 · {group_name} ({group_id})"
            if group_name and group_name != group_id
            else f"群聊 · {group_id}"
        )
    elif sender_id:
        label = (
            f"私聊 · {sender_name} ({sender_id})"
            if sender_name and sender_name not in ("N/A", sender_id)
            else f"私聊 · {sender_id}"
        )
    else:
        label = raw_umo

    return raw_umo, label, bot_uin


async def has_subscription_manage_permission(
    event: AstrMessageEvent,
    *,
    group_admin_only: bool = True,
) -> bool:
    """检查当前发送者是否有权管理当前会话的漫画订阅。

    规则：
    - 私聊会话始终允许本人管理；
    - 群聊会话：若 `group_admin_only=False` 则全员可操作；
      若 `group_admin_only=True`（默认），仅允许 Bot 管理员、QQ 群主 (`owner`) 或群管理员 (`admin`) 操作。
    """
    group_id = ""
    get_gid = getattr(event, "get_group_id", None)
    if callable(get_gid):
        group_id = str(get_gid() or "").strip()
    if not group_id:
        return True
    if not group_admin_only:
        return True

    is_admin_fn = getattr(event, "is_admin", None)
    if callable(is_admin_fn):
        with contextlib.suppress(Exception):
            if bool(is_admin_fn()):
                return True
    if str(getattr(event, "role", "") or "").strip().lower() == "admin":
        return True

    msg_obj = getattr(event, "message_obj", None)
    raw = getattr(msg_obj, "raw_message", None)
    if raw is not None and callable(getattr(raw, "get", None)):
        sender_info = raw.get("sender")
        if isinstance(sender_info, dict):
            role = str(sender_info.get("role") or "").strip().lower()
            if role in ("owner", "admin"):
                return True
            if role == "member":
                return False

    bot = getattr(event, "bot", None)
    api = getattr(bot, "api", bot) if bot is not None else None
    get_sid = getattr(event, "get_sender_id", None)
    sender_id = str(get_sid() or "").strip() if callable(get_sid) else ""
    if (
        api is not None
        and hasattr(api, "call_action")
        and group_id.isdigit()
        and sender_id.isdigit()
    ):
        with contextlib.suppress(Exception):
            info = await asyncio.wait_for(
                api.call_action(
                    "get_group_member_info",
                    group_id=int(group_id),
                    user_id=int(sender_id),
                    no_cache=False,
                ),
                timeout=3.0,
            )
            if isinstance(info, dict):
                role = str(info.get("role") or "").strip().lower()
                if role in ("owner", "admin"):
                    return True

    return False


def _iter_onebot_platforms(context: Any) -> list[Any]:
    """枚举当前 AstrBot 实例中已注册的全部 OneBot v11 (`aiocqhttp`) 平台适配器。"""
    pm = getattr(context, "platform_manager", None)
    insts = getattr(pm, "platform_insts", None)
    if not isinstance(insts, list):
        return []
    matched: list[Any] = []
    for pf in insts:
        meta_fn = getattr(pf, "meta", None)
        if not callable(meta_fn):
            continue
        with contextlib.suppress(Exception):
            meta = meta_fn()
            if str(getattr(meta, "name", "") or "").strip().lower() == SUPPORTED_PLATFORM:
                matched.append(pf)
    return matched


def normalize_onebot_umo(
    context: Any,
    *,
    raw_umo: str = "",
    platform_id: str = "",
    session_type: str = "group",
    target_id: str = "",
) -> tuple[str, str]:
    """校验并规范化 OneBot v11 目标会话 `umo`，返回 `(umo, default_label)`。"""
    umo = (raw_umo or "").strip()
    onebot_pfs = _iter_onebot_platforms(context)
    valid_pf_ids = {
        str(pf.meta().id or "").strip() for pf in onebot_pfs if str(pf.meta().id or "").strip()
    }

    if not umo:
        pf = (platform_id or "").strip()
        if not pf:
            pf = next(iter(valid_pf_ids), SUPPORTED_PLATFORM)
        tid = (target_id or "").strip()
        if not tid or not tid.isdigit():
            raise ValueError("请输入合法的纯数字 QQ 群号或 QQ 号")
        stype_norm = (session_type or "group").strip().lower()
        msg_type = (
            "FriendMessage"
            if stype_norm in ("private", "friend", "friendmessage", "user")
            else "GroupMessage"
        )
        umo = f"{pf}:{msg_type}:{tid}"

    parts = umo.split(":")
    if len(parts) != 3:
        raise ValueError(
            f"不合法的会话标识「{umo}」，格式应为 <平台ID>:GroupMessage:<群号> 或 <平台ID>:FriendMessage:<QQ号>"
        )
    pf_part, mtype_part, sid_part = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if not pf_part:
        raise ValueError(f"不合法的会话标识「{umo}」，平台 ID 不能为空")
    if mtype_part not in ("GroupMessage", "FriendMessage"):
        raise ValueError(
            f"仅支持群聊 (GroupMessage) 或私聊 (FriendMessage)，不支持「{mtype_part}」"
        )
    target_num = sid_part.split("_")[-1]
    if not target_num.isdigit():
        raise ValueError(f"会话目标 ID 必须为纯数字 QQ 群号或 QQ 号（当前：{sid_part}）")

    # 若运行期存在平台管理器且该 platform_id 指向非 aiocqhttp 平台，显式拦截（严守一期 OneBot v11 约束）
    pm = getattr(context, "platform_manager", None)
    all_insts = getattr(pm, "platform_insts", None)
    if isinstance(all_insts, list) and all_insts:
        for pf_inst in all_insts:
            meta_fn = getattr(pf_inst, "meta", None)
            if callable(meta_fn):
                meta = meta_fn()
                if str(getattr(meta, "id", "") or "").strip() == pf_part:
                    pf_type = str(getattr(meta, "name", "") or "").strip().lower()
                    if pf_type != SUPPORTED_PLATFORM:
                        raise ValueError(
                            f"平台「{pf_part}」类型为 {pf_type}，当前插件仅支持 OneBot v11 (aiocqhttp)"
                        )
                    break

    default_label = (
        f"群聊 · {target_num}" if mtype_part == "GroupMessage" else f"私聊 · {target_num}"
    )
    return f"{pf_part}:{mtype_part}:{target_num}", default_label


async def resolve_proactive_bot_uin(
    context: Any,
    umo: str,
    fallback_uin: str = "",
) -> str:
    """为主动推送会话解析机器人自身 QQ 号（作为合并转发 Node 的 `uin`）。"""
    clean_fb = (fallback_uin or "").strip()
    if clean_fb.isdigit() and clean_fb != "0":
        return clean_fb

    pf_target = umo.split(":", 1)[0].strip() if ":" in umo else ""
    for pf in _iter_onebot_platforms(context):
        pf_id = str(pf.meta().id or "").strip()
        if pf_target and pf_id != pf_target:
            continue
        cached_uin = str(getattr(pf, "_manga_cached_bot_uin", "") or "").strip()
        if cached_uin.isdigit() and cached_uin != "0":
            return cached_uin
        bot = getattr(pf, "bot", None)
        api = getattr(bot, "api", bot) if bot is not None else None
        if api is not None and hasattr(api, "call_action"):
            with contextlib.suppress(Exception):
                info = await asyncio.wait_for(api.call_action("get_login_info"), timeout=3.0)
                if isinstance(info, dict):
                    uid = str(info.get("user_id") or "").strip()
                    if uid.isdigit() and uid != "0":
                        with contextlib.suppress(Exception):
                            pf._manga_cached_bot_uin = uid
                        return uid
    return "10000"


async def send_proactive_text(context: Any, umo: str, text: str) -> None:
    """向指定 OneBot v11 会话主动发送纯文本提醒消息。"""
    send_fn = getattr(context, "send_message", None)
    if not callable(send_fn):
        raise RuntimeError("当前 AstrBot Context 不支持主动消息推送 (send_message)")
    delivered = await send_fn(umo, MessageChain(chain=[Comp.Plain(text)]))
    if delivered is False:
        raise RuntimeError(f"未找到在线的 OneBot v11 机器人会话（{umo}），请确认适配器已连接")


async def send_proactive_chapter_forward_batches(
    context: Any,
    umo: str,
    bundle: ResolvedChapterBundle,
    delivery_cfg: DeliveryConfig,
    *,
    bot_uin: str = "",
    batch_progress: tuple[int, int] | None = None,
    unlink_after_send: bool = True,
    header_badge_override: str = "",
) -> None:
    """向指定 OneBot v11 群聊或私聊会话主动发送整话合并转发（支持章末吐槽卡片与超长分批）。"""
    send_fn = getattr(context, "send_message", None)
    if not callable(send_fn):
        raise RuntimeError("当前 AstrBot Context 不支持主动消息推送 (send_message)")

    resolved_uin = await resolve_proactive_bot_uin(context, umo, fallback_uin=bot_uin)

    async def _send_via_context(chain: MessageChain) -> None:
        delivered = await send_fn(umo, chain)
        if delivered is False:
            raise RuntimeError(f"未找到在线的 OneBot v11 机器人会话（{umo}），请确认适配器已连接")

    await _dispatch_forward_batches(
        _send_via_context,
        bundle,
        delivery_cfg,
        bot_uin=resolved_uin,
        batch_progress=batch_progress,
        unlink_after_send=unlink_after_send,
        header_badge_override=header_badge_override,
    )


async def discover_onebot_targets(
    context: Any,
    known_sessions: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """自动枚举已连接的 OneBot v11 平台实例、QQ 群列表与历史已知订阅会话，供 WebUI 选择。"""
    platforms_out: list[dict[str, str]] = []
    targets_by_umo: dict[str, dict[str, str]] = {}

    for pf in _iter_onebot_platforms(context):
        pf_id = str(pf.meta().id or SUPPORTED_PLATFORM).strip() or SUPPORTED_PLATFORM
        bot_uin = str(getattr(pf, "_manga_cached_bot_uin", "") or "").strip()
        bot_nick = ""
        bot = getattr(pf, "bot", None)
        api = getattr(bot, "api", bot) if bot is not None else None

        if api is not None and hasattr(api, "call_action"):
            with contextlib.suppress(Exception):
                login_info = await asyncio.wait_for(api.call_action("get_login_info"), timeout=2.5)
                if isinstance(login_info, dict):
                    uid = str(login_info.get("user_id") or "").strip()
                    if uid.isdigit() and uid != "0":
                        bot_uin = uid
                        with contextlib.suppress(Exception):
                            pf._manga_cached_bot_uin = uid
                    bot_nick = str(login_info.get("nickname") or "").strip()

            with contextlib.suppress(Exception):
                groups = await asyncio.wait_for(api.call_action("get_group_list"), timeout=3.5)
                if isinstance(groups, list):
                    for g in groups:
                        if not isinstance(g, dict):
                            continue
                        gid = str(g.get("group_id") or "").strip()
                        if not gid.isdigit():
                            continue
                        gname = str(g.get("group_name") or "").strip()
                        umo = f"{pf_id}:GroupMessage:{gid}"
                        label = f"群聊 · {gname} ({gid})" if gname else f"群聊 · {gid}"
                        targets_by_umo[umo] = {
                            "umo": umo,
                            "label": label,
                            "platform_id": pf_id,
                            "session_type": "group",
                            "target_id": gid,
                            "bot_uin": bot_uin,
                        }

        platforms_out.append(
            {
                "platform_id": pf_id,
                "bot_uin": bot_uin,
                "bot_nickname": bot_nick,
            }
        )

    if not platforms_out:
        platforms_out.append(
            {
                "platform_id": SUPPORTED_PLATFORM,
                "bot_uin": "",
                "bot_nickname": "默认 OneBot v11 适配器",
            }
        )

    for item in known_sessions or []:
        umo = str(item.get("umo") or "").strip()
        if not umo or umo in targets_by_umo:
            continue
        parts = umo.split(":")
        pf_id = parts[0] if len(parts) == 3 else SUPPORTED_PLATFORM
        mtype = parts[1] if len(parts) == 3 else "GroupMessage"
        tid = parts[2] if len(parts) == 3 else ""
        targets_by_umo[umo] = {
            "umo": umo,
            "label": str(item.get("label") or umo),
            "platform_id": pf_id,
            "session_type": "private" if mtype == "FriendMessage" else "group",
            "target_id": tid,
            "bot_uin": str(item.get("bot_uin") or ""),
        }

    sorted_targets = sorted(
        targets_by_umo.values(),
        key=lambda x: (0 if x["session_type"] == "group" else 1, x["label"]),
    )
    return {
        "platforms": platforms_out,
        "sessions": sorted_targets,
    }


async def send_expanded_search_forward(
    event: AstrMessageEvent,
    query: str,
    per_source_results: list[tuple[SourceId, list[MangaCandidate]]],
    *,
    is_subscription: bool,
    chapter_spec: str = "",
    timeout_sec: int = 60,
) -> list[MangaCandidate]:
    """将各站点最多 10 条的扩展搜索结果按站点分成独立 `Node` 消息（3 站点即 3 条消息）合并转发发送。

    返回展平后的连续编号候选列表 `1..M`，供用户直接回复全局序号选择。
    """
    bot_uin = resolve_bot_uin(event)
    flat_options: list[MangaCandidate] = []
    source_blocks: list[tuple[SourceId, list[str]]] = []

    for src_id, cands in per_source_results:
        if not cands:
            source_blocks.append(
                (src_id, [f"📌 【{src_id.display_name}】未检索到与「{query}」相关的条目。"])
            )
            continue

        lines = [f"📌 【{src_id.display_name}】搜索「{query}」结果（共 {len(cands)} 条）："]
        for cand in cands:
            flat_options.append(cand)
            idx = len(flat_options)
            author_str = f" — {' / '.join(cand.authors[:2])}" if cand.authors else ""
            lines.append(f"{idx}. 《{cand.title}》{author_str}")
        source_blocks.append((src_id, lines))

    total = len(flat_options)
    if total > 0 and source_blocks:
        last_lines = source_blocks[-1][1]
        last_lines.append("")
        if is_subscription:
            last_lines.append(
                f"💡 请在 {timeout_sec} 秒内直接回复对应序号（1-{total}）确认订阅具体条目，回复 0 或「取消」退出。"
            )
        elif chapter_spec:
            last_lines.append(
                f"💡 请在 {timeout_sec} 秒内直接回复对应序号（1-{total}）点播 {chapter_spec}（或回复「序号 话数」改选话数），回复 0 取消。"
            )
        else:
            last_lines.append(
                f"💡 请在 {timeout_sec} 秒内回复「序号 话数」（如：1 第1话 / 1 1-5话），或仅回复序号（1-{total}）获取最新话；回复 0 取消。"
            )

    nodes = [
        Comp.Node(
            uin=bot_uin,
            name=f"{src_id.display_name} · 搜索结果",
            content=[Comp.Plain("\n".join(lines))],
        )
        for src_id, lines in source_blocks
    ]
    if nodes:
        try:
            await event.send(MessageChain(chain=[Comp.Nodes(nodes)]))
        except Exception as exc:
            if _is_timeout_exception(exc):
                logger.warning(
                    f"扩展搜索结果合并转发等待协议端回包超时，协议端后台继续上传中：{exc}"
                )
            else:
                raise
    return flat_options
