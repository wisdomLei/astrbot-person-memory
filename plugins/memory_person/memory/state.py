"""每个 scope 的摘要开关。

``scope`` 沿用 opt-in：**首次初始化**（``state.json`` 不存在）时把记忆库里
已经存在且不是 ``legacy:`` 的 scope 自动设为启用（已导入的会话）；
之后新出现的会话需要显式打开（插件配置 ``scope_enabled`` 或管理页开关），
不会因为新导入/新聊天自动开始摘要。

状态存在插件数据目录的 ``state.json``。配置里的 ``scope_enabled`` 作为
尚未写入 ``state.json`` 的 scope 的默认值；管理员在管理页开关后以
``state.json`` 为准并持久化。``legacy:`` scope 永远只读，永远不会被调度。
旧版管理页把开关存在宿主 KV ``memory_scopes`` 里，首次访问管理页时会
一次性迁移到状态文件（``legacy_kv_migrated`` 标记避免重复迁移）。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Iterable

from .scope import canonical_scope_key

STATE_VERSION = 1


def _synchronized(method):
    """用实例级 RLock 保护状态读写（摘要线程与管理页可能并发访问）。"""

    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".state-", dir=str(path.parent))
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


class StateStore:
    """scope 启用状态；不保存任何聊天内容。"""

    def __init__(
        self,
        path: str | Path,
        overrides: dict[str, bool] | None = None,
        *,
        scope_normalizer: Callable[[str], str] | None = None,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._normalize = scope_normalizer or canonical_scope_key
        # bootstrap 只在首次初始化（状态文件还不存在）时生效，之后新出现
        # 的 scope 保持 opt-in。
        self.initialized = self.path.is_file()
        self.legacy_kv_migrated = False
        self.overrides: dict[str, bool] = {}
        for scope, enabled in (overrides or {}).items():
            scope = self._key(scope)
            if not scope:
                continue
            # 同一逻辑 scope 的多个旧键冲突时，任一开启即视为开启。
            if scope in self.overrides:
                self.overrides[scope] = self.overrides[scope] or bool(enabled)
            else:
                self.overrides[scope] = bool(enabled)
        self.scopes: dict[str, dict[str, Any]] = {}
        self._load()

    def _key(self, scope: str) -> str:
        """把 scope 归一到稳定键；空值与 ``legacy:`` 返回空串。"""
        text = str(scope or "").strip()
        if not text or text.startswith("legacy:"):
            return ""
        try:
            normalized = str(self._normalize(text) or "").strip()
        except Exception:  # noqa: BLE001 - 规范化失败时退回原值
            normalized = text
        return normalized or text

    # ---------- 读写 ----------

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict):
            return
        self.legacy_kv_migrated = bool(payload.get("legacy_kv_migrated"))
        scopes = payload.get("scopes")
        if not isinstance(scopes, dict):
            return
        for scope, record in scopes.items():
            if not isinstance(scope, str) or not scope.strip():
                continue
            key = self._key(scope)
            if not key:
                continue
            if not isinstance(record, dict):
                continue
            entry = {
                "enabled": bool(record.get("enabled")),
                "source": str(record.get("source") or ""),
                "note": str(record.get("note") or ""),
            }
            existing = self.scopes.get(key)
            if existing is not None:
                # 旧键与稳定键并存时任一开启即开启，保留开启记录的来源。
                if existing.get("enabled") and not entry["enabled"]:
                    continue
                if entry["enabled"]:
                    entry["enabled"] = True
                elif existing.get("enabled"):
                    entry["enabled"] = True
                if not entry["source"]:
                    entry["source"] = existing.get("source", "")
                if not entry["note"]:
                    entry["note"] = existing.get("note", "")
            self.scopes[key] = entry

    @_synchronized
    def save(self) -> None:
        payload = {
            "version": STATE_VERSION,
            "legacy_kv_migrated": self.legacy_kv_migrated,
            "scopes": self.scopes,
        }
        self.initialized = True
        _atomic_write(
            self.path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    @_synchronized
    def bootstrap(self, known_scopes: Iterable[str]) -> int:
        """仅首次初始化时把已存在的导入 scope 设为启用；返回新增条数。

        状态文件已存在时不再自动启用新出现的 scope（新会话默认 opt-in）。
        """
        if self.initialized:
            return 0
        added = 0
        for scope in known_scopes:
            key = self._key(scope)
            if not key:
                continue
            if key in self.scopes or key in self.overrides:
                continue
            self.scopes[key] = {
                "enabled": True,
                "source": "imported",
                "note": "首次初始化自动启用已导入会话",
            }
            added += 1
        if added or not self.path.exists():
            self.save()
        return added

    @_synchronized
    def migrate_legacy_scopes(
        self,
        enabled_scopes: Iterable[str],
        *,
        source: str = "legacy_kv",
        note: str = "从旧版 memory_scopes 迁移",
    ) -> int:
        """把旧版管理页 KV 里开启的 scope 一次性并入状态文件。

        只在状态文件没有该 scope 记录时补入，不覆盖已有（含配置默认）状态；
        完成后写入 ``legacy_kv_migrated`` 标记，避免以后把已关闭的旧键重新打开。
        """
        if self.legacy_kv_migrated:
            return 0
        added = 0
        for scope in enabled_scopes or []:
            key = self._key(scope)
            if not key or key in self.scopes or key in self.overrides:
                continue
            self.scopes[key] = {
                "enabled": True,
                "source": source,
                "note": note,
            }
            added += 1
        self.legacy_kv_migrated = True
        self.save()
        return added

    # ---------- 查询与修改 ----------

    @_synchronized
    def is_enabled(self, scope: str) -> bool:
        key = self._key(scope)
        if not key:
            return False
        # 状态文件里的显式记录（含管理页开关）优先于配置默认值。
        record = self.scopes.get(key)
        if record is not None:
            return bool(record.get("enabled"))
        if key in self.overrides:
            return self.overrides[key]
        return False

    @_synchronized
    def enabled_scopes(self) -> list[str]:
        scopes = set(self.scopes) | set(self.overrides)
        return sorted(scope for scope in scopes if self.is_enabled(scope))

    @_synchronized
    def set_enabled(
        self,
        scope: str,
        enabled: bool,
        *,
        source: str = "manual",
        note: str = "",
        persist: bool = True,
    ) -> None:
        text = (scope or "").strip()
        if not text:
            raise ValueError("memory scope is empty")
        if text.startswith("legacy:"):
            raise ValueError("legacy scope 只读，不能启用摘要")
        key = self._key(text)
        self.scopes[key] = {
            "enabled": bool(enabled),
            "source": source,
            "note": note,
        }
        if persist:
            self.save()

    @_synchronized
    def snapshot(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "legacy_kv_migrated": self.legacy_kv_migrated,
            "scopes": json.loads(json.dumps(self.scopes)),
            "overrides": dict(self.overrides),
        }
