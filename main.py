"""AstrBot 漫画整话跨源解析、合并转发与更新订阅推送插件入口 (`main.py`)。"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools

if __package__:
    from .core.command_parser import (
        SUB_USAGE_TEXT,
        extract_args_after_command,
        extract_args_after_named_command,
        parse_manga_command,
        parse_sub_add_command,
    )
    from .core.config import redact_secrets
    from .core.image_downloader import TempDirManager
    from .core.models import CommandUsageError, MangaForwardError
    from .core.onebot_sender import (
        extract_session_metadata,
        has_subscription_manage_permission,
        is_onebot11_event,
        recall_wait_tip,
        send_chapter_forward_batches,
        send_wait_tip,
    )
    from .core.orchestrator import MangaForwardOrchestrator
    from .core.subscription_service import SubscriptionService
    from .core.subscription_store import SubscriptionStore
    from .core.web_api import SubscriptionWebApi
else:
    from core.command_parser import (
        SUB_USAGE_TEXT,
        extract_args_after_command,
        extract_args_after_named_command,
        parse_manga_command,
        parse_sub_add_command,
    )
    from core.config import redact_secrets
    from core.image_downloader import TempDirManager
    from core.models import CommandUsageError, MangaForwardError
    from core.onebot_sender import (
        extract_session_metadata,
        has_subscription_manage_permission,
        is_onebot11_event,
        recall_wait_tip,
        send_chapter_forward_batches,
        send_wait_tip,
    )
    from core.orchestrator import MangaForwardOrchestrator
    from core.subscription_service import SubscriptionService
    from core.subscription_store import SubscriptionStore
    from core.web_api import SubscriptionWebApi

PLUGIN_NAME = "astrbot_plugin_manga_forward"
TEMP_GC_INTERVAL_SEC = 60.0
TEMP_SCOPE_TTL_SEC = 180.0
SUB_SCHEDULER_TICK_SEC = 15.0
SUB_STARTUP_GRACE_SEC = 20.0

_ON_TOKENS = {"on", "true", "1", "yes", "y", "enable", "开启", "启用", "恢复"}
_OFF_TOKENS = {"off", "false", "0", "no", "n", "disable", "关闭", "禁用", "暂停"}


def _resolve_plugin_data_dir() -> Path:
    """遵循 AstrBot 存储规范获取位于 `data/plugin_data/` 下的插件持久化目录。"""
    try:
        raw_dir = StarTools.get_data_dir(PLUGIN_NAME)
        path = Path(raw_dir)
        path.mkdir(parents=True, exist_ok=True)
        return path
    except Exception:
        fallback = Path("data") / "plugin_data" / PLUGIN_NAME
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _event_raw_text(event: AstrMessageEvent) -> str:
    return (
        event.get_message_str() if hasattr(event, "get_message_str") else event.message_str
    ) or ""


class MangaForwardPlugin(Star):
    """支持 `manga` 整话合并转发、多源更新订阅推送与 AstrBot Web-UI 可视化订阅管理。"""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
    ) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = config if config is not None else {}
        self._data_dir: Path = _resolve_plugin_data_dir()
        self._temp_mgr = TempDirManager(self._data_dir / "temp", ttl_sec=TEMP_SCOPE_TTL_SEC)
        self._orchestrator = MangaForwardOrchestrator(
            self._data_dir,
            lambda: self.config,
            context=self.context,
        )
        self._sub_store = SubscriptionStore(self._data_dir / "subscriptions.json")
        self._sub_service = SubscriptionService(
            store=self._sub_store,
            orchestrator=self._orchestrator,
            temp_mgr=self._temp_mgr,
            context=self.context,
        )
        self._web_api = SubscriptionWebApi(
            plugin_name=PLUGIN_NAME,
            service=self._sub_service,
            orchestrator=self._orchestrator,
            raw_config_getter=lambda: self.config,
            context=self.context,
        )
        self._web_api.register_routes()
        self._gc_task: asyncio.Task[None] | None = None
        self._sub_poll_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._terminated = False

    async def _wait_or_stop(self, timeout_sec: float) -> bool:
        """可被 `terminate()` 毫秒级即时唤醒的等待辅助方法（免疫外部 sleep mock 零让出死循环）。"""
        if self._terminated or self._stop_event.is_set():
            return True
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=timeout_sec)
            return True
        except TimeoutError:
            return self._terminated or self._stop_event.is_set()

    async def initialize(self) -> None:
        """插件加载生命周期钩子：清扫残留临时文件、注册 Web API 并启动后台 GC 与订阅轮询协程。"""
        self._terminated = False
        self._stop_event.clear()
        self._web_api.register_routes()
        with contextlib.suppress(Exception):
            await self._temp_mgr.cleanup_expired(force_all_inactive=True)
        with contextlib.suppress(Exception):
            await self._orchestrator.run_maintenance()
        if self._gc_task is None or self._gc_task.done():
            self._gc_task = asyncio.create_task(self._gc_loop(), name=f"{PLUGIN_NAME}_temp_gc")
        if self._sub_poll_task is None or self._sub_poll_task.done():
            self._sub_poll_task = asyncio.create_task(
                self._subscription_poll_loop(),
                name=f"{PLUGIN_NAME}_sub_poll",
            )

    async def _gc_loop(self) -> None:
        try:
            while not self._terminated:
                if await self._wait_or_stop(TEMP_GC_INTERVAL_SEC):
                    return
                try:
                    removed_temp = await self._temp_mgr.cleanup_expired()
                    evicted_ram, removed_cache = await self._orchestrator.run_maintenance()
                    if removed_temp > 0 or removed_cache > 0:
                        logger.debug(
                            f"自动清理完成：回收临时目录/垃圾文件 {removed_temp} 项，"
                            f"索引缓存 {removed_cache} 项（内存索引卸载={evicted_ram}）。"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug(f"漫画缓存与临时目录巡检单轮异常：{exc}")
        except asyncio.CancelledError:
            return

    async def _subscription_poll_loop(self) -> None:
        """后台漫画订阅增量检查守护协程（动态响应 WebUI 或面板中的开关与间隔调整）。"""
        try:
            if await self._wait_or_stop(SUB_STARTUP_GRACE_SEC):
                return
            last_run_mono = 0.0
            while not self._terminated:
                try:
                    cfg = self._orchestrator.current_config()
                    if cfg.subscription.enabled:
                        interval_sec = max(300.0, float(cfg.subscription.check_interval_min) * 60.0)
                        now_mono = time.monotonic()
                        if last_run_mono == 0.0 or (now_mono - last_run_mono) >= interval_sec:
                            last_run_mono = now_mono
                            active_subs = await self._sub_store.list_subscriptions(
                                enabled_only=True
                            )
                            if active_subs:
                                summary = await self._sub_service.poll_once(trigger="auto")
                                if summary.updates_detected > 0 or summary.pushed_failed > 0:
                                    logger.info(
                                        f"漫画订阅定时巡检完成：检查 {summary.checked_mangas} 部漫画，"
                                        f"发现更新 {summary.updates_detected} 话，"
                                        f"成功推送 {summary.pushed_success} 次，失败 {summary.pushed_failed} 次。"
                                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning(f"漫画订阅后台定时巡检异常：{exc}")

                if await self._wait_or_stop(SUB_SCHEDULER_TICK_SEC):
                    return
        except asyncio.CancelledError:
            return

    async def terminate(self) -> None:
        """插件停用/重载生命周期钩子：幂等取消后台任务、注销 Web API 并清扫非活跃临时目录。"""
        self._terminated = True
        self._stop_event.set()
        for task in (self._gc_task, self._sub_poll_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._gc_task = None
        self._sub_poll_task = None
        self._web_api.unregister_routes()
        await self._orchestrator.close()
        with contextlib.suppress(Exception):
            await self._temp_mgr.cleanup_expired(force_all_inactive=True)

    def _secrets_list(self) -> list[str]:
        cfg = self._orchestrator.current_config()
        return [
            cfg.zaimanhua.password,
            cfg.zaimanhua.cookie,
            cfg.copymanga.token,
            cfg.komiic.password,
            cfg.komiic.cookie,
        ]

    @filter.command("manga")
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga(self, event: AstrMessageEvent):
        """解析整话漫画并通过合并消息按序推送。用法：manga <漫画名> <第几话>"""
        if not is_onebot11_event(event):
            return

        raw_args = extract_args_after_command(_event_raw_text(event))
        try:
            parsed_cmd = parse_manga_command(raw_args)
        except CommandUsageError as exc:
            yield event.plain_result(str(exc))
            return

        cfg = self._orchestrator.current_config()
        secrets = self._secrets_list()

        wait_msg_id: int | None = None
        if cfg.delivery.send_wait_tip:
            src_hint = (
                f"（指定源：{parsed_cmd.forced_source.display_name}）"
                if parsed_cmd.forced_source
                else ""
            )
            tip_text = (
                f"⏳ 正在检索并拉取《{parsed_cmd.manga_query}》"
                f" {parsed_cmd.chapter_spec}{src_hint}，请稍候…"
            )
            wait_msg_id = await send_wait_tip(event, tip_text)

        temp_scope = self._temp_mgr.create_scope()
        umo = getattr(event, "unified_msg_origin", None)
        sent_chapters = 0
        try:
            async for chap_idx, chap_total, bundle in self._orchestrator.iter_resolved_chapters(
                parsed_cmd,
                temp_scope,
                umo=str(umo) if umo else None,
            ):
                await send_chapter_forward_batches(
                    event,
                    bundle,
                    cfg.delivery,
                    batch_progress=(chap_idx, chap_total),
                )
                sent_chapters += 1
                if chap_idx < chap_total:
                    await asyncio.sleep(1.2)
        except MangaForwardError as exc:
            safe_msg = redact_secrets(str(exc), secrets)
            prefix = (
                f"⚠️ 已发送前 {sent_chapters} 话，后续章节中断：" if sent_chapters > 0 else "❌ "
            )
            yield event.plain_result(f"{prefix}{safe_msg}")
        except Exception as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            logger.exception(f"处理 manga 指令发生未预期异常：{safe_err}")
            prefix = (
                f"⚠️ 已发送前 {sent_chapters} 话，后续章节发生异常："
                if sent_chapters > 0
                else "❌ 解析或发送漫画时发生异常："
            )
            yield event.plain_result(f"{prefix}{safe_err}")
        finally:
            if wait_msg_id is not None and cfg.delivery.recall_wait_tip:
                await recall_wait_tip(event, wait_msg_id)
            await temp_scope.cleanup()

    @filter.command("manga_sub", alias={"漫画订阅", "订阅漫画"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_sub(self, event: AstrMessageEvent):
        """在当前群聊或私聊新增漫画更新订阅。用法：manga_sub <漫画名> [-s 源]"""
        if not is_onebot11_event(event):
            return

        cfg = self._orchestrator.current_config()
        if not await has_subscription_manage_permission(
            event,
            group_admin_only=cfg.subscription.group_admin_only,
        ):
            yield event.plain_result(
                "⚠️ 权限不足：当前群聊仅允许群主、群管理员或 Bot 管理员管理漫画订阅。"
            )
            return

        raw_args = extract_args_after_named_command(
            _event_raw_text(event),
            ("manga_sub", "漫画订阅", "订阅漫画"),
        )
        try:
            sub_cmd = parse_sub_add_command(raw_args)
        except CommandUsageError as exc:
            yield event.plain_result(str(exc))
            return

        umo, session_label, bot_uin = extract_session_metadata(event)
        sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
        secrets = self._secrets_list()

        try:
            saved, created, total_chaps = await self._sub_service.add_subscription(
                umo=umo,
                session_label=session_label,
                query=sub_cmd.manga_query,
                forced_source=sub_cmd.forced_source,
                explicit_manga_id=sub_cmd.explicit_manga_id,
                push_mode_override=sub_cmd.push_mode_override,
                bot_self_id=bot_uin,
                created_by=sender_id,
            )
            eff_mode = saved.effective_push_mode(cfg.subscription.push_mode)
            mode_desc = (
                "仅发送文字更新提醒"
                if eff_mode == "text_only"
                else "直接推送最新整话合并转发（含章末吐槽）"
            )
            action_word = "已新增漫画订阅" if created else "已更新现有漫画订阅"
            latest_desc = saved.last_chapter_title or "暂无正篇章节"
            yield event.plain_result(
                f"✅ {action_word} #{saved.sub_id}：《{saved.manga_title}》\n"
                f"来源：{saved.source_display_name}  |  基准最新话：{latest_desc}（共 {total_chaps} 话）\n"
                f"推送模式：{mode_desc}\n"
                f"💡 后续检测到新话更新时将自动推送至当前会话（发送 manga_sub_test {saved.sub_id} 可立即测试推送）"
            )
        except MangaForwardError as exc:
            yield event.plain_result(f"❌ {redact_secrets(str(exc), secrets)}")
        except Exception as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            logger.exception(f"新增漫画订阅失败：{safe_err}")
            yield event.plain_result(f"❌ 新增订阅发生异常：{safe_err}")

    @filter.command("manga_unsub", alias={"取消漫画订阅", "退订漫画"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_unsub(self, event: AstrMessageEvent):
        """取消当前会话的指定漫画订阅。用法：manga_unsub <订阅ID | 漫画名 | all>"""
        if not is_onebot11_event(event):
            return

        cfg = self._orchestrator.current_config()
        if not await has_subscription_manage_permission(
            event,
            group_admin_only=cfg.subscription.group_admin_only,
        ):
            yield event.plain_result(
                "⚠️ 权限不足：当前群聊仅允许群主、群管理员或 Bot 管理员取消漫画订阅。"
            )
            return

        target = extract_args_after_named_command(
            _event_raw_text(event),
            ("manga_unsub", "取消漫画订阅", "退订漫画"),
        )
        if not target:
            yield event.plain_result("用法：manga_unsub <订阅ID | 漫画名 | all>")
            return

        umo, _, _ = extract_session_metadata(event)
        removed = await self._sub_service.unsubscribe_by_query(target, umo_scope=umo)
        if not removed:
            yield event.plain_result(
                f"⚠️ 当前会话未找到匹配「{target}」的订阅，可发送 manga_subs 查看编号。"
            )
            return

        titles = "、".join(f"#{s.sub_id}《{s.manga_title}》" for s in removed)
        yield event.plain_result(f"🗑️ 已取消 {len(removed)} 条漫画订阅：{titles}")

    @filter.command("manga_subs", alias={"漫画订阅列表", "我的漫画订阅"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_subs(self, event: AstrMessageEvent):
        """查看当前群聊或私聊的漫画订阅列表。"""
        if not is_onebot11_event(event):
            return

        umo, session_label, _ = extract_session_metadata(event)
        subs = await self._sub_store.list_subscriptions(umo=umo)
        if not subs:
            yield event.plain_result(
                "📭 当前会话暂无漫画订阅。\n发送 manga_sub <漫画名> 即可开启新话自动推送。"
            )
            return

        cfg = self._orchestrator.current_config()
        lines = [f"📚 {session_label} · 漫画订阅列表（共 {len(subs)} 条）"]
        for s in subs:
            st_icon = "🟢" if s.enabled else "⏸️"
            if s.enabled and s.last_error:
                st_icon = "⚠️"
            mode_tag = (
                "文字提醒"
                if s.effective_push_mode(cfg.subscription.push_mode) == "text_only"
                else "整话转发"
            )
            latest = s.last_chapter_title or "待对齐"
            lines.append(
                f"{st_icon} #{s.sub_id} 《{s.manga_title}》 [{s.source_display_name} · {mode_tag}]  最新：{latest}"
            )
        lines.append(
            f"⏱️ 定时检查：{'已开启' if cfg.subscription.enabled else '已暂停'}"
            f"（每 {cfg.subscription.check_interval_min} 分钟）"
        )
        yield event.plain_result("\n".join(lines))

    @filter.command("manga_sub_state", alias={"漫画订阅状态"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_sub_state(self, event: AstrMessageEvent):
        """启用或暂停指定漫画订阅。用法：manga_sub_state <订阅ID> <on|off>"""
        if not is_onebot11_event(event):
            return

        cfg = self._orchestrator.current_config()
        if not await has_subscription_manage_permission(
            event,
            group_admin_only=cfg.subscription.group_admin_only,
        ):
            yield event.plain_result(
                "⚠️ 权限不足：当前群聊仅允许群主、群管理员或 Bot 管理员修改订阅状态。"
            )
            return

        raw_args = extract_args_after_named_command(
            _event_raw_text(event),
            ("manga_sub_state", "漫画订阅状态"),
        )
        parts = raw_args.split()
        if len(parts) != 2 or not parts[0].lstrip("#").isdigit():
            yield event.plain_result("用法：manga_sub_state <订阅ID> <on|off>")
            return

        sub_id = int(parts[0].lstrip("#"))
        flag_str = parts[1].strip().lower()
        if flag_str in _ON_TOKENS:
            enabled = True
        elif flag_str in _OFF_TOKENS:
            enabled = False
        else:
            yield event.plain_result("状态参数请填写 on（启用）或 off（暂停）。")
            return

        umo, _, _ = extract_session_metadata(event)
        try:
            updated = await self._sub_service.set_subscription_enabled(
                sub_id,
                enabled,
                umo_scope=umo,
            )
            word = "已恢复启用" if updated.enabled else "已暂停"
            yield event.plain_result(f"✅ 订阅 #{updated.sub_id}《{updated.manga_title}》{word}。")
        except MangaForwardError as exc:
            yield event.plain_result(f"❌ {exc}")

    @filter.command("manga_sub_test", alias={"测试漫画订阅"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_sub_test(self, event: AstrMessageEvent):
        """立即测试推送指定订阅的当前最新一话。用法：manga_sub_test <订阅ID>"""
        if not is_onebot11_event(event):
            return

        cfg = self._orchestrator.current_config()
        if not await has_subscription_manage_permission(
            event,
            group_admin_only=cfg.subscription.group_admin_only,
        ):
            yield event.plain_result(
                "⚠️ 权限不足：当前群聊仅允许群主、群管理员或 Bot 管理员执行订阅测试推送。"
            )
            return

        raw_args = extract_args_after_named_command(
            _event_raw_text(event),
            ("manga_sub_test", "测试漫画订阅"),
        ).strip()
        if not raw_args.lstrip("#").isdigit():
            yield event.plain_result("用法：manga_sub_test <订阅ID>（可通过 manga_subs 查看编号）")
            return

        sub_id = int(raw_args.lstrip("#"))
        umo, _, _ = extract_session_metadata(event)
        secrets = self._secrets_list()

        wait_msg_id: int | None = None
        if cfg.delivery.send_wait_tip:
            wait_msg_id = await send_wait_tip(
                event,
                f"⏳ 正在执行订阅 #{sub_id} 测试推送，请稍候…",
            )
        try:
            rec = await self._sub_service.test_push_subscription(sub_id, umo_scope=umo)
            yield event.plain_result(
                f"✅ 订阅 #{sub_id} 测试推送成功：《{rec.manga_title}》 {rec.chapter_title}"
            )
        except MangaForwardError as exc:
            yield event.plain_result(f"❌ {redact_secrets(str(exc), secrets)}")
        except Exception as exc:
            safe_err = redact_secrets(f"{type(exc).__name__}: {exc}", secrets)
            logger.exception(f"订阅测试推送异常：{safe_err}")
            yield event.plain_result(f"❌ 测试推送发生异常：{safe_err}")
        finally:
            if wait_msg_id is not None and cfg.delivery.recall_wait_tip:
                await recall_wait_tip(event, wait_msg_id)

    @filter.command("manga_sub_check", alias={"检查漫画更新"})
    @filter.platform_adapter_type(filter.PlatformAdapterType.AIOCQHTTP)
    async def cmd_manga_sub_check(self, event: AstrMessageEvent):
        """立即手动检查当前会话所有启用订阅是否有新章节更新。"""
        if not is_onebot11_event(event):
            return

        cfg = self._orchestrator.current_config()
        if not await has_subscription_manage_permission(
            event,
            group_admin_only=cfg.subscription.group_admin_only,
        ):
            yield event.plain_result(
                "⚠️ 权限不足：当前群聊仅允许群主、群管理员或 Bot 管理员手动触发订阅检查。"
            )
            return

        umo, _, _ = extract_session_metadata(event)
        active = await self._sub_store.list_subscriptions(umo=umo, enabled_only=True)
        if not active:
            yield event.plain_result(f"📭 当前会话没有启用中的漫画订阅。\n\n{SUB_USAGE_TEXT}")
            return

        wait_msg_id: int | None = None
        if cfg.delivery.send_wait_tip:
            wait_msg_id = await send_wait_tip(
                event,
                f"🔍 正在检查当前会话 {len(active)} 条漫画订阅的最新章节…",
            )
        try:
            summary = await self._sub_service.poll_once(umo_scope=umo, trigger="auto")
            if summary.updates_detected == 0 and not summary.errors:
                yield event.plain_result(
                    f"✅ 已完成检查（共 {summary.checked_mangas} 部漫画），暂无新章节更新。"
                )
            else:
                msg = (
                    f"🔔 检查完成：共检查 {summary.checked_mangas} 部漫画，"
                    f"发现更新 {summary.updates_detected} 话，已推送 {summary.pushed_success} 次。"
                )
                if summary.errors:
                    msg += "\n⚠️ 部分检查异常：\n" + "\n".join(summary.errors[:3])
                yield event.plain_result(msg)
        finally:
            if wait_msg_id is not None and cfg.delivery.recall_wait_tip:
                await recall_wait_tip(event, wait_msg_id)
