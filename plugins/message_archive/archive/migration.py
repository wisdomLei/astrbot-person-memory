"""把旧 ``memory_person`` 的消息副本幂等迁移到 message_archive。

规则：

* 保留源文件不删；目标已存在的文件不覆盖；
* 复制前校验目录名（hex scope）与文件内容（每行必须是 JSON 对象），坏文件
  跳过并打 WARNING；
* 先写入目标目录下的临时文件，再原子落位（不覆盖已有文件），部分失败只影响
  单个文件。
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .store import decode_scope

LOGGER = logging.getLogger("message_archive.migration")

MEMORY_PLUGIN_NAME = "memory_person"
_DAY_FILE = re.compile(r"^\d{4}-\d{2}-\d{2}\.jsonl$")


@dataclass
class MigrationReport:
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


def resolve_plugin_config(plugin_data: Path, plugin_name: str) -> dict[str, Any]:
    config_path = (
        plugin_data.parent.parent / "config" / f"{plugin_name}_config.json"
    )
    try:
        value = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _resolve_plugin_path(plugin_data: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else plugin_data / path


def legacy_messages_roots(memory_plugin_data: str | Path | None) -> list[Path]:
    """推导 ``memory_person`` 旧消息目录（只返回存在的目录）。"""
    if memory_plugin_data is None:
        return []
    plugin_data = Path(memory_plugin_data)
    config = resolve_plugin_config(plugin_data, MEMORY_PLUGIN_NAME)
    candidates: list[Path] = []
    raw_messages = str(config.get("messages_dir") or "").strip()
    if raw_messages:
        candidates.append(_resolve_plugin_path(plugin_data, raw_messages))
    else:
        raw_data = str(config.get("data_dir") or "").strip()
        base = (
            _resolve_plugin_path(plugin_data, raw_data)
            if raw_data
            else plugin_data / "memory"
        )
        candidates.append(base / "messages")
    candidates.append(plugin_data / "memory" / "messages")
    candidates.append(plugin_data / "messages")

    result: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            if not candidate.is_dir():
                continue
            key = str(candidate.resolve())
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        result.append(candidate)
    return result


def _validate_jsonl(path: Path) -> tuple[bool, str]:
    """校验文件可读且每行是非空 JSON 对象；返回 (是否合法, 原因)。"""
    try:
        with path.open("r", encoding="utf-8") as handle:
            for lineno, line in enumerate(handle, 1):
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except ValueError:
                    return False, f"第 {lineno} 行不是合法 JSON"
                if not isinstance(record, dict):
                    return False, f"第 {lineno} 行不是 JSON 对象"
    except UnicodeDecodeError:
        return False, "不是合法 UTF-8"
    except OSError as exc:
        return False, f"读取失败：{exc}"
    return True, ""


def _commit_without_overwrite(temp_path: Path, target: Path) -> bool:
    """把临时文件落位到 target；target 已存在时不覆盖并返回 False。"""
    try:
        os.link(temp_path, target)
        return True
    except FileExistsError:
        return False
    except OSError:
        if target.exists():
            return False
        try:
            os.replace(temp_path, target)
            return True
        except OSError:
            if target.exists():
                return False
            raise
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def _copy_atomic(source: Path, target: Path) -> bool:
    """先写临时文件再落位；target 已存在时返回 False。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as destination:
            with source.open("rb") as origin:
                while True:
                    chunk = origin.read(1024 * 1024)
                    if not chunk:
                        break
                    destination.write(chunk)
            destination.flush()
            os.fsync(destination.fileno())
        return _commit_without_overwrite(temp_path, target)
    finally:
        if temp_path.exists():
            try:
                temp_path.unlink()
            except OSError:
                pass


def migrate_from_memory_person(
    target_messages_root: str | Path,
    *,
    memory_plugin_data: str | Path | None = None,
    source_roots: Iterable[str | Path] | None = None,
    logger: logging.Logger | None = None,
) -> MigrationReport:
    """把旧 memory_person 消息 JSONL 复制到归档目录（幂等、不覆盖、不删源）。"""
    log = logger or LOGGER
    target = Path(target_messages_root)
    if source_roots is not None:
        sources: list[Path] = []
        for item in source_roots:
            path = Path(item)
            try:
                if path.is_dir():
                    sources.append(path)
            except OSError:
                continue
    else:
        sources = legacy_messages_roots(memory_plugin_data)

    report = MigrationReport(target=target, sources=sources)
    if not sources:
        log.info("message_archive: 未发现可迁移的旧消息目录，跳过迁移")
        return report

    for source_root in sources:
        try:
            scope_dirs = [
                item for item in source_root.iterdir() if item.is_dir()
            ]
        except OSError as exc:
            log.warning(
                "message_archive: 读取旧消息目录失败 %s：%s", source_root, exc
            )
            report.skipped_bad += 1
            continue
        for scope_dir in sorted(scope_dirs, key=lambda path: path.name):
            scope = decode_scope(scope_dir.name)
            if scope is None:
                log.warning(
                    "message_archive: 跳过非法 scope 目录 %s", scope_dir
                )
                report.skipped_bad += 1
                continue
            try:
                files = sorted(scope_dir.iterdir(), key=lambda path: path.name)
            except OSError as exc:
                log.warning("message_archive: 读取目录失败 %s：%s", scope_dir, exc)
                report.skipped_bad += 1
                continue
            for source_file in files:
                if not source_file.is_file():
                    continue
                if not _DAY_FILE.match(source_file.name):
                    log.warning(
                        "message_archive: 跳过非法文件名 %s", source_file
                    )
                    report.skipped_bad += 1
                    continue
                target_file = target / scope_dir.name / source_file.name
                try:
                    if target_file.exists():
                        report.skipped_existing += 1
                        continue
                except OSError:
                    pass
                ok, reason = _validate_jsonl(source_file)
                if not ok:
                    log.warning(
                        "message_archive: 跳过坏文件 %s：%s", source_file, reason
                    )
                    report.skipped_bad += 1
                    continue
                try:
                    copied = _copy_atomic(source_file, target_file)
                except OSError as exc:
                    log.warning(
                        "message_archive: 复制失败 %s → %s：%s",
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
        "message_archive: 迁移完成：复制 %d 个文件，跳过已存在 %d，坏文件 %d，失败 %d（目标 %s）",
        report.copied,
        report.skipped_existing,
        report.skipped_bad,
        report.failed,
        target,
    )
    return report
