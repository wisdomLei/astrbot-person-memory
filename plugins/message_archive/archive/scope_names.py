"""会话名称索引（``scope -> {name, updated_at}``）的原子读写。

索引文件位于归档数据根目录 ``<data_root>/scope_names.json``，只保存群聊
scope 的最新群名（不记录私聊对方昵称）。写入采用「同目录临时文件 + fsync +
os.replace」原子替换；只增改、不删除已有 scope。读取对缺失文件、坏 JSON 或
单条畸形记录保持容错，返回可用的名称映射。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCOPE_NAMES_FILENAME = "scope_names.json"
MAX_GROUP_NAME_CHARS = 120
MAX_SCOPE_NAME_KEY_CHARS = 512
MAX_UPDATED_AT_CHARS = 64

_LOCK_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}
_CACHE_LOCK = threading.Lock()
# 进程内缓存：resolved path -> ((mtime_ns, size), entries)。按文件签名失效，
# 避免每条消息都重读/解析 scope_names.json；写入后直接更新缓存。
_ENTRIES_CACHE: dict[
    str, tuple[tuple[int, int], dict[str, dict[str, str]]]
] = {}


def scope_names_path(data_dir: str | Path) -> Path:
    """归档数据根目录下的 ``scope_names.json`` 路径。"""
    return Path(data_dir) / SCOPE_NAMES_FILENAME


def scope_names_path_for_messages(messages_root: str | Path) -> Path:
    """由 ``messages`` 根目录推导归档数据根目录下的索引文件路径。"""
    return Path(messages_root).parent / SCOPE_NAMES_FILENAME


def sanitize_group_name(value: Any, limit: int = MAX_GROUP_NAME_CHARS) -> str:
    """清洗群名：只接受字符串，控制字符转空白、折叠空白并限长。"""
    if not isinstance(value, str):
        return ""
    chars: list[str] = []
    for char in value:
        code = ord(char)
        if code < 0x20 or code == 0x7F:
            chars.append(" ")
        else:
            chars.append(char)
    text = " ".join("".join(chars).split())
    if limit > 0 and len(text) > limit:
        text = text[:limit].rstrip()
    return text


def _lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve(strict=False))
    with _LOCK_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _cache_key(path: Path) -> str:
    return str(path.resolve(strict=False))


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _copy_entries(entries: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    return {scope: dict(item) for scope, item in entries.items()}


def _parse_entries(path: Path) -> dict[str, dict[str, str]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries: dict[str, dict[str, str]] = {}
    for scope, value in raw.items():
        if not isinstance(scope, str):
            continue
        key = scope.strip()
        if not key or len(key) > MAX_SCOPE_NAME_KEY_CHARS:
            continue
        name = ""
        updated_at = ""
        if isinstance(value, dict):
            name = sanitize_group_name(value.get("name"))
            updated_raw = value.get("updated_at")
            if isinstance(updated_raw, str):
                updated_at = updated_raw.strip()[:MAX_UPDATED_AT_CHARS]
        elif isinstance(value, str):
            name = sanitize_group_name(value)
        if not name:
            continue
        entries[key] = {"name": name, "updated_at": updated_at}
    return entries


def _remember_entries(path: Path, entries: dict[str, dict[str, str]]) -> None:
    with _CACHE_LOCK:
        _ENTRIES_CACHE[_cache_key(path)] = (
            _file_signature(path),
            _copy_entries(entries),
        )


def _read_entries(path: Path) -> dict[str, dict[str, str]]:
    """读取完整索引条目；坏文件/坏条目跳过而不抛异常。

    同一路径按 (mtime_ns, size) 记忆化，文件未变时不再读盘解析。
    """
    signature = _file_signature(path)
    if signature is None:
        with _CACHE_LOCK:
            _ENTRIES_CACHE.pop(_cache_key(path), None)
        return {}
    key = _cache_key(path)
    with _CACHE_LOCK:
        cached = _ENTRIES_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            return _copy_entries(cached[1])
    entries = _parse_entries(path)
    with _CACHE_LOCK:
        _ENTRIES_CACHE[key] = (signature, _copy_entries(entries))
    return entries


def _names_from_entries(entries: dict[str, dict[str, str]]) -> dict[str, str]:
    return {scope: item["name"] for scope, item in entries.items()}


def _iso_time(now: datetime | None) -> str:
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class ScopeNameIndex:
    """单个归档数据根目录的名称索引导航器（带进程内锁与原子写）。"""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.path = scope_names_path(self.data_dir)

    def entries(self) -> dict[str, dict[str, str]]:
        return _read_entries(self.path)

    def names(self) -> dict[str, str]:
        return _names_from_entries(self.entries())

    def name(self, scope: str) -> str:
        key = str(scope or "").strip()
        if not key:
            return ""
        return self.entries().get(key, {}).get("name", "")

    def update(
        self,
        scope: str,
        name: Any,
        *,
        now: datetime | None = None,
    ) -> bool:
        """新增或更新一个 scope 的群名；名称为空时忽略，不删除已有条目。"""
        scope_text = str(scope or "").strip()
        clean_name = sanitize_group_name(name)
        if (
            not scope_text
            or len(scope_text) > MAX_SCOPE_NAME_KEY_CHARS
            or not clean_name
        ):
            return False
        lock = _lock_for(self.path)
        with lock:
            entries = _read_entries(self.path)
            current = entries.get(scope_text)
            entry = {"name": clean_name, "updated_at": _iso_time(now)}
            if (
                current is not None
                and current.get("name") == clean_name
                and current.get("updated_at") == entry["updated_at"]
            ):
                return False
            if current is not None and current.get("name") == clean_name:
                # 名称未变化时不重写文件，避免每条消息都造成磁盘写入。
                return False
            entries[scope_text] = entry
            self._write_atomic(entries)
            _remember_entries(self.path, entries)
            return True

    def _write_atomic(self, entries: dict[str, dict[str, str]]) -> None:
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = (
            json.dumps(entries, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        )
        fd, temp_name = tempfile.mkstemp(
            prefix=".scope_names-",
            suffix=".tmp",
            dir=str(path.parent),
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, path)
        except BaseException:
            try:
                temp_path.unlink()
            except OSError:
                pass
            raise


def read_scope_names(data_dir: str | Path) -> dict[str, str]:
    """读取 ``<data_dir>/scope_names.json``，返回 ``scope -> 群名``。"""
    return ScopeNameIndex(data_dir).names()


def read_scope_names_for_messages(messages_root: str | Path) -> dict[str, str]:
    """由 ``messages`` 根目录读取归档数据根目录的名称索引。"""
    return _names_from_entries(
        _read_entries(scope_names_path_for_messages(messages_root))
    )


def read_scope_name_for_messages(messages_root: str | Path, scope: str) -> str:
    """精确读取某个 scope 在名称索引里的群名；不存在返回空串。"""
    key = str(scope or "").strip()
    if not key:
        return ""
    return _read_entries(scope_names_path_for_messages(messages_root)).get(
        key, {}
    ).get("name", "")


def backfill_scope_names(
    index: ScopeNameIndex,
    messages_root: str | Path,
    *,
    max_records: int = 20000,
    max_days_per_scope: int = 31,
    seconds: float = 2.0,
) -> int:
    """启动时从已有记录回填索引：每个 scope 取最新一天里最后的群名。

    有扫描条数/天数/耗时上限，旧记录没有 ``group_name`` 时自然跳过；索引已有
    的条目不会被删除。
    """
    from .query import iter_records, list_days, list_scopes

    root = Path(messages_root)
    if not root.is_dir():
        return 0
    started = time.monotonic()
    scanned = 0
    updated = 0
    for scope in list_scopes(root):
        days = list_days(root, scope)
        if not days:
            continue
        for day in reversed(days[-max_days_per_scope:]):
            latest = ""
            for record in iter_records(root, scope, day):
                scanned += 1
                if scanned > max_records or time.monotonic() - started > seconds:
                    break
                name = sanitize_group_name(record.get("group_name"))
                if name:
                    latest = name
            if latest:
                if index.update(scope, latest):
                    updated += 1
                break
            if scanned > max_records or time.monotonic() - started > seconds:
                break
        if scanned > max_records or time.monotonic() - started > seconds:
            break
    return updated
