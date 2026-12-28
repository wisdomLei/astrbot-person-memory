"""归档保留策略：按天清理过期消息与未被引用的过期媒体。

默认永久保留（``retention_days=0``）；开启后由管理员命令或 CLI 执行，
默认 dry-run，只有显式 ``dry_run=False`` / ``--apply`` 才删除文件。
删除范围仅限归档自身数据目录下的 ``messages/`` 与 ``media/``，不触碰
归档根目录之外的任意目录或路径（未知子目录只读忽略）。
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterable

from .store import decode_scope
from .stats_cache import get_stats_cache

_DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


def _is_inside(root: Path, path: Path) -> bool:
    try:
        root_resolved = root.resolve()
        target_resolved = path.resolve()
    except OSError:
        return False
    return target_resolved == root_resolved or root_resolved in target_resolved.parents


def _cutoff_date(now: datetime | None, retention_days: int) -> date:
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.date() - timedelta(days=max(0, int(retention_days)))


def _iter_message_files(messages_root: Path) -> Iterable[tuple[str, Path]]:
    """产出 ``(day, path)``：只认合法 scope 目录下的 ``YYYY-MM-DD.jsonl``。"""
    if not messages_root.is_dir():
        return
    try:
        scope_dirs = sorted(
            (item for item in messages_root.iterdir() if item.is_dir()),
            key=lambda item: item.name,
        )
    except OSError:
        return
    for scope_dir in scope_dirs:
        if decode_scope(scope_dir.name) is None:
            continue
        try:
            files = sorted(scope_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            continue
        for path in files:
            if not path.is_file() or not _DAY_FILE.match(path.name):
                continue
            yield path.stem, path


def _referenced_media(
    messages_root: Path, *, excluded: set[Path]
) -> tuple[set[str], set[str]]:
    """扫描保留的消息记录，收集被引用的 archive_path 与 archive_sha256。"""
    paths: set[str] = set()
    shas: set[str] = set()
    for _day, path in _iter_message_files(messages_root):
        if path in excluded:
            continue
        try:
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                attachments = record.get("attachments")
                if not isinstance(attachments, list):
                    continue
                for attachment in attachments:
                    if not isinstance(attachment, dict):
                        continue
                    archive_path = str(attachment.get("archive_path") or "").strip()
                    archive_sha = str(attachment.get("archive_sha256") or "").strip().lower()
                    if archive_path:
                        try:
                            paths.add(os.path.normcase(os.path.abspath(archive_path)))
                        except OSError:
                            paths.add(archive_path)
                    if archive_sha:
                        shas.add(archive_sha)
    return paths, shas


def prune_archive(
    data_root: str | Path,
    *,
    retention_days: int,
    dry_run: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """按保留天数清理归档；返回统计摘要（dry-run 时 deleted_* 为预计值）。"""
    root = Path(data_root)
    messages_root = root / "messages"
    media_root = root / "media"
    days = max(0, int(retention_days or 0))
    report: dict[str, Any] = {
        "root": str(root),
        "dry_run": bool(dry_run),
        "applied": not bool(dry_run),
        "retention_days": days,
        "enabled": days > 0,
        "cutoff": "",
        "messages": {
            "scanned_files": 0,
            "target_files": 0,
            "deleted_files": 0,
            "deleted_bytes": 0,
        },
        "media": {
            "scanned_files": 0,
            "referenced_files": 0,
            "orphan_files": 0,
            "deleted_files": 0,
            "deleted_bytes": 0,
        },
        "deleted_files": 0,
        "deleted_bytes": 0,
    }
    if days <= 0:
        return report

    cutoff = _cutoff_date(now, days)
    cutoff_text = cutoff.isoformat()
    report["cutoff"] = cutoff_text
    moment = now or datetime.now().astimezone()
    if moment.tzinfo is None:
        moment = moment.astimezone()
    cutoff_ts = datetime.combine(cutoff, time.min, tzinfo=moment.tzinfo).timestamp()

    # 1) 消息 JSONL：文件名日期早于 cutoff 的整天文件。
    target_files: list[tuple[Path, int]] = []
    for day, path in _iter_message_files(messages_root):
        report["messages"]["scanned_files"] += 1
        if day >= cutoff_text:
            continue
        if not _is_inside(messages_root, path):
            continue
        try:
            size = int(path.stat().st_size)
        except OSError:
            continue
        target_files.append((path, size))

    report["messages"]["target_files"] = len(target_files)
    report["messages"]["deleted_files"] = len(target_files)
    report["messages"]["deleted_bytes"] = sum(size for _, size in target_files)
    target_paths = {path for path, _ in target_files}

    # 2) 媒体：未被剩余消息引用且 mtime 早于 cutoff 的文件（含孤儿临时文件）。
    referenced_paths, referenced_shas = _referenced_media(
        messages_root, excluded=target_paths
    )
    media_targets: list[tuple[Path, int]] = []
    if media_root.is_dir():
        try:
            entries = sorted(media_root.rglob("*"))
        except OSError:
            entries = []
        for path in entries:
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            is_temp = path.name.startswith(".media-") and path.name.endswith(".tmp")
            if is_temp:
                report["media"]["scanned_files"] += 1
            else:
                report["media"]["scanned_files"] += 1
                key = os.path.normcase(os.path.abspath(str(path)))
                if key in referenced_paths or path.stem in referenced_shas:
                    report["media"]["referenced_files"] += 1
                    continue
                report["media"]["orphan_files"] += 1
            if stat.st_mtime >= cutoff_ts:
                continue
            if not _is_inside(media_root, path):
                continue
            media_targets.append((path, int(stat.st_size)))

    report["media"]["deleted_files"] = len(media_targets)
    report["media"]["deleted_bytes"] = sum(size for _, size in media_targets)
    report["deleted_files"] = (
        report["messages"]["deleted_files"] + report["media"]["deleted_files"]
    )
    report["deleted_bytes"] = (
        report["messages"]["deleted_bytes"] + report["media"]["deleted_bytes"]
    )

    if dry_run:
        return report

    # 3) 真正删除：只删除上面筛选过且位于归档自身目录内的文件。
    removed_days: list[tuple[str, str]] = []
    for path, _size in target_files:
        try:
            if path.is_file() and _is_inside(messages_root, path):
                path.unlink()
                scope = decode_scope(path.parent.name)
                if scope is not None:
                    removed_days.append((scope, path.stem))
        except OSError:
            pass
    # 删除后同步清理对应的统计缓存项（失败不影响清理结果）。
    if removed_days:
        try:
            get_stats_cache(messages_root).remove_entries(removed_days)
        except Exception:  # noqa: BLE001 - 缓存清理失败不阻断保留策略
            pass
    # 清理因删除而变空的 scope 目录（只删除空目录且必须是合法 scope）。
    if messages_root.is_dir():
        for scope_dir in messages_root.iterdir():
            if not scope_dir.is_dir() or decode_scope(scope_dir.name) is None:
                continue
            try:
                if not any(scope_dir.iterdir()):
                    scope_dir.rmdir()
            except OSError:
                pass
    for path, _size in media_targets:
        try:
            if path.is_file() and _is_inside(media_root, path):
                path.unlink()
        except OSError:
            pass
    if media_root.is_dir():
        for subdir in list(media_root.iterdir()):
            if not subdir.is_dir():
                continue
            try:
                if not any(subdir.iterdir()):
                    subdir.rmdir()
            except OSError:
                pass
    return report
