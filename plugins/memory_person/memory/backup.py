"""合并/去重前的备份与 undo。

布局参考作者本人的 wx-bot，后缀标明触发原因::

    <store_root>/backups/<YYYYMMDD-HHMMSS.mmm>-auto/<hex(scope)>/...
    <store_root>/backups/<...>/undo.json

``undo.json`` 记录 ``createdAt`` / ``reason`` / ``scopes``。恢复时把备份里的
scope 文件覆盖回去，并删除备份之后新出现的 entities/points/revisions/
extract 文件——merge 产生的墓碑因此会被撤销。备份绝不自动删除线上数据。
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from .store import MemoryStore, decode_scope, encode_scope

BACKUP_DIR = "backups"
_SUBDIRS = ("entities", "points", "revisions", "extract")


def _now_text(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def backup_scope(
    store: MemoryStore,
    scope: str,
    reason: str,
    *,
    suffix: str = "auto",
    now: datetime | None = None,
) -> Path:
    """把整个 scope 目录复制到 ``backups/<stamp>-<suffix>/``，返回备份目录。"""
    scope = (scope or "").strip()
    if not scope:
        raise ValueError("memory scope is empty")
    source = store.scope_path(scope)
    if not source.is_dir() and store.equivalent_scopes(scope):
        # 只有旧 scope 目录时先幂等迁移一份到当前 scope，再备份。
        store.migrate_scope(scope)
        source = store.scope_path(scope)
    if not source.is_dir():
        raise FileNotFoundError(f"scope {scope} 没有记忆目录")
    moment = _now_text(now)
    stamp = moment.strftime("%Y%m%d-%H%M%S.%f")[:19]
    directory = store.root / BACKUP_DIR / f"{stamp}-{suffix}"
    counter = 0
    while directory.exists():
        counter += 1
        directory = store.root / BACKUP_DIR / f"{stamp}-{suffix}-{counter}"
    target = directory / encode_scope(scope)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target)
    record = {
        "createdAt": moment.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "reason": reason,
        "scopes": [scope],
    }
    (directory / "undo.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return directory


def list_backups(store_root: str | Path) -> list[Path]:
    """按时间升序返回备份目录。"""
    root = Path(store_root) / BACKUP_DIR
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir() and (path / "undo.json").is_file())


def prune_backups(store_root: str | Path, keep: int) -> int:
    """只保留最近 ``keep`` 份备份；keep<=0 表示不清理。返回删除数量。"""
    if keep <= 0:
        return 0
    backups = list_backups(store_root)
    removed = 0
    for path in backups[: max(0, len(backups) - keep)]:
        shutil.rmtree(path, ignore_errors=True)
        removed += 1
    return removed


def _read_undo(backup_dir: Path) -> dict:
    path = backup_dir / "undo.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"备份缺少可读的 undo.json：{exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("scopes"), list):
        raise ValueError("undo.json 格式不正确")
    return value


def restore_backup(store: MemoryStore, backup_dir: str | Path) -> list[str]:
    """把一份备份恢复到 store，返回恢复的 scope 列表。"""
    directory = Path(backup_dir)
    record = _read_undo(directory)
    restored: list[str] = []
    for scope in record["scopes"]:
        if not isinstance(scope, str) or not scope.strip():
            continue
        scope = scope.strip()
        source = directory / encode_scope(scope)
        if not source.is_dir():
            continue
        target = store.scope_path(scope)
        target.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target, dirs_exist_ok=True)
        _remove_extra_files(source, target)
        store._bump(scope)  # noqa: SLF001 - 同包内的版本失效
        restored.append(scope)
    return restored


def _remove_extra_files(source: Path, target: Path) -> None:
    """删除备份之后才出现的记忆文件；备份里没有的子目录不动。"""
    for sub in _SUBDIRS:
        backup_sub = source / sub
        target_sub = target / sub
        if not target_sub.is_dir():
            continue
        if not backup_sub.is_dir():
            # 备份时整个子目录不存在，说明其中所有文件都是备份之后新增的。
            shutil.rmtree(target_sub, ignore_errors=True)
            continue
        keep = {
            path.relative_to(backup_sub).as_posix()
            for path in backup_sub.rglob("*")
            if path.is_file()
        }
        for path in target_sub.rglob("*"):
            if not path.is_file():
                continue
            if path.relative_to(target_sub).as_posix() not in keep:
                try:
                    path.unlink()
                except OSError:
                    pass


def undo_latest(store: MemoryStore) -> list[str]:
    """恢复最近一份备份；没有备份返回空列表。"""
    backups = list_backups(store.root)
    if not backups:
        return []
    return restore_backup(store, backups[-1])


def decode_backup_scope(name: str) -> str | None:
    """备份目录里的 scope 目录名解码（供管理页展示）。"""
    return decode_scope(name)
