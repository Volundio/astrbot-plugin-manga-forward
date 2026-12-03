"""`zmh.shadows.de5.net` 第三方静态二进制倒排索引检索客户端（紧凑内存布局 + 空闲自动卸载 + 磁盘分片生命周期清理）。

严格遵守项目红线：再漫画获取具体漫画 ID 必须使用 `https://zmh.shadows.de5.net/?needLogin=only1`
提供的静态索引资产（manifest.json + ZMHm/ZMHd/ZMHa/postings 二进制分片），绝不调用再漫画官方搜索接口。
"""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import gc
import gzip
import hashlib
import os
import re
import shutil
import struct
import sys
import time
import unicodedata
import uuid
from array import array
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qs, urlsplit

from astrbot.api import logger

from ..http_client import AsyncHttpClient
from ..models import MangaCandidate, SourceId
from ..text_utils import score_title_match, to_simplified

MANIFEST_TTL_SEC = 6 * 3600.0
MAX_RAM_POSTING_SHARDS = 4
DEFAULT_MAX_DISK_CACHE_BYTES = 30 * 1024 * 1024
_CLEAN_INDEX_TOKEN_RE = re.compile(r"[^\w\u4e00-\u9fff\u3040-\u30ff]+", re.UNICODE)


def _align4(offset: int) -> int:
    return (offset + 3) & ~3


def _maybe_gunzip(raw: bytes) -> bytes:
    if len(raw) >= 3 and raw[0] == 0x1F and raw[1] == 0x8B and raw[2] == 0x08:
        return gzip.decompress(raw)
    return raw


def _normalize_index_term(text: str) -> str:
    """对齐 `searchWorker.js` 的 `K(t)`：NFKC -> 小写 -> 仅保留字母与数字。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text).lower()
    return _CLEAN_INDEX_TOKEN_RE.sub("", s).replace("_", "")


def _extract_ngrams(term: str, n: int) -> list[str]:
    if len(term) < n:
        return []
    seen: dict[str, None] = {}
    for idx in range(len(term) - n + 1):
        seen.setdefault(term[idx : idx + n], None)
    return list(seen.keys())


def _encode_bigram_key(gram: str) -> int | None:
    if len(gram) != 2:
        return None
    c0 = ord(gram[0])
    c1 = ord(gram[1])
    if c0 > 0xFFFF or c1 > 0xFFFF:
        return None
    return (c0 << 16) | c1


def _decode_str_from_pool(pool: memoryview, offsets: array[int], idx: int) -> str:
    start = offsets[idx]
    end = offsets[idx + 1]
    if end <= start:
        return ""
    return bytes(pool[start:end]).decode("utf-8", errors="replace")


@dataclass(slots=True)
class _MetaShard:
    """紧凑元数据分片（已剥离无需驻留内存的封面 URL 池与冗余 ID 列表，降低约 45% 内存占用）。"""

    count: int
    sep: str
    titles_offsets: array[int]
    titles_pool: bytes
    author_ids_offsets: array[int]
    author_ids_pool: array[int]
    aliases_offsets: array[int]
    aliases_pool: bytes


@dataclass(slots=True)
class _NgramDict:
    version: int
    n: int
    keys: array[int]
    shard_ids: array[int]
    offsets: array[int]
    lengths: array[int]
    dfs: array[int]


@dataclass(slots=True)
class _LoadedIndex:
    origin: str
    loaded_at: float
    total_count: int
    meta_sep: str
    meta_shard_docs: int
    meta_shards: list[_MetaShard]
    shard_end_offsets: list[int]
    doc_ids: array[int]
    doc_flags: bytearray
    author_by_id: dict[int, str]
    ngram_dict: _NgramDict
    index_assets: list[dict[str, Any]]
    posting_shards: OrderedDict[int, bytes]


_T = TypeVar("_T")


def _unpack_u32_array(buf: bytes, offset: int, count: int) -> array[int]:
    end = offset + count * 4
    if offset < 0 or count < 0 or end > len(buf):
        raise ValueError("二进制 u32 数组越界")
    arr = array("I")
    arr.frombytes(buf[offset:end])
    if arr.itemsize != 4:  # pragma: no cover
        arr = array("I", struct.unpack_from(f"<{count}I", buf, offset))
    elif sys.byteorder != "little":  # pragma: no cover
        arr.byteswap()
    return arr


def _unpack_u16_array(buf: bytes, offset: int, count: int) -> array[int]:
    end = offset + count * 2
    if offset < 0 or count < 0 or end > len(buf):
        raise ValueError("二进制 u16 数组越界")
    arr = array("H")
    arr.frombytes(buf[offset:end])
    if sys.byteorder != "little":  # pragma: no cover
        arr.byteswap()
    return arr


def parse_meta_shard_bytes(raw: bytes) -> tuple[_MetaShard, array[int], bytes]:
    """解析 `ZMHm` v5 二进制分片，返回 `(紧凑分片对象, C紧凑doc_ids数组, flags字节串)`。"""
    buf = _maybe_gunzip(raw)
    if len(buf) < 20 or buf[:4] != b"ZMHm":
        raise ValueError("ZMHm 分片魔数校验失败")
    version, sep_code, count, tag_word_count, cover_base_count = struct.unpack_from(
        "<HHIII", buf, 4
    )
    if version != 5:
        raise ValueError(f"不支持的 ZMHm 分片版本: {version}")

    pos = 20
    ids = array("I")
    acc_id = 0
    buf_len = len(buf)
    for _ in range(count):
        shift = 0
        delta = 0
        while True:
            if pos >= buf_len:
                raise ValueError("ZMHm ids varint 越界")
            b = buf[pos]
            pos += 1
            delta |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                break
            shift += 7
            if shift > 28:
                raise ValueError("ZMHm ids varint 过长")
        acc_id += delta
        ids.append(acc_id)

    pos = _align4(pos)
    pos += count * tag_word_count * 4
    if pos + count > buf_len:
        raise ValueError("ZMHm flags 越界")
    flags = buf[pos : pos + count]
    pos = _align4(pos + count)

    def _read_pool(item_count: int) -> tuple[array[int], bytes]:
        nonlocal pos
        offs = _unpack_u32_array(buf, pos, item_count + 1)
        pos += (item_count + 1) * 4
        byte_len = offs[item_count] if item_count >= 0 else 0
        if pos + byte_len > buf_len:
            raise ValueError("ZMHm 字符串池越界")
        pool_bytes = buf[pos : pos + byte_len]
        pos = _align4(pos + byte_len)
        return offs, pool_bytes

    def _skip_pool(item_count: int) -> None:
        nonlocal pos
        if pos + (item_count + 1) * 4 > buf_len:
            raise ValueError("ZMHm 偏移表越界")
        last_off = struct.unpack_from("<I", buf, pos + item_count * 4)[0]
        pos += (item_count + 1) * 4
        if pos + last_off > buf_len:
            raise ValueError("ZMHm 跳过池越界")
        pos = _align4(pos + last_off)

    titles_offs, titles_pool = _read_pool(count)
    # 封面路径在合并转发正文中无需使用，跳过加载以显著节省常驻内存
    _skip_pool(cover_base_count)
    if cover_base_count <= 255:
        pos = _align4(pos + count)
    else:
        pos = _align4(pos + count * 2)
    _skip_pool(count)

    author_ids_offs = _unpack_u32_array(buf, pos, count + 1)
    pos += (count + 1) * 4
    authors_byte_len = author_ids_offs[count]
    author_ids_pool = _unpack_u16_array(buf, pos, authors_byte_len >> 1)
    pos = _align4(pos + authors_byte_len)

    aliases_offs, aliases_pool = _read_pool(count)

    shard = _MetaShard(
        count=count,
        sep=chr(sep_code) if sep_code else " ",
        titles_offsets=titles_offs,
        titles_pool=titles_pool,
        author_ids_offsets=author_ids_offs,
        author_ids_pool=author_ids_pool,
        aliases_offsets=aliases_offs,
        aliases_pool=aliases_pool,
    )
    return shard, ids, flags


def parse_authors_dict_bytes(raw: bytes) -> dict[int, str]:
    """解析 `ZMHa` v1 作者词典。"""
    buf = _maybe_gunzip(raw)
    if len(buf) < 16 or buf[:4] != b"ZMHa":
        raise ValueError("ZMHa 词典魔数校验失败")
    version = struct.unpack_from("<H", buf, 4)[0]
    if version != 1:
        raise ValueError(f"不支持的 ZMHa 版本: {version}")
    count = struct.unpack_from("<I", buf, 8)[0]
    pos = 16
    ids = _unpack_u16_array(buf, pos, count)
    pos = _align4(pos + count * 2)
    offs = _unpack_u32_array(buf, pos, count + 1)
    pos += (count + 1) * 4
    pool_len = offs[count]
    if pos + pool_len > len(buf):
        raise ValueError("ZMHa 字符串池越界")
    pool = memoryview(buf)[pos : pos + pool_len]

    mapping: dict[int, str] = {}
    for i in range(count):
        name = _decode_str_from_pool(pool, offs, i)
        if name:
            mapping[ids[i]] = name
    return mapping


def parse_ngram_dict_bytes(raw: bytes) -> _NgramDict:
    """解析 `ZMHd` v2/v3 2-gram 倒排词典。"""
    buf = _maybe_gunzip(raw)
    if len(buf) < 16 or buf[:4] != b"ZMHd":
        raise ValueError("ZMHd 词典魔数校验失败")
    version, n, count = struct.unpack_from("<HHI", buf, 4)
    pos = 16
    keys = _unpack_u32_array(buf, pos, count)
    pos += count * 4

    if version == 2:
        shard_ids = _unpack_u32_array(buf, pos, count)
        pos += count * 4
        offsets = _unpack_u32_array(buf, pos, count)
        pos += count * 4
        lengths = _unpack_u32_array(buf, pos, count)
        pos += count * 4
        dfs = _unpack_u32_array(buf, pos, count)
        return _NgramDict(version, n, keys, shard_ids, offsets, lengths, dfs)

    if version == 3:
        if pos + count > len(buf):
            raise ValueError("ZMHd 分片号表越界")
        raw_shards = buf[pos : pos + count]
        shard_ids = array("I", (b for b in raw_shards))
        pos = _align4(pos + count)
        offsets = _unpack_u32_array(buf, pos, count)
        pos += count * 4
        lengths = array("I", _unpack_u16_array(buf, pos, count))
        pos += count * 2
        dfs = array("I", _unpack_u16_array(buf, pos, count))
        return _NgramDict(version, n, keys, shard_ids, offsets, lengths, dfs)

    raise ValueError(f"不支持的 ZMHd 版本: {version}")


def decode_postings(shard_buf: bytes, offset: int, length: int) -> list[int]:
    """解码倒排链差分 varint 文档序号（初始基准为 -1，与 `searchWorker.js` `Nt` 一致）。"""
    end = offset + length
    if offset < 0 or length < 0 or end > len(shard_buf):
        raise ValueError("倒排链偏移越界")
    pos = offset
    doc_idx = -1
    out: list[int] = []
    while pos < end:
        shift = 0
        delta = 0
        while True:
            if pos >= end:
                raise ValueError("倒排链 varint 越界")
            b = shard_buf[pos]
            pos += 1
            delta |= (b & 0x7F) << shift
            if (b & 0x80) == 0:
                break
            shift += 7
            if shift > 28:
                raise ValueError("倒排链 varint 过长")
        doc_idx += delta
        out.append(doc_idx)
    return out


def _validate_postings_shard_bytes(raw: bytes, expected_bytes: int | None = None) -> bytes:
    if not raw and expected_bytes != 0:
        raise ValueError("倒排索引分片内容为空")
    head_lower = raw[:64].lstrip().lower()
    if head_lower.startswith((b"<!doctype html", b"<html")):
        raise ValueError("倒排索引分片响应为 HTML 错误页")
    return raw


class ZmhShadowSearchClient:
    """`zmh.shadows.de5.net` 离线二进制索引客户端（支持内存空闲卸载与磁盘缓存过期/容量清理）。"""

    def __init__(self, cache_dir: Path, http: AsyncHttpClient) -> None:
        self._cache_dir = cache_dir
        self._http = http
        self._index_lock = asyncio.Lock()
        self._shard_lock = asyncio.Lock()
        self._loaded: _LoadedIndex | None = None
        self._last_access_ts: float = 0.0
        self._active_searches: int = 0

    @property
    def is_index_loaded(self) -> bool:
        return self._loaded is not None

    @staticmethod
    def parse_site_url(site_url: str) -> tuple[str, str | None]:
        raw = (site_url or "https://zmh.shadows.de5.net/?needLogin=only1").strip()
        if not raw.startswith(("http://", "https://")):
            raw = f"https://{raw}"
        parts = urlsplit(raw)
        origin = f"{parts.scheme}://{parts.netloc}"
        qs = parse_qs(parts.query)
        nl_vals = qs.get("needLogin")
        nl = nl_vals[0] if nl_vals and nl_vals[0] in ("any", "only0", "only1") else None
        return origin, nl

    async def _fetch_asset_parsed(
        self,
        origin: str,
        asset_info: dict[str, Any],
        parser: Callable[[bytes], _T],
    ) -> _T:
        sha256_hex = str(asset_info.get("sha256") or "").strip().lower()
        rel_path = str(asset_info.get("path") or "").lstrip("/")
        if not rel_path:
            raise ValueError("manifest 资产缺少 path")

        if sha256_hex:
            cache_file = self._cache_dir / f"{sha256_hex}.bin"
            if cache_file.exists():
                try:
                    cached_bytes = await asyncio.to_thread(self._read_and_touch_sync, cache_file)
                    return parser(cached_bytes)
                except Exception:
                    await asyncio.to_thread(self._unlink_quiet_sync, cache_file)

        last_err: Exception | None = None
        for attempt in range(3):
            try:
                resp = await self._http.get(
                    f"{origin}/{rel_path}",
                    headers={"Referer": f"{origin}/"},
                    timeout_sec=35.0,
                    max_bytes=16 * 1024 * 1024,
                )
                if resp.status == 200:
                    decompressed = _maybe_gunzip(resp.body)
                    parsed = parser(decompressed)
                    if sha256_hex:
                        raw_hash = hashlib.sha256(resp.body).hexdigest().lower()
                        dec_hash = hashlib.sha256(decompressed).hexdigest().lower()
                        if sha256_hex not in (raw_hash, dec_hash):
                            logger.debug(
                                f"索引分片哈希提示 ({rel_path}): expected={sha256_hex[:12]}, got={dec_hash[:12]}"
                            )
                        await asyncio.to_thread(
                            self._write_cache_file_sync, sha256_hex, decompressed
                        )
                    return parsed
                last_err = RuntimeError(f"拉取再漫画索引分片失败 ({rel_path}): HTTP {resp.status}")
            except Exception as exc:
                last_err = exc
            if attempt < 2:
                await asyncio.sleep(0.6 * (attempt + 1))

        assert last_err is not None
        raise last_err

    async def _fetch_asset_cached(self, origin: str, asset_info: dict[str, Any]) -> bytes:
        raw_exp = asset_info.get("bytes")
        exp_bytes = int(raw_exp) if isinstance(raw_exp, int) else None
        return await self._fetch_asset_parsed(
            origin,
            asset_info,
            lambda b: _validate_postings_shard_bytes(b, exp_bytes),
        )

    @staticmethod
    def _unlink_quiet_sync(path: Path) -> None:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)

    @staticmethod
    def _read_and_touch_sync(path: Path) -> bytes:
        data = path.read_bytes()
        try:
            os.utime(path, None)
        except OSError:
            pass
        return data

    def _write_cache_file_sync(self, sha256_hex: str, content: bytes) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        target = self._cache_dir / f"{sha256_hex}.bin"
        tmp = self._cache_dir / f"{sha256_hex}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            tmp.write_bytes(content)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)

    def _prune_stale_cache_sync(
        self, valid_hashes: set[str], *, has_active_writes: bool = False
    ) -> None:
        if not self._cache_dir.exists():
            return
        now = time.time()
        for entry in list(self._cache_dir.iterdir()):
            if entry.suffix in (".tmp", ".part"):
                if has_active_writes:
                    try:
                        if (now - entry.stat().st_mtime) < 60.0:
                            continue
                    except OSError:
                        continue
                entry.unlink(missing_ok=True)
            elif entry.suffix == ".bin" and entry.stem.lower() not in valid_hashes:
                entry.unlink(missing_ok=True)

    async def run_maintenance(
        self,
        *,
        idle_unload_sec: float = 600.0,
        disk_max_age_sec: float = 72 * 3600.0,
        disk_max_bytes: int = DEFAULT_MAX_DISK_CACHE_BYTES,
        source_enabled: bool = True,
    ) -> tuple[bool, int]:
        """执行内存索引空闲卸载与磁盘分片垃圾/过期清理，返回 `(是否释放内存索引, 清理磁盘文件数)`。"""
        evicted_ram = False
        async with self._index_lock:
            now_mono = time.monotonic()
            is_busy = self._active_searches > 0
            should_unload = not source_enabled or (
                not is_busy and (now_mono - self._last_access_ts) >= idle_unload_sec
            )
            if self._loaded is not None and should_unload:
                # 仅解除实例引用，不原地清空列表/字典，避免进行中的 search() 协程发生 IndexError
                self._loaded = None
                evicted_ram = True

            if not is_busy:
                async with self._shard_lock:
                    removed_files = await asyncio.to_thread(
                        self._cleanup_disk_cache_sync,
                        disk_max_age_sec=disk_max_age_sec,
                        disk_max_bytes=disk_max_bytes,
                        wipe_all=not source_enabled,
                        has_active_writes=False,
                    )
            else:
                removed_files = await asyncio.to_thread(
                    self._cleanup_disk_cache_sync,
                    disk_max_age_sec=disk_max_age_sec,
                    disk_max_bytes=disk_max_bytes,
                    wipe_all=False,
                    has_active_writes=True,
                )

        if evicted_ram:
            gc.collect()
            logger.debug("再漫画离线索引因空闲超时已从内存卸载（保留本地分片按需秒级重载）。")

        return evicted_ram, removed_files

    def _cleanup_disk_cache_sync(
        self,
        *,
        disk_max_age_sec: float,
        disk_max_bytes: int,
        wipe_all: bool,
        has_active_writes: bool = False,
    ) -> int:
        if not self._cache_dir.exists():
            return 0
        if wipe_all:
            count = sum(1 for _ in self._cache_dir.iterdir())
            shutil.rmtree(self._cache_dir, ignore_errors=True)
            return count

        now = time.time()
        removed = 0
        kept_bins: list[tuple[float, int, Path]] = []

        for entry in list(self._cache_dir.iterdir()):
            if not entry.is_file():
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
                continue
            if entry.suffix != ".bin":
                if has_active_writes:
                    try:
                        if (now - entry.stat().st_mtime) < 60.0:
                            continue
                    except OSError:
                        continue
                entry.unlink(missing_ok=True)
                removed += 1
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            if (now - st.st_mtime) >= disk_max_age_sec:
                entry.unlink(missing_ok=True)
                removed += 1
            else:
                kept_bins.append((st.st_mtime, st.st_size, entry))

        # 若缓存目录总大小超过预算，按最久未访问 (LRU) 淘汰旧分片
        total_bytes = sum(sz for _, sz, _ in kept_bins)
        if total_bytes > disk_max_bytes:
            kept_bins.sort(key=lambda item: item[0])
            for _, sz, fpath in kept_bins:
                if total_bytes <= disk_max_bytes:
                    break
                fpath.unlink(missing_ok=True)
                total_bytes -= sz
                removed += 1

        try:
            if not any(self._cache_dir.iterdir()):
                self._cache_dir.rmdir()
        except OSError:
            pass
        return removed

    async def _ensure_index(self, origin: str) -> _LoadedIndex:
        now = time.monotonic()
        self._last_access_ts = now
        if (
            self._loaded is not None
            and self._loaded.origin == origin
            and (now - self._loaded.loaded_at) < MANIFEST_TTL_SEC
        ):
            return self._loaded

        async with self._index_lock:
            now = time.monotonic()
            self._last_access_ts = now
            if (
                self._loaded is not None
                and self._loaded.origin == origin
                and (now - self._loaded.loaded_at) < MANIFEST_TTL_SEC
            ):
                return self._loaded

            manifest_resp = None
            last_m_err: Exception | None = None
            for attempt in range(3):
                try:
                    manifest_resp = await self._http.get(
                        f"{origin}/assets/manifest.json",
                        headers={"Referer": f"{origin}/", "Cache-Control": "no-cache"},
                        timeout_sec=25.0,
                    )
                    if manifest_resp.status == 200:
                        break
                    last_m_err = RuntimeError(
                        f"请求再漫画搜索站 manifest.json 失败: HTTP {manifest_resp.status}"
                    )
                except Exception as exc:
                    last_m_err = exc
                if attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))

            if manifest_resp is None or manifest_resp.status != 200:
                if self._loaded is not None and self._loaded.origin == origin:
                    logger.warning(
                        f"刷新再漫画索引 manifest 异常，降级沿用已加载缓存索引：{last_m_err}"
                    )
                    return self._loaded
                assert last_m_err is not None
                raise last_m_err

            manifest = manifest_resp.json()
            stats = manifest.get("stats") or {}
            assets = manifest.get("assets") or {}
            total_count = int(stats.get("count") or 0)
            meta_shard_docs = int(stats.get("metaShardDocs") or total_count or 1)

            meta_assets: list[dict[str, Any]] = assets.get("metaShards") or (
                [assets["meta"]] if assets.get("meta") else []
            )
            index_assets: list[dict[str, Any]] = assets.get("indexShards") or (
                [assets["index"]] if assets.get("index") else []
            )
            if not meta_assets or not index_assets:
                raise RuntimeError("再漫画搜索站 manifest 缺少 metaShards 或 indexShards")

            valid_hashes: set[str] = set()
            for item in [assets.get("authors"), assets.get("dict"), *meta_assets, *index_assets]:
                if isinstance(item, dict) and item.get("sha256"):
                    valid_hashes.add(str(item["sha256"]).lower())

            sem = asyncio.Semaphore(4)

            async def _dl_parsed(info: dict[str, Any], parser: Callable[[bytes], _T]) -> _T:
                async with sem:
                    return await self._fetch_asset_parsed(origin, info, parser)

            author_map, ngram_dict = await asyncio.gather(
                _dl_parsed(assets["authors"], parse_authors_dict_bytes),
                _dl_parsed(assets["dict"], parse_ngram_dict_bytes),
            )

            # 并发校验并解析 meta 分片，避免损坏载荷写入缓存，且解析后不保留原始字节
            parsed_shards: list[_MetaShard] = []
            shard_end_offsets: list[int] = []
            doc_ids = array("I")
            doc_flags = bytearray()
            meta_sep = " "

            parsed_meta_list = await asyncio.gather(
                *(_dl_parsed(m, parse_meta_shard_bytes) for m in meta_assets)
            )
            running_docs = 0
            for sh, sh_ids, sh_flags in parsed_meta_list:
                if sh.sep:
                    meta_sep = sh.sep
                doc_ids.extend(sh_ids)
                doc_flags.extend(sh_flags)
                parsed_shards.append(sh)
                running_docs += sh.count
                shard_end_offsets.append(running_docs)
            del parsed_meta_list

            await asyncio.to_thread(
                self._prune_stale_cache_sync,
                valid_hashes,
                has_active_writes=(self._active_searches > 1),
            )

            self._loaded = _LoadedIndex(
                origin=origin,
                loaded_at=time.monotonic(),
                total_count=len(doc_ids),
                meta_sep=meta_sep,
                meta_shard_docs=max(
                    1, parsed_shards[0].count if parsed_shards else meta_shard_docs
                ),
                meta_shards=parsed_shards,
                shard_end_offsets=shard_end_offsets,
                doc_ids=doc_ids,
                doc_flags=doc_flags,
                author_by_id=author_map,
                ngram_dict=ngram_dict,
                index_assets=index_assets,
                posting_shards=OrderedDict(),
            )
            logger.info(
                f"再漫画离线索引就绪 ({origin})：共收录 {len(doc_ids)} 部漫画，"
                f"{len(parsed_shards)} 个紧凑分片。"
            )
            return self._loaded

    async def _get_posting_shard(self, idx: _LoadedIndex, sid: int) -> bytes | None:
        if sid < 0 or sid >= len(idx.index_assets):
            return None
        if sid in idx.posting_shards:
            idx.posting_shards.move_to_end(sid)
            return idx.posting_shards[sid]

        async with self._shard_lock:
            if sid in idx.posting_shards:
                idx.posting_shards.move_to_end(sid)
                return idx.posting_shards[sid]
            data = await self._fetch_asset_cached(idx.origin, idx.index_assets[sid])
            idx.posting_shards[sid] = data
            idx.posting_shards.move_to_end(sid)
            # 严格限制常驻内存中的倒排分片数量（最多 4 个 ≈ 1MB），超出按 LRU 移出内存
            while len(idx.posting_shards) > MAX_RAM_POSTING_SHARDS:
                idx.posting_shards.popitem(last=False)
            return data

    @staticmethod
    def _doc_matches_need_login(flags_byte: int, need_login_filter: str) -> bool:
        if need_login_filter == "any":
            return True
        is_need_login = (flags_byte & 4) != 0
        if need_login_filter == "only1":
            return is_need_login
        if need_login_filter == "only0":
            return not is_need_login
        return True

    @staticmethod
    def _locate_doc_in_shards(idx: _LoadedIndex, doc_pos: int) -> tuple[_MetaShard, int]:
        shard_no = bisect.bisect_right(idx.shard_end_offsets, doc_pos)
        if shard_no >= len(idx.meta_shards):
            raise IndexError(f"文档偏移越界: {doc_pos}")
        base_pos = idx.shard_end_offsets[shard_no - 1] if shard_no > 0 else 0
        local_idx = doc_pos - base_pos
        return idx.meta_shards[shard_no], local_idx

    @classmethod
    def _extract_doc_candidate(cls, idx: _LoadedIndex, doc_pos: int) -> MangaCandidate:
        sh, local_idx = cls._locate_doc_in_shards(idx, doc_pos)

        title = _decode_str_from_pool(memoryview(sh.titles_pool), sh.titles_offsets, local_idx)
        aliases_raw = _decode_str_from_pool(
            memoryview(sh.aliases_pool), sh.aliases_offsets, local_idx
        )
        aliases = [a for a in aliases_raw.split(idx.meta_sep) if a] if aliases_raw else []

        a_start = sh.author_ids_offsets[local_idx] >> 1
        a_end = sh.author_ids_offsets[local_idx + 1] >> 1
        authors = [
            idx.author_by_id[aid]
            for aid in sh.author_ids_pool[a_start:a_end]
            if aid in idx.author_by_id
        ]

        f_byte = idx.doc_flags[doc_pos]
        manga_id = str(idx.doc_ids[doc_pos])
        return MangaCandidate(
            source=SourceId.ZAIMANHUA,
            manga_id=manga_id,
            title=title,
            aliases=aliases,
            authors=authors,
            need_login=(f_byte & 4) != 0,
            url=f"https://manhua.zaimanhua.com/details/{manga_id}",
            extra={
                "hidden": (f_byte & 1) != 0,
                "is_hide_chapter": (f_byte & 2) != 0,
                "is_lock": (f_byte & 8) != 0,
            },
        )

    async def search(
        self,
        keyword: str,
        *,
        site_url: str,
        need_login_filter: str = "any",
        limit: int = 15,
        min_score: float = 0.35,
    ) -> list[MangaCandidate]:
        """在 `zmh.shadows.de5.net` 索引中检索漫画并返回高置信度候选列表。"""
        origin, _ = self.parse_site_url(site_url)
        self._active_searches += 1
        try:
            idx = await self._ensure_index(origin)
            self._last_access_ts = time.monotonic()

            raw_variants = [keyword.strip()]
            simp_kw = to_simplified(keyword).strip()
            if simp_kw and simp_kw not in raw_variants:
                raw_variants.append(simp_kw)

            recalled_docs: set[int] = set()
            for variant in raw_variants:
                tokens = [
                    _normalize_index_term(tok)
                    for tok in variant.split()
                    if _normalize_index_term(tok)
                ]
                if not tokens:
                    continue

                short_tokens = [t for t in tokens if len(t) < idx.ngram_dict.n]
                long_tokens = [t for t in tokens if len(t) >= idx.ngram_dict.n]

                if long_tokens:
                    matched_tok_pairs: list[tuple[str, list[int]]] = []
                    for tok in long_tokens:
                        grams = _extract_ngrams(tok, idx.ngram_dict.n)
                        d_indices: list[int] = []
                        for g in grams:
                            key = _encode_bigram_key(g)
                            if key is None:
                                continue
                            pos = bisect.bisect_left(idx.ngram_dict.keys, key)
                            if pos < len(idx.ngram_dict.keys) and idx.ngram_dict.keys[pos] == key:
                                d_indices.append(pos)
                        if d_indices:
                            matched_tok_pairs.append((tok, d_indices))

                    token_doc_sets: list[set[int]] = []
                    for tok, d_indices in matched_tok_pairs:
                        grams_count = max(1, len(_extract_ngrams(tok, idx.ngram_dict.n)))
                        min_hits = min(len(d_indices), max(1, int((grams_count * 0.6) + 0.9999)))
                        hit_counts: dict[int, int] = {}
                        for di in d_indices:
                            sid = idx.ngram_dict.shard_ids[di]
                            shard_buf = await self._get_posting_shard(idx, sid)
                            if shard_buf is None:
                                continue
                            off = idx.ngram_dict.offsets[di]
                            ln = idx.ngram_dict.lengths[di]
                            for doc_pos in decode_postings(shard_buf, off, ln):
                                if 0 <= doc_pos < idx.total_count and self._doc_matches_need_login(
                                    idx.doc_flags[doc_pos], need_login_filter
                                ):
                                    hit_counts[doc_pos] = hit_counts.get(doc_pos, 0) + 1
                        matched_for_tok = {d for d, cnt in hit_counts.items() if cnt >= min_hits}
                        token_doc_sets.append(matched_for_tok)

                    if token_doc_sets:
                        intersected = set.intersection(*token_doc_sets)
                        recalled_docs.update(intersected)

                if short_tokens and not long_tokens:
                    for doc_pos in range(idx.total_count):
                        if not self._doc_matches_need_login(
                            idx.doc_flags[doc_pos], need_login_filter
                        ):
                            continue
                        sh, local_idx = self._locate_doc_in_shards(idx, doc_pos)
                        t_str = _decode_str_from_pool(
                            memoryview(sh.titles_pool), sh.titles_offsets, local_idx
                        )
                        norm_title = _normalize_index_term(t_str)
                        if all(st in norm_title for st in short_tokens):
                            recalled_docs.add(doc_pos)
                            continue
                        a_str = _decode_str_from_pool(
                            memoryview(sh.aliases_pool), sh.aliases_offsets, local_idx
                        )
                        if a_str:
                            norm_alias = _normalize_index_term(a_str)
                            if all(st in norm_alias for st in short_tokens):
                                recalled_docs.add(doc_pos)

            scored: list[MangaCandidate] = []
            for doc_pos in recalled_docs:
                cand = self._extract_doc_candidate(idx, doc_pos)
                extra_terms = [*cand.aliases, *cand.authors] if min_score < 0.35 else cand.aliases
                cand.match_score = score_title_match(keyword, cand.title, extra_terms)
                if cand.match_score >= min_score:
                    scored.append(cand)

            scored.sort(
                key=lambda c: (
                    round(c.match_score, 4),
                    int(c.manga_id) if c.manga_id.isdigit() else 0,
                ),
                reverse=True,
            )
            return scored[: max(1, limit)]
        finally:
            self._active_searches = max(0, self._active_searches - 1)
            self._last_access_ts = time.monotonic()
