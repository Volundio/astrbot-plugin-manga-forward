"""漫画订阅与推送历史持久化存储模块（`subscriptions.json` 原子读写与协程锁保护）。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .models import SourceId

MAX_SEEN_CHAPTER_IDS = 80
MAX_PUSH_HISTORY_RECORDS = 250


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _opt_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class SubscriptionEntry:
    """单条会话级漫画订阅记录。"""

    sub_id: int
    umo: str
    session_label: str
    manga_query: str
    manga_title: str
    source: str
    manga_id: str
    pinned_source: bool = False
    bot_self_id: str = ""
    manga_url: str = ""
    cover_url: str = ""
    authors: list[str] = field(default_factory=list)
    enabled: bool = True
    push_mode_override: str = "inherit"  # inherit | full_chapter | text_only
    last_chapter_id: str = ""
    last_chapter_title: str = ""
    last_chapter_number: float | None = None
    last_part_number: int | None = None
    last_sub_order: int = 0
    seen_chapter_ids: list[str] = field(default_factory=list)
    created_at: int = 0
    created_by: str = ""
    last_checked_at: int = 0
    last_pushed_at: int = 0
    last_error: str = ""
    consecutive_failures: int = 0

    @property
    def source_id(self) -> SourceId:
        return SourceId.from_alias(self.source) or SourceId.ZAIMANHUA

    @property
    def source_display_name(self) -> str:
        sid = SourceId.from_alias(self.source)
        return sid.display_name if sid is not None else self.source

    def effective_push_mode(self, global_default: str) -> str:
        if self.push_mode_override in ("full_chapter", "text_only"):
            return self.push_mode_override
        return global_default if global_default in ("full_chapter", "text_only") else "full_chapter"

    def record_seen_chapter(self, chapter_id: str) -> None:
        clean = (chapter_id or "").strip()
        if not clean:
            return
        if clean in self.seen_chapter_ids:
            self.seen_chapter_ids.remove(clean)
        self.seen_chapter_ids.append(clean)
        if len(self.seen_chapter_ids) > MAX_SEEN_CHAPTER_IDS:
            self.seen_chapter_ids = self.seen_chapter_ids[-MAX_SEEN_CHAPTER_IDS:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sub_id": self.sub_id,
            "umo": self.umo,
            "session_label": self.session_label,
            "bot_self_id": self.bot_self_id,
            "manga_query": self.manga_query,
            "manga_title": self.manga_title,
            "source": self.source,
            "source_name": self.source_display_name,
            "pinned_source": self.pinned_source,
            "manga_id": self.manga_id,
            "manga_url": self.manga_url,
            "cover_url": self.cover_url,
            "authors": list(self.authors),
            "enabled": self.enabled,
            "push_mode_override": self.push_mode_override,
            "last_chapter_id": self.last_chapter_id,
            "last_chapter_title": self.last_chapter_title,
            "last_chapter_number": self.last_chapter_number,
            "last_part_number": self.last_part_number,
            "last_sub_order": self.last_sub_order,
            "seen_chapter_ids": list(self.seen_chapter_ids[-MAX_SEEN_CHAPTER_IDS:]),
            "created_at": self.created_at,
            "created_by": self.created_by,
            "last_checked_at": self.last_checked_at,
            "last_pushed_at": self.last_pushed_at,
            "last_error": self.last_error,
            "consecutive_failures": self.consecutive_failures,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> SubscriptionEntry:
        pmode = str(raw.get("push_mode_override") or "inherit").strip().lower()
        if pmode not in ("inherit", "full_chapter", "text_only"):
            pmode = "inherit"
        seen_raw = raw.get("seen_chapter_ids")
        seen_list = (
            [str(x).strip() for x in seen_raw if str(x).strip()][-MAX_SEEN_CHAPTER_IDS:]
            if isinstance(seen_raw, list)
            else []
        )
        authors_raw = raw.get("authors")
        authors_list = (
            [str(x).strip() for x in authors_raw if str(x).strip()]
            if isinstance(authors_raw, list)
            else []
        )
        return cls(
            sub_id=int(raw.get("sub_id") or 0),
            umo=str(raw.get("umo") or "").strip(),
            session_label=str(raw.get("session_label") or raw.get("umo") or "").strip(),
            bot_self_id=str(raw.get("bot_self_id") or "").strip(),
            manga_query=str(raw.get("manga_query") or "").strip(),
            manga_title=str(raw.get("manga_title") or "").strip(),
            source=str(raw.get("source") or "zaimanhua").strip(),
            pinned_source=bool(raw.get("pinned_source", False)),
            manga_id=str(raw.get("manga_id") or "").strip(),
            manga_url=str(raw.get("manga_url") or "").strip(),
            cover_url=str(raw.get("cover_url") or "").strip(),
            authors=authors_list,
            enabled=bool(raw.get("enabled", True)),
            push_mode_override=pmode,
            last_chapter_id=str(raw.get("last_chapter_id") or "").strip(),
            last_chapter_title=str(raw.get("last_chapter_title") or "").strip(),
            last_chapter_number=_opt_float(raw.get("last_chapter_number")),
            last_part_number=_opt_int(raw.get("last_part_number")),
            last_sub_order=int(raw.get("last_sub_order") or 0),
            seen_chapter_ids=seen_list,
            created_at=int(raw.get("created_at") or 0),
            created_by=str(raw.get("created_by") or "").strip(),
            last_checked_at=int(raw.get("last_checked_at") or 0),
            last_pushed_at=int(raw.get("last_pushed_at") or 0),
            last_error=str(raw.get("last_error") or "").strip(),
            consecutive_failures=int(raw.get("consecutive_failures") or 0),
        )


@dataclass(slots=True)
class PushHistoryRecord:
    """订阅更新或手动测试推送历史记录。"""

    history_id: int
    sub_id: int
    umo: str
    session_label: str
    bot_self_id: str
    manga_title: str
    source: str
    manga_id: str
    chapter_id: str
    chapter_title: str
    chapter_url: str = ""
    push_mode: str = "full_chapter"
    trigger: str = "auto"  # auto | test | retry
    status: str = "success"  # success | failed
    error: str = ""
    timestamp: int = 0

    @property
    def source_display_name(self) -> str:
        sid = SourceId.from_alias(self.source)
        return sid.display_name if sid is not None else self.source

    def to_dict(self) -> dict[str, Any]:
        return {
            "history_id": self.history_id,
            "sub_id": self.sub_id,
            "umo": self.umo,
            "session_label": self.session_label,
            "bot_self_id": self.bot_self_id,
            "manga_title": self.manga_title,
            "source": self.source,
            "source_name": self.source_display_name,
            "manga_id": self.manga_id,
            "chapter_id": self.chapter_id,
            "chapter_title": self.chapter_title,
            "chapter_url": self.chapter_url,
            "push_mode": self.push_mode,
            "trigger": self.trigger,
            "status": self.status,
            "error": self.error,
            "timestamp": self.timestamp,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PushHistoryRecord:
        return cls(
            history_id=int(raw.get("history_id") or 0),
            sub_id=int(raw.get("sub_id") or 0),
            umo=str(raw.get("umo") or "").strip(),
            session_label=str(raw.get("session_label") or raw.get("umo") or "").strip(),
            bot_self_id=str(raw.get("bot_self_id") or "").strip(),
            manga_title=str(raw.get("manga_title") or "").strip(),
            source=str(raw.get("source") or "zaimanhua").strip(),
            manga_id=str(raw.get("manga_id") or "").strip(),
            chapter_id=str(raw.get("chapter_id") or "").strip(),
            chapter_title=str(raw.get("chapter_title") or "").strip(),
            chapter_url=str(raw.get("chapter_url") or "").strip(),
            push_mode=str(raw.get("push_mode") or "full_chapter").strip(),
            trigger=str(raw.get("trigger") or "auto").strip(),
            status=str(raw.get("status") or "success").strip(),
            error=str(raw.get("error") or "").strip(),
            timestamp=int(raw.get("timestamp") or 0),
        )


class SubscriptionStore:
    """线程/协程安全的漫画订阅与推送历史 JSON 持久化仓库。"""

    def __init__(self, state_path: Path) -> None:
        self._path = state_path
        self._lock = asyncio.Lock()
        self._loaded = False
        self._next_sub_id = 1
        self._next_history_id = 1
        self._subs: dict[int, SubscriptionEntry] = {}
        self._history: list[PushHistoryRecord] = []

    def _load_sync(self) -> None:
        if not self._path.exists():
            return
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict):
            return

        subs_raw = data.get("subscriptions")
        loaded_subs: dict[int, SubscriptionEntry] = {}
        max_sid = 0
        if isinstance(subs_raw, list):
            for item in subs_raw:
                if not isinstance(item, dict):
                    continue
                entry = SubscriptionEntry.from_dict(item)
                if entry.sub_id > 0 and entry.umo and entry.manga_id:
                    loaded_subs[entry.sub_id] = entry
                    if entry.sub_id > max_sid:
                        max_sid = entry.sub_id

        hist_raw = data.get("push_history")
        loaded_hist: list[PushHistoryRecord] = []
        max_hid = 0
        if isinstance(hist_raw, list):
            for item in hist_raw:
                if not isinstance(item, dict):
                    continue
                rec = PushHistoryRecord.from_dict(item)
                if rec.history_id > 0 and rec.umo:
                    loaded_hist.append(rec)
                    if rec.history_id > max_hid:
                        max_hid = rec.history_id

        self._subs = loaded_subs
        self._history = loaded_hist[-MAX_PUSH_HISTORY_RECORDS:]
        self._next_sub_id = max(int(data.get("next_sub_id") or 1), max_sid + 1)
        self._next_history_id = max(int(data.get("next_history_id") or 1), max_hid + 1)

    def _save_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "next_sub_id": self._next_sub_id,
            "next_history_id": self._next_history_id,
            "subscriptions": [self._subs[sid].to_dict() for sid in sorted(self._subs.keys())],
            "push_history": [rec.to_dict() for rec in self._history[-MAX_PUSH_HISTORY_RECORDS:]],
        }
        tmp_path = self._path.with_suffix(f".tmp.{os.getpid()}")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._path)

    async def _ensure_loaded(self) -> None:
        if not self._loaded:
            await asyncio.to_thread(self._load_sync)
            self._loaded = True

    async def list_subscriptions(
        self,
        *,
        umo: str | None = None,
        enabled_only: bool = False,
    ) -> list[SubscriptionEntry]:
        async with self._lock:
            await self._ensure_loaded()
            items = [self._subs[sid] for sid in sorted(self._subs.keys())]
            if umo:
                items = [s for s in items if s.umo == umo]
            if enabled_only:
                items = [s for s in items if s.enabled]
            return [SubscriptionEntry.from_dict(s.to_dict()) for s in items]

    async def get_subscription(self, sub_id: int) -> SubscriptionEntry | None:
        async with self._lock:
            await self._ensure_loaded()
            entry = self._subs.get(sub_id)
            return SubscriptionEntry.from_dict(entry.to_dict()) if entry else None

    async def upsert_subscription(
        self,
        entry: SubscriptionEntry,
    ) -> tuple[SubscriptionEntry, bool]:
        """新增订阅，或复用同一会话对同一 `(source, manga_id)` 的已有订阅（返回 `(saved, is_created)`）。"""
        async with self._lock:
            await self._ensure_loaded()
            now = int(time.time())
            for existing in self._subs.values():
                if (
                    existing.umo == entry.umo
                    and existing.source == entry.source
                    and existing.manga_id == entry.manga_id
                ):
                    existing.enabled = True
                    existing.manga_title = entry.manga_title or existing.manga_title
                    existing.manga_url = entry.manga_url or existing.manga_url
                    existing.cover_url = entry.cover_url or existing.cover_url
                    existing.authors = entry.authors or existing.authors
                    existing.pinned_source = entry.pinned_source
                    if entry.session_label:
                        existing.session_label = entry.session_label
                    if entry.bot_self_id:
                        existing.bot_self_id = entry.bot_self_id
                    if entry.push_mode_override != "inherit":
                        existing.push_mode_override = entry.push_mode_override
                    if entry.last_chapter_id:
                        existing.last_chapter_id = entry.last_chapter_id
                        existing.last_chapter_title = entry.last_chapter_title
                        existing.last_chapter_number = entry.last_chapter_number
                        existing.last_part_number = entry.last_part_number
                        existing.last_sub_order = entry.last_sub_order
                        existing.record_seen_chapter(entry.last_chapter_id)
                    existing.last_checked_at = now
                    existing.last_error = ""
                    existing.consecutive_failures = 0
                    await asyncio.to_thread(self._save_sync)
                    return SubscriptionEntry.from_dict(existing.to_dict()), False

            new_copy = SubscriptionEntry.from_dict(entry.to_dict())
            new_copy.sub_id = self._next_sub_id
            self._next_sub_id += 1
            if not new_copy.created_at:
                new_copy.created_at = now
            if not new_copy.last_checked_at:
                new_copy.last_checked_at = now
            if new_copy.last_chapter_id:
                new_copy.record_seen_chapter(new_copy.last_chapter_id)
            self._subs[new_copy.sub_id] = new_copy
            await asyncio.to_thread(self._save_sync)
            return SubscriptionEntry.from_dict(new_copy.to_dict()), True

    async def mutate_subscription(
        self,
        sub_id: int,
        mutator: Any,
    ) -> SubscriptionEntry | None:
        async with self._lock:
            await self._ensure_loaded()
            target = self._subs.get(sub_id)
            if target is None:
                return None
            mutator(target)
            await asyncio.to_thread(self._save_sync)
            return SubscriptionEntry.from_dict(target.to_dict())

    async def delete_subscriptions(
        self,
        sub_ids: list[int],
        *,
        umo_scope: str | None = None,
    ) -> list[SubscriptionEntry]:
        async with self._lock:
            await self._ensure_loaded()
            removed: list[SubscriptionEntry] = []
            for sid in sub_ids:
                existing = self._subs.get(sid)
                if existing is None:
                    continue
                if umo_scope and existing.umo != umo_scope:
                    continue
                removed.append(SubscriptionEntry.from_dict(existing.to_dict()))
                del self._subs[sid]
            if removed:
                await asyncio.to_thread(self._save_sync)
            return removed

    async def batch_set_enabled(
        self,
        sub_ids: list[int],
        enabled: bool,
        *,
        umo_scope: str | None = None,
    ) -> int:
        async with self._lock:
            await self._ensure_loaded()
            changed = 0
            for sid in sub_ids:
                existing = self._subs.get(sid)
                if existing is None:
                    continue
                if umo_scope and existing.umo != umo_scope:
                    continue
                if existing.enabled != enabled:
                    existing.enabled = enabled
                if enabled:
                    existing.last_error = ""
                    existing.consecutive_failures = 0
                changed += 1
            if changed:
                await asyncio.to_thread(self._save_sync)
            return changed

    async def add_history(
        self,
        record: PushHistoryRecord,
    ) -> PushHistoryRecord:
        async with self._lock:
            await self._ensure_loaded()
            rec = PushHistoryRecord.from_dict(record.to_dict())
            rec.history_id = self._next_history_id
            self._next_history_id += 1
            if not rec.timestamp:
                rec.timestamp = int(time.time())
            self._history.append(rec)
            if len(self._history) > MAX_PUSH_HISTORY_RECORDS:
                self._history = self._history[-MAX_PUSH_HISTORY_RECORDS:]
            await asyncio.to_thread(self._save_sync)
            return PushHistoryRecord.from_dict(rec.to_dict())

    async def update_history(
        self,
        history_id: int,
        *,
        status: str,
        error: str = "",
        timestamp: int | None = None,
    ) -> PushHistoryRecord | None:
        async with self._lock:
            await self._ensure_loaded()
            for rec in self._history:
                if rec.history_id == history_id:
                    rec.status = status
                    rec.error = error
                    rec.timestamp = timestamp if timestamp is not None else int(time.time())
                    await asyncio.to_thread(self._save_sync)
                    return PushHistoryRecord.from_dict(rec.to_dict())
            return None

    async def get_history(self, history_id: int) -> PushHistoryRecord | None:
        async with self._lock:
            await self._ensure_loaded()
            for rec in self._history:
                if rec.history_id == history_id:
                    return PushHistoryRecord.from_dict(rec.to_dict())
            return None

    async def list_history(
        self,
        *,
        keyword: str = "",
        status: str = "",
        sub_id: int | None = None,
        limit: int = 100,
    ) -> list[PushHistoryRecord]:
        async with self._lock:
            await self._ensure_loaded()
            kw = (keyword or "").strip().lower()
            st = (status or "").strip().lower()
            filtered: list[PushHistoryRecord] = []
            for rec in reversed(self._history):
                if sub_id is not None and rec.sub_id != sub_id:
                    continue
                if st and st != "all" and rec.status != st:
                    continue
                if kw and not (
                    kw in rec.manga_title.lower()
                    or kw in rec.chapter_title.lower()
                    or kw in rec.session_label.lower()
                    or kw in rec.umo.lower()
                ):
                    continue
                filtered.append(PushHistoryRecord.from_dict(rec.to_dict()))
                if len(filtered) >= max(1, limit):
                    break
            return filtered

    async def clear_history(self, *, status: str = "all") -> int:
        async with self._lock:
            await self._ensure_loaded()
            before = len(self._history)
            st = (status or "all").strip().lower()
            if st == "failed":
                self._history = [r for r in self._history if r.status != "failed"]
            else:
                self._history = []
            removed = before - len(self._history)
            if removed > 0:
                await asyncio.to_thread(self._save_sync)
            return removed
