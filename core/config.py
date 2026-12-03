"""插件配置数据类解析与安全脱敏工具。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from .models import SourceId

DEFAULT_ZMH_SEARCH_URL = "https://zmh.shadows.de5.net/?needLogin=only1"
DEFAULT_COPYMANGA_API_DOMAIN = "api.mangacopy.com"
DEFAULT_COPYMANGA_WEB_DOMAIN = "www.mangacopy.com"
DEFAULT_KOMIIC_BASE_URL = "https://komiic.com"
DEFAULT_SOURCE_PRIORITY: tuple[SourceId, ...] = (
    SourceId.ZAIMANHUA,
    SourceId.COPYMANGA,
    SourceId.KOMIIC,
)


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return bool(val) if math.isfinite(val) else default
    if isinstance(val, str):
        s = val.strip().lower()
        if not s:
            return default
        if s in ("true", "1", "yes", "y", "on"):
            return True
        if s in ("false", "0", "no", "n", "off"):
            return False
        return default
    return default


def _clamp_int(val: Any, default: int, minimum: int, maximum: int) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        if isinstance(val, str):
            s = val.strip()
            if not s:
                return default
            if s.lstrip("+-").isdigit():
                parsed = int(s)
            else:
                fval = float(s)
                if not math.isfinite(fval):
                    return default
                parsed = int(fval)
        elif isinstance(val, float):
            if not math.isfinite(val):
                return default
            parsed = int(val)
        else:
            parsed = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, parsed))


def _strip_http_scheme(raw_domain: str) -> str:
    return re.sub(r"^https?://", "", raw_domain.strip(), flags=re.IGNORECASE).strip("/")


@dataclass(slots=True)
class ZaimanhuaConfig:
    enabled: bool = True
    search_site_url: str = DEFAULT_ZMH_SEARCH_URL
    need_login_filter: str = "any"
    username: str = ""
    password: str = ""
    cookie: str = ""
    prefer_cookie: bool = False
    auto_sign_in: bool = False


@dataclass(slots=True)
class CopymangaConfig:
    enabled: bool = True
    api_domain: str = DEFAULT_COPYMANGA_API_DOMAIN
    web_domain: str = DEFAULT_COPYMANGA_WEB_DOMAIN
    image_resolution: str = "1500"
    token: str = ""


@dataclass(slots=True)
class KomiicConfig:
    enabled: bool = True
    base_url: str = DEFAULT_KOMIIC_BASE_URL
    username: str = ""
    password: str = ""
    cookie: str = ""
    prefer_cookie: bool = False


@dataclass(slots=True)
class CommentsConfig:
    enable_comments: bool = True
    comments_per_page: int = 20
    max_comments: int = 60
    t2i_endpoint: str = ""
    theme: str = "paper"
    fallback_to_text: bool = True


@dataclass(slots=True)
class DeliveryConfig:
    include_header_node: bool = True
    max_pages_per_forward: int = 60
    max_mb_per_forward: int = 28
    max_batch_chapters: int = 10
    send_wait_tip: bool = True
    recall_wait_tip: bool = True


@dataclass(slots=True)
class SubscriptionConfig:
    enabled: bool = True
    check_interval_min: int = 30
    push_mode: str = "full_chapter"
    send_update_notice: bool = True
    group_admin_only: bool = True
    max_catchup_chapters: int = 0


@dataclass(slots=True)
class NetworkConfig:
    proxy: str = ""
    request_timeout_sec: int = 20
    download_concurrency: int = 6
    max_concurrent_tasks: int = 2
    max_waiting_tasks: int = 4
    max_single_image_mb: int = 18
    max_chapter_mb: int = 300
    index_idle_unload_min: int = 10
    cache_max_age_hours: int = 72


@dataclass(slots=True)
class PluginConfig:
    """强类型插件全局配置快照。"""

    source_priority: list[SourceId] = field(default_factory=lambda: list(DEFAULT_SOURCE_PRIORITY))
    zaimanhua: ZaimanhuaConfig = field(default_factory=ZaimanhuaConfig)
    copymanga: CopymangaConfig = field(default_factory=CopymangaConfig)
    komiic: KomiicConfig = field(default_factory=KomiicConfig)
    comments: CommentsConfig = field(default_factory=CommentsConfig)
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)
    subscription: SubscriptionConfig = field(default_factory=SubscriptionConfig)
    network: NetworkConfig = field(default_factory=NetworkConfig)

    def enabled_sources_in_order(self, forced_source: SourceId | None = None) -> list[SourceId]:
        """按配置的先后优先级返回当前已启用的漫画源列表。"""
        if forced_source is not None:
            return [forced_source]
        enabled_map = {
            SourceId.ZAIMANHUA: self.zaimanhua.enabled,
            SourceId.COPYMANGA: self.copymanga.enabled,
            SourceId.KOMIIC: self.komiic.enabled,
        }
        return [src for src in self.source_priority if enabled_map.get(src, False)]

    @classmethod
    def from_mapping(cls, raw: dict[str, Any] | None) -> PluginConfig:
        cfg = raw if isinstance(raw, dict) else {}

        # 解析漫画源优先级顺序（支持 list、逗号分隔字符串、中英文别名）
        raw_prio = cfg.get("source_priority")
        parsed_prio: list[SourceId] = []
        if isinstance(raw_prio, list):
            tokens = [str(item) for item in raw_prio]
        elif isinstance(raw_prio, str) and raw_prio.strip():
            tokens = [part.strip() for part in raw_prio.replace("，", ",").split(",")]
        else:
            tokens = [s.value for s in DEFAULT_SOURCE_PRIORITY]

        for tok in tokens:
            sid = SourceId.from_alias(tok)
            if sid is not None and sid not in parsed_prio:
                parsed_prio.append(sid)

        # 若用户在多选列表漏选了某个已启用源，按默认顺序补在末尾，避免启用开关失效；
        # 若用户确实想禁用某源，通过各源自身的 enabled 开关控制。
        for default_sid in DEFAULT_SOURCE_PRIORITY:
            if default_sid not in parsed_prio:
                parsed_prio.append(default_sid)

        zmh_raw = _as_dict(cfg.get("zaimanhua"))
        need_login_val = str(zmh_raw.get("need_login_filter") or "any").strip()
        if need_login_val not in ("any", "only1", "only0"):
            need_login_val = "any"
        zmh_cfg = ZaimanhuaConfig(
            enabled=_as_bool(zmh_raw.get("enabled"), True),
            search_site_url=(
                str(zmh_raw.get("search_site_url") or DEFAULT_ZMH_SEARCH_URL).strip()
                or DEFAULT_ZMH_SEARCH_URL
            ),
            need_login_filter=need_login_val,
            username=str(zmh_raw.get("username") or "").strip().strip("\"'“”"),
            password="" if zmh_raw.get("password") is None else str(zmh_raw.get("password")),
            cookie=str(zmh_raw.get("cookie") or "").strip(),
            prefer_cookie=_as_bool(zmh_raw.get("prefer_cookie"), False),
            auto_sign_in=_as_bool(zmh_raw.get("auto_sign_in"), False),
        )

        cm_raw = _as_dict(cfg.get("copymanga"))
        res_val = str(cm_raw.get("image_resolution") or "1500").strip()
        if res_val not in ("800", "1200", "1500"):
            res_val = "1500"
        cm_cfg = CopymangaConfig(
            enabled=_as_bool(cm_raw.get("enabled"), True),
            api_domain=(
                _strip_http_scheme(str(cm_raw.get("api_domain") or DEFAULT_COPYMANGA_API_DOMAIN))
                or DEFAULT_COPYMANGA_API_DOMAIN
            ),
            web_domain=(
                _strip_http_scheme(str(cm_raw.get("web_domain") or DEFAULT_COPYMANGA_WEB_DOMAIN))
                or DEFAULT_COPYMANGA_WEB_DOMAIN
            ),
            image_resolution=res_val,
            token=str(cm_raw.get("token") or "").strip(),
        )

        km_raw = _as_dict(cfg.get("komiic"))
        km_base = str(km_raw.get("base_url") or DEFAULT_KOMIIC_BASE_URL).strip().rstrip("/")
        if km_base:
            if not km_base.lower().startswith(("http://", "https://")):
                km_base = f"https://{km_base}"
            else:
                km_base = re.sub(
                    r"^(https?)://",
                    lambda m: f"{m.group(1).lower()}://",
                    km_base,
                    flags=re.IGNORECASE,
                )
        km_cfg = KomiicConfig(
            enabled=_as_bool(km_raw.get("enabled"), True),
            base_url=km_base or DEFAULT_KOMIIC_BASE_URL,
            username=str(km_raw.get("username") or "").strip(),
            password="" if km_raw.get("password") is None else str(km_raw.get("password")),
            cookie=str(km_raw.get("cookie") or "").strip(),
            prefer_cookie=_as_bool(km_raw.get("prefer_cookie"), False),
        )

        cmt_raw = _as_dict(cfg.get("comments"))
        theme_val = str(cmt_raw.get("theme") or "paper").strip().lower()
        if theme_val not in ("paper", "light", "dark"):
            theme_val = "paper"
        cmt_cfg = CommentsConfig(
            enable_comments=_as_bool(cmt_raw.get("enable_comments"), True),
            comments_per_page=_clamp_int(cmt_raw.get("comments_per_page"), 20, 5, 50),
            max_comments=_clamp_int(cmt_raw.get("max_comments"), 60, 5, 200),
            t2i_endpoint=str(cmt_raw.get("t2i_endpoint") or "").strip(),
            theme=theme_val,
            fallback_to_text=_as_bool(cmt_raw.get("fallback_to_text"), True),
        )

        dlv_raw = _as_dict(cfg.get("delivery"))
        dlv_cfg = DeliveryConfig(
            include_header_node=_as_bool(dlv_raw.get("include_header_node"), True),
            max_pages_per_forward=_clamp_int(dlv_raw.get("max_pages_per_forward"), 60, 1, 1000),
            max_mb_per_forward=_clamp_int(dlv_raw.get("max_mb_per_forward"), 28, 1, 2048),
            max_batch_chapters=_clamp_int(dlv_raw.get("max_batch_chapters"), 10, 1, 200),
            send_wait_tip=_as_bool(dlv_raw.get("send_wait_tip"), True),
            recall_wait_tip=_as_bool(dlv_raw.get("recall_wait_tip"), True),
        )

        sub_raw = _as_dict(cfg.get("subscription"))
        push_mode_val = str(sub_raw.get("push_mode") or "full_chapter").strip().lower()
        if push_mode_val not in ("full_chapter", "text_only"):
            push_mode_val = "full_chapter"
        sub_cfg = SubscriptionConfig(
            enabled=_as_bool(sub_raw.get("enabled"), True),
            check_interval_min=_clamp_int(sub_raw.get("check_interval_min"), 30, 5, 1440),
            push_mode=push_mode_val,
            send_update_notice=_as_bool(sub_raw.get("send_update_notice"), True),
            group_admin_only=_as_bool(sub_raw.get("group_admin_only"), True),
            max_catchup_chapters=_clamp_int(sub_raw.get("max_catchup_chapters"), 0, 0, 500),
        )

        net_raw = _as_dict(cfg.get("network"))
        net_cfg = NetworkConfig(
            proxy=str(net_raw.get("proxy") or "").strip(),
            request_timeout_sec=_clamp_int(net_raw.get("request_timeout_sec"), 20, 5, 120),
            download_concurrency=_clamp_int(net_raw.get("download_concurrency"), 6, 1, 32),
            max_concurrent_tasks=_clamp_int(net_raw.get("max_concurrent_tasks"), 2, 1, 16),
            max_waiting_tasks=_clamp_int(net_raw.get("max_waiting_tasks"), 4, 1, 50),
            max_single_image_mb=_clamp_int(net_raw.get("max_single_image_mb"), 18, 1, 500),
            max_chapter_mb=_clamp_int(net_raw.get("max_chapter_mb"), 300, 5, 10240),
            index_idle_unload_min=_clamp_int(net_raw.get("index_idle_unload_min"), 10, 1, 1440),
            cache_max_age_hours=_clamp_int(net_raw.get("cache_max_age_hours"), 72, 1, 720),
        )

        return cls(
            source_priority=parsed_prio,
            zaimanhua=zmh_cfg,
            copymanga=cm_cfg,
            komiic=km_cfg,
            comments=cmt_cfg,
            delivery=dlv_cfg,
            subscription=sub_cfg,
            network=net_cfg,
        )


_AUTH_HEADER_SECRET_RE = re.compile(r"(?i)(Authorization:\s*(?:Bearer|Token)\s+)\S+")
_BEARER_TOKEN_SECRET_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}")
_KV_SECRET_RE = re.compile(r"(?i)((?:komiic-access-token|passwd|password)\s*=\s*)[^&\s;,\"']+")


def redact_secrets(text: str, secrets: list[str]) -> str:
    """将异常或日志文本中可能出现的密码/Token/Cookie 脱敏为 `***`。"""
    if not text:
        return ""
    masked = text
    sub_secrets: list[str] = []
    for sec in secrets:
        clean = (sec or "").strip()
        if len(clean) >= 4 and clean in masked:
            masked = masked.replace(clean, "***")
        unquoted = clean.strip("\"'“”")
        if len(unquoted) >= 8 and unquoted != clean:
            sub_secrets.append(unquoted)
        stripped_prefix = re.sub(r"^(?:bearer|token)\s+", "", unquoted, flags=re.IGNORECASE).strip()
        if len(stripped_prefix) >= 8 and stripped_prefix != clean:
            sub_secrets.append(stripped_prefix)
        if ";" in unquoted or "=" in unquoted:
            for part in unquoted.split(";"):
                if "=" in part:
                    val = part.split("=", 1)[1].strip().strip("\"'")
                    if len(val) >= 8:
                        sub_secrets.append(val)

    for sub in sorted(set(sub_secrets), key=len, reverse=True):
        if sub in masked:
            masked = masked.replace(sub, "***")

    masked = _AUTH_HEADER_SECRET_RE.sub(r"\1***", masked)
    masked = _BEARER_TOKEN_SECRET_RE.sub(r"\1***", masked)
    masked = _KV_SECRET_RE.sub(r"\1***", masked)
    return masked
