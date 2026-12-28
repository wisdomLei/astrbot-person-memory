"""归档一致性校验：JSONL、附件 archive_* 字段与媒体目录。

检查项：

* 每个 ``<scope>/<YYYY-MM-DD>.jsonl`` 的每一行可解析为 JSON 对象；
* 带 ``archive_path`` 的附件：路径位于归档 ``media/`` 内、文件存在、
  ``archive_size`` 与 ``archive_sha256`` 匹配（按文件缓存哈希，避免重复读）；
* 只有 ``archive_sha256`` 没有 ``archive_path`` 的不完整记录；
* 旧记录没有 ``archive_*`` 字段 → 计为 ``legacy``（不算错误）；
* 媒体目录里的孤儿文件（未被任何记录引用）与临时文件。

只读、不修改任何文件。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

from .records import visible_attachments
from .store import decode_scope

_DAY_SUFFIX = ".jsonl"
_SAMPLE_LIMIT = 5
_REQUIRED_KINDS = frozenset({"image", "voice", "video", "file"})


def _path_key(value: str | Path) -> str:
    try:
        text = os.path.abspath(str(value))
    except OSError:
        text = str(value)
    return os.path.normcase(text)


def _is_inside(root: Path, path: Path) -> bool:
    try:
        root_resolved = root.resolve()
        target_resolved = path.resolve()
    except OSError:
        return False
    return target_resolved == root_resolved or root_resolved in target_resolved.parents


def _sha256_file(path: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _sample(items: list[str], value: str) -> None:
    if len(items) < _SAMPLE_LIMIT and value not in items:
        items.append(value)


def check_consistency(data_root: str | Path) -> dict[str, Any]:
    """校验归档数据根目录，返回统计摘要（``ok`` 表示无错误）。"""
    root = Path(data_root)
    messages_root = root / "messages"
    media_root = root / "media"

    invalid_lines = 0
    invalid_dirs = 0
    files = 0
    records = 0
    attachments_total = 0
    archived = 0
    unarchived = 0
    legacy = 0
    missing_media = 0
    size_mismatch = 0
    sha_mismatch = 0
    outside_media = 0

    invalid_samples: list[str] = []
    missing_samples: list[str] = []
    mismatch_samples: list[str] = []
    outside_samples: list[str] = []

    referenced_paths: set[str] = set()
    referenced_shas: set[str] = set()
    hash_cache: dict[str, str | None] = {}

    scope_dirs: list[Path] = []
    if messages_root.is_dir():
        try:
            scope_dirs = sorted(
                (item for item in messages_root.iterdir() if item.is_dir()),
                key=lambda item: item.name,
            )
        except OSError:
            scope_dirs = []
    valid_scopes = 0
    for scope_dir in scope_dirs:
        if decode_scope(scope_dir.name) is None:
            invalid_dirs += 1
            continue
        valid_scopes += 1
        try:
            day_files = sorted(scope_dir.glob(f"*{_DAY_SUFFIX}"))
        except OSError:
            continue
        for path in day_files:
            if not path.is_file() or len(path.stem) != 10:
                continue
            files += 1
            try:
                handle = path.open("r", encoding="utf-8", errors="replace")
            except OSError as exc:
                invalid_lines += 1
                _sample(invalid_samples, f"{path.name}: 读取失败 {exc}")
                continue
            with handle:
                for lineno, line in enumerate(handle, 1):
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        record = json.loads(text)
                    except ValueError:
                        invalid_lines += 1
                        _sample(
                            invalid_samples,
                            f"{scope_dir.name}/{path.name}:{lineno} 非法 JSON",
                        )
                        continue
                    if not isinstance(record, dict):
                        invalid_lines += 1
                        _sample(
                            invalid_samples,
                            f"{scope_dir.name}/{path.name}:{lineno} 不是 JSON 对象",
                        )
                        continue
                    records += 1
                    items = visible_attachments(record)
                    if not isinstance(items, list):
                        continue
                    for index, attachment in enumerate(items):
                        if not isinstance(attachment, dict):
                            continue
                        attachments_total += 1
                        attachment_label = (
                            f"{scope_dir.name}/{path.name}:{lineno}#{index}"
                        )
                        has_field = (
                            "archive_path" in attachment
                            or "archive_sha256" in attachment
                            or "archive_size" in attachment
                        )
                        archive_path = str(
                            attachment.get("archive_path") or ""
                        ).strip()
                        archive_sha = str(
                            attachment.get("archive_sha256") or ""
                        ).strip().lower()
                        try:
                            archive_size = int(attachment.get("archive_size") or 0)
                        except (TypeError, ValueError):
                            archive_size = 0
                        kind = str(attachment.get("kind") or "").strip().lower()

                        if not archive_path and not archive_sha:
                            if not has_field:
                                legacy += 1
                            elif kind in _REQUIRED_KINDS:
                                unarchived += 1
                            continue
                        if archive_sha:
                            referenced_shas.add(archive_sha)
                        if not archive_path:
                            missing_media += 1
                            _sample(
                                missing_samples,
                                f"{attachment_label} 缺 archive_path",
                            )
                            continue
                        archived += 1
                        referenced_paths.add(_path_key(archive_path))
                        target = Path(archive_path)
                        if not _is_inside(media_root, target):
                            outside_media += 1
                            _sample(outside_samples, f"{attachment_label} {archive_path}")
                            continue
                        if not target.is_file():
                            missing_media += 1
                            _sample(missing_samples, f"{attachment_label} {archive_path}")
                            continue
                        try:
                            actual_size = int(target.stat().st_size)
                        except OSError:
                            missing_media += 1
                            _sample(missing_samples, f"{attachment_label} {archive_path}")
                            continue
                        if archive_size and actual_size != archive_size:
                            size_mismatch += 1
                            _sample(
                                mismatch_samples,
                                f"{attachment_label} size {archive_size} != {actual_size}",
                            )
                        if archive_sha:
                            key = _path_key(target)
                            if key not in hash_cache:
                                hash_cache[key] = _sha256_file(target)
                            actual_sha = hash_cache[key]
                            if actual_sha is None:
                                missing_media += 1
                                _sample(missing_samples, f"{attachment_label} 哈希读取失败")
                            elif actual_sha != archive_sha:
                                sha_mismatch += 1
                                _sample(
                                    mismatch_samples,
                                    f"{attachment_label} sha 不匹配",
                                )

    media_files = 0
    media_bytes = 0
    referenced_files = 0
    orphan_files = 0
    orphan_bytes = 0
    temp_files = 0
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
            if path.name.startswith(".media-") and path.name.endswith(".tmp"):
                temp_files += 1
                continue
            media_files += 1
            media_bytes += stat.st_size
            key = _path_key(path)
            if key in referenced_paths or path.stem in referenced_shas:
                referenced_files += 1
            else:
                orphan_files += 1
                orphan_bytes += stat.st_size

    ok = (
        invalid_lines == 0
        and missing_media == 0
        and size_mismatch == 0
        and sha_mismatch == 0
        and outside_media == 0
    )
    return {
        "root": str(root),
        "ok": ok,
        "messages": {
            "scopes": valid_scopes,
            "invalid_dirs": invalid_dirs,
            "files": files,
            "records": records,
            "invalid_lines": invalid_lines,
        },
        "attachments": {
            "total": attachments_total,
            "archived": archived,
            "unarchived": unarchived,
            "legacy": legacy,
            "missing": missing_media,
            "size_mismatch": size_mismatch,
            "sha_mismatch": sha_mismatch,
            "outside_media": outside_media,
        },
        "media": {
            "files": media_files,
            "bytes": media_bytes,
            "referenced_files": referenced_files,
            "orphan_files": orphan_files,
            "orphan_bytes": orphan_bytes,
            "temp_files": temp_files,
        },
        "issues": {
            "invalid_lines": invalid_samples,
            "missing_media": missing_samples,
            "mismatch": mismatch_samples,
            "outside_media": outside_samples,
        },
    }
