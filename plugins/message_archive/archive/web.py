"""message_archive Dashboard 管理页的后端：只读浏览、查找、附件读取与导出。

本模块分两层：

* 纯函数（不依赖 AstrBot）：统计、会话/天列表、分页、关键字过滤、按
  message_id 查找、附件路径安全解析、导出；单测直接调用。
* ``register_web_apis(plugin, context)``：把上面的能力包装成
  ``context.register_web_api`` 路由。所有读接口要求 Dashboard 登录，
  导出接口要求 Dashboard 管理员。

归档记录只读；不修改 JSONL，不删除任何文件。附件只能按
``(scope, day, ref, index)`` 从归档记录里取明确列出的路径
（优先 ``archive_path``，旧记录回退 ``path``），请求里不能传任意文件路径。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import mimetypes
import time
from pathlib import Path
from typing import Any, Iterator

from .config import Settings
from .contract import verify_read_contract
from .media import is_http_url as _is_http_url
from .migration import legacy_messages_roots
from .query import (
    archive_stats,
    day_path,
    decode_scope,
    encode_scope,
    iter_records,
    list_days,
    list_scopes,
    scope_dir,
    scope_names as read_scope_names,
)
from .records import visible_attachments
from .size_guard import check_size_guard
from .stats_cache import (
    empty_entry as _empty_stats_entry,
    get_stats_cache,
    record_chat_name as _record_chat_name_impl,
)
from .store import MessageArchiveStore, parse_day

try:  # AstrBot 运行时提供；纯函数单测没有它也能 import 本模块
    from astrbot.api.web import error_response, file_response, json_response, request
except ImportError:  # pragma: no cover - 无 AstrBot 的离线环境
    error_response = None  # type: ignore[assignment]
    file_response = None  # type: ignore[assignment]
    json_response = None  # type: ignore[assignment]
    request = None  # type: ignore[assignment]

LOGGER = logging.getLogger("message_archive.web")

PLUGIN_NAME = "message_archive"

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_QUERY_BYTES = 1024
MAX_SCOPE_CHARS = 512
MAX_FILTER_DAYS = 31
MAX_FILTER_RECORDS = 20000
MAX_FILTER_BYTES = 8 * 1024 * 1024
MAX_FILTER_SECONDS = 1.5
MAX_FIND_RECORDS = 120000
MAX_FIND_BYTES = 16 * 1024 * 1024
MAX_FIND_SECONDS = 2.5
MAX_FIND_HITS = 50
# 概览/会话改为增量缓存后，正常情况下不再截断。下面的大预算是「缓存缺失或
# 大量文件同时变化时一次性重建」的保护上限，远大于实际归档规模，避免再出现
# 因 64MiB 预算而「统计已截断」的情况。
MAX_REBUILD_RECORDS = 20_000_000
MAX_REBUILD_BYTES = 8 * 1024 * 1024 * 1024
MAX_REBUILD_SECONDS = 300.0
MAX_SESSION_RECORDS = 5000
MAX_SESSION_BYTES = 4 * 1024 * 1024
MAX_SESSION_SECONDS = 0.8
MAX_DAY_SUMMARY_RECORDS = 20000
MAX_DAY_SUMMARY_BYTES = 8 * 1024 * 1024
MAX_DAY_SUMMARY_SECONDS = 2.0
MAX_INLINE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_READ_BYTES = 50 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
THUMB_SIZE = 360
MAX_EXPORT_BYTES = 10 * 1024 * 1024
MAX_EXPORT_RECORDS = 20000

_NAME_KEYS = (
    "group_name",
    "chat_name",
    "room_name",
    "session_name",
    "conversation_name",
    "title",
)
_IMAGE_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
}


class WebError(ValueError):
    """管理页接口的可公开错误（参数或数据问题）。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


# ---------- 参数校验 ----------


def validate_scope(scope: Any) -> str:
    value = str(scope or "").strip()
    if not value:
        raise WebError("缺少 scope")
    if len(value) > MAX_SCOPE_CHARS:
        raise WebError("scope 过长")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise WebError("scope 含有非法字符")
    return value


def validate_day(day: Any) -> str:
    text = str(day or "").strip()
    if not text:
        raise WebError("缺少日期")
    if len(text) > 10 and "-" not in text:
        raise WebError("日期格式应为 YYYY-MM-DD")
    try:
        return parse_day(text)
    except (TypeError, ValueError) as exc:
        raise WebError("日期格式应为 YYYY-MM-DD") from exc


def validate_sort(value: Any = "desc") -> str:
    """消息列表排序：默认 desc（最新在前）；显式 asc 时保持旧→新。"""
    text = str(value or "").strip().lower()
    if text in ("", "desc", "descending", "newest", "latest", "reverse"):
        return "desc"
    if text in ("asc", "ascending", "oldest", "forward"):
        return "asc"
    raise WebError("排序只能是 desc 或 asc")


def validate_query(query: Any, *, required: bool = False) -> str:
    text = str(query or "").strip()
    if required and not text:
        raise WebError("请输入查找内容")
    if len(text.encode("utf-8")) > MAX_QUERY_BYTES:
        raise WebError("搜索词过长（上限 1024 字节）")
    return text


def validate_ref(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise WebError("消息位置参数不合法") from exc
    if number < 0 or number > 10_000_000:
        raise WebError("消息位置参数不合法")
    return number


def validate_index(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise WebError("附件序号不合法") from exc
    if number < 0 or number > 10_000:
        raise WebError("附件序号不合法")
    return number


def page_args(limit: Any, offset: Any) -> tuple[int, int]:
    try:
        size = int(limit) if limit not in (None, "") else DEFAULT_PAGE_SIZE
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    try:
        start = int(offset) if offset not in (None, "") else 0
    except (TypeError, ValueError):
        start = 0
    return max(1, min(size, MAX_PAGE_SIZE)), max(0, start)


def is_admin(username: str | None, admin_username: str | None) -> bool:
    """Dashboard 单用户模型：登录名等于配置里的 dashboard.username 即管理员。"""
    if not username or not admin_username:
        return False
    return username.strip() == admin_username.strip()


# ---------- 预算控制 ----------


def _new_budget(max_records: int, max_bytes: int, seconds: float) -> dict[str, Any]:
    return {
        "records": 0,
        "bytes": 0,
        "days": 0,
        "max_records": max_records,
        "max_bytes": max_bytes,
        "deadline": time.monotonic() + seconds,
        "truncated": False,
        "reason": "",
    }


def _mark_truncated(budget: dict[str, Any], reason: str) -> None:
    budget["truncated"] = True
    if not budget["reason"]:
        budget["reason"] = reason


def _budget_exhausted(budget: dict[str, Any]) -> bool:
    if budget["truncated"]:
        return True
    if budget["records"] >= budget["max_records"]:
        _mark_truncated(budget, "records")
        return True
    if budget["bytes"] >= budget["max_bytes"]:
        _mark_truncated(budget, "bytes")
        return True
    if time.monotonic() > budget["deadline"]:
        _mark_truncated(budget, "time")
        return True
    return False


def _iter_budgeted(path: Path, budget: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """逐行读 JSONL 并在记录数/字节数/耗时预算内产出合法对象。"""
    if not path.is_file():
        return
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                if budget["records"] > 0 and _budget_exhausted_soft(budget):
                    return
                line_bytes = len(line.encode("utf-8"))
                if (
                    budget["records"] > 0
                    and budget["bytes"] + line_bytes > budget["max_bytes"]
                ):
                    _mark_truncated(budget, "bytes")
                    return
                budget["bytes"] += line_bytes
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                budget["records"] += 1
                yield record
                if budget["records"] >= budget["max_records"]:
                    _mark_truncated(budget, "records")
                    return
    except OSError:
        return


def _budget_exhausted_soft(budget: dict[str, Any]) -> bool:
    if time.monotonic() > budget["deadline"]:
        _mark_truncated(budget, "time")
        return True
    if budget["bytes"] >= budget["max_bytes"]:
        _mark_truncated(budget, "bytes")
        return True
    if budget["records"] >= budget["max_records"]:
        _mark_truncated(budget, "records")
        return True
    return False


def _budget_summary(budget: dict[str, Any], started: float) -> dict[str, Any]:
    return {
        "records": budget["records"],
        "bytes": budget["bytes"],
        "days": budget["days"],
        "truncated": bool(budget["truncated"]),
        "truncated_reason": budget["reason"],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


# ---------- 附件路径安全解析 ----------


def _is_within(path: Path, root: Path) -> bool:
    try:
        resolved_root = root.resolve(strict=False)
        resolved_path = path.resolve(strict=False)
        resolved_path.relative_to(resolved_root)
        return True
    except (OSError, ValueError):
        return False


def _as_size(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return number if number > 0 else 0


def _get_attachments(record: dict[str, Any]) -> list[Any]:
    return visible_attachments(record)


def _mark_remote_only(info: dict[str, Any], has_remote_url: bool) -> None:
    """无本地可用文件但带 http(s) url 时，标记 remote 并把「文件缺失」改为远端。

    旧记录里的假路径（如 ``/AstrBot/<resource_id>``）文件必然不存在，但 url
    可能仍可下载；此时不应显示「本地文件已不存在」，而应展示远端链接。
    """
    if not has_remote_url:
        return
    info["remote"] = True
    if info.get("reason") in ("no_path", "not_found", "not_file", "invalid_path"):
        info["reason"] = "remote_only"


def resolve_attachment(
    data_dir: str | Path,
    record: dict[str, Any],
    index: int,
) -> dict[str, Any]:
    """解析一条记录里的附件元数据与本地文件路径（不读取文件内容）。

    优先使用 ``attachments[index].archive_path``（归档媒体字段），
    旧记录回退 ``attachments[index].path``。``archive_path`` 必须位于归档
    ``messages``/``media`` 目录内；``path`` 只接受记录里明确写出的绝对路径，
    拒绝含 ``..`` 或 NUL 的路径。任何路径都不来自 HTTP 请求参数。
    """
    root = Path(data_dir)
    attachments = _get_attachments(record)
    if index >= len(attachments):
        raise WebError("附件不存在", 404)
    item = attachments[index]
    if not isinstance(item, dict):
        raise WebError("附件元数据无效", 400)

    archived = item.get("archive_path")
    raw_archived = archived.strip() if isinstance(archived, str) else ""
    raw_legacy = item.get("path")
    raw_legacy_text = raw_legacy.strip() if isinstance(raw_legacy, str) else ""
    source = "archive_path" if raw_archived else "path"
    raw_text = raw_archived or raw_legacy_text

    declared_size = _as_size(
        item.get("archive_size") if raw_archived else item.get("size")
    )
    if not declared_size:
        declared_size = _as_size(item.get("size"))
    sha256 = item.get("archive_sha256")
    kind = str(item.get("kind") or "").strip().lower() or "unknown"
    name = str(item.get("name") or "").strip()
    file_value = str(item.get("file") or "").strip()
    raw_url = item.get("url")
    url_value = raw_url.strip() if isinstance(raw_url, str) else ""
    has_remote_url = _is_http_url(url_value)

    info: dict[str, Any] = {
        "index": index,
        "kind": kind,
        "name": name,
        "file": file_value,
        "url": url_value,
        "size": declared_size,
        "source": source,
        "sha256": str(sha256 or "").strip(),
        "available": False,
        "remote": False,
        "reason": "",
        "mime": "",
        "is_image": kind == "image",
        "display_name": "",
        "_path": None,
    }

    if not raw_text:
        info["reason"] = "no_path"
        _mark_remote_only(info, has_remote_url)
        return info
    if "\x00" in raw_text:
        info["reason"] = "invalid_path"
        _mark_remote_only(info, has_remote_url)
        return info
    candidate = Path(raw_text)
    if not candidate.is_absolute():
        info["reason"] = "invalid_path"
        _mark_remote_only(info, has_remote_url)
        return info
    if any(part == ".." for part in candidate.parts):
        info["reason"] = "invalid_path"
        _mark_remote_only(info, has_remote_url)
        return info

    try:
        resolved = candidate.resolve(strict=False)
    except OSError:
        info["reason"] = "invalid_path"
        _mark_remote_only(info, has_remote_url)
        return info

    if source == "archive_path":
        archive_roots = [root / "messages", root / "media"]
        if not any(_is_within(resolved, archive_root) for archive_root in archive_roots):
            info["reason"] = "outside_archive"
            _mark_remote_only(info, has_remote_url)
            return info

    try:
        if not resolved.is_file():
            info["reason"] = "not_found" if not resolved.exists() else "not_file"
            _mark_remote_only(info, has_remote_url)
            return info
        stat = resolved.stat()
    except OSError:
        info["reason"] = "not_found"
        _mark_remote_only(info, has_remote_url)
        return info

    info["available"] = True
    info["_path"] = resolved
    if not info["size"]:
        info["size"] = int(stat.st_size)
    mime, _ = mimetypes.guess_type(resolved.name)
    info["mime"] = mime or ("image/jpeg" if info["is_image"] else "application/octet-stream")
    if info["mime"].startswith("image/"):
        info["is_image"] = True
    info["display_name"] = (
        name
        or (Path(file_value).name if file_value and "/" in file_value else file_value)
        or resolved.name
        or f"附件 {index + 1}"
    )
    # 如果 old record 的 file 字段是 URI，展示名仍优先取 name / 本地文件名。
    if not name and not info["display_name"]:
        info["display_name"] = resolved.name
    return info


def public_attachment(info: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in info.items() if not key.startswith("_")}


def _public_record(
    data_dir: str | Path,
    record: dict[str, Any],
    *,
    ref: int,
    scope: str,
    day: str,
) -> dict[str, Any]:
    attachments: list[dict[str, Any]] = []
    raw_attachments = _get_attachments(record)
    for index in range(len(raw_attachments)):
        try:
            info = resolve_attachment(data_dir, record, index)
        except WebError:
            info = {
                "index": index,
                "kind": "unknown",
                "name": "",
                "file": "",
                "size": 0,
                "source": "path",
                "sha256": "",
                "available": False,
                "reason": "invalid_attachment",
                "mime": "",
                "is_image": False,
                "display_name": f"附件 {index + 1}",
                "_path": None,
            }
        attachments.append(public_attachment(info))
    types_value = record.get("types")
    types = [str(item) for item in types_value] if isinstance(types_value, list) else []
    extra = record.get("extra")
    archive_event = record.get("archive_event")
    raw_event = record.get("raw_event")
    return {
        "ref": ref,
        "at": str(record.get("at") or ""),
        "ts": record.get("ts"),
        # scope/day 采用文件实际位置，保证附件按 (scope, day, ref) 回查一致。
        "day": day,
        "scope": scope,
        "sender_id": str(record.get("sender_id") or ""),
        "sender_name": str(record.get("sender_name") or ""),
        "group_name": str(record.get("group_name") or ""),
        "message_id": str(record.get("message_id") or ""),
        "text": str(record.get("text") or ""),
        "direction": str(record.get("direction") or ""),
        "at_bot": bool(record.get("at_bot")),
        "types": types,
        "attachments": attachments,
        "archive_event": archive_event if isinstance(archive_event, dict) and archive_event else None,
        "raw_event": raw_event if isinstance(raw_event, (dict, list)) else None,
        # 旧记录可能有 ``extra``（历史版本写入的事件元数据），原样只读返回。
        "extra": extra if isinstance(extra, dict) else None,
    }


def _record_at(
    data_dir: str | Path,
    scope: str,
    day: str,
    ref: int,
) -> tuple[dict[str, Any], int]:
    root = Path(data_dir) / "messages"
    index = 0
    for record in iter_records(root, scope, day):
        if index == ref:
            return record, index
        index += 1
    raise WebError("消息不存在", 404)


# ---------- 会话与可读名称 ----------


def _scope_parts(scope: str) -> list[str]:
    return scope.split(":")


def _is_private_scope(scope: str) -> bool:
    parts = _scope_parts(scope)
    if len(parts) < 3:
        return False
    message_type = parts[1].lower()
    if "friend" in message_type or "private" in message_type or "direct" in message_type:
        return True
    session_id = parts[2]
    return not session_id.endswith("@chatroom") and "group" not in message_type


def _record_chat_name(record: dict[str, Any]) -> str:
    """从记录里读取可读群名（复用统计缓存模块里的通用实现）。"""
    return _record_chat_name_impl(record)


def _index_scope_label(names: dict[str, str] | None, scope: str) -> str:
    """从 ``scope_names.json`` 的映射里取可读群名；不存在返回空串。"""
    if not names:
        return ""
    value = names.get((scope or "").strip())
    if isinstance(value, str) and value.strip():
        return value.strip()[:120]
    return ""


def _session_label_scan(
    root: Path,
    scope: str,
    days: list[str],
    budget: dict[str, Any],
    *,
    names: dict[str, str] | None = None,
) -> tuple[str, str]:
    """取会话可读标签：最新记录群名 → scope_names 索引 → 私聊发送者名。"""
    if names is None:
        names = read_scope_names(root)
    record_label = ""
    sender_name = ""
    for day in reversed(days):
        day_label = ""
        day_sender = ""
        for record in _iter_budgeted(day_path(root, scope, day), budget):
            name = _record_chat_name(record)
            if name:
                day_label = name
            elif (
                _is_private_scope(scope)
                and str(record.get("direction") or "").lower() != "out"
            ):
                value = str(record.get("sender_name") or "").strip()
                if value and value != "机器人":
                    day_sender = value[:80]
        if not record_label and day_label:
            record_label = day_label
        if not sender_name and day_sender:
            sender_name = day_sender
        if budget["truncated"] or record_label:
            break
    if record_label:
        return record_label, "record_name"
    index_label = _index_scope_label(names, scope)
    if index_label:
        return index_label, "scope_names"
    if sender_name:
        return sender_name, "sender_name"
    return "", ""


def _new_rebuild_budget() -> dict[str, Any]:
    """统计重建保护预算（远大于实际规模，正常不会触发，仅防止一次性超大重扫）。"""
    return {
        "records": 0,
        "bytes": 0,
        "max_records": MAX_REBUILD_RECORDS,
        "max_bytes": MAX_REBUILD_BYTES,
        "deadline": time.monotonic() + MAX_REBUILD_SECONDS,
        "truncated": False,
        "reason": "",
    }


def _rebuild_exhausted(budget: dict[str, Any], upcoming_bytes: int) -> str:
    """返回耗尽原因（records/bytes/time）；未耗尽返回空串。"""
    if budget["truncated"]:
        return budget["reason"] or "records"
    if budget["records"] >= budget["max_records"]:
        return "records"
    if budget["bytes"] + int(upcoming_bytes) > budget["max_bytes"]:
        return "bytes"
    if time.monotonic() > budget["deadline"]:
        return "time"
    return ""


def _resolve_day_entry(
    cache: Any,
    scope: str,
    day: str,
    path: Path,
    budget: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """取某 day 文件的统计条目：size/mtime 命中则复用，否则受预算约束重扫单文件。

    返回 ``(entry, size)``；文件无法 stat 时抛 OSError，由调用方跳过。
    """
    stat = path.stat()
    size = int(stat.st_size)
    mtime_ns = int(stat.st_mtime_ns)
    entry = cache.get_cached(scope, day, size=size, mtime_ns=mtime_ns)
    if entry is not None:
        return entry, size
    reason = _rebuild_exhausted(budget, size)
    if reason:
        budget["truncated"] = True
        if not budget["reason"]:
            budget["reason"] = reason
        stale = cache.get_stale(scope, day)
        if stale is not None:
            return stale, size
        return _empty_stats_entry(size=size, mtime_ns=mtime_ns), size
    entry = cache.scan_and_store(scope, day, path, size=size, mtime_ns=mtime_ns)
    budget["bytes"] += size
    budget["records"] += int(entry.get("records", 0))
    return entry, size


def _resolve_scope_label(
    scope: str,
    days: list[str],
    entries_by_day: dict[str, dict[str, Any]],
    names: dict[str, str] | None,
) -> tuple[str, str]:
    """会话可读标签：最新记录群名 → scope_names 索引 → 私聊发送者名。"""
    for day in reversed(days):
        entry = entries_by_day.get(day)
        if entry and entry.get("label"):
            return str(entry["label"]), "record_name"
    index_label = _index_scope_label(names, scope)
    if index_label:
        return index_label, "scope_names"
    if _is_private_scope(scope):
        for day in reversed(days):
            entry = entries_by_day.get(day)
            if entry and entry.get("sender_name"):
                return str(entry["sender_name"]), "sender_name"
    return "", ""


def _scan_scope_summary(
    data_dir: str | Path,
    scope: str,
    *,
    names: dict[str, str] | None = None,
    cache: Any = None,
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    root = Path(data_dir) / "messages"
    days = list_days(root, scope)
    if names is None:
        names = read_scope_names(root)
    if cache is None:
        cache = get_stats_cache(root)
    if budget is None:
        budget = _new_rebuild_budget()
    started = time.monotonic()
    entries_by_day: dict[str, dict[str, Any]] = {}
    files = 0
    total_bytes = 0
    messages = 0
    attachments = 0
    for day in days:
        path = day_path(root, scope, day)
        try:
            entry, size = _resolve_day_entry(cache, scope, day, path, budget)
        except OSError:
            continue
        files += 1
        total_bytes += size
        entries_by_day[day] = entry
        messages += int(entry.get("records", 0))
        attachments += int(entry.get("attachments", 0))
    latest_at = ""
    for day in reversed(days):
        entry = entries_by_day.get(day)
        if entry and int(entry.get("records", 0)) > 0 and entry.get("latest_at"):
            latest_at = str(entry["latest_at"])
            break
    label, label_source = _resolve_scope_label(scope, days, entries_by_day, names)
    try:
        cache.drop_missing(scope, set(days))
    except Exception:  # noqa: BLE001 - 缓存清理失败不影响展示
        pass
    scan = {
        "records": messages,
        "bytes": total_bytes,
        "days": files,
        "truncated": bool(budget["truncated"]),
        "truncated_reason": budget["reason"],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    return {
        "id": scope,
        "label": label,
        "label_source": label_source,
        "days": list(reversed(days)),
        "day_count": len(days),
        "file_count": files,
        "bytes": total_bytes,
        "latest_day": days[-1] if days else "",
        "latest_at": latest_at,
        "message_count": messages,
        "attachment_count": attachments,
        "counts_truncated": bool(budget["truncated"]),
        "scan": scan,
    }


def list_sessions(data_dir: str | Path) -> dict[str, Any]:
    root = Path(data_dir) / "messages"
    names = read_scope_names(root)
    cache = get_stats_cache(root)
    budget = _new_rebuild_budget()
    sessions = [
        _scan_scope_summary(
            data_dir, scope, names=names, cache=cache, budget=budget
        )
        for scope in list_scopes(root)
    ]
    try:
        cache.flush()  # 顺带把采集期间的增量计数持久化
    except Exception:  # noqa: BLE001 - 落盘失败不影响展示
        pass
    sessions.sort(key=lambda row: (row["latest_day"], row["id"]), reverse=True)
    return {"sessions": sessions, "total": len(sessions)}


def day_summaries(data_dir: str | Path, scope: str) -> dict[str, Any]:
    scope = validate_scope(scope)
    root = Path(data_dir) / "messages"
    names = read_scope_names(root)
    days = list(reversed(list_days(root, scope)))
    budget = _new_budget(
        MAX_DAY_SUMMARY_RECORDS,
        MAX_DAY_SUMMARY_BYTES,
        MAX_DAY_SUMMARY_SECONDS,
    )
    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    record_label = ""
    sender_name = ""
    for day in days:
        path = day_path(root, scope, day)
        try:
            size = path.stat().st_size if path.is_file() else 0
        except OSError:
            size = 0
        counts = None
        row_truncated = False
        if not budget["truncated"] or (
            budget["records"] < budget["max_records"]
            and budget["bytes"] < budget["max_bytes"]
            and time.monotonic() <= budget["deadline"]
        ):
            counts = {
                "total": 0,
                "in": 0,
                "out": 0,
                "with_attachments": 0,
                "attachments": 0,
            }
            budget["days"] += 1
            day_label = ""
            day_sender = ""
            for record in _iter_budgeted(path, budget):
                counts["total"] += 1
                direction = str(record.get("direction") or "").strip().lower()
                if direction == "in":
                    counts["in"] += 1
                elif direction == "out":
                    counts["out"] += 1
                attachments = _get_attachments(record)
                if attachments:
                    counts["with_attachments"] += 1
                    counts["attachments"] += len(attachments)
                name = _record_chat_name(record)
                if name:
                    day_label = name
                elif (
                    _is_private_scope(scope)
                    and direction != "out"
                ):
                    sender = str(record.get("sender_name") or "").strip()
                    if sender and sender != "机器人":
                        day_sender = sender[:80]
            if not record_label and day_label:
                record_label = day_label
            if not sender_name and day_sender:
                sender_name = day_sender
            row_truncated = bool(budget["truncated"])
        else:
            row_truncated = True
        rows.append(
            {
                "day": day,
                "bytes": size,
                "counts": counts,
                "truncated": row_truncated,
            }
        )
    scope_label = ""
    label_source = ""
    if record_label:
        scope_label, label_source = record_label, "record_name"
    else:
        index_label = _index_scope_label(names, scope)
        if index_label:
            scope_label, label_source = index_label, "scope_names"
        elif sender_name:
            scope_label, label_source = sender_name, "sender_name"
    scan = _budget_summary(budget, started)
    return {
        "scope": scope,
        "label": scope_label,
        "label_source": label_source,
        "days": rows,
        "total": len(rows),
        "truncated": bool(scan["truncated"]),
        "scan": scan,
    }


# ---------- 概览与迁移状态 ----------


def _count_media_dir(media_dir: Path) -> tuple[int, int]:
    if not media_dir.is_dir():
        return 0, 0
    files = 0
    total = 0
    try:
        for path in media_dir.rglob("*"):
            try:
                if path.is_file():
                    files += 1
                    total += path.stat().st_size
            except OSError:
                continue
    except OSError:
        return files, total
    return files, total


def _read_migration_record(data_dir: Path, plugin_data_dir: Path | None = None) -> dict[str, Any] | None:
    directories = [data_dir]
    if plugin_data_dir is not None and plugin_data_dir != data_dir:
        directories.append(plugin_data_dir)
    for directory in directories:
        for name in ("migration_report.json", "migration_status.json", "migration.json"):
            path = directory / name
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                return {"record_file": name, "record": data}
    return None


def migration_status(
    data_dir: str | Path,
    memory_plugin_data: str | Path | None = None,
    *,
    plugin_data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """优先读取 migration 记录文件；没有记录时按旧目录/目标目录重新统计。"""
    root = Path(data_dir)
    plugin_data = Path(plugin_data_dir) if plugin_data_dir is not None else None
    record = _read_migration_record(root, plugin_data)
    if record is not None:
        data = record["record"]
        summary = {
            "source": "record",
            "record_file": record["record_file"],
            "legacy_available": True,
            "legacy_roots": len(data.get("sources") or []),
            "legacy_files": None,
            "present_in_archive": None,
            "pending": None,
            "record": data,
        }
        return summary

    target = root / "messages"
    sources = (
        legacy_messages_roots(memory_plugin_data)
        if memory_plugin_data is not None
        else []
    )
    legacy_files = 0
    present = 0
    source_rows: list[dict[str, Any]] = []
    for source in sources:
        files = 0
        present_here = 0
        try:
            scope_dirs = [item for item in source.iterdir() if item.is_dir()]
        except OSError:
            continue
        for scope_path in sorted(scope_dirs, key=lambda item: item.name):
            if decode_scope(scope_path.name) is None:
                continue
            try:
                children = list(scope_path.glob("*.jsonl"))
            except OSError:
                continue
            for file_path in children:
                if not file_path.is_file() or len(file_path.stem) != 10:
                    continue
                files += 1
                legacy_files += 1
                target_file = target / scope_path.name / file_path.name
                try:
                    if target_file.is_file():
                        present += 1
                        present_here += 1
                except OSError:
                    pass
        source_rows.append(
            {
                "source": str(source),
                "files": files,
                "present_in_archive": present_here,
                "pending": files - present_here,
            }
        )
    return {
        "source": "recomputed",
        "record_file": "",
        "legacy_available": bool(sources),
        "legacy_roots": len(sources),
        "legacy_files": legacy_files,
        "present_in_archive": present,
        "pending": legacy_files - present,
        "sources": source_rows,
    }


def archive_overview(
    data_dir: str | Path,
    *,
    settings: Settings | None = None,
    memory_plugin_data: str | Path | None = None,
) -> dict[str, Any]:
    root = Path(data_dir)
    messages_root = root / "messages"
    stats = archive_stats(messages_root)
    media_files, media_bytes = _count_media_dir(root / "media")
    scopes = list_scopes(messages_root)
    names = read_scope_names(messages_root)
    cache = get_stats_cache(messages_root)
    budget = _new_rebuild_budget()
    started = time.monotonic()
    total_records = 0
    total_attachments = 0
    with_attachments = 0
    by_scope: list[dict[str, Any]] = []
    day_rollup: dict[str, dict[str, Any]] = {}
    for scope in scopes:
        days = list_days(messages_root, scope)
        files = 0
        total_bytes = 0
        scope_records = 0
        scope_attachments = 0
        scope_with_attachments = 0
        entries_by_day: dict[str, dict[str, Any]] = {}
        for day in days:
            path = day_path(messages_root, scope, day)
            try:
                entry, size = _resolve_day_entry(cache, scope, day, path, budget)
            except OSError:
                continue
            files += 1
            total_bytes += size
            entries_by_day[day] = entry
            scope_records += int(entry.get("records", 0))
            scope_attachments += int(entry.get("attachments", 0))
            scope_with_attachments += int(entry.get("with_attachments", 0))
            day_row = day_rollup.setdefault(
                day, {"day": day, "scopes": 0, "files": 0, "bytes": 0}
            )
            day_row["scopes"] += 1
            day_row["files"] += 1
            day_row["bytes"] += size
        try:
            cache.drop_missing(scope, set(days))
        except Exception:  # noqa: BLE001 - 缓存清理失败不影响展示
            pass
        total_records += scope_records
        total_attachments += scope_attachments
        with_attachments += scope_with_attachments
        scope_label, label_source = _resolve_scope_label(
            scope, days, entries_by_day, names
        )
        by_scope.append(
            {
                "scope": scope,
                "label": scope_label,
                "label_source": label_source,
                "days": len(days),
                "files": files,
                "bytes": total_bytes,
                "records": scope_records,
                "attachments": scope_attachments,
                "truncated": False,
            }
        )
    scan = {
        "records": total_records,
        "bytes": budget["bytes"],
        "days": sum(row["days"] for row in by_scope),
        "truncated": bool(budget["truncated"]),
        "truncated_reason": budget["reason"],
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    by_day = [day_rollup[key] for key in sorted(day_rollup)]
    try:
        cache.flush()  # 顺带把采集期间的增量计数持久化
    except Exception:  # noqa: BLE001 - 落盘失败不影响展示
        pass
    size_guard = check_size_guard(
        root,
        size_warn_bytes=(
            settings.size_warn_mb * 1024 * 1024 if settings is not None else 2048 * 1024 * 1024
        ),
        disk_warn_percent=(
            settings.size_warn_disk_percent if settings is not None else 80
        ),
        retention_days=(settings.retention_days if settings is not None else 0),
        retention_auto=(settings.retention_auto if settings is not None else False),
        retention_auto_dry_run=(
            settings.retention_auto_dry_run if settings is not None else False
        ),
    )
    contract = verify_read_contract(
        root, max_records=5000, max_bytes=4 * 1024 * 1024, max_seconds=0.8
    )
    return {
        "stats": stats,
        "media": {
            "dir": str(root / "media"),
            "files": media_files,
            "bytes": media_bytes,
        },
        "counts": {
            "records": total_records,
            "attachments": total_attachments,
            "with_attachments": with_attachments,
        },
        "scan": scan,
        "size_guard": size_guard,
        "contract": contract,
        "capture_enabled": bool(settings.capture_enabled) if settings is not None else None,
        "data_dir": str(settings.data_dir if settings is not None else root),
        "messages_dir": str(messages_root),
        "migration": migration_status(
            root,
            memory_plugin_data,
            plugin_data_dir=settings.plugin_data_dir if settings is not None else None,
        ),
        "by_scope": by_scope,
        "by_day": by_day,
    }


# ---------- 消息分页与关键字过滤 ----------


def _iter_short_strings(value: Any, *, depth: int, limit: int = 4) -> Iterator[str]:
    if depth > limit:
        return
    if isinstance(value, str):
        yield value[:500]
        return
    if isinstance(value, dict):
        for item in list(value.values())[:32]:
            yield from _iter_short_strings(item, depth=depth + 1, limit=limit)
    elif isinstance(value, (list, tuple)):
        for item in list(value)[:16]:
            yield from _iter_short_strings(item, depth=depth + 1, limit=limit)


def _matches_query(record: dict[str, Any], needle: str) -> bool:
    haystacks = [
        str(record.get("text") or ""),
        str(record.get("sender_name") or ""),
        str(record.get("sender_id") or ""),
        str(record.get("message_id") or ""),
    ]
    for item in _get_attachments(record):
        if isinstance(item, dict):
            haystacks.append(str(item.get("name") or ""))
            haystacks.append(str(item.get("file") or ""))
            haystacks.append(str(item.get("kind") or ""))
    archive_event = record.get("archive_event")
    if isinstance(archive_event, dict):
        # 平台中立的 archive_event 常见文本字段与嵌套短字符串都可参与搜索。
        for key in ("text", "notice_text", "recalled_text", "target_message_id", "kind"):
            value = archive_event.get(key)
            if isinstance(value, str):
                haystacks.append(value)
        for value in _iter_short_strings(archive_event, depth=0):
            haystacks.append(value)
    extra = record.get("extra")
    if isinstance(extra, dict):
        # 旧数据 ``extra`` 里的通用字符串字段也参与搜索，不做平台专属分支。
        for value in _iter_short_strings(extra, depth=0):
            haystacks.append(value)
    for value in haystacks:
        if value and needle in value.casefold():
            return True
    return False


def list_messages(
    data_dir: str | Path,
    *,
    scope: Any,
    day: Any,
    limit: Any = DEFAULT_PAGE_SIZE,
    offset: Any = 0,
    q: Any = "",
    start: Any = None,
    end: Any = None,
    sort: Any = "desc",
) -> dict[str, Any]:
    scope_text = validate_scope(scope)
    query = validate_query(q)
    sort_order = validate_sort(sort)
    page_limit, page_offset = page_args(limit, offset)
    root = Path(data_dir)
    messages_root = root / "messages"

    if query:
        if start or end:
            start_day = validate_day(start or day)
            end_day = validate_day(end or day)
            start_date = parse_day(start_day)
            end_date = parse_day(end_day)
            from datetime import datetime as _dt

            try:
                span = (
                    _dt.strptime(end_date, "%Y-%m-%d")
                    - _dt.strptime(start_date, "%Y-%m-%d")
                ).days + 1
            except ValueError as exc:
                raise WebError("日期范围不合法") from exc
            if span < 1:
                raise WebError("结束日期不能早于开始日期")
            if span > MAX_FILTER_DAYS:
                raise WebError(f"日期范围过大（最多 {MAX_FILTER_DAYS} 天）")
            days = [
                item
                for item in list_days(messages_root, scope_text)
                if start_date <= item <= end_date
            ]
        else:
            day_text = validate_day(day)
            start_day = end_day = day_text
            days = [day_text] if day_path(messages_root, scope_text, day_text).is_file() else []

        budget = _new_budget(
            MAX_FILTER_RECORDS,
            MAX_FILTER_BYTES,
            MAX_FILTER_SECONDS,
        )
        started = time.monotonic()
        needle = query.casefold()
        # 只暂存命中的原始记录与位置，先计数/切片，再对当前页构建 _public_record，
        # 避免为未展示的命中项逐个解析附件/stat 文件。
        matches: list[tuple[dict[str, Any], str, int]] = []
        for current_day in days:
            if budget["truncated"]:
                break
            path = day_path(messages_root, scope_text, current_day)
            if not path.is_file():
                continue
            budget["days"] += 1
            ref = 0
            for record in _iter_budgeted(path, budget):
                if _matches_query(record, needle):
                    matches.append((record, current_day, ref))
                ref += 1
        if sort_order == "desc":
            matches.reverse()
        total = len(matches)
        page = [
            _public_record(
                root,
                record,
                ref=ref,
                scope=scope_text,
                day=record_day,
            )
            for record, record_day, ref in matches[
                page_offset : page_offset + page_limit
            ]
        ]
        scan = _budget_summary(budget, started)
        return {
            "scope": scope_text,
            "day": start_day if start_day == end_day else "",
            "range": {"start": start_day, "end": end_day},
            "q": query,
            "sort": sort_order,
            "records": page,
            "total": total,
            "offset": page_offset,
            "limit": page_limit,
            "exists": bool(days),
            "truncated": bool(scan["truncated"]),
            "truncated_reason": scan["truncated_reason"],
            "scan": {
                "days": scan["days"],
                "records": scan["records"],
                "bytes": scan["bytes"],
                "elapsed_ms": scan["elapsed_ms"],
                "matched": total,
            },
        }

    day_text = validate_day(day)
    path = day_path(messages_root, scope_text, day_text)
    exists = path.is_file()
    started = time.monotonic()
    scanned_bytes = 0
    entries: list[tuple[int, dict[str, Any]]] = []
    if exists:
        for ref, record in enumerate(iter_records(messages_root, scope_text, day_text)):
            entries.append((ref, record))
        try:
            scanned_bytes = path.stat().st_size
        except OSError:
            scanned_bytes = 0
    if sort_order == "desc":
        entries.reverse()
    total = len(entries)
    page = [
        _public_record(
            root,
            record,
            ref=ref,
            scope=scope_text,
            day=day_text,
        )
        for ref, record in entries[page_offset : page_offset + page_limit]
    ]
    return {
        "scope": scope_text,
        "day": day_text,
        "range": None,
        "q": "",
        "sort": sort_order,
        "records": page,
        "total": total,
        "offset": page_offset,
        "limit": page_limit,
        "exists": exists,
        "truncated": False,
        "truncated_reason": "",
        "scan": {
            "days": 1 if exists else 0,
            "records": total,
            "bytes": scanned_bytes,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "matched": total,
        },
    }


# ---------- 按 message_id 查找 ----------


def find_messages(
    data_dir: str | Path,
    *,
    q: Any,
    scope: Any = None,
    mode: Any = "auto",
    limit: Any = MAX_FIND_HITS,
) -> dict[str, Any]:
    query = validate_query(q, required=True)
    mode_text = str(mode or "auto").strip().lower()
    if mode_text not in ("auto", "exact", "fuzzy"):
        raise WebError("查找模式只能是 auto/exact/fuzzy")
    try:
        hit_limit = int(limit) if limit not in (None, "") else MAX_FIND_HITS
    except (TypeError, ValueError):
        hit_limit = MAX_FIND_HITS
    hit_limit = max(1, min(hit_limit, MAX_FIND_HITS))

    root = Path(data_dir)
    messages_root = root / "messages"
    if scope not in (None, "", "all"):
        scopes = [validate_scope(scope)]
    else:
        scopes = list_scopes(messages_root)

    budget = _new_budget(MAX_FIND_RECORDS, MAX_FIND_BYTES, MAX_FIND_SECONDS)
    started = time.monotonic()
    needle = query.casefold()
    hits: list[dict[str, Any]] = []
    stop_for_hits = False
    for current_scope in scopes:
        if budget["truncated"] or stop_for_hits:
            break
        for current_day in reversed(list_days(messages_root, current_scope)):
            if budget["truncated"] or stop_for_hits:
                break
            path = day_path(messages_root, current_scope, current_day)
            if not path.is_file():
                continue
            budget["days"] += 1
            ref = 0
            for record in _iter_budgeted(path, budget):
                message_id = str(record.get("message_id") or "").strip()
                match = ""
                if message_id:
                    if mode_text in ("auto", "exact") and message_id == query:
                        match = "exact"
                    elif (
                        mode_text in ("auto", "fuzzy")
                        and needle in message_id.casefold()
                    ):
                        match = "fuzzy"
                if match:
                    hits.append(
                        {
                            "scope": current_scope,
                            "day": current_day,
                            "ref": ref,
                            "match": match,
                            "record": _public_record(
                                root,
                                record,
                                ref=ref,
                                scope=current_scope,
                                day=current_day,
                            ),
                        }
                    )
                    if len(hits) >= hit_limit:
                        stop_for_hits = True
                        break
                ref += 1
    scan = _budget_summary(budget, started)
    hits.sort(
        key=lambda hit: (
            0 if hit["match"] == "exact" else 1,
            -float(hit["record"].get("ts") or 0),
        )
    )
    return {
        "query": query,
        "mode": mode_text,
        "hits": hits,
        "hit_count": len(hits),
        "limit": hit_limit,
        "truncated": bool(scan["truncated"] or stop_for_hits),
        "truncated_reason": (
            scan["truncated_reason"] if scan["truncated"] else ("hits" if stop_for_hits else "")
        ),
        "scan": {
            "scopes": len(scopes),
            "days": scan["days"],
            "records": scan["records"],
            "bytes": scan["bytes"],
            "elapsed_ms": scan["elapsed_ms"],
        },
    }


# ---------- 附件内容（缩略图/内联/下载） ----------


def inline_attachment(
    data_dir: str | Path,
    record: dict[str, Any],
    index: int,
    *,
    thumb: bool = True,
) -> dict[str, Any]:
    info = resolve_attachment(data_dir, record, index)
    meta = public_attachment(info)
    result: dict[str, Any] = {"attachment": meta, "inline": None, "inline_error": ""}
    if not info["available"]:
        result["inline_error"] = "远端媒体（未归档），请用链接查看" if info.get("remote") else "文件不可用"
        return result
    path: Path | None = info["_path"]
    if path is None or not info["is_image"]:
        result["inline_error"] = "该类型不支持图片预览" if not info["is_image"] else "文件不可用"
        return result
    try:
        if path.stat().st_size > MAX_IMAGE_READ_BYTES:
            result["inline_error"] = "图片文件过大，请下载查看"
            return result
        raw = path.read_bytes()
    except OSError:
        result["inline_error"] = "读取文件失败"
        return result
    if not raw:
        result["inline_error"] = "文件为空"
        return result

    try:
        from PIL import Image, ImageOps  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - Pillow 不可用时退回原图内联
        if len(raw) > MAX_INLINE_BYTES:
            result["inline_error"] = "图片过大，无法内联预览，请下载查看"
            return result
        mime = info["mime"] or "application/octet-stream"
        result["inline"] = {
            "mime": mime,
            "base64": base64.b64encode(raw).decode("ascii"),
            "thumbnail": False,
            "width": None,
            "height": None,
            "bytes": len(raw),
        }
        return result

    try:
        with Image.open(io.BytesIO(raw)) as image:
            width, height = image.size
            if width * height > MAX_IMAGE_PIXELS:
                result["inline_error"] = "图片尺寸过大，无法预览"
                return result
            if not thumb and len(raw) <= MAX_INLINE_BYTES:
                mime = _IMAGE_MIME.get(str(image.format or "").upper(), info["mime"])
                result["inline"] = {
                    "mime": mime or "image/jpeg",
                    "base64": base64.b64encode(raw).decode("ascii"),
                    "thumbnail": False,
                    "width": width,
                    "height": height,
                    "bytes": len(raw),
                }
                return result
            working = ImageOps.exif_transpose(image)
            working.thumbnail((THUMB_SIZE, THUMB_SIZE))
            buffer = io.BytesIO()
            if working.mode in ("RGBA", "LA", "P"):
                working.convert("RGBA").save(buffer, format="PNG", optimize=True)
                mime = "image/png"
            else:
                working.convert("RGB").save(buffer, format="JPEG", quality=80)
                mime = "image/jpeg"
            encoded = buffer.getvalue()
            result["inline"] = {
                "mime": mime,
                "base64": base64.b64encode(encoded).decode("ascii"),
                "thumbnail": True,
                "width": width,
                "height": height,
                "bytes": len(encoded),
            }
    except Exception as exc:  # noqa: BLE001 - 坏图不暴露内部异常
        LOGGER.warning("message_archive: 图片预览失败：%s", type(exc).__name__)
        result["inline_error"] = "无法解析图片"
    return result


def safe_filename(name: str, fallback: str = "attachment") -> str:
    base = Path(str(name or "")).name.strip()
    cleaned = "".join(
        ch for ch in base if ord(ch) >= 0x20 and ch not in '<>:"/\\|?*'
    ).strip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:120]


# ---------- 导出 ----------


def export_day(
    data_dir: str | Path,
    *,
    scope: Any,
    day: Any,
    fmt: Any = "jsonl",
) -> dict[str, Any]:
    scope_text = validate_scope(scope)
    day_text = validate_day(day)
    format_text = str(fmt or "jsonl").strip().lower()
    if format_text not in ("jsonl", "json"):
        raise WebError("导出格式只能是 jsonl 或 json")
    path = day_path(Path(data_dir) / "messages", scope_text, day_text)
    if not path.is_file():
        raise WebError("该会话在这一天没有归档文件", 404)
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise WebError("读取归档文件失败", 500) from exc
    if size > MAX_EXPORT_BYTES:
        raise WebError(
            f"当天归档文件过大（{size} 字节，单次导出上限 {MAX_EXPORT_BYTES} 字节）"
        )
    records = list(MessageArchiveStore.read_records(path))
    if len(records) > MAX_EXPORT_RECORDS:
        raise WebError(f"当天记录过多（超过 {MAX_EXPORT_RECORDS} 条），请缩小范围")
    if format_text == "jsonl":
        content = "".join(
            json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            for record in records
        )
    else:
        content = json.dumps(records, ensure_ascii=False, indent=2)
    filename = f"message_archive_{day_text}_{encode_scope(scope_text)[:12]}.{format_text}"
    return {
        "filename": filename,
        "content": content,
        "count": len(records),
        "bytes": len(content.encode("utf-8")),
        "format": format_text,
        "scope": scope_text,
        "day": day_text,
    }


# ---------- HTTP 路由（AstrBot Web API） ----------


def _plugin_data_dir_for(plugin: Any, name: str) -> str | None:
    getter = getattr(plugin, "resolve_plugin_data_dir", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:  # noqa: BLE001
            return None
        return str(value) if value is not None else None
    return None


class ArchiveWebAPI:
    """把纯函数包装为 AstrBot Web API 处理函数。"""

    def __init__(self, plugin: Any) -> None:
        self.plugin = plugin

    # ---- 运行上下文 ----

    def _settings(self) -> Settings:
        settings = getattr(self.plugin, "settings", None)
        if settings is None:
            setup = getattr(self.plugin, "_setup", None)
            if callable(setup):
                try:
                    setup()
                except Exception:  # noqa: BLE001
                    pass
                settings = getattr(self.plugin, "settings", None)
        if settings is None:
            error = getattr(self.plugin, "setup_error", "")
            raise WebError(error or "消息归档插件未初始化", 503)
        return settings

    def _data_dir(self) -> Path:
        return Path(self._settings().data_dir)

    def _admin_username(self) -> str:
        context = getattr(self.plugin, "context", None)
        if context is None:
            return ""
        try:
            config = context.get_config()
        except Exception:  # noqa: BLE001
            return ""
        dashboard = config.get("dashboard", {}) if hasattr(config, "get") else {}
        if not isinstance(dashboard, dict):
            return ""
        return str(dashboard.get("username", "") or "")

    def _username(self) -> str | None:
        try:
            value = getattr(request, "username", None)
        except RuntimeError:
            return None
        return str(value) if value else None

    def _is_admin_user(self) -> bool:
        return is_admin(self._username(), self._admin_username())

    def _guard(self, *, write: bool = False):
        username = self._username()
        if not username:
            return error_response("登录已失效，请刷新页面", status_code=401)
        if write and not is_admin(username, self._admin_username()):
            return error_response("仅管理员可以执行此操作", status_code=403)
        return None

    @staticmethod
    def _query(name: str, default: Any = "") -> Any:
        return request.query.get(name, default)

    def _error(self, exc: Exception):
        if isinstance(exc, WebError):
            return error_response(str(exc), status_code=exc.status_code)
        LOGGER.exception("message_archive: 管理接口失败")
        return error_response("操作失败，请查看插件日志", status_code=500)

    # ---- 路由处理函数 ----

    async def api_stats(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            settings = self._settings()
            memory_data = _plugin_data_dir_for(self.plugin, "memory_person")
            data = await asyncio.to_thread(
                archive_overview,
                settings.data_dir,
                settings=settings,
                memory_plugin_data=memory_data,
            )
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_sessions(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            data = await asyncio.to_thread(list_sessions, self._settings().data_dir)
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_days(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            data = await asyncio.to_thread(
                day_summaries, self._data_dir(), self._query("scope")
            )
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_messages(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            data = await asyncio.to_thread(
                list_messages,
                self._data_dir(),
                scope=self._query("scope"),
                day=self._query("day"),
                limit=self._query("limit", DEFAULT_PAGE_SIZE),
                offset=self._query("offset", 0),
                q=self._query("q", ""),
                start=self._query("start") or None,
                end=self._query("end") or None,
                sort=self._query("sort", "desc"),
            )
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_find(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            data = await asyncio.to_thread(
                find_messages,
                self._data_dir(),
                q=self._query("q"),
                scope=self._query("scope") or None,
                mode=self._query("mode", "auto"),
                limit=self._query("limit", MAX_FIND_HITS),
            )
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_attachment(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            scope_text = validate_scope(self._query("scope"))
            day_text = validate_day(self._query("day"))
            ref = validate_ref(self._query("ref"))
            index = validate_index(self._query("idx", 0))
            data_dir = self._data_dir()
            record, _ = await asyncio.to_thread(
                _record_at, data_dir, scope_text, day_text, ref
            )
            inline = str(self._query("inline", "") or "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            if not inline:
                info = await asyncio.to_thread(
                    resolve_attachment, data_dir, record, index
                )
                return json_response(
                    {
                        "attachment": public_attachment(info),
                        "isAdmin": self._is_admin_user(),
                    }
                )
            thumb = str(self._query("thumb", "1") or "1").strip().lower() not in (
                "0",
                "false",
                "no",
            )
            data = await asyncio.to_thread(
                inline_attachment, data_dir, record, index, thumb=thumb
            )
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_download(self):
        denied = self._guard()
        if denied is not None:
            return denied
        try:
            scope_text = validate_scope(self._query("scope"))
            day_text = validate_day(self._query("day"))
            ref = validate_ref(self._query("ref"))
            index = validate_index(self._query("idx", 0))
            data_dir = self._data_dir()
            record, _ = await asyncio.to_thread(
                _record_at, data_dir, scope_text, day_text, ref
            )
            info = await asyncio.to_thread(resolve_attachment, data_dir, record, index)
            if not info["available"] or info["_path"] is None:
                return error_response("文件不可用", status_code=404)
            filename = safe_filename(info["display_name"] or info["_path"].name)
            return file_response(
                info["_path"],
                filename=filename,
                content_type=info["mime"] or "application/octet-stream",
                headers={
                    "Cache-Control": "private, no-store",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_export(self):
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            data = await asyncio.to_thread(
                export_day,
                self._data_dir(),
                scope=self._query("scope"),
                day=self._query("day"),
                fmt=self._query("format", "jsonl"),
            )
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_refresh_names(self):
        """管理员触发：从平台接口回填群会话名称（取不到保留原样）。"""
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            refresh = getattr(self.plugin, "refresh_group_names", None)
            if not callable(refresh):
                raise WebError("当前插件不支持刷新群名", 501)
            raw_scope = str(self._query("scope", "") or "").strip()
            scopes = [validate_scope(raw_scope)] if raw_scope else None
            refresh_all = str(self._query("all", "") or "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            data = await refresh(scopes=scopes, only_missing=not refresh_all)
            if not isinstance(data, dict):
                data = {"ok": True}
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)

    async def api_backfill_remote(self):
        """管理员触发：把只有远端 URL、未入库的附件下载进归档并回写记录。"""
        denied = self._guard(write=True)
        if denied is not None:
            return denied
        try:
            backfill = getattr(self.plugin, "backfill_remote_media", None)
            if not callable(backfill):
                raise WebError("当前插件不支持回填远端媒体", 501)
            dry_run = str(self._query("dry_run", "") or "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            data = await backfill(dry_run=dry_run)
            if not isinstance(data, dict):
                data = {"ok": True}
            data["isAdmin"] = self._is_admin_user()
            return json_response(data)
        except Exception as exc:  # noqa: BLE001
            return self._error(exc)


def register_web_apis(plugin: Any, context: Any) -> None:
    """向 AstrBot 注册归档管理页的所有 Web API 路由。"""
    register = getattr(context, "register_web_api", None)
    if not callable(register):
        return
    api = ArchiveWebAPI(plugin)
    routes = [
        (f"/{PLUGIN_NAME}/stats", api.api_stats, ["GET"], "归档：概览统计"),
        (f"/{PLUGIN_NAME}/sessions", api.api_sessions, ["GET"], "归档：会话列表"),
        (f"/{PLUGIN_NAME}/days", api.api_days, ["GET"], "归档：按天汇总"),
        (f"/{PLUGIN_NAME}/messages", api.api_messages, ["GET"], "归档：消息浏览/过滤"),
        (f"/{PLUGIN_NAME}/find", api.api_find, ["GET"], "归档：按 message_id 查找"),
        (f"/{PLUGIN_NAME}/attachment", api.api_attachment, ["GET"], "归档：附件元数据/预览"),
        (f"/{PLUGIN_NAME}/download", api.api_download, ["GET"], "归档：附件下载"),
        (f"/{PLUGIN_NAME}/export", api.api_export, ["GET"], "归档：导出单日 JSON/JSONL"),
        (
            f"/{PLUGIN_NAME}/refresh_names",
            api.api_refresh_names,
            ["POST"],
            "归档：回填会话群名",
        ),
        (
            f"/{PLUGIN_NAME}/backfill_remote",
            api.api_backfill_remote,
            ["POST"],
            "归档：回填远端未入库媒体",
        ),
    ]
    for route, handler, methods, desc in routes:
        try:
            register(route, handler, methods, desc)
        except Exception:  # noqa: BLE001 - 老版本宿主没有 Web API 时不影响插件
            LOGGER.exception("message_archive: 注册 Web API %s 失败", route)


__all__ = [
    "ArchiveWebAPI",
    "WebError",
    "archive_overview",
    "day_summaries",
    "export_day",
    "find_messages",
    "inline_attachment",
    "is_admin",
    "list_messages",
    "list_sessions",
    "migration_status",
    "public_attachment",
    "register_web_apis",
    "resolve_attachment",
    "safe_filename",
    "validate_sort",
]
