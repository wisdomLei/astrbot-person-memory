"""预览 / 草稿覆盖层存储。

预览服务（``tools/preview_galaxy.py``）里的编辑、归档、删除、合并、复核、链接
以及会话开关等写操作，本质都是「草稿 / 预览态」：它们不应该污染正式记忆库
（``memory/store.py`` 维护的 markdown 记忆文件）。本模块把这些写操作记录成一份
**独立的 JSON 覆盖层（overlay）**，用原子写持久化到单独的预览数据目录，重启
预览服务后按记录重放，从而不再「只保存在内存、重启即丢失」。

设计要点（与插件现有存储风格一致，参考 ``memory/state.py``）：

- 顶层带 ``version`` 与 ``updatedAt`` 时间戳，方便后续迁移与排查；
- 文件损坏 / 不可读 / 结构非法时回退为空态并 ``logging.warning``，绝不抛出；
- 覆盖层与正式记忆库物理隔离：本模块只读写自己的文件，从不调用
  ``MemoryStore`` 的任何写方法，也不会把覆盖层写到正式 memory 目录里；
- 每条记录带 ``updated_at``，超过 TTL（默认 7 天）的记录在加载 / 保存时清理，
  避免长期堆积；TTL 可配置。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

PREVIEW_OVERLAY_VERSION = 1
# 默认 TTL：7 天。预览 / 草稿属于临时态，太久没人碰就自动过期。
DEFAULT_OVERLAY_TTL_SECONDS = 7 * 24 * 60 * 60

UTC = timezone.utc

# 允许持久化的 Entry 字段白名单（预览写操作可能改动到的可序列化字段）。
ENTRY_FIELD_KEYS = ("content", "archived", "review", "review_note", "entity_ids", "merged_into")


def _to_iso(value: datetime | None) -> str:
    """RFC3339（秒精度，UTC）；空值返回空串。"""
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: object) -> datetime | None:
    """解析 ``_to_iso`` 写出的时间戳；非法值返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _atomic_write(path: Path, text: str) -> None:
    """原子写：先写同目录临时文件再 ``os.replace``，避免半截文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".preview-", dir=str(path.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            try:
                os.remove(temp_name)
            except OSError:
                pass


class PreviewOverlayStore:
    """预览 / 草稿覆盖层：一份版本化的 JSON，原子写，带损坏降级与 TTL 清理。"""

    def __init__(
        self,
        path: str | Path,
        *,
        ttl_seconds: float | None = DEFAULT_OVERLAY_TTL_SECONDS,
        now: datetime | None = None,
        clock: Callable[[], datetime] | None = None,
        source: str | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.path = Path(path)
        self.ttl_seconds = (
            DEFAULT_OVERLAY_TTL_SECONDS if ttl_seconds is None else max(0.0, float(ttl_seconds))
        )
        self.source = str(source) if source is not None else ""
        self._clock = clock
        self._log = logger or logging.getLogger(__name__)
        self.corrupted = False
        self.version = PREVIEW_OVERLAY_VERSION
        self.updated_at = ""
        # scopes: {scope_id: {"enabled": bool | None, "updated_at": iso, "entries": {entry_id: {...}}}}
        self._scopes: dict[str, dict[str, Any]] = {}
        # createdScopes: {scope_id: {"label": str, "enabled": bool, "updated_at": iso}}
        self._created: dict[str, dict[str, Any]] = {}
        self.load()
        self.prune(now)

    # ---------- 时间 ----------

    def _now(self) -> datetime:
        moment = self._clock() if self._clock is not None else datetime.now(UTC)
        if moment is None:
            moment = datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        return moment.astimezone(UTC)

    def _stamp(self) -> str:
        return _to_iso(self._now())

    # ---------- 载入 / 落盘 ----------

    def load(self) -> None:
        self._scopes = {}
        self._created = {}
        self.corrupted = False
        if not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("覆盖层顶层不是对象")
            scopes = payload.get("scopes")
            created = payload.get("createdScopes")
            if scopes is not None and not isinstance(scopes, dict):
                raise ValueError("scopes 不是对象")
            if created is not None and not isinstance(created, dict):
                raise ValueError("createdScopes 不是对象")
        except (OSError, ValueError, json.JSONDecodeError) as exc:  # noqa: PERF203
            self.corrupted = True
            self._scopes = {}
            self._created = {}
            self._log.warning("预览覆盖层文件损坏，已回退为空态：%s (%s)", self.path, exc)
            return

        stored_source = payload.get("source")
        if (
            self.source
            and isinstance(stored_source, str)
            and stored_source
            and stored_source != self.source
        ):
            # 不同数据源（合成 / 不同快照）的覆盖层不能互相污染，直接忽略旧文件。
            self._log.warning(
                "预览覆盖层来源不匹配（%r != %r），忽略旧覆盖层：%s",
                stored_source,
                self.source,
                self.path,
            )
            self._scopes = {}
            self._created = {}
            return

        self.version = int(payload.get("version") or PREVIEW_OVERLAY_VERSION)
        self.updated_at = str(payload.get("updatedAt") or "")

        for scope_id, record in (scopes or {}).items():
            if not isinstance(scope_id, str) or not isinstance(record, dict):
                continue
            entries_raw = record.get("entries")
            clean_entries: dict[str, dict[str, Any]] = {}
            if isinstance(entries_raw, dict):
                for entry_id, override in entries_raw.items():
                    if not isinstance(entry_id, str) or not isinstance(override, dict):
                        continue
                    raw_fields = override.get("fields")
                    fields = (
                        {key: raw_fields[key] for key in ENTRY_FIELD_KEYS if key in raw_fields}
                        if isinstance(raw_fields, dict)
                        else {}
                    )
                    clean_entries[entry_id] = {
                        "fields": fields,
                        "deleted": bool(override.get("deleted")),
                        "updated_at": str(override.get("updated_at") or ""),
                        "entry_updated_at": str(override.get("entry_updated_at") or ""),
                    }
            enabled = record.get("enabled")
            enabled = enabled if isinstance(enabled, bool) else None
            if enabled is None and not clean_entries:
                continue
            self._scopes[scope_id] = {
                "enabled": enabled,
                "updated_at": str(record.get("updated_at") or ""),
                "entries": clean_entries,
            }

        for scope_id, record in (created or {}).items():
            if not isinstance(scope_id, str) or not isinstance(record, dict):
                continue
            self._created[scope_id] = {
                "label": str(record.get("label") or scope_id),
                "enabled": bool(record.get("enabled", True)),
                "updated_at": str(record.get("updated_at") or ""),
            }

    def prune(self, now: datetime | None = None) -> int:
        """清理超过 TTL 的记录；返回清理条数。``ttl_seconds<=0`` 表示不清理。"""
        if self.ttl_seconds <= 0:
            return 0
        moment = now
        if moment is None:
            moment = self._now()
        elif moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        cutoff = moment.astimezone(UTC) - timedelta(seconds=self.ttl_seconds)
        removed = 0
        for scope_id in list(self._scopes):
            record = self._scopes[scope_id]
            entries = record.get("entries") or {}
            for entry_id in list(entries):
                ts = parse_iso(entries[entry_id].get("updated_at"))
                if ts is not None and ts < cutoff:
                    del entries[entry_id]
                    removed += 1
            if entries:
                continue
            # 没有条目了：若只是 scope 开关，过期也一并清掉，避免残留空记录。
            if record.get("enabled") is None:
                del self._scopes[scope_id]
                continue
            ts = parse_iso(record.get("updated_at"))
            if ts is None or ts < cutoff:
                del self._scopes[scope_id]
                removed += 1
        for scope_id in list(self._created):
            ts = parse_iso(self._created[scope_id].get("updated_at"))
            if ts is not None and ts < cutoff:
                del self._created[scope_id]
                removed += 1
        return removed

    def save(self) -> None:
        """清理过期记录后原子写回文件；写失败只告警，不影响内存态。"""
        self.prune()
        stamp = self._stamp()
        payload = {
            "version": PREVIEW_OVERLAY_VERSION,
            "updatedAt": stamp,
            "source": self.source,
            "scopes": self._scopes,
            "createdScopes": self._created,
        }
        try:
            _atomic_write(
                self.path,
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            self.updated_at = stamp
        except OSError as exc:
            self._log.warning("预览覆盖层写入失败：%s (%s)", self.path, exc)

    # ---------- 记录写操作 ----------

    def record_entry(
        self,
        scope_id: str,
        entry_id: str,
        fields: dict[str, Any] | None = None,
        *,
        entry_updated_at: datetime | None = None,
        deleted: bool = False,
    ) -> None:
        """记录某条记忆的字段覆盖（或删除标记）。"""
        stamp = self._stamp()
        record = self._scopes.get(scope_id)
        if record is None:
            record = {"enabled": None, "updated_at": stamp, "entries": {}}
            self._scopes[scope_id] = record
        override = record["entries"].get(entry_id)
        if override is None:
            override = {"fields": {}, "deleted": False, "updated_at": stamp, "entry_updated_at": ""}
            record["entries"][entry_id] = override
        if fields:
            for key in ENTRY_FIELD_KEYS:
                if key in fields:
                    value = fields[key]
                    override["fields"][key] = list(value) if isinstance(value, list) else value
        if deleted:
            override["deleted"] = True
        if entry_updated_at is not None:
            override["entry_updated_at"] = _to_iso(entry_updated_at)
        override["updated_at"] = stamp
        record["updated_at"] = stamp
        self.save()

    def record_scope_enabled(self, scope_id: str, enabled: bool) -> None:
        stamp = self._stamp()
        record = self._scopes.get(scope_id)
        if record is None:
            record = {"enabled": None, "updated_at": stamp, "entries": {}}
            self._scopes[scope_id] = record
        record["enabled"] = bool(enabled)
        record["updated_at"] = stamp
        self.save()

    def record_created_scope(self, scope_id: str, label: str, enabled: bool = True) -> None:
        stamp = self._stamp()
        self._created[scope_id] = {
            "label": str(label or scope_id),
            "enabled": bool(enabled),
            "updated_at": stamp,
        }
        self.save()

    # ---------- 查询 ----------

    def scope_enabled(self, scope_id: str) -> bool | None:
        record = self._scopes.get(scope_id)
        return record.get("enabled") if record else None

    def entry_overrides(self, scope_id: str) -> dict[str, dict[str, Any]]:
        record = self._scopes.get(scope_id)
        return dict(record.get("entries") or {}) if record else {}

    def created_scopes(self) -> dict[str, dict[str, Any]]:
        return dict(self._created)

    def has_data(self) -> bool:
        return bool(self._scopes or self._created)

    def stats(self) -> dict[str, Any]:
        entries = sum(len(record.get("entries") or {}) for record in self._scopes.values())
        return {
            "enabled": True,
            "path": str(self.path),
            "version": self.version,
            "source": self.source,
            "scopes": len(self._scopes),
            "entries": entries,
            "createdScopes": len(self._created),
            "ttlSeconds": int(self.ttl_seconds),
            "corrupted": self.corrupted,
            "updatedAt": self.updated_at,
        }
