"""把旧 ``wechat_golem/forward_records`` 索引幂等迁移进归档数据目录。

归档侧只约定存储位置，不解析 golem 报文::

    <message_archive data_dir>/forward_records/<hex(scope)>.json

格式与旧索引完全兼容（``{"version":1,"scope":...,"entries":{...}}``）。
迁移规则与消息副本迁移一致：只复制目标缺失的文件，不删源、不覆盖、
坏文件/坏文件名跳过并打 WARNING，先写临时文件再原子落位。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .migration import _copy_atomic
from .store import decode_scope

LOGGER = logging.getLogger("message_archive.forward_records")

WECHAT_GOLEM_PLUGIN_NAME = "wechat_golem"
MAX_FORWARD_INDEX_BYTES = 16 * 1024 * 1024


@dataclass
class ForwardMigrationReport:
    target: Path
    sources: list[Path] = field(default_factory=list)
    copied: int = 0
    skipped_existing: int = 0
    skipped_bad: int = 0
    failed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": str(self.target),
            "sources": [str(item) for item in self.sources],
            "copied": self.copied,
            "skipped_existing": self.skipped_existing,
            "skipped_bad": self.skipped_bad,
            "failed": self.failed,
        }


def legacy_forward_records_root(wechat_plugin_data: str | Path | None) -> Path | None:
    """旧 ``wechat_golem`` 转发索引目录（存在才返回）。"""
    if wechat_plugin_data is None:
        return None
    plugin_data = Path(wechat_plugin_data)
    candidates = [
        plugin_data / "forward_records",
        plugin_data / "wechat_golem" / "forward_records",
    ]
    for candidate in candidates:
        try:
            if candidate.is_dir():
                return candidate
        except OSError:
            continue
    return None


def _validate_forward_index(path: Path) -> tuple[bool, str]:
    try:
        if path.stat().st_size > MAX_FORWARD_INDEX_BYTES:
            return False, "索引文件过大"
        raw = json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError:
        return False, "不是合法 UTF-8"
    except OSError as exc:
        return False, f"读取失败：{exc}"
    except ValueError:
        return False, "不是合法 JSON"
    if not isinstance(raw, dict):
        return False, "不是 JSON 对象"
    entries = raw.get("entries")
    if entries is not None and not isinstance(entries, dict):
        return False, "entries 不是对象"
    return True, ""


def migrate_forward_records(
    target_forward_root: str | Path,
    *,
    wechat_plugin_data: str | Path | None = None,
    source_roots: Iterable[str | Path] | None = None,
    logger: logging.Logger | None = None,
) -> ForwardMigrationReport:
    """复制旧转发索引到归档目录（幂等、不覆盖、不删源）。"""
    log = logger or LOGGER
    target = Path(target_forward_root)
    if source_roots is not None:
        sources: list[Path] = []
        for item in source_roots:
            path = Path(item)
            try:
                if path.is_dir() and path not in sources:
                    sources.append(path)
            except OSError:
                continue
    else:
        legacy = legacy_forward_records_root(wechat_plugin_data)
        sources = [legacy] if legacy is not None else []

    report = ForwardMigrationReport(target=target, sources=sources)
    if not sources:
        log.info("message_archive: 未发现可迁移的旧转发索引目录，跳过迁移")
        return report

    for source_root in sources:
        try:
            files = sorted(source_root.iterdir(), key=lambda path: path.name)
        except OSError as exc:
            log.warning("message_archive: 读取旧转发索引目录失败 %s：%s", source_root, exc)
            report.skipped_bad += 1
            continue
        for source_file in files:
            if not source_file.is_file() or source_file.suffix.lower() != ".json":
                continue
            if decode_scope(source_file.stem) is None:
                log.warning("message_archive: 跳过非法转发索引文件名 %s", source_file)
                report.skipped_bad += 1
                continue
            target_file = target / source_file.name
            try:
                if target_file.exists():
                    report.skipped_existing += 1
                    continue
            except OSError:
                pass
            ok, reason = _validate_forward_index(source_file)
            if not ok:
                log.warning(
                    "message_archive: 跳过坏转发索引 %s：%s", source_file, reason
                )
                report.skipped_bad += 1
                continue
            try:
                copied = _copy_atomic(source_file, target_file)
            except OSError as exc:
                log.warning(
                    "message_archive: 复制转发索引失败 %s → %s：%s",
                    source_file,
                    target_file,
                    exc,
                )
                report.failed += 1
                continue
            if copied:
                report.copied += 1
            else:
                report.skipped_existing += 1

    log.info(
        "message_archive: 转发索引迁移完成：复制 %d 个文件，跳过已存在 %d，坏文件 %d，失败 %d（目标 %s）",
        report.copied,
        report.skipped_existing,
        report.skipped_bad,
        report.failed,
        target,
    )
    return report
