"""AstrBot Plugin Pages (`views/subscriptions/`) 后端 Web API 路由处理器。"""

from __future__ import annotations

import inspect
import time
from typing import Any

from astrbot.api import logger

try:
    from astrbot.api.web import error_response, json_response, request
except ImportError:  # pragma: no cover - 兼容低版本环境导入
    request = None  # type: ignore[assignment]

    def json_response(data: Any = None, *, status_code: int = 200, **_kw: Any) -> Any:
        return data if data is not None else {}

    def error_response(
        message: str, *, status_code: int = 400, data: Any = None, **_kw: Any
    ) -> Any:
        return {"status": "error", "message": message, "data": data}


from .config import _clamp_int, redact_secrets
from .models import MangaForwardError, SourceId
from .onebot_sender import discover_onebot_targets, normalize_onebot_umo
from .orchestrator import MangaForwardOrchestrator
from .subscription_service import SubscriptionService


def _ok(data: Any = None, message: str = "ok") -> Any:
    return json_response({"status": "ok", "message": message, "data": {} if data is None else data})


class SubscriptionWebApi:
    """暴露给 AstrBot Web-UI 插件页面的订阅管理 HTTP 接口集合。"""

    def __init__(
        self,
        *,
        plugin_name: str,
        service: SubscriptionService,
        orchestrator: MangaForwardOrchestrator,
        raw_config_getter: Any,
        context: Any,
    ) -> None:
        self._plugin_name = plugin_name
        self._service = service
        self._orchestrator = orchestrator
        self._get_raw_cfg = raw_config_getter
        self._context = context
        self._registered_routes: list[tuple[str, list[str]]] = []

    def _secrets(self) -> list[str]:
        cfg = self._orchestrator.current_config()
        return [
            cfg.zaimanhua.password,
            cfg.zaimanhua.cookie,
            cfg.copymanga.token,
            cfg.komiic.password,
            cfg.komiic.cookie,
        ]

    def _err(self, message: str, *, status_code: int = 400) -> Any:
        safe = redact_secrets(message, self._secrets())
        return error_response(safe, status_code=status_code)

    async def _read_json(self) -> dict[str, Any]:
        if request is None:
            return {}
        data = await request.json(default={})
        return data if isinstance(data, dict) else {}

    def _query_param(self, key: str, default: str = "") -> str:
        if request is None:
            return default
        val = request.query.get(key, default)
        return str(val if val is not None else default).strip()

    def register_routes(self) -> None:
        """向 AstrBot `Context` 注册全部 Web API 端点（幂等可重入）。"""
        reg_fn = getattr(self._context, "register_web_api", None)
        if not callable(reg_fn):
            return

        prefix = f"/{self._plugin_name}"
        specs: list[tuple[str, Any, list[str], str]] = [
            (f"{prefix}/overview", self.handle_overview, ["GET"], "获取漫画订阅统计概览与设置"),
            (f"{prefix}/targets", self.handle_targets, ["GET"], "获取可用 OneBot v11 推送目标会话"),
            (
                f"{prefix}/subscriptions",
                self.handle_list_subscriptions,
                ["GET"],
                "查询漫画订阅列表",
            ),
            (
                f"{prefix}/subscriptions/search",
                self.handle_search_candidates,
                ["POST"],
                "检索候选漫画词条",
            ),
            (
                f"{prefix}/subscriptions/add",
                self.handle_add_subscription,
                ["POST"],
                "新增或更新漫画订阅",
            ),
            (
                f"{prefix}/subscriptions/update",
                self.handle_update_subscription,
                ["POST"],
                "修改单条漫画订阅",
            ),
            (
                f"{prefix}/subscriptions/delete",
                self.handle_delete_subscription,
                ["POST"],
                "删除单条漫画订阅",
            ),
            (
                f"{prefix}/subscriptions/batch",
                self.handle_batch_subscriptions,
                ["POST"],
                "批量启停或删除订阅",
            ),
            (
                f"{prefix}/subscriptions/test",
                self.handle_test_subscription,
                ["POST"],
                "立即测试推送最新一话",
            ),
            (
                f"{prefix}/subscriptions/poll",
                self.handle_poll_subscriptions,
                ["POST"],
                "立即检查漫画更新",
            ),
            (f"{prefix}/history", self.handle_list_history, ["GET"], "查询漫画订阅推送历史"),
            (f"{prefix}/history/retry", self.handle_retry_history, ["POST"], "重试历史推送记录"),
            (f"{prefix}/history/clear", self.handle_clear_history, ["POST"], "清理推送历史记录"),
            (
                f"{prefix}/settings/save",
                self.handle_save_settings,
                ["POST"],
                "保存漫画订阅全局设置",
            ),
        ]
        self._registered_routes.clear()
        for route, handler, methods, desc in specs:
            reg_fn(route, handler, methods, desc)
            self._registered_routes.append((route, methods))

    def unregister_routes(self) -> None:
        """插件卸载/停用时从 `registered_web_apis` 移除本插件端点，避免悬挂引用。"""
        apis = getattr(self._context, "registered_web_apis", None)
        if not isinstance(apis, list) or not self._registered_routes:
            return
        prefix = f"/{self._plugin_name}/"
        apis[:] = [
            item
            for item in apis
            if not (isinstance(item, tuple) and len(item) >= 1 and str(item[0]).startswith(prefix))
        ]
        self._registered_routes.clear()

    async def handle_overview(self) -> Any:
        try:
            cfg = self._orchestrator.current_config()
            subs = await self._service.store.list_subscriptions()
            hist = await self._service.store.list_history(limit=250)

            now = int(time.time())
            cutoff_24h = now - 86400
            active_cnt = sum(1 for s in subs if s.enabled)
            error_cnt = sum(1 for s in subs if s.enabled and s.last_error)
            distinct_mangas = len({(s.source, s.manga_id) for s in subs})
            distinct_sessions = len({s.umo for s in subs})
            pushes_24h_ok = sum(
                1 for r in hist if r.timestamp >= cutoff_24h and r.status == "success"
            )
            pushes_24h_fail = sum(
                1 for r in hist if r.timestamp >= cutoff_24h and r.status == "failed"
            )

            source_counts: dict[str, int] = {}
            for s in subs:
                sname = s.source_display_name
                source_counts[sname] = source_counts.get(sname, 0) + 1

            sources_meta = [
                {
                    "id": sid.value,
                    "name": sid.display_name,
                    "enabled": sid in cfg.enabled_sources_in_order(),
                }
                for sid in (SourceId.ZAIMANHUA, SourceId.COPYMANGA, SourceId.KOMIIC)
            ]

            return _ok(
                {
                    "stats": {
                        "total_subscriptions": len(subs),
                        "active_subscriptions": active_cnt,
                        "paused_subscriptions": len(subs) - active_cnt,
                        "error_subscriptions": error_cnt,
                        "distinct_mangas": distinct_mangas,
                        "distinct_sessions": distinct_sessions,
                        "pushes_24h_success": pushes_24h_ok,
                        "pushes_24h_failed": pushes_24h_fail,
                        "is_polling": self._service.is_polling,
                        "last_poll_at": self._service.last_poll_at,
                    },
                    "source_distribution": [
                        {"name": k, "count": v}
                        for k, v in sorted(source_counts.items(), key=lambda x: -x[1])
                    ],
                    "sources": sources_meta,
                    "recent_history": [r.to_dict() for r in hist[:8]],
                    "settings": {
                        "enabled": cfg.subscription.enabled,
                        "check_interval_min": cfg.subscription.check_interval_min,
                        "push_mode": cfg.subscription.push_mode,
                        "send_update_notice": cfg.subscription.send_update_notice,
                        "group_admin_only": cfg.subscription.group_admin_only,
                        "max_catchup_chapters": cfg.subscription.max_catchup_chapters,
                    },
                }
            )
        except Exception as exc:
            logger.exception("WebAPI overview 查询失败")
            return self._err(str(exc), status_code=500)

    async def handle_targets(self) -> Any:
        try:
            subs = await self._service.store.list_subscriptions()
            known = [
                {
                    "umo": s.umo,
                    "label": s.session_label,
                    "bot_uin": s.bot_self_id,
                }
                for s in subs
            ]
            discovered = await discover_onebot_targets(self._context, known_sessions=known)
            return _ok(discovered)
        except Exception as exc:
            return self._err(str(exc), status_code=500)

    async def handle_list_subscriptions(self) -> Any:
        try:
            kw = self._query_param("keyword").lower()
            src_filter = self._query_param("source").lower()
            state_filter = self._query_param("state", "all").lower()
            umo_filter = self._query_param("umo")

            cfg = self._orchestrator.current_config()
            subs = await self._service.store.list_subscriptions()
            items: list[dict[str, Any]] = []
            for s in subs:
                if umo_filter and s.umo != umo_filter:
                    continue
                if src_filter and src_filter != "all" and s.source != src_filter:
                    continue
                if state_filter == "enabled" and not s.enabled:
                    continue
                if state_filter == "disabled" and s.enabled:
                    continue
                if state_filter == "error" and not s.last_error:
                    continue
                if kw and not (
                    kw in s.manga_title.lower()
                    or kw in s.manga_query.lower()
                    or kw in s.session_label.lower()
                    or kw in s.umo.lower()
                    or kw == str(s.sub_id)
                ):
                    continue
                row = s.to_dict()
                row["effective_push_mode"] = s.effective_push_mode(cfg.subscription.push_mode)
                items.append(row)

            return _ok({"items": items, "total": len(items)})
        except Exception as exc:
            return self._err(str(exc), status_code=500)

    async def handle_search_candidates(self) -> Any:
        body = await self._read_json()
        query = str(body.get("query") or "").strip()
        if not query:
            return self._err("请输入要搜索的漫画名称")
        raw_src = str(body.get("source") or "").strip()
        forced = (
            SourceId.from_alias(raw_src)
            if raw_src and raw_src.lower() not in ("auto", "all", "")
            else None
        )
        try:
            cands = await self._orchestrator.search_top_manga_options(
                query,
                forced_source=forced,
                limit=5,
            )
            return _ok(
                {
                    "items": [
                        {
                            "source": c.source.value,
                            "source_name": c.source.display_name,
                            "manga_id": c.manga_id,
                            "title": c.title,
                            "authors": c.authors,
                            "cover_url": c.cover_url,
                            "url": c.url,
                            "match_score": round(c.match_score, 3),
                        }
                        for c in cands
                    ]
                }
            )
        except Exception as exc:
            return self._err(str(exc))

    async def handle_add_subscription(self) -> Any:
        body = await self._read_json()
        query = str(body.get("query") or "").strip()
        explicit_id = str(body.get("manga_id") or "").strip() or None
        if not query and not explicit_id:
            return self._err("请输入要订阅的漫画名称")

        raw_src = str(body.get("source") or "").strip()
        forced = (
            SourceId.from_alias(raw_src)
            if raw_src and raw_src.lower() not in ("auto", "all", "")
            else None
        )
        if explicit_id and forced is None:
            return self._err("指定漫画 ID 时请同时选择所属漫画源")

        try:
            umo, default_label = normalize_onebot_umo(
                self._context,
                raw_umo=str(body.get("umo") or ""),
                platform_id=str(body.get("platform_id") or ""),
                session_type=str(body.get("session_type") or "group"),
                target_id=str(body.get("target_id") or ""),
            )
        except ValueError as exc:
            return self._err(str(exc))

        custom_label = str(body.get("session_label") or "").strip() or default_label
        push_mode_override = str(body.get("push_mode_override") or "inherit").strip().lower()
        bot_self_id = str(body.get("bot_self_id") or "").strip()
        username = (
            str(getattr(request, "username", "") or "admin") if request is not None else "admin"
        )

        pinned_opt = (
            bool(body["pinned_source"]) if isinstance(body.get("pinned_source"), bool) else None
        )

        try:
            saved, created, total_chaps = await self._service.add_subscription(
                umo=umo,
                session_label=custom_label,
                query=query or (explicit_id or ""),
                forced_source=forced,
                explicit_manga_id=explicit_id,
                pinned_source=pinned_opt,
                push_mode_override=push_mode_override,
                bot_self_id=bot_self_id,
                created_by=f"webui:{username}",
            )
            return _ok(
                {
                    "subscription": saved.to_dict(),
                    "created": created,
                    "total_chapters": total_chaps,
                }
            )
        except MangaForwardError as exc:
            return self._err(str(exc))
        except Exception as exc:
            logger.exception("WebAPI 新增订阅失败")
            return self._err(str(exc), status_code=500)

    async def handle_update_subscription(self) -> Any:
        body = await self._read_json()
        try:
            sub_id = int(body.get("sub_id") or 0)
        except (TypeError, ValueError):
            sub_id = 0
        if sub_id <= 0:
            return self._err("缺少有效的订阅编号 sub_id")

        enabled = body.get("enabled") if isinstance(body.get("enabled"), bool) else None
        pmode = (
            str(body.get("push_mode_override")).strip().lower()
            if body.get("push_mode_override") is not None
            else None
        )
        slabel = (
            str(body.get("session_label")).strip()
            if body.get("session_label") is not None
            else None
        )
        reset_latest = bool(body.get("reset_to_latest", False))

        try:
            updated = await self._service.update_subscription(
                sub_id,
                enabled=enabled,
                push_mode_override=pmode,
                session_label=slabel,
                reset_to_latest=reset_latest,
            )
            return _ok({"subscription": updated.to_dict()})
        except MangaForwardError as exc:
            return self._err(str(exc))
        except Exception as exc:
            return self._err(str(exc), status_code=500)

    async def handle_delete_subscription(self) -> Any:
        body = await self._read_json()
        try:
            sub_id = int(body.get("sub_id") or 0)
        except (TypeError, ValueError):
            sub_id = 0
        if sub_id <= 0:
            return self._err("缺少有效的订阅编号 sub_id")

        removed = await self._service.store.delete_subscriptions([sub_id])
        if not removed:
            return self._err(f"未找到订阅 #{sub_id}", status_code=404)
        return _ok({"deleted": removed[0].to_dict()})

    async def handle_batch_subscriptions(self) -> Any:
        body = await self._read_json()
        action = str(body.get("action") or "").strip().lower()
        raw_ids = body.get("sub_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return self._err("请至少勾选一条订阅记录")
        sub_ids: list[int] = []
        for x in raw_ids:
            try:
                val = int(x)
                if val > 0:
                    sub_ids.append(val)
            except (TypeError, ValueError):
                continue
        if not sub_ids:
            return self._err("请至少勾选一条有效的订阅记录")

        if action == "enable":
            changed = await self._service.store.batch_set_enabled(sub_ids, True)
            return _ok({"affected": changed})
        if action == "disable":
            changed = await self._service.store.batch_set_enabled(sub_ids, False)
            return _ok({"affected": changed})
        if action == "delete":
            removed = await self._service.store.delete_subscriptions(sub_ids)
            return _ok({"affected": len(removed)})
        return self._err(f"不支持的批量操作：{action}")

    async def handle_test_subscription(self) -> Any:
        body = await self._read_json()
        try:
            sub_id = int(body.get("sub_id") or 0)
        except (TypeError, ValueError):
            sub_id = 0
        if sub_id <= 0:
            return self._err("缺少有效的订阅编号 sub_id")

        try:
            rec = await self._service.test_push_subscription(sub_id)
            return _ok({"record": rec.to_dict()})
        except MangaForwardError as exc:
            return self._err(str(exc))
        except Exception as exc:
            logger.exception("WebAPI 测试推送异常")
            return self._err(str(exc), status_code=500)

    async def handle_poll_subscriptions(self) -> Any:
        body = await self._read_json()
        raw_sid = body.get("sub_id")
        sub_id: int | None = None
        if raw_sid is not None and str(raw_sid).strip():
            try:
                sub_id = int(raw_sid)
            except (TypeError, ValueError):
                return self._err("sub_id 格式不合法")

        try:
            summary = await self._service.poll_once(sub_id=sub_id, trigger="auto")
            return _ok({"summary": summary.to_dict()})
        except Exception as exc:
            logger.exception("WebAPI 手动巡检异常")
            return self._err(str(exc), status_code=500)

    async def handle_list_history(self) -> Any:
        try:
            kw = self._query_param("keyword")
            st = self._query_param("status", "all")
            raw_sid = self._query_param("sub_id")
            sid = int(raw_sid) if raw_sid.isdigit() else None
            raw_limit = self._query_param("limit", "100")
            limit = _clamp_int(raw_limit, 100, 1, 250)

            records = await self._service.store.list_history(
                keyword=kw,
                status=st,
                sub_id=sid,
                limit=limit,
            )
            return _ok({"items": [r.to_dict() for r in records], "total": len(records)})
        except Exception as exc:
            return self._err(str(exc), status_code=500)

    async def handle_retry_history(self) -> Any:
        body = await self._read_json()
        try:
            history_id = int(body.get("history_id") or 0)
        except (TypeError, ValueError):
            history_id = 0
        if history_id <= 0:
            return self._err("缺少有效的历史记录编号 history_id")

        try:
            rec = await self._service.retry_history_record(history_id)
            return _ok({"record": rec.to_dict()})
        except MangaForwardError as exc:
            return self._err(str(exc))
        except Exception as exc:
            logger.exception("WebAPI 重试历史推送失败")
            return self._err(str(exc), status_code=500)

    async def handle_clear_history(self) -> Any:
        body = await self._read_json()
        status = str(body.get("status") or "all").strip().lower()
        removed = await self._service.store.clear_history(status=status)
        return _ok({"removed": removed})

    async def handle_save_settings(self) -> Any:
        body = await self._read_json()
        raw_cfg = self._get_raw_cfg()
        if not isinstance(raw_cfg, dict):
            return self._err("当前配置对象不可写", status_code=500)

        sub_section = raw_cfg.get("subscription")
        if not isinstance(sub_section, dict):
            sub_section = {}
            raw_cfg["subscription"] = sub_section

        if "enabled" in body:
            sub_section["enabled"] = bool(body["enabled"])
        if "check_interval_min" in body:
            sub_section["check_interval_min"] = _clamp_int(
                body["check_interval_min"],
                30,
                5,
                1440,
            )
        if "push_mode" in body:
            pm = str(body["push_mode"] or "").strip().lower()
            if pm in ("full_chapter", "text_only"):
                sub_section["push_mode"] = pm
        if "send_update_notice" in body:
            sub_section["send_update_notice"] = bool(body["send_update_notice"])
        if "group_admin_only" in body:
            sub_section["group_admin_only"] = bool(body["group_admin_only"])
        if "max_catchup_chapters" in body:
            sub_section["max_catchup_chapters"] = _clamp_int(
                body["max_catchup_chapters"],
                0,
                0,
                500,
            )

        save_async = getattr(raw_cfg, "save_config_async", None)
        save_sync = getattr(raw_cfg, "save_config", None)
        try:
            if callable(save_async):
                res = save_async()
                if inspect.isawaitable(res):
                    await res
            elif callable(save_sync):
                save_sync()
        except Exception as exc:
            logger.warning(f"持久化插件配置文件时出现警告：{exc}")

        parsed = self._orchestrator.current_config()
        return _ok(
            {
                "settings": {
                    "enabled": parsed.subscription.enabled,
                    "check_interval_min": parsed.subscription.check_interval_min,
                    "push_mode": parsed.subscription.push_mode,
                    "send_update_notice": parsed.subscription.send_update_notice,
                    "group_admin_only": parsed.subscription.group_admin_only,
                    "max_catchup_chapters": parsed.subscription.max_catchup_chapters,
                }
            }
        )
