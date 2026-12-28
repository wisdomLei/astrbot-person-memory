"""回填旧记录的远端媒体：把只有临时 URL、未入库的附件下载进归档。

背景：QQ/OneBot 视频等消息只有腾讯临时下载地址（``url``，rkey 会过期），
采集时若没及时下载，旧记录里 ``archive_path`` 为空或是一个伪造的本地路径
（如 ``/AstrBot/<resource_id>``）。本模块扫描归档里所有 scope/天的 JSONL，
把「``archive_path`` 为空、没有有效本地文件、带 http(s) ``url``」的附件下载
到 ``media/`` 内容寻址目录，并把该记录行的附件字段就地更新为
``archive_path`` / ``archive_sha256`` / ``archive_size``（``size`` 也可补）。

约束：

* 只处理 image/voice/video/file 附件（``kind`` 命中），跳过 emoji 等伪附件；
* 下载复用 :class:`archive.media.MediaArchiver`，遵守大小上限与超时；
  单个附件失败（如 url 已过期）只计入 ``failed``，不删记录、不抛出；
* 天文件采用「同目录临时文件 + fsync + os.replace」原子写回；无法解析的
  坏行原样保留；可传入外部 ``lock``（通常为 ``MessageArchiveStore._lock``）
  以和采集追加互斥，避免并发丢写；
* 统计信息绝对不修改任何非目标字段。

返回 ``{scanned, candidates, archived, failed, skipped, bytes}`` 及
``dry_run`` / ``updated_files``。
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from .media import (
    MediaArchiver,
    attachment_has_local_file,
    is_http_url,
)
from .query import day_path, list_days, list_scopes

LOGGER = logging.getLogger("message_archive.backfill")

_BACKFILL_KINDS = frozenset({"image", "voice", "video", "file"})


def _read_lines(path: Path) -> list[str]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if raw == "":
        return []
    lines = raw.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _write_lines_atomic(path: Path, lines: list[str]) -> None:
    parent = path.parent
    handle, temp_name = tempfile.mkstemp(
        prefix=".backfill-", suffix=".tmp", dir=str(parent)
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as destination:
            for line in lines:
                destination.write(line)
                destination.write("\n")
            destination.flush()
            try:
                os.fsync(destination.fileno())
            except OSError:
                pass
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _is_candidate(attachment: dict[str, Any]) -> bool:
    kind = str(attachment.get("kind") or "").strip().lower()
    if kind not in _BACKFILL_KINDS:
        return False
    archive_path = str(attachment.get("archive_path") or "").strip()
    if archive_path:
        return False
    if attachment_has_local_file(attachment):
        return False
    return is_http_url(attachment.get("url"))


def _collect_updates(
    path: Path,
    *,
    dry_run: bool,
    archiver: MediaArchiver | None,
    stats: dict[str, int],
) -> list[tuple[int, int, dict[str, Any]]]:
    """扫描单个天文件，返回 ``[(行号, 附件序号, 归档结果)]``。"""
    updates: list[tuple[int, int, dict[str, Any]]] = []
    lines = _read_lines(path)
    for line_index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict):
            continue
        attachments = record.get("attachments")
        if not isinstance(attachments, list):
            continue
        for att_index, attachment in enumerate(attachments):
            if not isinstance(attachment, dict):
                continue
            stats["scanned"] += 1
            if not _is_candidate(attachment):
                # 有 archive_path 但文件不存在且无 url：无法恢复，计入 skipped。
                archive_path = str(attachment.get("archive_path") or "").strip()
                if (
                    archive_path
                    and not attachment_has_local_file(attachment)
                    and not is_http_url(attachment.get("url"))
                ):
                    stats["skipped"] += 1
                continue
            stats["candidates"] += 1
            if dry_run:
                stats["skipped"] += 1
                continue
            if archiver is None:
                stats["skipped"] += 1
                continue
            kind = str(attachment.get("kind") or "").strip().lower()
            archived = archiver.fetch_remote(str(attachment.get("url")), kind=kind)
            if archived.get("archive_path"):
                result = {
                    "archive_path": archived["archive_path"],
                    "archive_sha256": archived["archive_sha256"],
                    "archive_size": archived["archive_size"],
                }
                updates.append((line_index, att_index, result))
                stats["archived"] += 1
                stats["bytes"] += int(archived.get("archive_size") or 0)
            else:
                stats["failed"] += 1
    return updates


def _apply_updates(
    path: Path,
    updates: list[tuple[int, int, dict[str, Any]]],
    *,
    lock: Any = None,
) -> bool:
    """在锁内重读文件、应用更新并原子写回；返回是否发生了改写。"""
    if not updates:
        return False
    by_line: dict[int, dict[int, dict[str, Any]]] = {}
    for line_index, att_index, result in updates:
        by_line.setdefault(line_index, {})[att_index] = result

    def _do() -> bool:
        lines = _read_lines(path)
        changed = False
        for line_index, att_updates in by_line.items():
            if line_index >= len(lines):
                continue
            stripped = lines[line_index].strip()
            if not stripped:
                continue
            try:
                record = json.loads(stripped)
            except (ValueError, TypeError):
                continue
            if not isinstance(record, dict):
                continue
            attachments = record.get("attachments")
            if not isinstance(attachments, list):
                continue
            line_changed = False
            for att_index, result in att_updates.items():
                if att_index >= len(attachments):
                    continue
                attachment = attachments[att_index]
                if not isinstance(attachment, dict):
                    continue
                attachment.update(result)
                if not int(attachment.get("size") or 0):
                    attachment["size"] = int(result["archive_size"] or 0)
                line_changed = True
            if line_changed:
                lines[line_index] = json.dumps(
                    record, ensure_ascii=False, separators=(",", ":")
                )
                changed = True
        if changed:
            _write_lines_atomic(path, lines)
        return changed

    if lock is not None:
        with lock:
            return _do()
    return _do()


def backfill_remote_media(
    data_dir: str | Path,
    *,
    dry_run: bool = False,
    archiver: MediaArchiver | None = None,
    lock: Any = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """扫描全部 scope/天，把只有远端 URL 的未入库附件下载入库并回写记录。

    ``dry_run=True`` 时只统计候选，不下载、不写文件。``archiver`` 为空或
    其 ``fetch_remote_enabled`` 关闭时，候选都会计入 ``skipped``。
    """
    log = logger or LOGGER
    messages_root = Path(data_dir) / "messages"
    stats: dict[str, int] = {
        "scanned": 0,
        "candidates": 0,
        "archived": 0,
        "failed": 0,
        "skipped": 0,
        "bytes": 0,
    }
    updated_files = 0
    if not messages_root.is_dir():
        return {**stats, "dry_run": bool(dry_run), "updated_files": 0}

    active_archiver = archiver
    if active_archiver is not None and not getattr(
        active_archiver, "fetch_remote_enabled", False
    ):
        active_archiver = None

    for scope in list_scopes(messages_root):
        for day in list_days(messages_root, scope):
            path = day_path(messages_root, scope, day)
            if not path.is_file():
                continue
            try:
                updates = _collect_updates(
                    path,
                    dry_run=dry_run,
                    archiver=active_archiver,
                    stats=stats,
                )
            except OSError as exc:
                log.warning("message_archive: 回填远端媒体读取失败 %s：%s", path, exc)
                continue
            if dry_run or not updates:
                continue
            try:
                changed = _apply_updates(path, updates, lock=lock)
            except OSError as exc:
                log.warning("message_archive: 回填远端媒体写回失败 %s：%s", path, exc)
                # 写回失败：已下载的媒体成为孤儿，计入失败而非成功。
                stats["archived"] -= len(updates)
                stats["bytes"] -= sum(int(u[2]["archive_size"] or 0) for u in updates)
                stats["failed"] += len(updates)
                continue
            if changed:
                updated_files += 1

    if stats["archived"] or stats["failed"]:
        log.info(
            "message_archive: 远端媒体回填完成：候选 %d，入库 %d，失败 %d，"
            "跳过 %d，新增 %d 字节，改写文件 %d 个",
            stats["candidates"],
            stats["archived"],
            stats["failed"],
            stats["skipped"],
            stats["bytes"],
            updated_files,
        )
    return {**stats, "dry_run": bool(dry_run), "updated_files": updated_files}


__all__ = ["backfill_remote_media"]
