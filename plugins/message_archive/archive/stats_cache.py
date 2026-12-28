"""归档统计的增量缓存（按「scope + 天文件」粒度）。

归档管理页的概览与会话列表过去每次打开都要全量解析 ``messages/`` 下的
JSONL，数据一多就会被扫描预算截断（``统计已截断``、``61865+``）。本模块
把每个 day 文件的统计结果缓存到归档根目录下的 ``stats_cache.json``：

* 每个条目记录该 day 文件的 ``size`` / ``mtime_ns`` 与解析计数
  （``records`` / ``attachments`` / ``with_attachments`` / ``latest_at``）
  以及会话标签所需的 ``label``（最新群名）与 ``sender_name``（最新入站发送者）；
* 汇总时对每个文件 ``os.stat``，``size`` + ``mtime_ns`` 与缓存一致就直接复用，
  只有不一致（或缓存缺失 / 损坏 / 版本不符）才重扫该**单个**文件并回写；
* 采集追加记录时按增量累加对应 scope/day 的计数，刚写的那天无需重扫；
* 删除 day 文件（retention / archive_prune）时同步清除对应缓存项。

缓存文件采用「同目录临时文件 + fsync + os.replace」原子替换，带版本号；
缺失、坏 JSON、旧版本、单条畸形条目都按「无缓存」处理，绝不抛异常，并在
下一次访问时自动重建。同一进程内按缓存路径共享实例与锁；同时用文件
``mtime_ns`` 判断磁盘上的缓存是否被外部改写（多进程 / 手动编辑 / 损坏），
发现变化即重新加载，因此也能自动识别缓存损坏与外部更新。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from .records import visible_attachments

STATS_CACHE_FILENAME = "stats_cache.json"
# v2：旧记录里的 kind=="emoji" 伪附件不再计入附件数/含附件消息数；提升版本号
# 让磁盘上 v1 的旧缓存整体失效并重扫，修正历史计数。
STATS_CACHE_VERSION = 2
# 采集逐条追加时只更新内存计数，落盘最多每 N 秒一次，避免每条消息都整文件
# 重写 + fsync 拖慢采集；进程内读取始终以内存为准，退出/读页时再强制落盘。
STATS_CACHE_FLUSH_SECONDS = 2.0

# 会话标签用的通用群名字段（与 web / records 保持一致的读取顺序）。
_NAME_KEYS = (
    "group_name",
    "chat_name",
    "room_name",
    "session_name",
    "conversation_name",
    "title",
)

_BOT_SENDER_NAME = "机器人"

_REGISTRY_LOCK = threading.Lock()
_INSTANCES: dict[str, "StatsCache"] = {}


def cache_path_for(messages_root: str | Path) -> Path:
    """由 ``messages`` 根目录推导归档根目录下的缓存文件路径。"""
    return Path(messages_root).parent / STATS_CACHE_FILENAME


def encode_scope_key(scope: str) -> str:
    """scope 的稳定十六进制编码（目录名同款，避免分隔符冲突）。"""
    return (scope or "").strip().encode("utf-8").hex()


def cache_key(scope: str, day: str) -> str:
    return f"{encode_scope_key(scope)}/{day}"


def record_chat_name(record: dict[str, Any]) -> str:
    """从记录里读取可读群名：顶层字段优先，其次 ``archive_event``/``extra``。"""
    for key in _NAME_KEYS:
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:120]
    for container_key in ("archive_event", "extra"):
        container = record.get(container_key)
        if isinstance(container, dict):
            for key in _NAME_KEYS:
                value = container.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:120]
    return ""


def _get_attachments(record: dict[str, Any]) -> list[Any]:
    return visible_attachments(record)


def iter_day_records(path: Path) -> Iterator[dict[str, Any]]:
    """逐行解析 JSONL，跳过坏行与非对象行（不设预算，用于缓存重建单文件）。"""
    if not path.is_file():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


def empty_entry(*, size: int = 0, mtime_ns: int = 0) -> dict[str, Any]:
    """空统计条目（0 计数）。"""
    return {
        "size": int(size),
        "mtime_ns": int(mtime_ns),
        "records": 0,
        "attachments": 0,
        "with_attachments": 0,
        "latest_at": "",
        "label": "",
        "sender_name": "",
    }


def scan_day_file(path: Path) -> dict[str, Any]:
    """完整解析一个 day 文件并统计（不读取文件大小之外的额外 IO）。"""
    entry = empty_entry()
    for record in iter_day_records(path):
        entry["records"] += 1
        attachments = _get_attachments(record)
        count = len(attachments)
        if count:
            entry["attachments"] += count
            entry["with_attachments"] += 1
        if not entry["latest_at"]:
            at = str(record.get("at") or "")
            if at:
                entry["latest_at"] = at
        name = record_chat_name(record)
        if name:
            entry["label"] = name
        if str(record.get("direction") or "").strip().lower() != "out":
            sender = str(record.get("sender_name") or "").strip()
            if sender and sender != _BOT_SENDER_NAME:
                entry["sender_name"] = sender[:80]
    return entry


def _coerce_entry(value: Any) -> dict[str, Any] | None:
    """校验并规整一个缓存条目；缺字段/类型不对的条目视为无效（返回 None）。"""
    if not isinstance(value, dict):
        return None
    try:
        size = int(value.get("size"))
        mtime_ns = int(value.get("mtime_ns"))
        records = int(value.get("records"))
        attachments = int(value.get("attachments"))
        with_attachments = int(value.get("with_attachments"))
    except (TypeError, ValueError):
        return None
    if min(size, mtime_ns, records, attachments, with_attachments) < 0:
        return None
    latest_at = value.get("latest_at")
    label = value.get("label")
    sender_name = value.get("sender_name")
    return {
        "size": size,
        "mtime_ns": mtime_ns,
        "records": records,
        "attachments": attachments,
        "with_attachments": with_attachments,
        "latest_at": latest_at if isinstance(latest_at, str) else "",
        "label": label if isinstance(label, str) else "",
        "sender_name": sender_name if isinstance(sender_name, str) else "",
    }


class StatsCache:
    """单个归档根目录的统计缓存（进程内共享、按文件 mtime 感知外部变化）。"""

    def __init__(self, cache_path: str | Path) -> None:
        self.cache_path = Path(cache_path)
        self._entries: dict[str, dict[str, Any]] = {}
        self._loaded = False
        self._disk_mtime_ns: int | None = None
        self._dirty = False
        self._last_save_monotonic = 0.0
        self._lock = threading.RLock()

    # ---- 磁盘读写 ----

    def _current_disk_mtime(self) -> int | None:
        try:
            return os.stat(self.cache_path).st_mtime_ns
        except OSError:
            return None

    def _ensure_loaded_locked(self) -> None:
        """按需（或磁盘缓存变化时）从磁盘加载；缺失/损坏/旧版本按空缓存处理。"""
        disk_mtime = self._current_disk_mtime()
        if self._loaded and disk_mtime == self._disk_mtime_ns:
            return
        self._loaded = True
        self._disk_mtime_ns = disk_mtime
        self._entries = {}
        self._dirty = False
        if disk_mtime is None:
            return
        try:
            raw = self.cache_path.read_text(encoding="utf-8-sig")
            data = json.loads(raw)
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict) or data.get("version") != STATS_CACHE_VERSION:
            return
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return
        clean: dict[str, dict[str, Any]] = {}
        for key, value in entries.items():
            if not isinstance(key, str):
                continue
            entry = _coerce_entry(value)
            if entry is not None:
                clean[key] = entry
        self._entries = clean

    def _save_locked(self) -> None:
        payload = {"version": STATS_CACHE_VERSION, "entries": self._entries}
        try:
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return
        tmp = self.cache_path.with_name(
            f"{self.cache_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.cache_path)
            self._disk_mtime_ns = self._current_disk_mtime()
            self._loaded = True
            self._dirty = False
            self._last_save_monotonic = time.monotonic()
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _maybe_flush_locked(self) -> None:
        """脏数据按固定间隔节流落盘（采集逐条追加时使用）。"""
        if not self._dirty:
            return
        if time.monotonic() - self._last_save_monotonic >= STATS_CACHE_FLUSH_SECONDS:
            self._save_locked()

    def flush(self) -> None:
        """强制把脏数据落盘（读页 / 进程退出时调用），无脏数据则跳过。"""
        with self._lock:
            self._ensure_loaded_locked()
            if self._dirty:
                self._save_locked()

    # ---- 查询 ----

    def get_cached(
        self, scope: str, day: str, *, size: int, mtime_ns: int
    ) -> dict[str, Any] | None:
        """命中（size + mtime_ns 完全一致）时返回缓存条目副本，否则 None。"""
        key = cache_key(scope, day)
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.get("size") == int(size)
                and entry.get("mtime_ns") == int(mtime_ns)
            ):
                return dict(entry)
            return None

    def get_stale(self, scope: str, day: str) -> dict[str, Any] | None:
        """即便 size/mtime 不一致也返回现有条目（用于重建保护触发时的兜底）。"""
        key = cache_key(scope, day)
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._entries.get(key)
            return dict(entry) if entry is not None else None

    # ---- 写入 ----

    def scan_and_store(
        self, scope: str, day: str, path: Path, *, size: int, mtime_ns: int
    ) -> dict[str, Any]:
        """完整重扫单个 day 文件并回写缓存，返回条目副本。"""
        entry = scan_day_file(path)
        entry["size"] = int(size)
        entry["mtime_ns"] = int(mtime_ns)
        key = cache_key(scope, day)
        with self._lock:
            self._ensure_loaded_locked()
            self._entries[key] = entry
            self._save_locked()
        return dict(entry)

    def update_after_append(
        self,
        scope: str,
        day: str,
        path: Path,
        record: dict[str, Any],
        *,
        prev_size: int,
        prev_mtime_ns: int,
    ) -> None:
        """采集追加一条记录后增量更新计数；基准不一致时退回重扫该文件。"""
        try:
            stat = os.stat(path)
        except OSError:
            return
        new_size = int(stat.st_size)
        new_mtime_ns = int(stat.st_mtime_ns)
        key = cache_key(scope, day)
        with self._lock:
            self._ensure_loaded_locked()
            entry = self._entries.get(key)
            if (
                entry is not None
                and entry.get("size") == int(prev_size)
                and entry.get("mtime_ns") == int(prev_mtime_ns)
            ):
                entry = dict(entry)
                entry["records"] = int(entry.get("records", 0)) + 1
                attachments = _get_attachments(record)
                count = len(attachments)
                if count:
                    entry["attachments"] = int(entry.get("attachments", 0)) + count
                    entry["with_attachments"] = (
                        int(entry.get("with_attachments", 0)) + 1
                    )
                if not entry.get("latest_at"):
                    at = str(record.get("at") or "")
                    if at:
                        entry["latest_at"] = at
                name = record_chat_name(record)
                if name:
                    entry["label"] = name
                if str(record.get("direction") or "").strip().lower() != "out":
                    sender = str(record.get("sender_name") or "").strip()
                    if sender and sender != _BOT_SENDER_NAME:
                        entry["sender_name"] = sender[:80]
                entry["size"] = new_size
                entry["mtime_ns"] = new_mtime_ns
                self._entries[key] = entry
                self._dirty = True
                self._maybe_flush_locked()
                return
            # 基准未知或不一致（缓存缺失、外部改动过）：重扫这一个文件。
            entry = scan_day_file(path)
            entry["size"] = new_size
            entry["mtime_ns"] = new_mtime_ns
            self._entries[key] = entry
            self._dirty = True
            self._maybe_flush_locked()

    def remove_entries(self, pairs: Any) -> int:
        """删除若干 ``(scope, day)`` 的缓存项并落盘，返回删除数量。"""
        removed = 0
        with self._lock:
            self._ensure_loaded_locked()
            for scope, day in pairs:
                key = cache_key(scope, day)
                if self._entries.pop(key, None) is not None:
                    removed += 1
            if removed:
                self._save_locked()
        return removed

    def drop_missing(self, scope: str, live_days: Any) -> int:
        """清除某 scope 下已不存在（不在 ``live_days`` 里）的缓存项。"""
        prefix = f"{encode_scope_key(scope)}/"
        live = {str(day) for day in live_days}
        removed = 0
        with self._lock:
            self._ensure_loaded_locked()
            stale = [
                key
                for key in self._entries
                if key.startswith(prefix) and key.split("/", 1)[1] not in live
            ]
            for key in stale:
                self._entries.pop(key, None)
                removed += 1
            if removed:
                self._save_locked()
        return removed


def get_stats_cache(messages_root: str | Path) -> StatsCache:
    """取得某 ``messages`` 根目录对应的进程内共享缓存实例。"""
    path = cache_path_for(messages_root)
    key = os.path.normcase(os.path.abspath(str(path)))
    with _REGISTRY_LOCK:
        instance = _INSTANCES.get(key)
        if instance is None:
            instance = StatsCache(path)
            _INSTANCES[key] = instance
        return instance


def reset_stats_cache(messages_root: str | Path) -> None:
    """丢弃进程内共享实例（测试或需要强制从磁盘重载时使用）。"""
    path = cache_path_for(messages_root)
    key = os.path.normcase(os.path.abspath(str(path)))
    with _REGISTRY_LOCK:
        _INSTANCES.pop(key, None)


__all__ = [
    "STATS_CACHE_FILENAME",
    "STATS_CACHE_VERSION",
    "StatsCache",
    "cache_path_for",
    "cache_key",
    "empty_entry",
    "get_stats_cache",
    "record_chat_name",
    "reset_stats_cache",
    "scan_day_file",
]
