"""跨插件只读读取契约自检。

``memory_person`` 等其它插件**不跨插件 import**，而是直接按
目录与字段约定读取本插件的归档::

    <data_root>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl

一旦归档记录格式（字段名 / 类型 / scope 编码）发生不兼容变化，读取方会
**静默读到空结果**而不报错。本模块提供只读的 schema 版本 / 必需列检查：

* ``ensure_schema_manifest(data_root)``：在归档根目录写出/确认 ``schema.json``
  （含 ``schema_version`` 与必需字段列表），供读取方与运维快速判断版本；
* ``verify_read_contract(data_root)``：按预算抽样扫描现有记录，检查必需字段
  是否存在且类型正确、scope 目录是否可解码，格式不兼容时返回明确的 ``errors``
  而不是静默通过。

只读：``verify_read_contract`` 不写任何文件；``ensure_schema_manifest`` 仅在
缺失时原子写入一个小的版本标记文件，不影响消息/媒体。
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .store import decode_scope

SCHEMA_VERSION = 1
SCHEMA_FILE = "schema.json"

# 读取方依赖的「必需列」：缺失或类型错误会让其静默读空/读坏。
ESSENTIAL_FIELDS = ("at", "ts", "day", "scope", "text")
# 每条记录内 ``attachments`` 条目里读取方依赖的字段（kind 决定是否媒体）。
ATTACHMENT_FIELDS = ("kind", "path", "archive_path", "archive_sha256", "archive_size")

DEFAULT_MAX_RECORDS = 20000
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_SECONDS = 1.5
_SAMPLE_LIMIT = 5


def _field_ok(field: str, value: Any) -> bool:
    if field == "ts":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, str)


def _manifest_payload() -> dict[str, Any]:
    return {
        "plugin": "message_archive",
        "schema_version": SCHEMA_VERSION,
        "required_fields": list(ESSENTIAL_FIELDS),
        "attachment_fields": list(ATTACHMENT_FIELDS),
        "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def read_schema_manifest(data_root: str | Path) -> dict[str, Any] | None:
    """只读读取 ``schema.json``；缺失或坏 JSON 返回 ``None``。"""
    path = Path(data_root) / SCHEMA_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def ensure_schema_manifest(data_root: str | Path) -> dict[str, Any]:
    """确认归档根目录存在当前版本的 ``schema.json``。

    * 不存在：原子写入当前版本标记，返回 ``written=True``；
    * 已存在且版本一致：不重写，返回 ``written=False, mismatch=False``；
    * 已存在但版本/内容不同：**不覆盖**（避免掩盖升级问题），
      返回 ``written=False, mismatch=True``，由调用方记录告警。
    """
    root = Path(data_root)
    path = root / SCHEMA_FILE
    payload = _manifest_payload()
    result: dict[str, Any] = {
        "path": str(path),
        "schema_version": SCHEMA_VERSION,
        "written": False,
        "mismatch": False,
        "manifest": None,
        "error": "",
    }
    if path.is_file():
        existing = read_schema_manifest(root)
        result["manifest"] = existing
        if isinstance(existing, dict) and existing.get("schema_version") == SCHEMA_VERSION:
            return result
        result["mismatch"] = True
        return result
    try:
        root.mkdir(parents=True, exist_ok=True)
        handle, temp_name = tempfile.mkstemp(
            prefix=".schema-", suffix=".tmp", dir=str(root)
        )
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, ensure_ascii=False, indent=2)
                stream.flush()
                try:
                    os.fsync(stream.fileno())
                except OSError:
                    pass
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
        result["written"] = True
        result["manifest"] = payload
    except OSError as exc:
        result["error"] = str(exc)
    return result


def _sample(items: list[str], value: str) -> None:
    if len(items) < _SAMPLE_LIMIT and value not in items:
        items.append(value)


def verify_read_contract(
    data_root: str | Path,
    *,
    max_records: int = DEFAULT_MAX_RECORDS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_seconds: float = DEFAULT_MAX_SECONDS,
) -> dict[str, Any]:
    """只读校验归档目录是否符合跨插件读取契约（版本 + 必需列）。

    返回摘要；``ok=True`` 表示可安全读取（或有记录被抽样且全部合规）。
    无任何记录时 ``ok=True`` 但 ``checked=False``（尚无数据可校验）。
    格式不兼容时 ``ok=False``，``errors`` 给出明确原因。
    """
    root = Path(data_root)
    messages_root = root / "messages"

    manifest = read_schema_manifest(root)
    manifest_version = None
    if isinstance(manifest, dict):
        value = manifest.get("schema_version")
        if isinstance(value, int) and not isinstance(value, bool):
            manifest_version = value

    errors: list[str] = []
    samples: list[str] = []
    missing_counts = {field: 0 for field in ESSENTIAL_FIELDS}
    records_checked = 0
    invalid_records = 0
    invalid_json_lines = 0
    invalid_scope_dirs = 0
    scopes_scanned = 0
    truncated = False
    reason = ""

    if manifest_version is not None and manifest_version != SCHEMA_VERSION:
        errors.append(
            "schema 版本不匹配：归档标记为 v{}，本插件读取契约为 v{}".format(
                manifest_version, SCHEMA_VERSION
            )
        )

    deadline = time.monotonic() + max_seconds
    scanned_bytes = 0

    def budget_hit() -> bool:
        nonlocal truncated, reason
        if records_checked >= max_records:
            truncated, reason = True, "records"
            return True
        if scanned_bytes >= max_bytes:
            truncated, reason = True, "bytes"
            return True
        if time.monotonic() > deadline:
            truncated, reason = True, "time"
            return True
        return False

    scope_dirs: list[Path] = []
    if messages_root.is_dir():
        try:
            scope_dirs = sorted(
                (item for item in messages_root.iterdir() if item.is_dir()),
                key=lambda item: item.name,
            )
        except OSError:
            scope_dirs = []

    for scope_dir in scope_dirs:
        if decode_scope(scope_dir.name) is None:
            invalid_scope_dirs += 1
            _sample(samples, f"非法 scope 目录：{scope_dir.name[:32]}")
            continue
        scopes_scanned += 1
        try:
            day_files = sorted(scope_dir.glob("*.jsonl"), key=lambda p: p.name)
        except OSError:
            continue
        for path in day_files:
            if not path.is_file() or len(path.stem) != 10:
                continue
            if budget_hit():
                break
            try:
                handle = path.open("r", encoding="utf-8", errors="replace")
            except OSError:
                continue
            with handle:
                for lineno, line in enumerate(handle, 1):
                    if budget_hit():
                        break
                    text = line.strip()
                    if not text:
                        continue
                    scanned_bytes += len(line.encode("utf-8"))
                    try:
                        record = json.loads(text)
                    except ValueError:
                        invalid_json_lines += 1
                        continue
                    if not isinstance(record, dict):
                        invalid_records += 1
                        _sample(
                            samples,
                            f"{scope_dir.name}/{path.name}:{lineno} 非 JSON 对象",
                        )
                        continue
                    records_checked += 1
                    bad_fields = [
                        field
                        for field in ESSENTIAL_FIELDS
                        if field not in record
                        or not _field_ok(field, record.get(field))
                    ]
                    if bad_fields:
                        invalid_records += 1
                        for field in bad_fields:
                            missing_counts[field] += 1
                        _sample(
                            samples,
                            "{}/{}:{} 缺少/类型不符必需字段 {}".format(
                                scope_dir.name,
                                path.name,
                                lineno,
                                ",".join(bad_fields),
                            ),
                        )
            if truncated:
                break
        if truncated:
            break

    for field, count in missing_counts.items():
        if count:
            errors.append(f"必填字段 {field} 缺失或类型不符：{count} 条记录")

    if scopes_scanned == 0 and invalid_scope_dirs > 0:
        errors.append(
            f"全部 {invalid_scope_dirs} 个 scope 目录都无法解码（读取方将读到空）"
        )

    ok = invalid_records == 0 and not errors
    checked = records_checked > 0
    note = ""
    if not checked and not errors:
        note = "尚无归档记录，跳过字段校验"
    elif truncated:
        note = f"抽样校验达到预算（{reason}），结果可能不完整"
    return {
        "root": str(root),
        "ok": ok,
        "compatible": ok,
        "schema_version": SCHEMA_VERSION,
        "manifest_version": manifest_version,
        "manifest_present": manifest is not None,
        "required_fields": list(ESSENTIAL_FIELDS),
        "attachment_fields": list(ATTACHMENT_FIELDS),
        "checked": checked,
        "records_checked": records_checked,
        "invalid_records": invalid_records,
        "invalid_json_lines": invalid_json_lines,
        "missing_fields": {k: v for k, v in missing_counts.items() if v},
        "scopes_scanned": scopes_scanned,
        "invalid_scope_dirs": invalid_scope_dirs,
        "truncated": truncated,
        "truncated_reason": reason,
        "errors": errors,
        "samples": samples,
        "note": note,
    }


__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA_FILE",
    "ESSENTIAL_FIELDS",
    "ATTACHMENT_FIELDS",
    "read_schema_manifest",
    "ensure_schema_manifest",
    "verify_read_contract",
]
