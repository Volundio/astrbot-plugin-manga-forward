"""漫画订阅核心业务编排服务：新增/退订、多会话合并轮询、增量水位推进、主动合并转发推送与重试。"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from dataclasses import dataclass
from typing import Any

from astrbot.api import logger

from .chapter_matcher import (
    extract_chapter_watermark,
    find_new_chapters_since,
    parse_chapter_target,
    pick_latest_subscription_chapter,
    select_matching_chapter,
)
from .config import redact_secrets
from .image_downloader import TempDirManager
from .models import (
    ChapterInfo,
    ChapterKind,
    MangaCandidate,
    MangaForwardError,
    SourceId,
)
from .onebot_sender import (
    send_proactive_chapter_forward_batches,
    send_proactive_text,
)
from .orchestrator import MangaForwardOrchestrator
from .subscription_store import (
    MAX_SEEN_CHAPTER_IDS,
    PushHistoryRecord,
    SubscriptionEntry,
    SubscriptionStore,
)
from .text_utils import normalize_for_match, to_simplified


def _watermark_progress_key(
    part_number: int | None,
    chapter_number: float,
    sub_order: int,
) -> tuple[int, float, float]:
    """将章节水位映射为单调递增比较键（完整话 `sub_order=0` 视为涵盖同话全部拆分篇）。"""
    eff_part = part_number or 1
    eff_num = round(chapter_number, 4)
    eff_sub = float("inf") if sub_order == 0 else float(sub_order)
    return (eff_part, eff_num, eff_sub)


def _can_advance_numeric_watermark(
    cur_part: int | None,
    cur_num: float | None,
    cur_sub: int,
    new_part: int | None,
    new_num: float,
    new_sub: int,
) -> bool:
    """判断新推送章节是否不早于当前已记录的数字水位（防止旧章节或跨部回退倒挂）。"""
    if cur_num is None:
        return True
    if (cur_part or 1) == (new_part or 1) and math.isclose(cur_num, new_num, abs_tol=1e-4):
        if cur_sub == 0:
            return new_sub == 0
        return new_sub == 0 or new_sub >= cur_sub
    return _watermark_progress_key(new_part, new_num, new_sub) >= _watermark_progress_key(
        cur_part,
        cur_num,
        cur_sub,
    )


def _collect_recent_chapter_ids(
    chapters: list[ChapterInfo],
    latest_id: str = "",
) -> list[str]:
    """按阅读/更新时间升序提取最近章节 ID（兼容再漫画倒序目录，防止旧章节误判为新更）。"""
    ordered = sorted(
        chapters,
        key=lambda c: (
            1 if (c.kind == ChapterKind.CHAPTER and not c.is_trial) else 0,
            1 if c.number is not None else 0,
            c.part_number or 1,
            round(c.number, 4) if c.number is not None else -1.0,
            c.sub_order,
            c.updated_at if c.updated_at > 0 else 0,
            c.order_index,
        ),
    )
    seen_ids: list[str] = []
    for ch in ordered:
        cid = (ch.chapter_id or "").strip()
        if not cid:
            continue
        if cid in seen_ids:
            seen_ids.remove(cid)
        seen_ids.append(cid)
    clean_latest = (latest_id or "").strip()
    if clean_latest:
        if clean_latest in seen_ids:
            seen_ids.remove(clean_latest)
        seen_ids.append(clean_latest)
    return seen_ids[-MAX_SEEN_CHAPTER_IDS:]


@dataclass(slots=True)
class PollSummary:
    """单轮订阅巡检结果统计。"""

    checked_subscriptions: int = 0
    checked_mangas: int = 0
    updates_detected: int = 0
    pushed_success: int = 0
    pushed_failed: int = 0
    errors: list[str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked_subscriptions": self.checked_subscriptions,
            "checked_mangas": self.checked_mangas,
            "updates_detected": self.updates_detected,
            "pushed_success": self.pushed_success,
            "pushed_failed": self.pushed_failed,
            "errors": self.errors or [],
        }


class SubscriptionService:
    """漫画更新订阅调度与主动推送服务。"""

    def __init__(
        self,
        *,
        store: SubscriptionStore,
        orchestrator: MangaForwardOrchestrator,
        temp_mgr: TempDirManager,
        context: Any,
    ) -> None:
        self._store = store
        self._orchestrator = orchestrator
        self._temp_mgr = temp_mgr
        self._context = context
        self._poll_lock = asyncio.Lock()
        self._is_polling = False
        self._last_poll_at = 0

    @property
    def store(self) -> SubscriptionStore:
        return self._store

    @property
    def is_polling(self) -> bool:
        return self._is_polling

    @property
    def last_poll_at(self) -> int:
        return self._last_poll_at

    def _collect_secrets(self) -> list[str]:
        cfg = self._orchestrator.current_config()
        return [
            cfg.zaimanhua.password,
            cfg.zaimanhua.cookie,
            cfg.copymanga.token,
            cfg.komiic.password,
            cfg.komiic.cookie,
        ]

    @staticmethod
    def _candidate_from_entry(entry: SubscriptionEntry) -> MangaCandidate:
        return MangaCandidate(
            source=entry.source_id,
            manga_id=entry.manga_id,
            title=entry.manga_title or entry.manga_query,
            authors=list(entry.authors),
            cover_url=entry.cover_url,
            url=entry.manga_url,
        )

    async def add_subscription(
        self,
        *,
        umo: str,
        session_label: str,
        query: str,
        forced_source: SourceId | None = None,
        explicit_manga_id: str | None = None,
        preferred_candidate: MangaCandidate | None = None,
        pinned_source: bool | None = None,
        push_mode_override: str = "inherit",
        bot_self_id: str = "",
        created_by: str = "",
    ) -> tuple[SubscriptionEntry, bool, int]:
        """解析目标漫画并保存会话订阅，返回 `(订阅对象, 是否新建, 当前总章节数)`。"""
        src_id, cand, chapters, latest = await self._orchestrator.resolve_manga_for_subscription(
            query,
            forced_source=forced_source,
            explicit_manga_id=explicit_manga_id,
            preferred_candidate=preferred_candidate,
        )
        ch_id, ch_title, ch_num, ch_part, ch_sub = extract_chapter_watermark(latest)
        recent_ids = _collect_recent_chapter_ids(chapters, ch_id)

        now = int(time.time())
        is_pinned = pinned_source if pinned_source is not None else (forced_source is not None)
        entry = SubscriptionEntry(
            sub_id=0,
            umo=umo,
            session_label=session_label or umo,
            bot_self_id=bot_self_id,
            manga_query=query,
            manga_title=cand.title,
            source=src_id.value,
            pinned_source=is_pinned,
            manga_id=cand.manga_id,
            manga_url=cand.url,
            cover_url=cand.cover_url,
            authors=list(cand.authors),
            enabled=True,
            push_mode_override=(
                push_mode_override
                if push_mode_override in ("inherit", "full_chapter", "text_only")
                else "inherit"
            ),
            last_chapter_id=ch_id,
            last_chapter_title=ch_title,
            last_chapter_number=ch_num,
            last_part_number=ch_part,
            last_sub_order=ch_sub,
            seen_chapter_ids=recent_ids,
            created_at=now,
            created_by=created_by,
            last_checked_at=now,
        )
        saved, created = await self._store.upsert_subscription(entry)
        return saved, created, len(chapters)

    async def unsubscribe_by_query(
        self,
        raw_target: str,
        *,
        umo_scope: str,
    ) -> list[SubscriptionEntry]:
        """在指定会话内按 `all`、订阅 ID（支持逗号分隔）或漫画名取消订阅。"""
        clean = (raw_target or "").strip()
        if not clean:
            return []

        session_subs = await self._store.list_subscriptions(umo=umo_scope)
        if not session_subs:
            return []

        if clean.lower() in ("all", "全部", "所有", "*"):
            return await self._store.delete_subscriptions(
                [s.sub_id for s in session_subs],
                umo_scope=umo_scope,
            )

        # 支持单个或多个纯数字 ID（如 `1` 或 `1,2,3`）
        has_hash_prefix = clean.startswith("#")
        parts = [
            p.strip().lstrip("#")
            for p in clean.replace("，", ",").replace("、", ",").split(",")
            if p.strip()
        ]
        if parts and all(p.isdigit() for p in parts):
            ids = [int(p) for p in parts]
            removed_by_id = await self._store.delete_subscriptions(ids, umo_scope=umo_scope)
            if removed_by_id or has_hash_prefix or len(parts) > 1:
                return removed_by_id
            # 若单个无 # 前缀的纯数字未命中任何订阅编号，兼容《86》等纯数字漫画名精确退订
            num_norm = normalize_for_match(to_simplified(clean))
            exact_num_ids = [
                s.sub_id
                for s in session_subs
                if num_norm
                and (
                    num_norm == normalize_for_match(to_simplified(s.manga_title))
                    or num_norm == normalize_for_match(to_simplified(s.manga_query))
                )
            ]
            if not exact_num_ids:
                return []
            return await self._store.delete_subscriptions(exact_num_ids, umo_scope=umo_scope)

        # 按漫画标题或查询名匹配：优先精确匹配，无精确命中时再回退子串匹配（防止退订正篇误删同名续作/外传）
        target_norm = normalize_for_match(to_simplified(clean))
        if not target_norm:
            return []
        exact_ids: list[int] = []
        substring_ids: list[int] = []
        for s in session_subs:
            t_norm = normalize_for_match(to_simplified(s.manga_title))
            q_norm = normalize_for_match(to_simplified(s.manga_query))
            if target_norm == t_norm or target_norm == q_norm:
                exact_ids.append(s.sub_id)
            elif target_norm in t_norm:
                substring_ids.append(s.sub_id)
        matched_ids = exact_ids if exact_ids else substring_ids
        if not matched_ids:
            return []
        return await self._store.delete_subscriptions(matched_ids, umo_scope=umo_scope)

    async def set_subscription_enabled(
        self,
        sub_id: int,
        enabled: bool,
        *,
        umo_scope: str | None = None,
    ) -> SubscriptionEntry:
        existing = await self._store.get_subscription(sub_id)
        if existing is None or (umo_scope and existing.umo != umo_scope):
            raise MangaForwardError(f"未找到编号为 #{sub_id} 的漫画订阅")

        def _mut(s: SubscriptionEntry) -> None:
            s.enabled = enabled
            if enabled:
                s.last_error = ""
                s.consecutive_failures = 0

        updated = await self._store.mutate_subscription(sub_id, _mut)
        assert updated is not None
        return updated

    async def update_subscription(
        self,
        sub_id: int,
        *,
        enabled: bool | None = None,
        push_mode_override: str | None = None,
        session_label: str | None = None,
        reset_to_latest: bool = False,
    ) -> SubscriptionEntry:
        existing = await self._store.get_subscription(sub_id)
        if existing is None:
            raise MangaForwardError(f"未找到编号为 #{sub_id} 的漫画订阅")

        latest_watermark: tuple[str, str, float | None, int | None, int] | None = None
        reset_seen_ids: list[str] = []
        if reset_to_latest:
            cand = self._candidate_from_entry(existing)
            _, chapters = await self._orchestrator.fetch_subscription_chapters(
                existing.source_id,
                cand,
            )
            latest_chap = pick_latest_subscription_chapter(chapters)
            if latest_chap is not None:
                latest_watermark = extract_chapter_watermark(latest_chap)
                reset_seen_ids = _collect_recent_chapter_ids(chapters, latest_watermark[0])
            else:
                reset_seen_ids = _collect_recent_chapter_ids(chapters)

        def _mut(s: SubscriptionEntry) -> None:
            if enabled is not None:
                s.enabled = bool(enabled)
                if s.enabled:
                    s.last_error = ""
                    s.consecutive_failures = 0
            if push_mode_override in ("inherit", "full_chapter", "text_only"):
                s.push_mode_override = push_mode_override
            if session_label is not None and session_label.strip():
                s.session_label = session_label.strip()
            if reset_to_latest:
                for scid in reset_seen_ids:
                    s.record_seen_chapter(scid)
                if latest_watermark is not None:
                    cid, ctitle, cnum, cpart, csub = latest_watermark
                    s.last_chapter_id = cid
                    s.last_chapter_title = ctitle
                    s.last_chapter_number = cnum
                    s.last_part_number = cpart
                    s.last_sub_order = csub
                    s.record_seen_chapter(cid)
                s.last_checked_at = int(time.time())
                s.last_error = ""
                s.consecutive_failures = 0

        updated = await self._store.mutate_subscription(sub_id, _mut)
        assert updated is not None
        return updated

    async def _deliver_chapter_to_entry(
        self,
        *,
        entry: SubscriptionEntry,
        source_id: SourceId,
        manga: MangaCandidate,
        chapter: ChapterInfo,
        push_mode: str,
        trigger: str,
        pre_downloaded_bundle: Any = None,
        unlink_after_send: bool = True,
    ) -> PushHistoryRecord:
        """向单个订阅会话执行实际推送（文字提醒或整话合并转发），并写入推送历史。"""
        cfg = self._orchestrator.current_config()
        secrets = self._collect_secrets()
        now = int(time.time())
        src_name = source_id.display_name

        try:
            if push_mode == "text_only":
                lines = [
                    f"🔔 漫画订阅更新：《{manga.title}》 {chapter.title}",
                    f"来源：{src_name}",
                ]
                if chapter.url or manga.url:
                    lines.append(f"🔗 {chapter.url or manga.url}")
                lines.append(f"💡 发送 manga {manga.title} {chapter.title} 即可获取整话")
                await send_proactive_text(self._context, entry.umo, "\n".join(lines))
            else:
                if cfg.subscription.send_update_notice and trigger == "auto":
                    notice = (
                        f"🔔 订阅更新：《{manga.title}》更新了 {chapter.title}"
                        f"（来源：{src_name}），正在为您推送整话…"
                    )
                    with contextlib.suppress(Exception):
                        await send_proactive_text(self._context, entry.umo, notice)

                badge = "〔订阅更新〕" if trigger == "auto" else "〔订阅测试〕"
                if pre_downloaded_bundle is not None:
                    await send_proactive_chapter_forward_batches(
                        self._context,
                        entry.umo,
                        pre_downloaded_bundle,
                        cfg.delivery,
                        bot_uin=entry.bot_self_id,
                        unlink_after_send=unlink_after_send,
                        header_badge_override=badge,
                    )
                else:
                    temp_scope = self._temp_mgr.create_scope()
                    try:
                        bundle = await self._orchestrator.download_chapter_for_push(
                            source_id=source_id,
                            manga=manga,
                            chapter=chapter,
                            temp_scope=temp_scope,
                            subdir_tag=f"sub_{entry.sub_id}",
                            umo=entry.umo,
                            allow_cross_source_fallback=not entry.pinned_source,
                        )
                        await send_proactive_chapter_forward_batches(
                            self._context,
                            entry.umo,
                            bundle,
                            cfg.delivery,
                            bot_uin=entry.bot_self_id,
                            unlink_after_send=True,
                            header_badge_override=badge,
                        )
                    finally:
                        await temp_scope.cleanup()

            return await self._store.add_history(
                PushHistoryRecord(
                    history_id=0,
                    sub_id=entry.sub_id,
                    umo=entry.umo,
                    session_label=entry.session_label,
                    bot_self_id=entry.bot_self_id,
                    manga_title=manga.title,
                    source=source_id.value,
                    manga_id=manga.manga_id,
                    chapter_id=chapter.chapter_id,
                    chapter_title=chapter.title,
                    chapter_url=chapter.url,
                    push_mode=push_mode,
                    trigger=trigger,
                    status="success",
                    timestamp=now,
                )
            )
        except Exception as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            logger.warning(
                f"订阅 #{entry.sub_id} 推送《{manga.title}》({chapter.title}) 至 {entry.umo} 失败：{safe_err}"
            )
            return await self._store.add_history(
                PushHistoryRecord(
                    history_id=0,
                    sub_id=entry.sub_id,
                    umo=entry.umo,
                    session_label=entry.session_label,
                    bot_self_id=entry.bot_self_id,
                    manga_title=manga.title,
                    source=source_id.value,
                    manga_id=manga.manga_id,
                    chapter_id=chapter.chapter_id,
                    chapter_title=chapter.title,
                    chapter_url=chapter.url,
                    push_mode=push_mode,
                    trigger=trigger,
                    status="failed",
                    error=safe_err,
                    timestamp=now,
                )
            )

    async def test_push_subscription(
        self,
        sub_id: int,
        *,
        umo_scope: str | None = None,
    ) -> PushHistoryRecord:
        """立即测试推送某条订阅的当前最新一话（验证解析、下载、合并转发及章末吐槽全链路）。"""
        entry = await self._store.get_subscription(sub_id)
        if entry is None or (umo_scope and entry.umo != umo_scope):
            raise MangaForwardError(f"未找到编号为 #{sub_id} 的漫画订阅")

        cfg = self._orchestrator.current_config()
        cand = self._candidate_from_entry(entry)
        try:
            refreshed_cand, chapters = await self._orchestrator.fetch_subscription_chapters(
                entry.source_id,
                cand,
            )
            eff_source = entry.source_id
        except Exception:
            if entry.pinned_source:
                raise
            (
                eff_source,
                refreshed_cand,
                chapters,
                _,
            ) = await self._orchestrator.resolve_manga_for_subscription(entry.manga_title)

        target_chap = pick_latest_subscription_chapter(chapters)
        if target_chap is None:
            raise MangaForwardError(f"《{entry.manga_title}》当前暂无可推送的正篇章节")

        push_mode = entry.effective_push_mode(cfg.subscription.push_mode)
        rec = await self._deliver_chapter_to_entry(
            entry=entry,
            source_id=eff_source,
            manga=refreshed_cand,
            chapter=target_chap,
            push_mode=push_mode,
            trigger="test",
        )
        if rec.status == "failed":
            raise MangaForwardError(f"测试推送失败：{rec.error}")

        now = int(time.time())
        cid, ctitle, cnum, cpart, csub = extract_chapter_watermark(target_chap)
        same_src = eff_source == entry.source_id

        def _mut(s: SubscriptionEntry) -> None:
            s.last_checked_at = now
            s.last_pushed_at = now
            s.last_error = ""
            s.consecutive_failures = 0
            if not s.last_chapter_id and s.last_chapter_number is None:
                s.last_chapter_title = ctitle
                s.last_chapter_number = cnum
                s.last_part_number = cpart
                s.last_sub_order = csub
            if same_src and cid and not s.last_chapter_id:
                s.last_chapter_id = cid
                s.record_seen_chapter(cid)

        await self._store.mutate_subscription(entry.sub_id, _mut)
        return rec

    async def retry_history_record(self, history_id: int) -> PushHistoryRecord:
        """在 WebUI 中对某条历史推送记录执行手动重放重试，并原地更新该历史记录状态。"""
        rec = await self._store.get_history(history_id)
        if rec is None:
            raise MangaForwardError(f"未找到历史推送记录 #{history_id}")

        sub = await self._store.get_subscription(rec.sub_id)
        temp_entry = sub or SubscriptionEntry(
            sub_id=rec.sub_id,
            umo=rec.umo,
            session_label=rec.session_label,
            bot_self_id=rec.bot_self_id,
            manga_query=rec.manga_title,
            manga_title=rec.manga_title,
            source=rec.source,
            manga_id=rec.manga_id,
        )

        src_id = SourceId.from_alias(rec.source) or SourceId.ZAIMANHUA
        cand = MangaCandidate(
            source=src_id,
            manga_id=rec.manga_id,
            title=rec.manga_title,
        )
        refreshed_cand, chapters = await self._orchestrator.fetch_subscription_chapters(
            src_id,
            cand,
        )
        matched_chap: ChapterInfo | None = None
        for ch in chapters:
            if ch.chapter_id == rec.chapter_id:
                matched_chap = ch
                break
        if matched_chap is None and rec.chapter_title:
            matched_chap = select_matching_chapter(
                chapters,
                parse_chapter_target(rec.chapter_title),
                manga_title=rec.manga_title,
            )
        if matched_chap is None:
            raise MangaForwardError(f"源站未找到章节「{rec.chapter_title}」")

        cfg = self._orchestrator.current_config()
        secrets = self._collect_secrets()
        now = int(time.time())

        try:
            if rec.push_mode == "text_only":
                lines = [
                    f"🔔 漫画订阅更新：《{refreshed_cand.title}》 {matched_chap.title}",
                    f"来源：{src_id.display_name}",
                ]
                if matched_chap.url or refreshed_cand.url:
                    lines.append(f"🔗 {matched_chap.url or refreshed_cand.url}")
                await send_proactive_text(self._context, temp_entry.umo, "\n".join(lines))
            else:
                temp_scope = self._temp_mgr.create_scope()
                try:
                    bundle = await self._orchestrator.download_chapter_for_push(
                        source_id=src_id,
                        manga=refreshed_cand,
                        chapter=matched_chap,
                        temp_scope=temp_scope,
                        subdir_tag=f"retry_{history_id}",
                        umo=temp_entry.umo,
                        allow_cross_source_fallback=True,
                    )
                    await send_proactive_chapter_forward_batches(
                        self._context,
                        temp_entry.umo,
                        bundle,
                        cfg.delivery,
                        bot_uin=temp_entry.bot_self_id,
                        unlink_after_send=True,
                        header_badge_override="〔重试推送〕",
                    )
                finally:
                    await temp_scope.cleanup()

            updated_rec = await self._store.update_history(
                history_id,
                status="success",
                error="",
                timestamp=now,
            )
            if sub is not None:
                cid, ctitle, cnum, cpart, csub = extract_chapter_watermark(matched_chap)
                same_src = src_id == sub.source_id

                def _clear_err(s: SubscriptionEntry) -> None:
                    s.last_error = ""
                    s.consecutive_failures = 0
                    s.last_pushed_at = now
                    if cnum is not None and _can_advance_numeric_watermark(
                        s.last_part_number,
                        s.last_chapter_number,
                        s.last_sub_order,
                        cpart,
                        cnum,
                        csub,
                    ):
                        s.last_chapter_title = ctitle
                        s.last_chapter_number = cnum
                        s.last_part_number = cpart
                        s.last_sub_order = csub
                        if same_src and cid:
                            s.last_chapter_id = cid
                    if same_src and cid:
                        s.record_seen_chapter(cid)

                await self._store.mutate_subscription(sub.sub_id, _clear_err)
            assert updated_rec is not None
            return updated_rec
        except Exception as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            await self._store.update_history(
                history_id,
                status="failed",
                error=safe_err,
                timestamp=now,
            )
            raise MangaForwardError(f"重试推送失败：{safe_err}") from exc

    async def poll_once(
        self,
        *,
        sub_id: int | None = None,
        umo_scope: str | None = None,
        trigger: str = "auto",
    ) -> PollSummary:
        """执行一轮订阅更新检查（多会话共享同源同漫画检查，串行加锁防并发撞车）。"""
        async with self._poll_lock:
            self._is_polling = True
            summary = PollSummary(errors=[])
            try:
                cfg = self._orchestrator.current_config()
                secrets = self._collect_secrets()
                if sub_id is not None:
                    single = await self._store.get_subscription(sub_id)
                    targets = [single] if single is not None else []
                    if umo_scope:
                        targets = [t for t in targets if t.umo == umo_scope]
                else:
                    targets = await self._store.list_subscriptions(
                        umo=umo_scope,
                        enabled_only=True,
                    )

                if not targets:
                    self._last_poll_at = int(time.time())
                    return summary

                summary.checked_subscriptions = len(targets)

                # 按 (source, manga_id) 聚合，避免多个群订阅同一部漫画时重复请求源站目录接口
                grouped: dict[tuple[str, str], list[SubscriptionEntry]] = {}
                for item in targets:
                    grouped.setdefault((item.source, item.manga_id), []).append(item)

                summary.checked_mangas = len(grouped)
                max_catchup = max(0, cfg.subscription.max_catchup_chapters)

                for g_idx, ((src_str, _manga_id), group_entries) in enumerate(grouped.items()):
                    if g_idx > 0 and trigger == "auto":
                        await asyncio.sleep(0.8)

                    primary_sid = SourceId.from_alias(src_str) or SourceId.ZAIMANHUA
                    rep = group_entries[0]
                    cand = self._candidate_from_entry(rep)
                    eff_sid = primary_sid
                    chapters: list[ChapterInfo] = []
                    safe_fetch_err = ""

                    try:
                        cand, chapters = await self._orchestrator.fetch_subscription_chapters(
                            primary_sid,
                            cand,
                        )
                    except Exception as fetch_exc:
                        safe_fetch_err = redact_secrets(
                            f"{type(fetch_exc).__name__}: {fetch_exc}",
                            secrets,
                        )
                        # 若主源临时故障且订阅未锁死源，且已有话数水位，允许跨源查询章节号比对兜底
                        can_fallback = any(
                            (not e.pinned_source and e.last_chapter_number is not None)
                            for e in group_entries
                        )
                        if can_fallback:
                            try:
                                (
                                    fb_sid,
                                    fb_cand,
                                    fb_chaps,
                                    _,
                                ) = await self._orchestrator.resolve_manga_for_subscription(
                                    rep.manga_title
                                )
                                eff_sid = fb_sid
                                cand = fb_cand
                                chapters = fb_chaps
                            except Exception:
                                chapters = []
                        if not chapters:
                            logger.warning(
                                f"[{primary_sid.display_name}] 订阅轮检《{rep.manga_title}》拉取目录失败：{safe_fetch_err}"
                            )
                            assert summary.errors is not None
                            summary.errors.append(f"《{rep.manga_title}》：{safe_fetch_err}")
                            now_err = int(time.time())
                            for entry in group_entries:

                                def _mark_fetch_err(
                                    s: SubscriptionEntry,
                                    _e: str = safe_fetch_err,
                                    _t: int = now_err,
                                ) -> None:
                                    s.last_checked_at = _t
                                    s.last_error = _e
                                    s.consecutive_failures += 1

                                await self._store.mutate_subscription(
                                    entry.sub_id,
                                    _mark_fetch_err,
                                )
                            continue

                    now_check = int(time.time())
                    # 计算每个订阅各自待推送的新增章节列表（严格按阅读升序）
                    pending_by_sub: dict[int, list[ChapterInfo]] = {}
                    pending_keys_by_sub: dict[int, set[str]] = {}
                    distinct_pending: dict[str, tuple[int, ChapterInfo]] = {}

                    def _chap_key(ch: ChapterInfo) -> str:
                        return ch.chapter_id or f"title:{ch.title}:{ch.order_index}"

                    for entry in group_entries:
                        # 若回退到了异源，仅对有明确数字水位且未锁死源的订阅执行正篇号增量判定；
                        # 对锁死源的订阅记录主源异常状态，避免静默掩盖主源故障
                        if eff_sid != primary_sid and (
                            entry.pinned_source or entry.last_chapter_number is None
                        ):
                            if safe_fetch_err:

                                def _mark_skipped_fetch_err(
                                    s: SubscriptionEntry,
                                    _e: str = safe_fetch_err,
                                    _t: int = now_check,
                                ) -> None:
                                    s.last_checked_at = _t
                                    s.last_error = _e
                                    s.consecutive_failures += 1

                                await self._store.mutate_subscription(
                                    entry.sub_id,
                                    _mark_skipped_fetch_err,
                                )
                            continue

                        new_chaps = find_new_chapters_since(
                            chapters,
                            last_chapter_id=(
                                entry.last_chapter_id if eff_sid == primary_sid else ""
                            ),
                            last_chapter_number=entry.last_chapter_number,
                            last_part_number=entry.last_part_number,
                            last_sub_order=entry.last_sub_order,
                            seen_chapter_ids=(
                                entry.seen_chapter_ids if eff_sid == primary_sid else ()
                            ),
                            max_catchup=max_catchup,
                        )
                        if not new_chaps:

                            def _mark_ok(
                                s: SubscriptionEntry,
                                _t: int = now_check,
                                _cand: MangaCandidate = cand,
                                _same_src: bool = (eff_sid == primary_sid),
                            ) -> None:
                                s.last_checked_at = _t
                                s.last_error = ""
                                s.consecutive_failures = 0
                                if _same_src and _cand.cover_url and not s.cover_url:
                                    s.cover_url = _cand.cover_url

                            await self._store.mutate_subscription(entry.sub_id, _mark_ok)
                            continue

                        pending_by_sub[entry.sub_id] = new_chaps
                        key_set: set[str] = set()
                        for ch in new_chaps:
                            ck = _chap_key(ch)
                            key_set.add(ck)
                            if ck not in distinct_pending:
                                distinct_pending[ck] = (len(distinct_pending), ch)
                        pending_keys_by_sub[entry.sub_id] = key_set
                        summary.updates_detected += len(new_chaps)

                    if not pending_by_sub:
                        continue

                    # 严格按全局阅读升序逐话处理：
                    # 1. 多会话需要同一话 full_chapter 时仅下载/渲染 1 次并共享分发；
                    # 2. 不同水位的群（如群A待补 85,86 话、群B待推 86 话）先推 85 话再共享推 86 话，绝不乱序；
                    # 3. 某会话若较早一话推送失败，立即停止推进该会话本轮后续话数，杜绝跳过中间漏话。
                    ordered_pending_chapters = [
                        item[1]
                        for item in sorted(
                            distinct_pending.values(),
                            key=lambda pair: (
                                0 if pair[1].number is not None else 1,
                                pair[1].part_number or 1,
                                round(pair[1].number, 4) if pair[1].number is not None else 0.0,
                                pair[1].sub_order,
                                pair[1].updated_at if pair[1].updated_at > 0 else 0,
                                pair[1].order_index,
                                pair[0],
                            ),
                        )
                    ]

                    failed_subs: set[int] = set()
                    pushed_count_by_sub: dict[int, int] = {}

                    for chap_obj in ordered_pending_chapters:
                        ck = _chap_key(chap_obj)
                        eligible_entries = [
                            e
                            for e in group_entries
                            if ck in pending_keys_by_sub.get(e.sub_id, ())
                            and e.sub_id not in failed_subs
                        ]
                        if not eligible_entries:
                            continue

                        if any(pushed_count_by_sub.get(e.sub_id, 0) > 0 for e in eligible_entries):
                            await asyncio.sleep(1.0)

                        full_entries = [
                            e
                            for e in eligible_entries
                            if e.effective_push_mode(cfg.subscription.push_mode) == "full_chapter"
                        ]
                        text_entries = [
                            e
                            for e in eligible_entries
                            if e.effective_push_mode(cfg.subscription.push_mode) != "full_chapter"
                        ]

                        if full_entries:
                            allow_cross_fb = any(not e.pinned_source for e in full_entries)
                            chap_scope = self._temp_mgr.create_scope()
                            try:
                                shared_bundle = await self._orchestrator.download_chapter_for_push(
                                    source_id=eff_sid,
                                    manga=cand,
                                    chapter=chap_obj,
                                    temp_scope=chap_scope,
                                    subdir_tag=f"push_{chap_obj.chapter_id or 'chap'}",
                                    umo=full_entries[0].umo,
                                    allow_cross_source_fallback=allow_cross_fb,
                                )
                                deliverable_full: list[SubscriptionEntry] = []
                                for target_entry in full_entries:
                                    if (
                                        shared_bundle.source != eff_sid
                                        and target_entry.pinned_source
                                    ):
                                        pin_err = (
                                            f"[{eff_sid.display_name}] 锁定源下载《{cand.title}》"
                                            f"({chap_obj.title})失败"
                                        )
                                        summary.pushed_failed += 1
                                        failed_subs.add(target_entry.sub_id)
                                        await self._store.add_history(
                                            PushHistoryRecord(
                                                history_id=0,
                                                sub_id=target_entry.sub_id,
                                                umo=target_entry.umo,
                                                session_label=target_entry.session_label,
                                                bot_self_id=target_entry.bot_self_id,
                                                manga_title=cand.title,
                                                source=eff_sid.value,
                                                manga_id=cand.manga_id,
                                                chapter_id=chap_obj.chapter_id,
                                                chapter_title=chap_obj.title,
                                                chapter_url=chap_obj.url,
                                                push_mode="full_chapter",
                                                trigger=trigger,
                                                status="failed",
                                                error=pin_err,
                                                timestamp=int(time.time()),
                                            )
                                        )
                                        await self._record_entry_push_error(
                                            target_entry.sub_id,
                                            pin_err,
                                        )
                                    else:
                                        deliverable_full.append(target_entry)

                                for idx_e, target_entry in enumerate(deliverable_full):
                                    is_last_target = idx_e == len(deliverable_full) - 1
                                    rec = await self._deliver_chapter_to_entry(
                                        entry=target_entry,
                                        source_id=shared_bundle.source,
                                        manga=shared_bundle.manga,
                                        chapter=chap_obj,
                                        push_mode="full_chapter",
                                        trigger=trigger,
                                        pre_downloaded_bundle=shared_bundle,
                                        unlink_after_send=is_last_target,
                                    )
                                    if rec.status == "success":
                                        summary.pushed_success += 1
                                        pushed_count_by_sub[target_entry.sub_id] = (
                                            pushed_count_by_sub.get(target_entry.sub_id, 0) + 1
                                        )
                                        await self._advance_entry_watermark(
                                            target_entry.sub_id,
                                            chap_obj,
                                            same_source=(
                                                eff_sid == primary_sid
                                                and shared_bundle.source == primary_sid
                                            ),
                                        )
                                    else:
                                        summary.pushed_failed += 1
                                        failed_subs.add(target_entry.sub_id)
                                        await self._record_entry_push_error(
                                            target_entry.sub_id,
                                            rec.error,
                                        )
                            except Exception as dl_exc:
                                safe_dl_err = redact_secrets(
                                    f"{type(dl_exc).__name__}: {dl_exc}",
                                    secrets,
                                )
                                now_dl_err = int(time.time())
                                for target_entry in full_entries:
                                    summary.pushed_failed += 1
                                    failed_subs.add(target_entry.sub_id)
                                    await self._store.add_history(
                                        PushHistoryRecord(
                                            history_id=0,
                                            sub_id=target_entry.sub_id,
                                            umo=target_entry.umo,
                                            session_label=target_entry.session_label,
                                            bot_self_id=target_entry.bot_self_id,
                                            manga_title=cand.title,
                                            source=eff_sid.value,
                                            manga_id=cand.manga_id,
                                            chapter_id=chap_obj.chapter_id,
                                            chapter_title=chap_obj.title,
                                            chapter_url=chap_obj.url,
                                            push_mode="full_chapter",
                                            trigger=trigger,
                                            status="failed",
                                            error=safe_dl_err,
                                            timestamp=now_dl_err,
                                        )
                                    )
                                    await self._record_entry_push_error(
                                        target_entry.sub_id,
                                        safe_dl_err,
                                    )
                            finally:
                                await chap_scope.cleanup()

                        for target_entry in text_entries:
                            rec = await self._deliver_chapter_to_entry(
                                entry=target_entry,
                                source_id=eff_sid,
                                manga=cand,
                                chapter=chap_obj,
                                push_mode="text_only",
                                trigger=trigger,
                            )
                            if rec.status == "success":
                                summary.pushed_success += 1
                                pushed_count_by_sub[target_entry.sub_id] = (
                                    pushed_count_by_sub.get(target_entry.sub_id, 0) + 1
                                )
                                await self._advance_entry_watermark(
                                    target_entry.sub_id,
                                    chap_obj,
                                    same_source=(eff_sid == primary_sid),
                                )
                            else:
                                summary.pushed_failed += 1
                                failed_subs.add(target_entry.sub_id)
                                await self._record_entry_push_error(
                                    target_entry.sub_id,
                                    rec.error,
                                )

                self._last_poll_at = int(time.time())
                return summary
            finally:
                self._is_polling = False

    async def _advance_entry_watermark(
        self,
        sub_id: int,
        chapter: ChapterInfo,
        *,
        same_source: bool = True,
    ) -> None:
        now = int(time.time())
        cid, ctitle, cnum, cpart, csub = extract_chapter_watermark(chapter)

        def _mut(s: SubscriptionEntry) -> None:
            s.last_checked_at = now
            s.last_pushed_at = now
            s.last_error = ""
            s.consecutive_failures = 0
            if cnum is not None:
                if _can_advance_numeric_watermark(
                    s.last_part_number,
                    s.last_chapter_number,
                    s.last_sub_order,
                    cpart,
                    cnum,
                    csub,
                ):
                    s.last_chapter_title = ctitle
                    s.last_chapter_number = cnum
                    s.last_part_number = cpart
                    s.last_sub_order = csub
                    if same_source and cid:
                        s.last_chapter_id = cid
            else:
                s.last_chapter_title = ctitle
                if same_source and cid:
                    s.last_chapter_id = cid
            if same_source and cid:
                s.record_seen_chapter(cid)

        await self._store.mutate_subscription(sub_id, _mut)

    async def _record_entry_push_error(self, sub_id: int, error: str) -> None:
        now = int(time.time())

        def _mut(s: SubscriptionEntry) -> None:
            s.last_checked_at = now
            s.last_error = error
            s.consecutive_failures += 1

        await self._store.mutate_subscription(sub_id, _mut)
