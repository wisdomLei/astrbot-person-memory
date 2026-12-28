"""平台无关的归档查询逻辑（供 AstrBot AI 工具调用，不导入 AstrBot）。

约束：

* 只读归档 JSONL 与归档媒体，不写文件、不发消息、不访问网络；
* 默认只允许查询当前事件所属 scope，跨会话必须显式开启配置；
* 日期范围、条数、扫描预算、单条文本、原始事件摘要与总输出长度全部有界；
* 遇到损坏 JSONL、旧记录缺字段、附件丢失或不可读时安全降级，不抛异常给调用方。
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections import OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from . import web
from .query import day_path, list_days, list_scopes, scope_name
from .records import sanitize_raw_event, visible_attachments

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
MAX_OFFSET = 10000
MAX_QUERY_CHARS = 200
MAX_SENDER_CHARS = 128
MAX_SCOPE_CHARS = 512
MAX_MESSAGE_ID_CHARS = 128
MAX_SEARCH_DAYS = 366
MAX_SEARCH_RECORDS = 20000
MAX_SEARCH_BYTES = 8 * 1024 * 1024
MAX_SEARCH_SECONDS = 1.5
MAX_GET_RECORDS = 120000
MAX_GET_BYTES = 16 * 1024 * 1024
MAX_GET_SECONDS = 2.5
MAX_SCOPES = 100
MAX_RESULT_CHARS = 9000
MAX_GET_CHARS = 10000
PREVIEW_CHARS = 200
MAX_GET_TEXT_CHARS = 4000
MAX_RAW_SUMMARY_CHARS = 900
MAX_ATTACHMENTS = 20
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 6 * 1024 * 1024
MAX_IMAGE_TOTAL_BYTES = 12 * 1024 * 1024

# 近期撤回事件提示（平台中立，仅依据归档记录与 archive_event 约定）
RECALL_CONTEXT_TTL_S = 30 * 60
RECALL_CONTEXT_MAX_ITEMS = 5
RECALL_CONTEXT_MAX_SCAN_RECORDS = 5000
RECALL_CONTEXT_MAX_SCAN_BYTES = 4 * 1024 * 1024
RECALL_CONTEXT_MAX_SCAN_SECONDS = 0.5
RECALL_CONTEXT_BLOCK_START = "<recent_message_recalls>"
RECALL_CONTEXT_BLOCK_END = "</recent_message_recalls>"
RECALL_CONTEXT_TOOL = "archive_get_message"
_REVERSE_CHUNK_BYTES = 64 * 1024
_RECALL_CACHE_LOCK = threading.Lock()
_RECALL_FILE_CACHE: OrderedDict[
    str, tuple[tuple[int, int], list[dict[str, Any]]]
] = OrderedDict()
_RECALL_CACHE_MAX_FILES = 64

_STANDARD_TYPES = {
    "text",
    "image",
    "voice",
    "video",
    "emoji",
    "file",
    "at",
    "reply",
    "forward",
    "app",
    "face",
    "record",
    "json",
    "nodes",
    "node",
    "plain",
    "unknown",
}


def _error(message: str, *, code: str = "invalid_argument") -> dict[str, Any]:
    return {"ok": False, "error": str(message), "code": code}


def _text(value: Any, limit: int = 200) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if len(text) > limit:
        return text[:limit]
    return text


def _clean_arg(value: Any, limit: int) -> str:
    return _text(value, limit).strip()


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _parse_int_arg(
    value: Any,
    *,
    default: int,
    minimum: int,
    maximum: int,
    name: str,
) -> tuple[int, str | None]:
    if value is None or value == "":
        return default, None
    if isinstance(value, bool):
        return 0, f"{name} 必须是整数"
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0, f"{name} 必须是整数"
    if number < minimum:
        return 0, f"{name} 不能小于 {minimum}"
    clamped = min(number, maximum)
    return clamped, None


def _parse_bool_arg(value: Any, *, default: bool, name: str) -> tuple[bool, str | None]:
    if value is None or value == "":
        return default, None
    if isinstance(value, bool):
        return value, None
    if isinstance(value, (int, float)):
        return bool(value), None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True, None
        if lowered in ("false", "0", "no", "off"):
            return False, None
    return default, f"{name} 必须是布尔值"


def _parse_day_arg(value: Any, name: str) -> tuple[str, str | None]:
    text = _clean_arg(value, 32)
    if not text:
        return "", None
    try:
        return web.validate_day(text), None
    except web.WebError as exc:
        return "", f"{name} 格式应为 YYYY-MM-DD"


def _validate_scope(scope: str) -> str | None:
    if not scope:
        return "缺少 scope"
    if len(scope) > MAX_SCOPE_CHARS:
        return "scope 过长"
    if _has_control_chars(scope):
        return "scope 含有非法字符"
    return None


def resolve_scopes(
    messages_root: str | Path,
    *,
    current_scope: str,
    cross_scope: bool,
    requested_scope: Any = "",
) -> tuple[list[str], bool, str | None]:
    """解析查询 scope：默认只允许当前会话；跨会话需显式开启。

    返回 ``(scopes, all_scopes, error)``。``all_scopes`` 表示显式请求了 ``*``。
    """
    current = _clean_arg(current_scope, MAX_SCOPE_CHARS + 1)
    requested = _clean_arg(requested_scope, MAX_SCOPE_CHARS + 1)
    if len(current) > MAX_SCOPE_CHARS:
        return [], False, "当前会话 scope 过长"
    if current and _has_control_chars(current):
        return [], False, "当前会话 scope 含有非法字符"
    if not requested:
        if not current:
            return [], False, "无法确定当前会话 scope"
        return [current], False, None
    if len(requested) > MAX_SCOPE_CHARS:
        return [], False, "scope 过长"
    if _has_control_chars(requested):
        return [], False, "scope 含有非法字符"
    if requested == current:
        return [current], False, None
    if requested.casefold() in ("*", "all"):
        if not cross_scope:
            return (
                [],
                False,
                "跨会话查询未启用（ai_tool_cross_scope=false），默认只能查询当前会话",
            )
        scopes = list_scopes(messages_root)
        if current and current in scopes:
            scopes = [current] + [item for item in scopes if item != current]
        return scopes[:MAX_SCOPES], True, None
    if not cross_scope:
        return (
            [],
            False,
            "跨会话查询未启用（ai_tool_cross_scope=false），默认只能查询当前会话",
        )
    return [requested], False, None


def _resolve_range(
    start_date: Any,
    end_date: Any,
) -> tuple[str, str, str | None]:
    start, error = _parse_day_arg(start_date, "start_date")
    if error:
        return "", "", error
    end, error = _parse_day_arg(end_date, "end_date")
    if error:
        return "", "", error
    if start and end:
        try:
            span = (
                datetime.strptime(end, "%Y-%m-%d")
                - datetime.strptime(start, "%Y-%m-%d")
            ).days + 1
        except ValueError:
            return "", "", "日期范围不合法"
        if span < 1:
            return "", "", "结束日期不能早于开始日期"
        if span > MAX_SEARCH_DAYS:
            return "", "", f"日期范围过大（最多 {MAX_SEARCH_DAYS} 天）"
    return start, end, None


def _scope_days(
    messages_root: Path,
    scope: str,
    start: str,
    end: str,
) -> list[str]:
    days = list_days(messages_root, scope)
    if start:
        days = [day for day in days if day >= start]
    if end:
        days = [day for day in days if day <= end]
    return list(reversed(days))


def _budget_hit(budget: dict[str, Any], max_days: int) -> bool:
    if budget["truncated"]:
        return True
    if time.monotonic() > budget["deadline"]:
        web._mark_truncated(budget, "time")
        return True
    if budget["days"] >= max_days:
        web._mark_truncated(budget, "days")
        return True
    return False


def _iter_day_desc(path: Path, budget: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """按文件内从新到旧产出记录；受共享预算约束。

    从文件末尾按块反向读取（不把整天 JSONL 先加载成 list 再倒序），每块内
    按行倒序解析；跨块被截断的行留在 ``remainder`` 里与上一块拼接。
    """
    if not path.is_file():
        return
    chunk_size = max(16, int(_REVERSE_CHUNK_BYTES))
    try:
        handle = path.open("rb")
    except OSError:
        return
    with handle:
        try:
            handle.seek(0, 2)
            position = handle.tell()
        except OSError:
            return
        remainder = b""

        def emit(raw_line: bytes) -> Iterator[dict[str, Any]]:
            stripped = raw_line.strip()
            if not stripped:
                return
            if budget["records"] > 0 and web._budget_exhausted_soft(budget):
                return
            line_bytes = len(raw_line) + 1
            if (
                budget["records"] > 0
                and budget["bytes"] + line_bytes > budget["max_bytes"]
            ):
                web._mark_truncated(budget, "bytes")
                return
            budget["bytes"] += line_bytes
            try:
                record = json.loads(stripped.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                return
            if not isinstance(record, dict):
                return
            budget["records"] += 1
            yield record
            if budget["records"] >= budget["max_records"]:
                web._mark_truncated(budget, "records")

        while position > 0:
            if budget["truncated"]:
                return
            if budget["records"] > 0 and web._budget_exhausted_soft(budget):
                return
            read_size = min(chunk_size, position)
            position -= read_size
            try:
                handle.seek(position)
                chunk = handle.read(read_size)
            except OSError:
                return
            chunk = chunk + remainder
            lines = chunk.split(b"\n")
            if position > 0:
                remainder = lines.pop(0)
            else:
                remainder = b""
            for raw_line in reversed(lines):
                yield from emit(raw_line)
                if budget["truncated"]:
                    return
                if budget["records"] > 0 and web._budget_exhausted_soft(budget):
                    return


def _budget_summary(budget: dict[str, Any], started: float) -> dict[str, Any]:
    return {
        "scanned_days": int(budget.get("days", 0)),
        "scanned_records": int(budget.get("records", 0)),
        "scanned_bytes": int(budget.get("bytes", 0)),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "truncated": bool(budget.get("truncated")),
        "truncated_reason": str(budget.get("reason") or ""),
    }


_TRUNC_REASON_TEXT = {
    "days": "日期跨度已达上限（366 天）",
    "records": "扫描记录数已达上限（2 万条）",
    "bytes": "扫描字节数已达上限（8 MiB）",
    "time": "扫描耗时已达上限（约 1.5 秒）",
    "more_matches": "命中结果超过单页上限",
    "output_limit": "输出长度超过上限",
}


def _coverage(
    scanned_days: list[str],
    scanned_scopes: list[str],
    budget: dict[str, Any],
) -> dict[str, Any]:
    """实际扫描覆盖范围（供模型/用户判断结果是否完整）。"""
    days = sorted(set(scanned_days))
    return {
        "scopes_scanned": sorted(set(scanned_scopes)),
        "days_scanned": len(days),
        "day_range": [days[0], days[-1]] if days else [],
        "complete": not bool(budget.get("truncated")),
    }


def _attachments(record: dict[str, Any]) -> list[Any]:
    return visible_attachments(record)


def is_event_record(record: dict[str, Any]) -> bool:
    """通用判断是否事件类记录（不依赖任何平台专属字段名）。"""
    if not isinstance(record, dict):
        return False
    archive_event = record.get("archive_event")
    if isinstance(archive_event, dict) and archive_event:
        return True
    types = record.get("types")
    if isinstance(types, list):
        for item in types:
            value = str(item or "").strip().casefold()
            if value and value not in _STANDARD_TYPES:
                return True
    text = str(record.get("text") or "").strip()
    if text.startswith("[撤回") or text.startswith("[事件"):
        return True
    return False


def _matches_query(record: dict[str, Any], needle: str) -> bool:
    return web._matches_query(record, needle)


def _summary(record: dict[str, Any], *, scope: str, day: str) -> dict[str, Any]:
    full_text = str(record.get("text") or "")
    preview = (
        full_text
        if len(full_text) <= PREVIEW_CHARS
        else full_text[: PREVIEW_CHARS - 1] + "…"
    )
    types_value = record.get("types")
    types = (
        [_text(item, 40) for item in types_value[:16]]
        if isinstance(types_value, list)
        else []
    )
    item: dict[str, Any] = {
        "scope": _text(scope, MAX_SCOPE_CHARS),
        "day": _text(record.get("day") or day, 32),
        "at": _text(record.get("at"), 64),
        "ts": record.get("ts") if isinstance(record.get("ts"), (int, float)) else None,
        "sender_id": _text(record.get("sender_id"), 128),
        "sender_name": _text(record.get("sender_name"), 120),
        "message_id": _text(record.get("message_id"), MAX_MESSAGE_ID_CHARS),
        "direction": _text(record.get("direction"), 16),
        "text": preview,
        "text_truncated": len(full_text) > PREVIEW_CHARS,
        "is_event": is_event_record(record),
        "types": types,
        "attachment_count": len(_attachments(record)),
    }
    group_name = record.get("group_name")
    if isinstance(group_name, str) and group_name.strip():
        item["group_name"] = _text(group_name.strip(), 120)
    archive_event = record.get("archive_event")
    if isinstance(archive_event, dict) and archive_event:
        kind = archive_event.get("kind")
        if isinstance(kind, str) and kind.strip():
            item["event_kind"] = _text(kind.strip(), 64)
    return item


def _dump_compact(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _fit_list_payload(
    payload: dict[str, Any],
    *,
    max_chars: int,
    list_key: str = "messages",
) -> dict[str, Any]:
    items = payload.get(list_key)
    if not isinstance(items, list):
        return payload
    trimmed = list(items)
    while trimmed and len(_dump_compact({**payload, list_key: trimmed})) > max_chars:
        trimmed.pop()
    if len(trimmed) != len(items):
        payload[list_key] = trimmed
        payload["returned"] = len(trimmed)
        payload["truncated"] = True
        if not payload.get("truncated_reason"):
            payload["truncated_reason"] = "output_limit"
        if not payload.get("scan_truncated"):
            # 扫描预算已触顶时保留其「覆盖范围不完整」提示，避免被输出上限提示覆盖。
            payload["hint"] = (
                "结果超过输出长度上限，已截断；请缩小日期范围、增加关键词或使用 offset 翻页。"
            )
    return payload


def _hint_for_truncated(payload: dict[str, Any], *, has_more: bool) -> None:
    if payload.get("scan_truncated"):
        coverage = payload.get("coverage") or {}
        day_range = coverage.get("day_range") or []
        range_text = f"{day_range[0]}~{day_range[1]}" if day_range else "无"
        reason = str(payload.get("truncated_reason") or "budget")
        reason_text = _TRUNC_REASON_TEXT.get(reason, reason)
        payload["hint"] = (
            f"扫描预算触顶（{reason_text}），仅覆盖 {coverage.get('days_scanned', 0)} 天"
            f"（{range_text}）、{len(coverage.get('scopes_scanned') or [])} 个会话，"
            "结果不完整；请缩小日期/会话范围、加关键词或使用 offset 翻页后重试。"
        )
        return
    if has_more:
        payload["has_more"] = True
        payload["truncated"] = True
        payload.setdefault("truncated_reason", "more_matches")
        payload["hint"] = (
            "命中结果超过当前条数上限，已截断；可使用 offset 翻页或缩小日期/关键词范围。"
        )
    elif payload.get("truncated") and not payload.get("hint"):
        reason = str(payload.get("truncated_reason") or "")
        reason_text = _TRUNC_REASON_TEXT.get(reason, reason)
        payload["hint"] = (
            f"结果已截断（{reason_text or '预算或输出上限'}）；结果可能不完整，请缩小查询范围。"
        )


def search_messages(
    messages_root: str | Path,
    *,
    current_scope: str,
    cross_scope: bool = False,
    query: Any = "",
    start_date: Any = "",
    end_date: Any = "",
    sender: Any = "",
    scope: Any = "",
    limit: Any = DEFAULT_LIMIT,
    offset: Any = 0,
) -> dict[str, Any]:
    """按关键词/日期范围/发送者/会话搜索归档，返回结构化精简列表（新→旧）。"""
    root = Path(messages_root)
    scopes, all_scopes, error = resolve_scopes(
        root,
        current_scope=current_scope,
        cross_scope=bool(cross_scope),
        requested_scope=scope,
    )
    if error:
        return _error(error)
    query_text = _clean_arg(query, MAX_QUERY_CHARS + 1)
    if len(query_text) > MAX_QUERY_CHARS:
        return _error(f"query 过长（最多 {MAX_QUERY_CHARS} 字符）")
    if _has_control_chars(query_text):
        return _error("query 含有非法控制字符")
    sender_text = _clean_arg(sender, MAX_SENDER_CHARS + 1)
    if len(sender_text) > MAX_SENDER_CHARS:
        return _error(f"sender 过长（最多 {MAX_SENDER_CHARS} 字符）")
    if _has_control_chars(sender_text):
        return _error("sender 含有非法控制字符")
    start, end, error = _resolve_range(start_date, end_date)
    if error:
        return _error(error)
    page_limit, error = _parse_int_arg(
        limit, default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT, name="limit"
    )
    if error:
        return _error(error)
    page_offset, error = _parse_int_arg(
        offset, default=0, minimum=0, maximum=MAX_OFFSET, name="offset"
    )
    if error:
        return _error(error)

    started = time.monotonic()
    budget = web._new_budget(MAX_SEARCH_RECORDS, MAX_SEARCH_BYTES, MAX_SEARCH_SECONDS)
    needle = query_text.casefold()
    sender_needle = sender_text.casefold()
    matches: list[dict[str, Any]] = []
    skipped = 0
    has_more = False
    budget_days = 0
    scanned_days: list[str] = []
    scanned_scopes: list[str] = []
    for current in scopes:
        if has_more or budget["truncated"]:
            break
        for day in _scope_days(root, current, start, end):
            budget_days += 1
            budget["days"] = budget_days
            if _budget_hit(budget, MAX_SEARCH_DAYS):
                break
            path = day_path(root, current, day)
            if not path.is_file():
                continue
            scanned_days.append(day)
            if current not in scanned_scopes:
                scanned_scopes.append(current)
            for record in _iter_day_desc(path, budget):
                if needle and not _matches_query(record, needle):
                    continue
                if sender_needle:
                    sender_haystacks = (
                        str(record.get("sender_name") or ""),
                        str(record.get("sender_id") or ""),
                    )
                    if not any(sender_needle in item.casefold() for item in sender_haystacks):
                        continue
                if skipped < page_offset:
                    skipped += 1
                    continue
                if len(matches) >= page_limit:
                    has_more = True
                    break
                matches.append(
                    {
                        "scope": current,
                        "day": day,
                        "record": record,
                    }
                )
            if has_more or budget["truncated"]:
                break
    items = [
        _summary(entry["record"], scope=entry["scope"], day=entry["day"])
        for entry in matches
    ]
    payload: dict[str, Any] = {
        "ok": True,
        "action": "search",
        "scope": _clean_arg(scope, MAX_SCOPE_CHARS) or _clean_arg(current_scope, MAX_SCOPE_CHARS),
        "scopes": [_text(item, MAX_SCOPE_CHARS) for item in scopes[:MAX_SCOPES]],
        "all_scopes": all_scopes,
        "query": query_text,
        "sender": sender_text,
        "start_date": start,
        "end_date": end,
        "limit": page_limit,
        "offset": page_offset,
        "returned": len(items),
        "has_more": has_more,
        "truncated": bool(has_more or budget["truncated"]),
        "truncated_reason": (
            str(budget.get("reason") or "")
            if budget["truncated"]
            else ("more_matches" if has_more else "")
        ),
        "scan_truncated": bool(budget["truncated"]),
        "coverage": _coverage(scanned_days, scanned_scopes, budget),
        "archive_available": root.is_dir(),
        "messages": items,
        "scan": _budget_summary(budget, started),
    }
    _hint_for_truncated(payload, has_more=has_more)
    return _fit_list_payload(payload, max_chars=MAX_RESULT_CHARS)


def recent_messages(
    messages_root: str | Path,
    *,
    current_scope: str,
    cross_scope: bool = False,
    scope: Any = "",
    day: Any = "",
    limit: Any = DEFAULT_LIMIT,
    offset: Any = 0,
    events_only: Any = False,
) -> dict[str, Any]:
    """列出近期消息/事件（指定日期或最近若干天），默认新→旧，可只看事件类。"""
    root = Path(messages_root)
    scopes, all_scopes, error = resolve_scopes(
        root,
        current_scope=current_scope,
        cross_scope=bool(cross_scope),
        requested_scope=scope,
    )
    if error:
        return _error(error)
    day_text, error = _parse_day_arg(day, "day")
    if error:
        return _error(error)
    page_limit, error = _parse_int_arg(
        limit, default=DEFAULT_LIMIT, minimum=1, maximum=MAX_LIMIT, name="limit"
    )
    if error:
        return _error(error)
    page_offset, error = _parse_int_arg(
        offset, default=0, minimum=0, maximum=MAX_OFFSET, name="offset"
    )
    if error:
        return _error(error)
    events_flag, error = _parse_bool_arg(
        events_only, default=False, name="events_only"
    )
    if error:
        return _error(error)

    started = time.monotonic()
    budget = web._new_budget(MAX_SEARCH_RECORDS, MAX_SEARCH_BYTES, MAX_SEARCH_SECONDS)
    entries: list[dict[str, Any]] = []
    skipped = 0
    has_more = False
    budget_days = 0
    scanned_days: list[str] = []
    scanned_scopes: list[str] = []
    for current in scopes:
        if has_more or budget["truncated"]:
            break
        days = (
            [day_text]
            if day_text
            else list(reversed(list_days(root, current)))
        )
        for current_day in days:
            budget_days += 1
            budget["days"] = budget_days
            if _budget_hit(budget, MAX_SEARCH_DAYS):
                break
            path = day_path(root, current, current_day)
            if not path.is_file():
                continue
            scanned_days.append(current_day)
            if current not in scanned_scopes:
                scanned_scopes.append(current)
            for record in _iter_day_desc(path, budget):
                if events_flag and not is_event_record(record):
                    continue
                if skipped < page_offset:
                    skipped += 1
                    continue
                if len(entries) >= page_limit:
                    has_more = True
                    break
                entries.append(
                    {
                        "scope": current,
                        "day": current_day,
                        "record": record,
                    }
                )
            if has_more or budget["truncated"]:
                break
    items = [
        _summary(entry["record"], scope=entry["scope"], day=entry["day"])
        for entry in entries
    ]
    payload: dict[str, Any] = {
        "ok": True,
        "action": "recent",
        "scope": _clean_arg(scope, MAX_SCOPE_CHARS) or _clean_arg(current_scope, MAX_SCOPE_CHARS),
        "scopes": [_text(item, MAX_SCOPE_CHARS) for item in scopes[:MAX_SCOPES]],
        "all_scopes": all_scopes,
        "day": day_text,
        "events_only": events_flag,
        "limit": page_limit,
        "offset": page_offset,
        "returned": len(items),
        "has_more": has_more,
        "truncated": bool(has_more or budget["truncated"]),
        "truncated_reason": (
            str(budget.get("reason") or "")
            if budget["truncated"]
            else ("more_matches" if has_more else "")
        ),
        "scan_truncated": bool(budget["truncated"]),
        "coverage": _coverage(scanned_days, scanned_scopes, budget),
        "archive_available": root.is_dir(),
        "messages": items,
        "scan": _budget_summary(budget, started),
    }
    _hint_for_truncated(payload, has_more=has_more)
    return _fit_list_payload(payload, max_chars=MAX_RESULT_CHARS)


def _safe_archive_event(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or not value:
        return None
    safe = sanitize_raw_event(value)
    return safe if isinstance(safe, dict) else None


def _summarize_raw_event(raw: Any, *, max_chars: int = MAX_RAW_SUMMARY_CHARS) -> dict[str, Any] | None:
    if not isinstance(raw, (dict, list)) or not raw:
        return None
    safe = sanitize_raw_event(raw)
    if not isinstance(safe, (dict, list)) or not safe:
        return None
    try:
        serialized = _dump_compact(safe)
    except (TypeError, ValueError):
        serialized = ""
    if not serialized:
        return None
    keys: list[str] = []
    if isinstance(safe, dict):
        keys = [_text(key, 64) for key in list(safe.keys())[:24]]
    return {
        "keys": keys,
        "preview": serialized[:max_chars],
        "truncated": len(serialized) > max_chars,
    }


def _attachment_meta(
    data_root: Path,
    record: dict[str, Any],
    index: int,
    raw_item: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """返回 (可输出附件元数据, resolve_attachment 结果或 None)。"""
    raw_archive_path = ""
    if isinstance(raw_item, dict):
        value = raw_item.get("archive_path")
        if isinstance(value, str):
            raw_archive_path = value.strip()[:400]
    fallback: dict[str, Any] = {
        "index": index,
        "kind": _text(raw_item.get("kind") if isinstance(raw_item, dict) else "", 40) or "unknown",
        "name": _text(raw_item.get("name") if isinstance(raw_item, dict) else "", 200),
        "size": 0,
        "mime": "",
        "is_image": False,
        "available": False,
        "reason": "invalid_metadata",
        "archive_path": raw_archive_path,
        "sha256": "",
        "display_name": f"附件 {index + 1}",
    }
    try:
        info = web.resolve_attachment(data_root, record, index)
    except Exception:  # noqa: BLE001 - 单条附件损坏不影响整条记录
        return fallback, None
    meta: dict[str, Any] = {
        "index": index,
        "kind": _text(info.get("kind"), 40) or "unknown",
        "name": _text(info.get("name"), 200),
        "size": int(info.get("size") or 0),
        "mime": _text(info.get("mime"), 80),
        "is_image": bool(info.get("is_image")),
        "available": bool(info.get("available")),
        "reason": _text(info.get("reason"), 60),
        "archive_path": raw_archive_path,
        "sha256": _text(info.get("sha256"), 80),
        "display_name": _text(info.get("display_name"), 200),
    }
    return meta, info


def _read_images(
    data_root: Path,
    record: dict[str, Any],
    attachment_metas: list[dict[str, Any]],
    resolved: dict[int, dict[str, Any]],
    *,
    include_images: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """读取可返回给视觉模型的图片（有数量与字节上限）。"""
    images_meta: list[dict[str, Any]] = []
    payloads: list[dict[str, Any]] = []
    if not include_images:
        return images_meta, payloads
    total_bytes = 0
    for meta in attachment_metas:
        index = int(meta["index"])
        info = resolved.get(index)
        if not info or not info.get("available") or not info.get("is_image"):
            continue
        if len(payloads) >= MAX_IMAGES:
            meta["image_skipped"] = "image_limit"
            continue
        path = info.get("_path")
        if not isinstance(path, Path):
            meta["image_skipped"] = "not_found"
            continue
        try:
            size = path.stat().st_size
            if size <= 0:
                meta["image_skipped"] = "empty"
                continue
            if size > MAX_IMAGE_BYTES:
                meta["image_skipped"] = "too_large"
                continue
            if total_bytes + size > MAX_IMAGE_TOTAL_BYTES:
                meta["image_skipped"] = "total_limit"
                continue
            raw_bytes = path.read_bytes()
        except OSError:
            meta["image_skipped"] = "read_error"
            continue
        if not raw_bytes:
            meta["image_skipped"] = "empty"
            continue
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        mime = _text(meta.get("mime"), 80) or "image/png"
        if not mime.startswith("image/"):
            meta["image_skipped"] = "not_image"
            continue
        archive_path = _text(meta.get("archive_path"), 400)
        total_bytes += len(raw_bytes)
        meta["image_returned"] = True
        payloads.append(
            {
                "index": index,
                "mime": mime,
                "bytes": len(raw_bytes),
                "archive_path": archive_path,
                "base64": encoded,
            }
        )
        images_meta.append(
            {
                "index": index,
                "mime": mime,
                "bytes": len(raw_bytes),
                "archive_path": archive_path,
                "returned": True,
            }
        )
    return images_meta, payloads


def _build_record_payload(
    record: dict[str, Any],
    *,
    data_root: Path,
    messages_root: Path,
    scope: str,
    day: str,
    include_images: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    full_text = str(record.get("text") or "")
    text = full_text if len(full_text) <= MAX_GET_TEXT_CHARS else full_text[:MAX_GET_TEXT_CHARS]
    types_value = record.get("types")
    types = (
        [_text(item, 40) for item in types_value[:16]]
        if isinstance(types_value, list)
        else []
    )
    raw_attachments = _attachments(record)
    metas: list[dict[str, Any]] = []
    resolved: dict[int, dict[str, Any]] = {}
    attachments_truncated = len(raw_attachments) > MAX_ATTACHMENTS
    for index in range(min(len(raw_attachments), MAX_ATTACHMENTS)):
        meta, info = _attachment_meta(data_root, record, index, raw_attachments[index])
        metas.append(meta)
        if info is not None:
            resolved[index] = info
    images_meta, image_payloads = _read_images(
        data_root,
        record,
        metas,
        resolved,
        include_images=include_images,
    )
    group_name = record.get("group_name")
    if not (isinstance(group_name, str) and group_name.strip()):
        try:
            group_name = scope_name(messages_root, scope)
        except Exception:  # noqa: BLE001
            group_name = ""
    payload_record: dict[str, Any] = {
        "scope": _text(scope, MAX_SCOPE_CHARS),
        "day": _text(record.get("day") or day, 32),
        "at": _text(record.get("at"), 64),
        "ts": record.get("ts") if isinstance(record.get("ts"), (int, float)) else None,
        "group_name": _text(group_name, 120),
        "sender_id": _text(record.get("sender_id"), 128),
        "sender_name": _text(record.get("sender_name"), 120),
        "message_id": _text(record.get("message_id"), MAX_MESSAGE_ID_CHARS),
        "direction": _text(record.get("direction"), 16),
        "at_bot": bool(record.get("at_bot")),
        "text": text,
        "text_truncated": len(full_text) > MAX_GET_TEXT_CHARS,
        "types": types,
        "attachments": metas,
        "attachments_truncated": attachments_truncated,
        "archive_event": _safe_archive_event(record.get("archive_event")),
        "raw_event_summary": _summarize_raw_event(record.get("raw_event")),
        "extra_summary": _summarize_raw_event(record.get("extra"), max_chars=500),
        "is_event": is_event_record(record),
    }
    return payload_record, image_payloads


def _fit_get_payload(payload: dict[str, Any], *, max_chars: int = MAX_GET_CHARS) -> dict[str, Any]:
    """限制文本载荷长度；``image_payloads`` 的 base64 由调用方单独放进 ImageContent。"""

    def text_size() -> int:
        return len(_dump_compact({k: v for k, v in payload.items() if k != "image_payloads"}))

    if text_size() <= max_chars:
        return payload
    record = payload.get("record")
    if not isinstance(record, dict):
        return payload
    payload["output_truncated"] = True

    def too_big() -> bool:
        return text_size() > max_chars

    if isinstance(record.get("extra_summary"), dict):
        record["extra_summary"] = None
    if too_big() and isinstance(record.get("raw_event_summary"), dict):
        summary = record["raw_event_summary"]
        summary["preview"] = _text(summary.get("preview"), 400)
        summary["truncated"] = True
    if too_big() and isinstance(record.get("archive_event"), dict):
        value = record["archive_event"]
        record["archive_event"] = {
            "keys": [_text(key, 64) for key in list(value.keys())[:16]],
            "preview": _dump_compact(value)[:400],
            "truncated": True,
        }
    if too_big():
        text = str(record.get("text") or "")
        record["text"] = text[:1200]
        record["text_truncated"] = True
    if too_big():
        attachments = record.get("attachments")
        if isinstance(attachments, list):
            while len(attachments) > 1 and too_big():
                attachments.pop()
            record["attachments_truncated"] = True
    if too_big():
        record["text"] = str(record.get("text") or "")[:400]
        if isinstance(record.get("attachments"), list):
            record["attachments"] = record["attachments"][:1]
            record["attachments_truncated"] = True
    return payload


def get_message(
    messages_root: str | Path,
    *,
    current_scope: str,
    cross_scope: bool = False,
    message_id: Any,
    scope: Any = "",
    include_images: Any = True,
    data_dir: str | Path | None = None,
) -> dict[str, Any]:
    """按消息 ID 获取完整归档记录（含附件元数据、事件摘要与可选图片内容）。"""
    root = Path(messages_root)
    data_root = Path(data_dir) if data_dir is not None else root.parent
    target = _clean_arg(message_id, MAX_MESSAGE_ID_CHARS + 1)
    if not target:
        return _error("缺少 message_id")
    if len(target) > MAX_MESSAGE_ID_CHARS:
        return _error(f"message_id 过长（最多 {MAX_MESSAGE_ID_CHARS} 字符）")
    if _has_control_chars(target):
        return _error("message_id 含有非法控制字符")
    include_flag, error = _parse_bool_arg(
        include_images, default=True, name="include_images"
    )
    if error:
        return _error(error)
    scopes, all_scopes, error = resolve_scopes(
        root,
        current_scope=current_scope,
        cross_scope=bool(cross_scope),
        requested_scope=scope,
    )
    if error:
        return _error(error)

    started = time.monotonic()
    budget = web._new_budget(MAX_GET_RECORDS, MAX_GET_BYTES, MAX_GET_SECONDS)
    found: dict[str, Any] | None = None
    found_scope = ""
    found_day = ""
    budget_days = 0
    for current in scopes:
        if found is not None or budget["truncated"]:
            break
        for day in reversed(list_days(root, current)):
            budget_days += 1
            budget["days"] = budget_days
            if _budget_hit(budget, MAX_SEARCH_DAYS * 4):
                break
            path = day_path(root, current, day)
            if not path.is_file():
                continue
            for record in _iter_day_desc(path, budget):
                value = str(record.get("message_id") or "").strip()
                if value != target:
                    continue
                if found is None:
                    found, found_scope, found_day = record, current, day
                if str(record.get("text") or "").strip():
                    found, found_scope, found_day = record, current, day
                    break
            if found is not None and str(found.get("text") or "").strip():
                break
        if found is not None and str(found.get("text") or "").strip():
            break
    if found is None:
        payload = _error(
            "归档中未找到该消息 ID（可能尚未归档、消息已过期清理或不属于可查询会话）",
            code="not_found",
        )
        payload["truncated"] = bool(budget["truncated"])
        if budget["truncated"]:
            payload["hint"] = "查询扫描预算已耗尽，可尝试显式指定 scope/day 或稍后重试。"
        payload["scan"] = _budget_summary(budget, started)
        return payload

    record_payload, image_payloads = _build_record_payload(
        found,
        data_root=data_root,
        messages_root=root,
        scope=found_scope,
        day=found_day,
        include_images=include_flag,
    )
    payload: dict[str, Any] = {
        "ok": True,
        "action": "get",
        "scope": found_scope,
        "all_scopes": all_scopes,
        "record": record_payload,
        "images_returned": len(image_payloads),
        "images_available": any(
            bool(meta.get("available")) and bool(meta.get("is_image"))
            for meta in record_payload["attachments"]
        ),
        "scan": _budget_summary(budget, started),
    }
    if image_payloads:
        payload["image_payloads"] = image_payloads
    return _fit_get_payload(payload)

# ---------------------------------------------------------------- 近期撤回事件提示


def _record_ts(record: dict[str, Any]) -> float | None:
    value = record.get("ts")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    at = record.get("at")
    if isinstance(at, str) and at.strip():
        try:
            return float(datetime.fromisoformat(at.strip()).timestamp())
        except (ValueError, OSError, OverflowError):
            return None
    return None


def _day_from_ts(stamp: float) -> str:
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")
    except (OSError, OverflowError, ValueError):
        return ""


def _recall_event_entry(record: dict[str, Any], stamp: float) -> dict[str, Any] | None:
    archive_event = record.get("archive_event")
    if not isinstance(archive_event, dict) or not archive_event:
        return None
    kind = _text(archive_event.get("kind"), 64).strip().lower()
    if kind != "recall":
        return None
    return {
        "ts": stamp,
        "target_message_id": _text(
            archive_event.get("target_message_id"), MAX_MESSAGE_ID_CHARS
        ).strip(),
        "operator_name": _text(archive_event.get("operator_name"), 60).strip(),
        "operator_id": _text(archive_event.get("operator_id"), 60).strip(),
        "author_name": _text(archive_event.get("author_name"), 60).strip(),
        "author_id": _text(archive_event.get("author_id"), 60).strip(),
        "notice_text": (
            _text(archive_event.get("text"), 200).strip()
            or _text(archive_event.get("notice_text"), 200).strip()
        ),
        "recalled_text": _text(archive_event.get("recalled_text"), 300).strip(),
        "member_revoke": bool(archive_event.get("member_revoke", False)),
    }


def _file_recall_entries(
    path: Path, budget: dict[str, Any]
) -> list[dict[str, Any]]:
    """读一个天文件里的撤回事件候选；按 (mtime_ns, size) 内存缓存。

    当天没有撤回事件时也缓存空列表，后续 LLM 请求只需 stat 无需重读/解析。
    """
    try:
        stat = path.stat()
    except OSError:
        return []
    signature = (int(stat.st_mtime_ns), int(stat.st_size))
    key = str(path.resolve(strict=False))
    with _RECALL_CACHE_LOCK:
        cached = _RECALL_FILE_CACHE.get(key)
        if cached is not None and cached[0] == signature:
            _RECALL_FILE_CACHE.move_to_end(key)
            return [dict(item) for item in cached[1]]

    truncated_before = bool(budget.get("truncated"))
    entries: list[dict[str, Any]] = []
    for record in web._iter_budgeted(path, budget):
        stamp = _record_ts(record)
        if stamp is None:
            continue
        entry = _recall_event_entry(record, stamp)
        if entry is not None:
            entries.append(entry)
    if not truncated_before and not budget.get("truncated"):
        with _RECALL_CACHE_LOCK:
            _RECALL_FILE_CACHE[key] = (
                signature,
                [dict(item) for item in entries],
            )
            _RECALL_FILE_CACHE.move_to_end(key)
            while len(_RECALL_FILE_CACHE) > _RECALL_CACHE_MAX_FILES:
                _RECALL_FILE_CACHE.popitem(last=False)
    return entries


def recent_recall_events(
    messages_root: str | Path,
    *,
    scope: Any,
    now: float | None = None,
    ttl_s: Any = RECALL_CONTEXT_TTL_S,
    max_items: Any = RECALL_CONTEXT_MAX_ITEMS,
) -> list[dict[str, Any]]:
    """读取某会话归档里 TTL 内最近的 ``archive_event.kind == "recall"`` 事件。

    只依赖归档目录与平台中立 ``archive_event`` 约定；按会话隔离；扫描天数、
    记录数、字节与耗时均有上限。返回按时间从旧到新、按目标消息 ID 去重后的
    最多 ``max_items`` 条事件摘要。
    """
    scope_text = _clean_arg(scope, MAX_SCOPE_CHARS + 1)
    if not scope_text or len(scope_text) > MAX_SCOPE_CHARS or _has_control_chars(scope_text):
        return []
    try:
        ttl = float(ttl_s)
        limit = int(max_items)
    except (TypeError, ValueError):
        return []
    if ttl <= 0 or limit <= 0:
        return []
    moment = float(now) if now is not None else time.time()
    cutoff = moment - ttl
    start_day = _day_from_ts(cutoff)
    end_day = _day_from_ts(moment)
    if not start_day or not end_day:
        return []
    root = Path(messages_root)
    if not root.is_dir():
        return []
    days = [
        day
        for day in list_days(root, scope_text)
        if start_day <= day <= end_day
    ]
    days.sort(reverse=True)
    budget = web._new_budget(
        RECALL_CONTEXT_MAX_SCAN_RECORDS,
        RECALL_CONTEXT_MAX_SCAN_BYTES,
        RECALL_CONTEXT_MAX_SCAN_SECONDS,
    )
    candidates: list[dict[str, Any]] = []
    for day in days:
        path = day_path(root, scope_text, day)
        if not path.is_file():
            continue
        for entry in _file_recall_entries(path, budget):
            stamp = float(entry.get("ts") or 0.0)
            if stamp < cutoff or stamp > moment:
                continue
            candidates.append(entry)
        if budget["truncated"]:
            break
    candidates.sort(key=lambda item: float(item.get("ts") or 0.0), reverse=True)
    picked: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    for item in candidates:
        target = str(item.get("target_message_id") or "")
        if target:
            if target in seen_targets:
                continue
            seen_targets.add(target)
        picked.append(item)
        if len(picked) >= limit:
            break
    picked.reverse()
    return picked


def _prompt_text(value: Any, limit: int) -> str:
    text = _text(value, limit).strip()
    return "".join(
        " " if (ord(ch) < 0x20 or ord(ch) == 0x7F) else ch for ch in text
    ).strip()


def _format_recall_event_line(event: dict[str, Any]) -> str:
    target = _prompt_text(event.get("target_message_id"), MAX_MESSAGE_ID_CHARS)
    parts = [f"被撤回消息 ID：{target}" if target else "被撤回消息 ID：未知"]
    operator = _prompt_text(event.get("operator_name"), 60) or _prompt_text(
        event.get("operator_id"), 60
    )
    if operator:
        parts.append(f"操作者：{operator}")
    author = _prompt_text(event.get("author_name"), 60)
    author_id = _prompt_text(event.get("author_id"), 60)
    if author and author != operator:
        parts.append(f"原作者：{author}")
    elif not author and author_id and author_id != operator:
        parts.append(f"原作者：{author_id}")
    notice = _prompt_text(event.get("notice_text"), 200)
    if notice:
        parts.append(f"撤回提示：{notice}")
    recalled = _prompt_text(event.get("recalled_text"), 300)
    if recalled:
        recalled = recalled.replace("\r\n", "\n").replace("\r", "\n")
        recalled = recalled.replace("\n", " / ")
        parts.append(f"归档原文：「{recalled}」")
    return "- " + "；".join(parts)


def format_recall_context_block(
    events: list[dict[str, Any]],
    *,
    ttl_s: Any = RECALL_CONTEXT_TTL_S,
) -> str:
    """把近期撤回事件格式化成平台中立的系统提示块；无事件返回空串。"""
    if not events:
        return ""
    try:
        minutes = max(1, int(round(float(ttl_s) / 60)))
    except (TypeError, ValueError):
        minutes = max(1, int(round(RECALL_CONTEXT_TTL_S / 60)))
    lines = [
        RECALL_CONTEXT_BLOCK_START,
        (
            f"以下为本会话最近 {minutes} 分钟内的消息撤回事件"
            "（来自消息归档的平台中立 archive_event）："
        ),
        (
            f"如需查看被撤回消息的原文、附件或原图，请调用工具 {RECALL_CONTEXT_TOOL}，"
            "把对应的被撤回消息 ID 作为 message_id 传入查询。"
        ),
        *(_format_recall_event_line(event) for event in events),
        RECALL_CONTEXT_BLOCK_END,
    ]
    return "\n".join(lines)


def format_recent_recall_block(
    messages_root: str | Path,
    *,
    scope: Any,
    now: float | None = None,
    ttl_s: Any = RECALL_CONTEXT_TTL_S,
    max_items: Any = RECALL_CONTEXT_MAX_ITEMS,
) -> str:
    """读取当前会话归档并生成近期撤回提示块；无相关事件时返回空串。"""
    events = recent_recall_events(
        messages_root,
        scope=scope,
        now=now,
        ttl_s=ttl_s,
        max_items=max_items,
    )
    return format_recall_context_block(events, ttl_s=ttl_s)


def inject_recent_recalls_into_request(
    req: Any,
    messages_root: str | Path,
    *,
    scope: Any,
    now: float | None = None,
    ttl_s: Any = RECALL_CONTEXT_TTL_S,
    max_items: Any = RECALL_CONTEXT_MAX_ITEMS,
) -> bool:
    """把当前会话近期撤回提示块追加到 ``req.system_prompt`` 末尾。

    返回是否真的追加了内容；没有相关事件或请求已带同标记时不追加。
    """
    block = format_recent_recall_block(
        messages_root,
        scope=scope,
        now=now,
        ttl_s=ttl_s,
        max_items=max_items,
    )
    if not block:
        return False
    current = getattr(req, "system_prompt", "") or ""
    if not isinstance(current, str):
        current = str(current)
    if RECALL_CONTEXT_BLOCK_START in current:
        return False
    if current.strip():
        setattr(req, "system_prompt", f"{current.rstrip()}\n\n{block}")
    else:
        setattr(req, "system_prompt", block)
    return True
