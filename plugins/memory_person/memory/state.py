"""每个 scope 的摘要开关。

``scope`` 沿用 opt-in：升级到本版本时，记忆库里已经存在且不是 ``legacy:``
的 scope 自动设为启用（已导入的会话），之后新出现的会话需要
在插件配置 ``scope_enabled`` 里显式打开。

状态存在插件数据目录的 ``state.json``，配置里的 ``scope_enabled`` 优先于
文件；``legacy:`` scope 永远只读，永远不会被调度。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable

STATE_VERSION = 1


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
    ) -> None:
        self.path = Path(path)
        self.overrides: dict[str, bool] = {}
        for scope, enabled in (overrides or {}).items():
            scope = str(scope or "").strip()
            if scope and not scope.startswith("legacy:"):
                self.overrides[scope] = bool(enabled)
        self.scopes: dict[str, dict[str, Any]] = {}
        self._load()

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
        scopes = payload.get("scopes")
        if not isinstance(scopes, dict):
            return
        for scope, record in scopes.items():
            if not isinstance(scope, str) or not scope.strip():
                continue
            if scope.startswith("legacy:"):
                continue
            if not isinstance(record, dict):
                continue
            self.scopes[scope.strip()] = {
                "enabled": bool(record.get("enabled")),
                "source": str(record.get("source") or ""),
                "note": str(record.get("note") or ""),
            }

    def save(self) -> None:
        payload = {
            "version": STATE_VERSION,
            "scopes": self.scopes,
        }
        _atomic_write(
            self.path,
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        )

    def bootstrap(self, known_scopes: Iterable[str]) -> int:
        """首次看到的已导入 scope 设为启用；返回新增条数。"""
        added = 0
        for scope in known_scopes:
            scope = str(scope or "").strip()
            if not scope or scope.startswith("legacy:"):
                continue
            if scope in self.scopes:
                continue
            self.scopes[scope] = {
                "enabled": True,
                "source": "imported",
                "note": "升级时自动启用已导入会话",
            }
            added += 1
        if added:
            self.save()
        return added

    # ---------- 查询与修改 ----------

    def is_enabled(self, scope: str) -> bool:
        scope = (scope or "").strip()
        if not scope or scope.startswith("legacy:"):
            return False
        if scope in self.overrides:
            return self.overrides[scope]
        record = self.scopes.get(scope)
        return bool(record and record.get("enabled"))

    def enabled_scopes(self) -> list[str]:
        scopes = set(self.scopes) | set(self.overrides)
        return sorted(scope for scope in scopes if self.is_enabled(scope))

    def set_enabled(
        self,
        scope: str,
        enabled: bool,
        *,
        source: str = "manual",
        note: str = "",
        persist: bool = True,
    ) -> None:
        scope = (scope or "").strip()
        if not scope:
            raise ValueError("memory scope is empty")
        if scope.startswith("legacy:"):
            raise ValueError("legacy scope 只读，不能启用摘要")
        self.scopes[scope] = {
            "enabled": bool(enabled),
            "source": source,
            "note": note,
        }
        if persist:
            self.save()

    def snapshot(self) -> dict[str, Any]:
        return {
            "version": STATE_VERSION,
            "scopes": json.loads(json.dumps(self.scopes)),
            "overrides": dict(self.overrides),
        }
