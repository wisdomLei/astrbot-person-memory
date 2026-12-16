"""只读查询 API：供其他插件按文件路径读取 message_archive 归档。

调用方不需要跨插件 import；可以复制本文件的约定或直接把归档根目录当作
普通文件读取。这里提供的函数只读、不写、不创建目录。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Iterator

from .scope_names import (
    read_scope_name_for_messages,
    read_scope_names_for_messages,
)
from .store import decode_scope, encode_scope, parse_day, MessageArchiveStore

__all__ = [
    "encode_scope",
    "decode_scope",
    "scope_dir",
    "day_path",
    "list_scopes",
    "list_days",
    "iter_records",
    "read_day",
    "iter_range",
    "find_message",
    "day_counts",
    "summary_by_day",
    "archive_stats",
    "scope_names",
    "scope_name",
    "attachment_archive_path",
    "attachment_path",
    "record_attachment_paths",
    "iter_all_records",
]


def scope_dir(messages_root: str | Path, scope: str) -> Path:
    return Path(messages_root) / encode_scope(scope)


def day_path(
    messages_root: str | Path,
    scope: str,
    day: date | datetime | str,
) -> Path:
    return scope_dir(messages_root, scope) / f"{parse_day(day)}.jsonl"


def list_scopes(messages_root: str | Path) -> list[str]:
    root = Path(messages_root)
    if not root.is_dir():
        return []
    result: list[str] = []
    for item in sorted(root.iterdir(), key=lambda path: path.name):
        if not item.is_dir():
            continue
        decoded = decode_scope(item.name)
        if decoded is not None:
            result.append(decoded)
    return result


def list_days(messages_root: str | Path, scope: str) -> list[str]:
    directory = scope_dir(messages_root, scope)
    if not directory.is_dir():
        return []
    return sorted(
        path.stem
        for path in directory.glob("*.jsonl")
        if path.is_file() and len(path.stem) == 10
    )


def scope_names(messages_root: str | Path) -> dict[str, str]:
    """读取 ``<归档数据根>/scope_names.json`` 的 ``scope -> 群名`` 映射。

    文件不存在、坏 JSON 或单条畸形记录都按缺失处理，不抛异常。
    """
    return read_scope_names_for_messages(messages_root)


def scope_name(messages_root: str | Path, scope: str) -> str:
    """精确读取某个 scope 的群名；索引缺失或没有该 scope 时返回空串。"""
    return read_scope_name_for_messages(messages_root, scope)


def iter_records(
    messages_root: str | Path,
    scope: str,
    day: date | datetime | str,
) -> Iterator[dict[str, Any]]:
    """逐条产出某 scope 某天的合法 JSON 对象（坏行跳过）。"""
    path = day_path(messages_root, scope, day)
    yield from MessageArchiveStore.read_records(path)


def read_day(
    messages_root: str | Path,
    scope: str,
    day: date | datetime | str,
) -> list[dict[str, Any]]:
    return list(iter_records(messages_root, scope, day))


def iter_range(
    messages_root: str | Path,
    scope: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> Iterator[dict[str, Any]]:
    start_text = parse_day(start)
    end_text = parse_day(end)
    for day in list_days(messages_root, scope):
        if day < start_text or day > end_text:
            continue
        yield from iter_records(messages_root, scope, day)


def _normalize_ids(message_id: str | Iterable[str]) -> list[str]:
    if isinstance(message_id, str):
        raw: Iterable[Any] = (message_id,)
    else:
        raw = message_id
    result: list[str] = []
    for item in raw:
        value = str(item or "").strip()
        if value and value not in result:
            result.append(value)
    return result


def find_message(
    messages_root: str | Path,
    message_id: str | Iterable[str],
    *,
    scope: str | None = None,
    days: Iterable[str] | None = None,
) -> dict[str, Any] | None:
    """按平台 message_id 查找记录；``scope`` 省略时按会话目录顺序搜索。"""
    targets = set(_normalize_ids(message_id))
    if not targets:
        return None
    scopes = [scope] if scope else list_scopes(messages_root)
    day_filter = (
        sorted({parse_day(item) for item in days}, reverse=True)
        if days is not None
        else None
    )
    for current_scope in scopes:
        scope_days = day_filter if day_filter is not None else list(reversed(list_days(messages_root, current_scope)))
        for day in scope_days:
            for record in iter_records(messages_root, current_scope, day):
                value = str(record.get("message_id") or "").strip()
                if value in targets and str(record.get("text") or "").strip():
                    return record
    return None


def day_counts(
    messages_root: str | Path,
    scope: str,
    day: date | datetime | str,
) -> dict[str, int]:
    """按天汇总计数：total / in / out / with_attachments / attachments。"""
    counts = {
        "total": 0,
        "in": 0,
        "out": 0,
        "with_attachments": 0,
        "attachments": 0,
    }
    for record in iter_records(messages_root, scope, day):
        counts["total"] += 1
        direction = str(record.get("direction") or "").strip().lower()
        if direction == "in":
            counts["in"] += 1
        elif direction == "out":
            counts["out"] += 1
        attachments = record.get("attachments")
        if isinstance(attachments, list) and attachments:
            counts["with_attachments"] += 1
            counts["attachments"] += len(attachments)
    return counts


def summary_by_day(
    messages_root: str | Path,
    scope: str,
) -> dict[str, dict[str, int]]:
    """返回某 scope 每天、每个会话的汇总计数。"""
    return {
        day: day_counts(messages_root, scope, day)
        for day in list_days(messages_root, scope)
    }


def attachment_archive_path(attachment: Any) -> str:
    """附件入库后的稳定绝对路径；未入库或旧记录返回空串。"""
    if not isinstance(attachment, dict):
        return ""
    value = attachment.get("archive_path")
    return str(value).strip() if isinstance(value, str) else ""


def attachment_path(attachment: Any) -> str:
    """按附件取可读路径：优先归档内 ``archive_path``，否则回退组件原 ``path``。

    回退路径只作兼容，不保证文件仍存在；需要判断时请自行检查。
    """
    if not isinstance(attachment, dict):
        return ""
    archived = attachment_archive_path(attachment)
    if archived:
        return archived
    value = attachment.get("path")
    return str(value).strip() if isinstance(value, str) else ""


def record_attachment_paths(
    record: Any, *, kinds: Iterable[str] | None = None
) -> list[str]:
    """一条记录里附件的可读路径（``archive_path`` 优先，回退 ``path``；跳过空路径）。

    ``kinds`` 非空时只返回 kind 命中（忽略大小写）的附件。
    """
    if not isinstance(record, dict):
        return []
    wanted = {str(item).strip().lower() for item in kinds} if kinds else None
    attachments = record.get("attachments")
    if not isinstance(attachments, list):
        return []
    result: list[str] = []
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        if wanted is not None:
            kind = str(attachment.get("kind") or "").strip().lower()
            if kind not in wanted:
                continue
        path = attachment_path(attachment)
        if path:
            result.append(path)
    return result


def iter_all_records(messages_root: str | Path) -> Iterator[tuple[str, str, dict[str, Any]]]:
    """遍历所有会话/天的合法记录，产出 ``(scope, day, record)``。"""
    for scope in list_scopes(messages_root):
        for day in list_days(messages_root, scope):
            for record in iter_records(messages_root, scope, day):
                yield scope, day, record


def archive_stats(messages_root: str | Path) -> dict[str, Any]:
    """归档目录的轻量统计（不解析 JSONL 内容）。"""
    root = Path(messages_root)
    scopes = list_scopes(root)
    days: set[str] = set()
    files = 0
    total_bytes = 0
    for scope in scopes:
        for day in list_days(root, scope):
            days.add(day)
            path = day_path(root, scope, day)
            try:
                if path.is_file():
                    files += 1
                    total_bytes += path.stat().st_size
            except OSError:
                continue
    return {
        "root": str(root),
        "scopes": len(scopes),
        "days": len(days),
        "files": files,
        "bytes": total_bytes,
    }
