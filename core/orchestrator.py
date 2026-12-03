"""多漫画源优先级调度、自动降级回退与结果汇总编排器。"""

from __future__ import annotations

import asyncio
import inspect
import stat
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .auth_manager import AuthManager
from .chapter_matcher import (
    parse_chapter_target,
    pick_latest_subscription_chapter,
    select_matching_chapter,
    select_matching_chapters_batch,
)
from .comment_renderer import CommentCardRenderer
from .config import PluginConfig, redact_secrets
from .http_client import AsyncHttpClient
from .image_downloader import ChapterImageDownloader, TempScope
from .models import (
    AllSourcesFailedError,
    ChapterComment,
    ChapterInfo,
    ChapterKind,
    ChapterNotFoundError,
    CommandUsageError,
    MangaCandidate,
    MangaForwardError,
    MangaNotFoundError,
    ParsedMangaCommand,
    ResolvedChapterBundle,
    SourceId,
)
from .sources import BaseMangaSource, CopymangaSource, KomiicSource, ZaimanhuaSource
from .sources.zmh_shadow_index import ZmhShadowSearchClient
from .text_utils import format_chapter_num, normalize_for_match, to_simplified

MIN_ACCEPT_MATCH_SCORE = 0.52


def _is_root_temp_artifact(name: str) -> bool:
    return name.endswith((".tmp", ".part")) or ".tmp." in name


def _build_cross_source_chapter_spec(chap: ChapterInfo) -> str:
    """构造跨源补偿回退的章节定位表达式，严格隔离正篇话、单行本卷与番外杂项。"""
    if chap.number is not None and chap.sub_order == 0:
        num_str = format_chapter_num(chap.number)
        if chap.kind == ChapterKind.CHAPTER:
            return f"第{chap.part_number}部 第{num_str}话" if chap.part_number else f"第{num_str}话"
        if chap.kind == ChapterKind.VOLUME:
            return f"第{num_str}卷"
    return chap.title


class BoundedTaskLimiter:
    """有界并发与等待队列背压控制器，防止极端刷屏请求无限堆积导致内存暴涨。"""

    def __init__(self, max_concurrent: int, max_waiting: int) -> None:
        self._max_concurrent = max(1, max_concurrent)
        self._max_waiting = max(1, max_waiting)
        self._active = 0
        self._waiting = 0
        self._cond = asyncio.Condition()

    def update_limits(self, max_concurrent: int, max_waiting: int) -> None:
        self._max_concurrent = max(1, max_concurrent)
        self._max_waiting = max(1, max_waiting)

    async def __aenter__(self) -> BoundedTaskLimiter:
        async with self._cond:
            if self._active >= self._max_concurrent:
                if self._waiting >= self._max_waiting:
                    raise MangaForwardError(
                        f"当前漫画解析队列繁忙（执行中 {self._active}，排队 {self._waiting}），请稍后再试"
                    )
                self._waiting += 1
                try:
                    while self._active >= self._max_concurrent:
                        await self._cond.wait()
                finally:
                    self._waiting -= 1
            self._active += 1
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        async with self._cond:
            self._active = max(0, self._active - 1)
            self._cond.notify(max(1, self._max_concurrent - self._active))


class MangaForwardOrchestrator:
    """核心业务编排器：按自定义源优先级检索、匹配章节、保序下载图片并渲染章末吐槽卡片。"""

    def __init__(
        self,
        data_dir: Path,
        raw_config_getter: Any,
        *,
        context: Any = None,
    ) -> None:
        self._data_dir = data_dir
        self._get_raw_cfg = raw_config_getter
        self._context = context

        cfg = self.current_config()
        self._http = AsyncHttpClient(
            timeout_sec=cfg.network.request_timeout_sec,
            proxy=cfg.network.proxy,
        )
        self._auth = AuthManager(data_dir / "auth_state.json", self._http)
        self._zmh_shadow = ZmhShadowSearchClient(data_dir / "zmh_index_cache", self._http)
        self._downloader = ChapterImageDownloader(self._http)
        self._comment_renderer = CommentCardRenderer(context=context, http=self._http)

        self._sources: dict[SourceId, BaseMangaSource] = {
            SourceId.ZAIMANHUA: ZaimanhuaSource(
                lambda: self.current_config().zaimanhua,
                self._http,
                self._auth,
                self._zmh_shadow,
            ),
            SourceId.COPYMANGA: CopymangaSource(
                lambda: self.current_config().copymanga,
                self._http,
            ),
            SourceId.KOMIIC: KomiicSource(
                lambda: self.current_config().komiic,
                self._http,
                self._auth,
            ),
        }

        self._task_limiter = BoundedTaskLimiter(
            cfg.network.max_concurrent_tasks,
            cfg.network.max_waiting_tasks,
        )

    def current_config(self) -> PluginConfig:
        raw = self._get_raw_cfg()
        return PluginConfig.from_mapping(raw if isinstance(raw, dict) else None)

    def _collect_secrets(self, cfg: PluginConfig) -> list[str]:
        return [
            cfg.zaimanhua.password,
            cfg.zaimanhua.cookie,
            cfg.copymanga.token,
            cfg.komiic.password,
            cfg.komiic.cookie,
        ]

    def _sync_runtime_limits(self, cfg: PluginConfig) -> None:
        self._http.update_settings(
            timeout_sec=cfg.network.request_timeout_sec,
            proxy=cfg.network.proxy,
        )
        self._task_limiter.update_limits(
            cfg.network.max_concurrent_tasks,
            cfg.network.max_waiting_tasks,
        )

    def _clean_root_tmp_files_sync(self, min_tmp_age_sec: float = 60.0) -> int:
        if not self._data_dir.exists():
            return 0
        now = time.time()
        removed = 0
        for entry in list(self._data_dir.iterdir()):
            if not _is_root_temp_artifact(entry.name):
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if min_tmp_age_sec > 0 and (now - st.st_mtime) < min_tmp_age_sec:
                continue
            try:
                entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        return removed

    async def run_maintenance(self, *, min_tmp_age_sec: float = 60.0) -> tuple[bool, int]:
        """后台周期巡检：释放长时间闲置的内存索引，清理过期索引分片与 `.tmp`/`.part` 垃圾文件。"""
        cfg = self.current_config()
        root_removed = await asyncio.to_thread(
            self._clean_root_tmp_files_sync,
            min_tmp_age_sec,
        )
        evicted_ram, cache_removed = await self._zmh_shadow.run_maintenance(
            idle_unload_sec=cfg.network.index_idle_unload_min * 60.0,
            disk_max_age_sec=cfg.network.cache_max_age_hours * 3600.0,
            source_enabled=cfg.zaimanhua.enabled,
        )
        return evicted_ram, root_removed + cache_removed

    async def close(self) -> None:
        cfg = self.current_config()
        try:
            await self._zmh_shadow.run_maintenance(
                idle_unload_sec=0.0,
                disk_max_age_sec=cfg.network.cache_max_age_hours * 3600.0,
                source_enabled=cfg.zaimanhua.enabled,
            )
        except Exception:
            pass
        await self._http.close()

    async def resolve_and_download(
        self,
        cmd: ParsedMangaCommand,
        temp_scope: TempScope,
        *,
        umo: str | None = None,
    ) -> ResolvedChapterBundle:
        """在全局并发保护下按源优先级依次尝试解析、下载整话图片并渲染章末吐槽图片。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        secrets = self._collect_secrets(cfg)
        target = parse_chapter_target(cmd.chapter_spec)
        sources_order = cfg.enabled_sources_in_order(cmd.forced_source)

        if not sources_order:
            raise AllSourcesFailedError([])

        async with self._task_limiter:
            attempts: list[tuple[SourceId, str]] = []
            for src_id in sources_order:
                source = self._sources[src_id]
                try:
                    bundle = await self._try_single_source(
                        source=source,
                        cmd=cmd,
                        target=target,
                        cfg=cfg,
                        temp_scope=temp_scope,
                        umo=umo,
                    )
                    return bundle
                except MangaForwardError as exc:
                    safe_reason = redact_secrets(str(exc), secrets)
                    logger.warning(
                        f"[{src_id.display_name}] 未能完成《{cmd.manga_query}》"
                        f"({cmd.chapter_spec})，准备尝试下一优先级源：{safe_reason}"
                    )
                    attempts.append((src_id, safe_reason))
                    await temp_scope.clear_subdir(src_id.value)
                    await temp_scope.clear_subdir(f"{src_id.value}_comments")
                except Exception as exc:
                    safe_reason = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
                    logger.warning(
                        f"[{src_id.display_name}] 解析异常，回退下一优先级源：{safe_reason}"
                    )
                    attempts.append((src_id, safe_reason))
                    await temp_scope.clear_subdir(src_id.value)
                    await temp_scope.clear_subdir(f"{src_id.value}_comments")

            raise AllSourcesFailedError(attempts)

    async def _download_and_render_chapter(
        self,
        *,
        source: BaseMangaSource,
        cand: MangaCandidate,
        matched_chapter: ChapterInfo,
        cfg: PluginConfig,
        temp_scope: TempScope,
        subdir_tag: str,
        umo: str | None = None,
    ) -> ResolvedChapterBundle:
        """下载单话全部图片并按需渲染章末吐槽卡片图片。"""
        page_specs = await source.fetch_chapter_pages(cand, matched_chapter)
        dest_dir = temp_scope.subdir(subdir_tag)
        want_comments = cfg.comments.enable_comments and source.source_id.supports_comments
        secrets = self._collect_secrets(cfg)

        async def _safe_fetch_comments(
            _want: bool = want_comments,
            _cand: MangaCandidate = cand,
            _chap: ChapterInfo = matched_chapter,
        ) -> list[ChapterComment]:
            if not _want:
                return []
            try:
                return await source.fetch_chapter_comments(
                    _cand,
                    _chap,
                    max_count=cfg.comments.max_comments,
                )
            except Exception as c_exc:
                safe_c = redact_secrets(str(c_exc), secrets)
                logger.warning(
                    f"[{source.source_id.display_name}] 拉取章末吐槽失败，已忽略 "
                    f"({_cand.title} {_chap.title}): {safe_c}"
                )
                return []

        max_single_img_bytes = cfg.network.max_single_image_mb * 1024 * 1024
        downloaded_pages, comments = await asyncio.gather(
            self._downloader.download_chapter_pages(
                source=source,
                manga=cand,
                chapter=matched_chapter,
                specs=page_specs,
                dest_dir=dest_dir,
                concurrency=cfg.network.download_concurrency,
                max_single_image_bytes=max_single_img_bytes,
                max_chapter_bytes=cfg.network.max_chapter_mb * 1024 * 1024,
            ),
            _safe_fetch_comments(),
        )

        comment_image_paths: list[Path] = []
        if comments:
            try:
                comments_dir = temp_scope.subdir(f"{subdir_tag}_comments")
                comment_image_paths = await self._comment_renderer.render_comment_pages(
                    source=source.source_id,
                    manga=cand,
                    chapter=matched_chapter,
                    comments=comments,
                    comments_cfg=cfg.comments,
                    dest_dir=comments_dir,
                    umo=umo,
                    max_image_bytes=max_single_img_bytes,
                )
            except Exception as r_exc:
                safe_r = redact_secrets(str(r_exc), secrets)
                logger.warning(
                    f"[{source.source_id.display_name}] 远程渲染章末吐槽图片失败 "
                    f"({cand.title} {matched_chapter.title}): {safe_r}"
                )
                comment_image_paths = []
                await temp_scope.clear_subdir(f"{subdir_tag}_comments")
                if not cfg.comments.fallback_to_text:
                    comments = []

        return ResolvedChapterBundle(
            source=source.source_id,
            manga=cand,
            chapter=matched_chapter,
            downloaded_pages=downloaded_pages,
            comments=comments,
            comment_image_paths=comment_image_paths,
        )

    async def iter_resolved_chapters(
        self,
        cmd: ParsedMangaCommand,
        temp_scope: TempScope,
        *,
        umo: str | None = None,
        preferred_candidate: MangaCandidate | None = None,
    ) -> AsyncIterator[tuple[int, int, ResolvedChapterBundle]]:
        """支持单话与批量多话的流式逐话解析生成器：每完成一话立即投递并释放本地文件，零内存/磁盘堆积。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        secrets = self._collect_secrets(cfg)
        probe_target = parse_chapter_target(cmd.chapter_spec)
        base_order = cfg.enabled_sources_in_order(cmd.forced_source)
        if preferred_candidate is not None:
            sources_order = [preferred_candidate.source] + [
                s for s in base_order if s != preferred_candidate.source
            ]
        else:
            sources_order = base_order

        if not sources_order:
            raise AllSourcesFailedError([])

        effective_query = (
            preferred_candidate.title if preferred_candidate is not None else cmd.manga_query
        )

        async with self._task_limiter:
            attempts: list[tuple[SourceId, str]] = []
            selected_source: BaseMangaSource | None = None
            selected_cand: MangaCandidate | None = None
            selected_chapters: list[ChapterInfo] = []
            first_bundle: ResolvedChapterBundle | None = None
            first_tag = ""

            for src_id in sources_order:
                source = self._sources[src_id]
                try:
                    if preferred_candidate is not None and src_id == preferred_candidate.source:
                        candidates = [preferred_candidate]
                    elif cmd.explicit_manga_id and cmd.forced_source == source.source_id:
                        candidates = [await source.get_manga_by_id(cmd.explicit_manga_id)]
                    else:
                        raw_cands = await source.search_manga(effective_query)
                        candidates = [
                            c for c in raw_cands if c.match_score >= MIN_ACCEPT_MATCH_SCORE
                        ]
                        if not candidates:
                            top_hint = (
                                f"（最接近词条：《{raw_cands[0].title}》）" if raw_cands else ""
                            )
                            raise MangaNotFoundError(
                                f"未找到匹配的漫画「{effective_query}」{top_hint}"
                            )

                    max_try = 3 if probe_target.part_number is not None else 2
                    score_gap_limit = 0.18 if probe_target.part_number is not None else 0.12
                    cand_err: Exception | None = None

                    for idx_c, cand in enumerate(candidates[:max_try]):
                        tag_1 = f"{source.source_id.value}_ch1"
                        try:
                            all_chapters = await source.fetch_chapters(cand)
                            matched_list = select_matching_chapters_batch(
                                all_chapters,
                                cmd.chapter_spec,
                                manga_title=cand.title,
                                max_chapters=cfg.delivery.max_batch_chapters,
                            )
                            b1 = await self._download_and_render_chapter(
                                source=source,
                                cand=cand,
                                matched_chapter=matched_list[0],
                                cfg=cfg,
                                temp_scope=temp_scope,
                                subdir_tag=tag_1,
                                umo=umo,
                            )
                            selected_source = source
                            selected_cand = cand
                            selected_chapters = matched_list
                            first_bundle = b1
                            first_tag = tag_1
                            cand_err = None
                            break
                        except CommandUsageError:
                            raise
                        except ChapterNotFoundError as exc:
                            cand_err = exc
                        except Exception as exc:
                            cand_err = exc
                            await temp_scope.clear_subdir(tag_1)
                            await temp_scope.clear_subdir(f"{tag_1}_comments")

                        next_idx = idx_c + 1
                        if (
                            next_idx >= len(candidates[:max_try])
                            or (cand.match_score - candidates[next_idx].match_score)
                            > score_gap_limit
                        ):
                            break

                    if first_bundle is not None:
                        break
                    assert cand_err is not None
                    raise cand_err
                except CommandUsageError:
                    raise
                except MangaForwardError as exc:
                    safe_reason = redact_secrets(str(exc), secrets)
                    logger.warning(
                        f"[{src_id.display_name}] 未能完成《{cmd.manga_query}》"
                        f"({cmd.chapter_spec})，准备尝试下一优先级源：{safe_reason}"
                    )
                    attempts.append((src_id, safe_reason))
                except Exception as exc:
                    safe_reason = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
                    logger.warning(
                        f"[{src_id.display_name}] 解析异常，回退下一优先级源：{safe_reason}"
                    )
                    attempts.append((src_id, safe_reason))

            if first_bundle is None or selected_source is None or selected_cand is None:
                raise AllSourcesFailedError(attempts)

            total_chaps = len(selected_chapters)
            try:
                yield 1, total_chaps, first_bundle
            finally:
                await temp_scope.clear_subdir(first_tag)
                await temp_scope.clear_subdir(f"{first_tag}_comments")

            # 逐话流式处理后续第 2..K 话，每完成一话即发即删
            for c_idx in range(2, total_chaps + 1):
                chap = selected_chapters[c_idx - 1]
                tag_k = f"{selected_source.source_id.value}_ch{c_idx}"
                bundle_k: ResolvedChapterBundle | None = None
                try:
                    bundle_k = await self._download_and_render_chapter(
                        source=selected_source,
                        cand=selected_cand,
                        matched_chapter=chap,
                        cfg=cfg,
                        temp_scope=temp_scope,
                        subdir_tag=tag_k,
                        umo=umo,
                    )
                except Exception as prim_exc:
                    await temp_scope.clear_subdir(tag_k)
                    await temp_scope.clear_subdir(f"{tag_k}_comments")
                    safe_p = redact_secrets(str(prim_exc), secrets)
                    logger.warning(
                        f"[{selected_source.source_id.display_name}] 批量第 {c_idx}/{total_chaps} 话 "
                        f"({chap.title}) 下载失败，尝试跨源回退补偿：{safe_p}"
                    )
                    sub_spec = _build_cross_source_chapter_spec(chap)
                    sub_target = parse_chapter_target(sub_spec)
                    for fb_sid in sources_order:
                        if fb_sid == selected_source.source_id:
                            continue
                        fb_src = self._sources[fb_sid]
                        fb_tag = f"{fb_sid.value}_ch{c_idx}"
                        try:
                            fb_cmd = ParsedMangaCommand(
                                manga_query=effective_query,
                                chapter_spec=sub_spec,
                            )
                            bundle_k = await self._try_single_source(
                                source=fb_src,
                                cmd=fb_cmd,
                                target=sub_target,
                                cfg=cfg,
                                temp_scope=temp_scope,
                                umo=umo,
                                subdir_tag=fb_tag,
                            )
                            tag_k = fb_tag
                            break
                        except Exception:
                            await temp_scope.clear_subdir(fb_tag)
                            await temp_scope.clear_subdir(f"{fb_tag}_comments")
                    if bundle_k is None:
                        raise prim_exc

                try:
                    yield c_idx, total_chaps, bundle_k
                finally:
                    await temp_scope.clear_subdir(tag_k)
                    await temp_scope.clear_subdir(f"{tag_k}_comments")

    async def _try_single_source(
        self,
        *,
        source: BaseMangaSource,
        cmd: ParsedMangaCommand,
        target: Any,
        cfg: PluginConfig,
        temp_scope: TempScope,
        umo: str | None = None,
        subdir_tag: str | None = None,
    ) -> ResolvedChapterBundle:
        # 1. 获取候选漫画（支持显式 ID 直达或关键词检索）
        if cmd.explicit_manga_id and cmd.forced_source == source.source_id:
            candidates = [await source.get_manga_by_id(cmd.explicit_manga_id)]
        else:
            raw_candidates = await source.search_manga(cmd.manga_query)
            candidates = [c for c in raw_candidates if c.match_score >= MIN_ACCEPT_MATCH_SCORE]
            if not candidates:
                top_hint = (
                    f"（最接近词条：《{raw_candidates[0].title}》）" if raw_candidates else ""
                )
                raise MangaNotFoundError(f"未找到匹配的漫画「{cmd.manga_query}」{top_hint}")

        # 若用户指定了第X部/章（如 "第二章 13话"），兼容“同词条分部”与“独立第二部词条”两种源站收录方式
        max_try = 3 if target.part_number is not None else 2
        score_gap_limit = 0.18 if target.part_number is not None else 0.12
        eff_tag = subdir_tag or source.source_id.value

        last_err: Exception | None = None
        for idx_c, cand in enumerate(candidates[:max_try]):
            try:
                chapters = await source.fetch_chapters(cand)
                matched_chapter = select_matching_chapter(chapters, target, manga_title=cand.title)
                return await self._download_and_render_chapter(
                    source=source,
                    cand=cand,
                    matched_chapter=matched_chapter,
                    cfg=cfg,
                    temp_scope=temp_scope,
                    subdir_tag=eff_tag,
                    umo=umo,
                )
            except ChapterNotFoundError as exc:
                last_err = exc
                next_idx = idx_c + 1
                if (
                    next_idx >= len(candidates[:max_try])
                    or (cand.match_score - candidates[next_idx].match_score) > score_gap_limit
                ):
                    break
            except Exception as exc:
                last_err = exc
                await temp_scope.clear_subdir(eff_tag)
                await temp_scope.clear_subdir(f"{eff_tag}_comments")
                next_idx = idx_c + 1
                if (
                    next_idx >= len(candidates[:max_try])
                    or (cand.match_score - candidates[next_idx].match_score) > score_gap_limit
                ):
                    break

        assert last_err is not None
        raise last_err

    async def search_top_manga_options(
        self,
        query: str,
        *,
        forced_source: SourceId | None = None,
        limit: int = 5,
    ) -> list[MangaCandidate]:
        """按漫画名并发检索各已启用源，综合匹配度与源优先级返回最靠前的前 `limit`（默认 5）个候选条目。

        排序与去重策略：
        1. 第一轮优先纳入不同作品名（简体归一化去重）中匹配分最高、源优先级靠前的条目，避免同一作品占满全部 5 个名额；
        2. 若不同作品不足 `limit` 个，再用其余高分多源同作品条目补齐至最多 `limit` 个，方便用户按需选择特定源。
        """
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        clean_q = (query or "").strip()
        max_out = max(1, int(limit))
        sources_order = cfg.enabled_sources_in_order(forced_source)
        if not clean_q or not sources_order:
            return []

        secrets = self._collect_secrets(cfg)
        prio_rank = {sid: idx for idx, sid in enumerate(sources_order)}

        async def _query_one(sid: SourceId) -> list[MangaCandidate]:
            try:
                return await self._sources[sid].search_manga(clean_q)
            except Exception as exc:
                logger.debug(
                    f"[{sid.display_name}] 候选条目检索跳过：{redact_secrets(str(exc), secrets)}"
                )
                return []

        per_source_lists = await asyncio.gather(*(_query_one(sid) for sid in sources_order))
        all_raw: list[MangaCandidate] = [c for sub in per_source_lists for c in sub]
        if not all_raw:
            return []

        qualified = [c for c in all_raw if c.match_score >= 0.28]
        pool = qualified if qualified else all_raw
        pool.sort(
            key=lambda c: (
                -round(c.match_score, 3),
                prio_rank.get(c.source, 99),
            )
        )

        selected: list[MangaCandidate] = []
        seen_keys: set[tuple[SourceId, str]] = set()
        seen_titles: set[str] = set()

        # Pass 1: 优先展示不重名的前 N 个独立作品条目
        for cand in pool:
            ukey = (cand.source, cand.manga_id)
            if ukey in seen_keys:
                continue
            norm_t = normalize_for_match(to_simplified(cand.title))
            if norm_t and norm_t in seen_titles:
                continue
            seen_keys.add(ukey)
            if norm_t:
                seen_titles.add(norm_t)
            selected.append(cand)
            if len(selected) >= max_out:
                return selected

        # Pass 2: 若独立作品数不足 limit，用剩余高匹配度的不同漫画源条目补齐至 limit
        for cand in pool:
            ukey = (cand.source, cand.manga_id)
            if ukey in seen_keys:
                continue
            seen_keys.add(ukey)
            selected.append(cand)
            if len(selected) >= max_out:
                break

        return selected

    async def search_per_source_options(
        self,
        query: str,
        *,
        forced_source: SourceId | None = None,
        per_source_limit: int = 10,
    ) -> list[tuple[SourceId, list[MangaCandidate]]]:
        """点击「显示更多」时，按源优先级并发检索每个已启用漫画源最多 `per_source_limit`（默认 10）条结果。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        clean_q = (query or "").strip()
        cap = max(1, int(per_source_limit))
        sources_order = cfg.enabled_sources_in_order(forced_source)
        if not clean_q or not sources_order:
            return []

        secrets = self._collect_secrets(cfg)

        async def _query_source(sid: SourceId) -> tuple[SourceId, list[MangaCandidate]]:
            source = self._sources[sid]
            try:
                sig = inspect.signature(source.search_manga)
                if "limit" in sig.parameters and "min_score" in sig.parameters:
                    items = await source.search_manga(  # type: ignore[call-arg]
                        clean_q,
                        limit=cap,
                        min_score=0.0,
                    )
                else:
                    items = await source.search_manga(clean_q)
                return sid, list(items[:cap])
            except Exception as exc:
                logger.debug(
                    f"[{sid.display_name}] 扩展搜索跳过：{redact_secrets(str(exc), secrets)}"
                )
                return sid, []

        grouped = await asyncio.gather(*(_query_source(sid) for sid in sources_order))
        return list(grouped)

    async def search_subscription_candidates(
        self,
        query: str,
        *,
        forced_source: SourceId | None = None,
        max_per_source: int = 5,
    ) -> list[MangaCandidate]:
        """跨已启用漫画源检索最靠前的候选漫画列表（默认前 5 个）。"""
        return await self.search_top_manga_options(
            query,
            forced_source=forced_source,
            limit=max_per_source,
        )

    async def resolve_manga_for_subscription(
        self,
        query: str,
        *,
        forced_source: SourceId | None = None,
        explicit_manga_id: str | None = None,
        preferred_candidate: MangaCandidate | None = None,
    ) -> tuple[SourceId, MangaCandidate, list[ChapterInfo], ChapterInfo | None]:
        """按源优先级（或用户选定的候选条目）解析目标订阅漫画并拉取当前章节列表与基准最新话水位。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        secrets = self._collect_secrets(cfg)
        base_order = cfg.enabled_sources_in_order(forced_source)
        if preferred_candidate is not None:
            sources_order = [preferred_candidate.source] + [
                s for s in base_order if s != preferred_candidate.source
            ]
        else:
            sources_order = base_order
        if not sources_order:
            raise AllSourcesFailedError([])

        effective_query = preferred_candidate.title if preferred_candidate is not None else query
        attempts: list[tuple[SourceId, str]] = []
        for src_id in sources_order:
            source = self._sources[src_id]
            try:
                if preferred_candidate is not None and src_id == preferred_candidate.source:
                    candidates = [preferred_candidate]
                elif explicit_manga_id and forced_source == src_id:
                    candidates = [await source.get_manga_by_id(explicit_manga_id)]
                else:
                    raw_cands = await source.search_manga(effective_query)
                    candidates = [c for c in raw_cands if c.match_score >= MIN_ACCEPT_MATCH_SCORE]
                    if not candidates:
                        top_hint = f"（最接近词条：《{raw_cands[0].title}》）" if raw_cands else ""
                        raise MangaNotFoundError(f"未找到匹配的漫画「{effective_query}」{top_hint}")

                last_err: Exception | None = None
                for cand in candidates[:2]:
                    try:
                        chapters = await source.fetch_chapters(cand)
                        if not chapters:
                            raise ChapterNotFoundError(f"《{cand.title}》暂无可用章节列表")
                        latest = pick_latest_subscription_chapter(chapters)
                        return src_id, cand, chapters, latest
                    except Exception as c_exc:
                        last_err = c_exc
                assert last_err is not None
                raise last_err
            except MangaForwardError as exc:
                safe_reason = redact_secrets(str(exc), secrets)
                logger.warning(
                    f"[{src_id.display_name}] 订阅绑定《{query}》失败，尝试下一优先级源：{safe_reason}"
                )
                attempts.append((src_id, safe_reason))
            except Exception as exc:
                safe_reason = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
                logger.warning(f"[{src_id.display_name}] 订阅绑定异常：{safe_reason}")
                attempts.append((src_id, safe_reason))

        raise AllSourcesFailedError(attempts)

    async def fetch_subscription_chapters(
        self,
        source_id: SourceId,
        manga: MangaCandidate,
    ) -> tuple[MangaCandidate, list[ChapterInfo]]:
        """轻量拉取已订阅漫画的最新章节目录（无需下载图片）。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        source = self._sources[source_id]
        chapters = await source.fetch_chapters(manga)
        if not chapters:
            refreshed = await source.get_manga_by_id(manga.manga_id)
            chapters = await source.fetch_chapters(refreshed)
            return refreshed, chapters
        return manga, chapters

    async def download_chapter_for_push(
        self,
        *,
        source_id: SourceId,
        manga: MangaCandidate,
        chapter: ChapterInfo,
        temp_scope: TempScope,
        subdir_tag: str,
        umo: str | None = None,
        allow_cross_source_fallback: bool = True,
    ) -> ResolvedChapterBundle:
        """为订阅主动推送流式下载单话并渲染章末吐槽卡片（支持主源异常时跨源兜底）。"""
        cfg = self.current_config()
        self._sync_runtime_limits(cfg)
        secrets = self._collect_secrets(cfg)
        primary_source = self._sources[source_id]

        async with self._task_limiter:
            try:
                return await self._download_and_render_chapter(
                    source=primary_source,
                    cand=manga,
                    matched_chapter=chapter,
                    cfg=cfg,
                    temp_scope=temp_scope,
                    subdir_tag=subdir_tag,
                    umo=umo,
                )
            except Exception as prim_exc:
                await temp_scope.clear_subdir(subdir_tag)
                await temp_scope.clear_subdir(f"{subdir_tag}_comments")
                if not allow_cross_source_fallback:
                    raise

                safe_p = redact_secrets(str(prim_exc), secrets)
                logger.warning(
                    f"[{source_id.display_name}] 订阅推送下载《{manga.title}》({chapter.title}) 失败，"
                    f"尝试跨源补偿：{safe_p}"
                )
                sub_spec = _build_cross_source_chapter_spec(chapter)
                sub_target = parse_chapter_target(sub_spec)

                for fb_sid in cfg.enabled_sources_in_order():
                    if fb_sid == source_id:
                        continue
                    fb_src = self._sources[fb_sid]
                    fb_tag = f"{subdir_tag}_{fb_sid.value}"
                    try:
                        fb_cmd = ParsedMangaCommand(
                            manga_query=manga.title,
                            chapter_spec=sub_spec,
                        )
                        return await self._try_single_source(
                            source=fb_src,
                            cmd=fb_cmd,
                            target=sub_target,
                            cfg=cfg,
                            temp_scope=temp_scope,
                            umo=umo,
                            subdir_tag=fb_tag,
                        )
                    except Exception:
                        await temp_scope.clear_subdir(fb_tag)
                        await temp_scope.clear_subdir(f"{fb_tag}_comments")

                raise prim_exc
