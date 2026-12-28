"""把 AstrBot 事件转成归档记录：文本摘要、组件类型、附件与通用事件透传。

不导入 AstrBot，按组件类名和普通属性读取，方便纯 Python 单测构造假组件。
字段与旧 ``memory_person`` 的 JSONL 兼容，并在末尾追加 ``attachments``、
有界且脱敏的 ``raw_event`` 以及可选的平台中立 ``archive_event``。
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from .scope_names import sanitize_group_name

_IN_TEXT = {
    "Plain": "",
    "Image": "[图片]",
    "Record": "[语音]",
    "Video": "[视频]",
    "Face": "[表情]",
    "Json": "[应用消息]",
    "Forward": "[合并转发]",
    "Nodes": "[合并转发]",
    "Node": "[合并转发]",
    "File": "[文件]",
    "Unknown": "[不支持的消息类型]",
}

_TYPE_NAMES = {
    "Plain": "text",
    "Image": "image",
    "Record": "voice",
    "Video": "video",
    "Face": "emoji",
    "Json": "app",
    "Forward": "forward",
    "Nodes": "forward",
    "Node": "forward",
    "File": "file",
    "At": "at",
    "AtAll": "at",
    "Reply": "reply",
}

_ATTACHMENT_KINDS = {
    "Image": "image",
    "Record": "voice",
    "Video": "video",
    "File": "file",
}

MAX_FIELD_CHARS = 2048
MAX_EXTRA_KEYS = 32
MAX_EXTRA_TOTAL_CHARS = 4000

# 通用 raw_event 透传边界：嵌套深度、单层键/列表长度、单字符串长度、
# 节点总数与总字符/序列化长度全部有上限，防止把大报文写进归档。
MAX_RAW_EVENT_DEPTH = 4
MAX_RAW_EVENT_KEYS = 32
MAX_RAW_EVENT_LIST = 16
MAX_RAW_EVENT_STRING = 500
MAX_RAW_EVENT_NODES = 200
MAX_RAW_EVENT_TOTAL_CHARS = 3500
MAX_RAW_EVENT_SERIALIZED = 4000

MAX_ARCHIVE_EVENT_KEYS = 32
MAX_ARCHIVE_EVENT_TOTAL_CHARS = 4000
_ARCHIVE_EVENT_FIELD_LIMITS = {
    "kind": 64,
    "target_message_id": 128,
    "text": 500,
    "notice_text": 200,
    "recalled_text": 500,
    "operator_id": 128,
    "operator_name": 120,
    "author_id": 128,
    "author_name": 120,
    "room_name": 120,
    "chatroom_name": 120,
    "group_name": 120,
    "channel_id": 128,
    "channel_name": 120,
}
_SENSITIVE_KEY_TOKENS = (
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "authorization",
    "cookie",
    "credential",
    "api_key",
    "apikey",
    "access_key",
    "secret_key",
    "private_key",
    "session_key",
)
_REDACTED = "[REDACTED]"


def _component_type(component: object) -> str:
    return type(component).__name__


def _raw_field(component: object, name: str) -> Any:
    """读取组件字段，避免触发会下载文件的属性（如 File.file）。"""
    data = getattr(component, "__dict__", None)
    if isinstance(data, dict) and name in data:
        return data.get(name)
    try:
        return getattr(component, name, None)
    except Exception:  # noqa: BLE001 - 属性读取失败按缺失处理
        return None


def _text_value(value: Any, limit: int = MAX_FIELD_CHARS) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        text = str(int(value)) if float(value).is_integer() else str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return ""
    if len(text) > limit:
        return text[:limit]
    return text


def render_chain(chain: Iterable[Any] | None, self_id: str = "") -> tuple[str, bool, list[str]]:
    """把消息链渲染成可读文本，同时返回是否 @ 机器人与组件类型列表。"""
    if not chain:
        return "", False, []
    parts: list[str] = []
    at_bot = False
    types: list[str] = []
    pending_quote = ""
    for component in chain:
        name = _component_type(component)
        kind = _TYPE_NAMES.get(name)
        if kind and kind not in types:
            types.append(kind)

        if name == "Plain":
            parts.append(str(getattr(component, "text", "") or ""))
        elif name in ("At", "AtAll"):
            qq = str(getattr(component, "qq", "") or "")
            label = str(getattr(component, "name", "") or "")
            if name == "AtAll" or qq == "all":
                parts.append("@全体成员")
            else:
                if self_id and qq == str(self_id):
                    at_bot = True
                    parts.append("@机器人")
                else:
                    parts.append(f"@{label or qq}")
        elif name == "Reply":
            sender = str(getattr(component, "sender_nickname", "") or "").strip()
            quoted = str(getattr(component, "message_str", "") or "").strip()
            if quoted:
                prefix = f"{sender}：" if sender else ""
                pending_quote = f"[引用 {prefix}{quoted}]"
        elif name == "File":
            filename = str(getattr(component, "name", "") or "").strip()
            parts.append(f"[文件 {filename}]" if filename else "[文件]")
        elif name == "Image":
            parts.append("[图片]")
        elif name == "Record":
            parts.append("[语音]")
        elif name == "Video":
            parts.append("[视频]")
        elif name in _IN_TEXT:
            parts.append(_IN_TEXT[name])
        else:
            parts.append("")
    body = "".join(part for part in parts if part).strip()
    if pending_quote:
        body = f"{pending_quote} {body}".strip()
    return body, at_bot, types


def _file_uri_to_path(value: str) -> str:
    try:
        parsed = urlparse(value)
    except ValueError:
        return ""
    raw = unquote(parsed.path or "")
    if parsed.netloc and parsed.netloc not in ("", "localhost"):
        raw = f"//{parsed.netloc}{raw}"
    if os.name == "nt" and raw.startswith("/") and len(raw) > 2 and raw[2] == ":":
        raw = raw[1:]
    return raw


def _local_path_from(*values: Any) -> str:
    """从若干候选值里取一个真实的本地文件路径。

    只接受 ``file://`` URI、绝对路径、或确实存在于当前工作目录的相对路径；
    裸 resource_id（如 QQ 视频的 ``file`` 字段）或并不存在的相对文件名一律
    返回 ``""``，绝不把资源 ID ``abspath`` 成假路径写进归档。
    """
    for value in values:
        text = _text_value(value, MAX_FIELD_CHARS)
        if not text:
            continue
        lower = text.lower()
        if lower.startswith("file://"):
            decoded = _file_uri_to_path(text)
            if decoded:
                try:
                    return os.path.abspath(decoded)
                except OSError:
                    continue
            continue
        if "://" in text or lower.startswith(("base64:", "data:")):
            continue
        try:
            if os.path.isabs(text):
                return os.path.abspath(text)
            # 相对路径只有在当前工作目录下确实存在时才接受。
            if os.path.exists(text):
                return os.path.abspath(text)
        except OSError:
            continue
    return ""


def _stat_size(path: str) -> int:
    if not path:
        return 0
    try:
        if os.path.isfile(path):
            return int(os.stat(path).st_size)
    except OSError:
        pass
    return 0


def _attachment_from_component(component: object, *, source: str = "") -> dict[str, Any] | None:
    name = _component_type(component)
    kind = _ATTACHMENT_KINDS.get(name)
    if kind is None:
        return None

    if name == "File":
        raw_file = _raw_field(component, "file_")
        if not raw_file:
            # File.file 是可能触发下载的属性，只接受实例字典里显式存的值。
            data = getattr(component, "__dict__", None)
            if isinstance(data, dict):
                raw_file = data.get("file")
        path = _local_path_from(_raw_field(component, "path"), raw_file)
        attachment: dict[str, Any] = {
            "kind": "file",
            "path": path,
            "file": _text_value(raw_file),
            "name": _text_value(_raw_field(component, "name")),
            "size": _stat_size(path),
        }
        url = _text_value(_raw_field(component, "url"))
        if url:
            attachment["url"] = url
    else:
        raw_path = _raw_field(component, "path")
        raw_file = _raw_field(component, "file")
        path = _local_path_from(raw_path, raw_file)
        attachment = {
            "kind": kind,
            "path": path,
            "file": _text_value(raw_file),
            "name": _text_value(_raw_field(component, "name")),
            "size": _stat_size(path),
        }
        url = _text_value(_raw_field(component, "url"))
        if url:
            attachment["url"] = url

    if source:
        attachment["source"] = source
    return attachment


def collect_attachments(chain: Iterable[Any] | None, *, source: str = "") -> list[dict[str, Any]]:
    """收集消息链里的媒体组件；同时遍历 Reply.chain 与合并转发节点内容。"""
    if not chain:
        return []
    result: list[dict[str, Any]] = []
    for component in chain:
        name = _component_type(component)
        if name == "Reply":
            nested = getattr(component, "chain", None)
            result.extend(collect_attachments(nested, source="reply"))
            continue
        if name == "Node":
            nested = getattr(component, "content", None)
            result.extend(collect_attachments(nested, source="forward"))
            continue
        if name == "Nodes":
            for node in getattr(component, "nodes", None) or []:
                nested = getattr(node, "content", None)
                result.extend(collect_attachments(nested, source="forward"))
            continue
        attachment = _attachment_from_component(component, source=source)
        if attachment is not None:
            result.append(attachment)
    return result


def visible_attachments(record: dict[str, Any]) -> list[Any]:
    """返回记录里对用户可见的附件，忽略旧记录中 ``kind == "emoji"`` 的伪附件。

    Face 表情在旧版本被误写进 ``attachments``（``kind=emoji``、``path`` 为空），
    前端会把它渲染成「附件 · 不可用文件」。新记录已不再产生 emoji 附件，这里
    统一在读取侧过滤，保证旧记录的展示、计数、预览与 AI 工具都不再把它当成附件。
    非 dict 条目（历史坏数据）原样保留，交由上层按既有逻辑处理。
    """
    attachments = record.get("attachments") if isinstance(record, dict) else None
    if not isinstance(attachments, list):
        return []
    return [
        item
        for item in attachments
        if not (
            isinstance(item, dict)
            and str(item.get("kind") or "").strip().lower() == "emoji"
        )
    ]


def _is_sensitive_key(key: Any) -> bool:
    lowered = str(key or "").casefold()
    return any(token in lowered for token in _SENSITIVE_KEY_TOKENS)


def _raw_budget_text(text: str, limit: int, state: dict[str, Any]) -> str:
    """在单字段与总字符预算内截断字符串，不修改输入。"""
    value = str(text)
    if len(value) > limit:
        value = value[:limit]
        state["truncated"] = True
    remaining = int(state.get("remaining", 0))
    if remaining <= 0:
        if value:
            state["truncated"] = True
        return ""
    if len(value) > remaining:
        value = value[:remaining]
        state["truncated"] = True
    state["remaining"] = remaining - len(value)
    return value


def _raw_budget_key(key: Any, state: dict[str, Any]) -> str:
    raw = key if isinstance(key, str) else str(key)
    value = raw.strip()[:64]
    remaining = int(state.get("remaining", 0))
    if not value:
        return ""
    if remaining <= 0:
        state["truncated"] = True
        return ""
    if len(value) > remaining:
        value = value[:remaining]
        state["truncated"] = True
    state["remaining"] = remaining - len(value)
    return value


def _sanitize_raw_value(
    value: Any,
    *,
    depth: int,
    state: dict[str, Any],
    seen: set[int],
) -> Any:
    """把任意原始值转成有界、可 JSON 序列化、已脱敏的对象，绝不修改原对象。"""
    state["nodes"] = int(state.get("nodes", 0)) + 1
    if state["nodes"] > MAX_RAW_EVENT_NODES:
        state["truncated"] = True
        return "[TRUNCATED]"
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        return str(value)
    if isinstance(value, str):
        return _raw_budget_text(value, MAX_RAW_EVENT_STRING, state)
    if isinstance(value, (bytes, bytearray)):
        try:
            decoded = bytes(value[:MAX_RAW_EVENT_STRING]).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - 任意对象读取失败按空串处理
            decoded = ""
        return _raw_budget_text(decoded, MAX_RAW_EVENT_STRING, state)
    if depth >= MAX_RAW_EVENT_DEPTH:
        state["truncated"] = True
        return "[TRUNCATED]"
    if isinstance(value, dict):
        object_id = id(value)
        if object_id in seen:
            return "[CIRCULAR]"
        seen.add(object_id)
        try:
            result: dict[str, Any] = {}
            for index, (key, item) in enumerate(value.items()):
                if index >= MAX_RAW_EVENT_KEYS:
                    state["truncated"] = True
                    break
                key_text = _raw_budget_key(key, state)
                if not key_text:
                    continue
                if _is_sensitive_key(key):
                    result[key_text] = _REDACTED
                    remaining = int(state.get("remaining", 0))
                    if remaining > 0:
                        state["remaining"] = max(0, remaining - len(_REDACTED))
                    continue
                result[key_text] = _sanitize_raw_value(
                    item,
                    depth=depth + 1,
                    state=state,
                    seen=seen,
                )
            return result
        finally:
            seen.discard(object_id)
    if isinstance(value, (list, tuple)):
        object_id = id(value)
        if object_id in seen:
            return "[CIRCULAR]"
        seen.add(object_id)
        try:
            items = list(value)
            if len(items) > MAX_RAW_EVENT_LIST:
                state["truncated"] = True
            result_list: list[Any] = []
            for item in items[:MAX_RAW_EVENT_LIST]:
                result_list.append(
                    _sanitize_raw_value(
                        item,
                        depth=depth + 1,
                        state=state,
                        seen=seen,
                    )
                )
            return result_list
        finally:
            seen.discard(object_id)
    if isinstance(value, (set, frozenset)):
        items = sorted(value, key=lambda item: str(item))[:MAX_RAW_EVENT_LIST]
        if len(value) > MAX_RAW_EVENT_LIST:
            state["truncated"] = True
        return [
            _sanitize_raw_value(item, depth=depth + 1, state=state, seen=seen)
            for item in items
        ]
    try:
        text = str(value)
    except Exception:  # noqa: BLE001 - 不可序列化对象安全降级为截断字符串
        text = f"<{type(value).__name__}>"
    return _raw_budget_text(text, MAX_RAW_EVENT_STRING, state)


def sanitize_raw_event(raw: Any) -> Any:
    """把事件原始数据转成有界、JSON 安全、凭据脱敏的副本。

    * 不修改原 ``raw`` 对象，也不保留任何平台专属字段假设；
    * 限制嵌套深度、键数、列表长度、字符串长度、节点数与序列化体积；
    * 键名含 token/password/authorization/cookie/secret 等凭据含义时替换为
      ``[REDACTED]``；
    * 不可序列化对象降级为截断字符串，循环引用标记 ``[CIRCULAR]``；
    * 空原始数据返回 ``None``。
    """
    if raw is None:
        return None
    if isinstance(raw, (dict, list, tuple, str, bytes, bytearray)) and len(raw) == 0:
        return None
    state: dict[str, Any] = {
        "remaining": MAX_RAW_EVENT_TOTAL_CHARS,
        "nodes": 0,
        "truncated": False,
    }
    try:
        safe = _sanitize_raw_value(raw, depth=0, state=state, seen=set())
    except Exception:  # noqa: BLE001 - 任意原始对象异常时退回截断字符串
        try:
            preview = str(raw)[:MAX_RAW_EVENT_STRING]
        except Exception:  # noqa: BLE001
            preview = f"<{type(raw).__name__}>"
        return {"_truncated": True, "preview": preview}
    if isinstance(safe, (dict, list)):
        if not safe:
            return None
        try:
            serialized = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            serialized = ""
        if not serialized:
            return None
        if len(serialized) > MAX_RAW_EVENT_SERIALIZED:
            preview = serialized[: MAX_RAW_EVENT_SERIALIZED - 64]
            return {"_truncated": True, "preview": preview}
        return safe
    if safe is None:
        return None
    if isinstance(safe, str) and not safe:
        return None
    return {"value": safe}


def _sanitize_archive_event(value: Any) -> dict[str, Any]:
    """校验/截断可选的平台中立 ``archive_event``，只接受有界平铺结构。"""
    if not isinstance(value, dict) or not value:
        return {}
    result: dict[str, Any] = {}
    used_chars = 0
    for key, item in value.items():
        if len(result) >= MAX_ARCHIVE_EVENT_KEYS:
            break
        key_text = str(key or "").strip()[:64]
        if not key_text:
            continue
        if _is_sensitive_key(key_text):
            result[key_text] = _REDACTED
            continue
        limit = int(_ARCHIVE_EVENT_FIELD_LIMITS.get(key_text, 300))
        if isinstance(item, str):
            text = item[:limit]
            remaining = max(0, MAX_ARCHIVE_EVENT_TOTAL_CHARS - used_chars)
            if len(text) > remaining:
                text = text[:remaining]
            if text or item == "":
                result[key_text] = text
                used_chars += len(text)
        elif isinstance(item, (bool, type(None))):
            result[key_text] = item
        elif isinstance(item, int):
            result[key_text] = item
        elif isinstance(item, float):
            if math.isfinite(item):
                result[key_text] = item
        elif isinstance(item, (list, tuple)):
            remaining = max(0, MAX_ARCHIVE_EVENT_TOTAL_CHARS - used_chars)
            cleaned: list[Any] = []
            for entry in list(item)[:MAX_RAW_EVENT_LIST]:
                if isinstance(entry, str):
                    text = entry[:100]
                    cap = min(100, remaining)
                    if len(text) > cap:
                        text = text[:cap]
                    remaining -= len(text)
                    used_chars += len(text)
                    cleaned.append(text)
                elif isinstance(entry, (bool, type(None))):
                    cleaned.append(entry)
                elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
                    if isinstance(entry, float) and not math.isfinite(entry):
                        continue
                    cleaned.append(entry)
            result[key_text] = cleaned
        elif isinstance(item, dict):
            nested_state: dict[str, Any] = {
                "remaining": max(0, min(600, MAX_ARCHIVE_EVENT_TOTAL_CHARS - used_chars)),
                "nodes": 0,
                "truncated": False,
            }
            nested = _sanitize_raw_value(
                item, depth=1, state=nested_state, seen=set()
            )
            used_chars += max(0, 600 - int(nested_state.get("remaining", 0)))
            result[key_text] = nested
    return result


def _event_raw_message(event: object) -> Any:
    message_obj = getattr(event, "message_obj", None)
    raw = getattr(message_obj, "raw_message", None) if message_obj is not None else None
    if raw is None:
        raw = getattr(event, "raw_message", None)
    return raw


def _event_archive_event(event: object) -> dict[str, Any]:
    """读取适配器可选填充的 ``raw_message["archive_event"]``（也兼容事件属性）。"""
    raw = _event_raw_message(event)
    value = raw.get("archive_event") if isinstance(raw, dict) else None
    if value is None:
        value = getattr(event, "archive_event", None)
    return _sanitize_archive_event(value)


def _scope_is_group(scope: str) -> bool:
    text = (scope or "").strip()
    if not text:
        return False
    parts = text.split(":")
    if len(parts) >= 3:
        message_type = parts[1].lower()
        return "group" in message_type or parts[2].endswith("@chatroom")
    return text.endswith("@chatroom")


def is_group_scope(scope: str) -> bool:
    """判断 scope 是否为群聊（供群名补存/回填复用，语义同 ``_scope_is_group``）。"""
    return _scope_is_group(scope)


def event_group_name(event: object) -> str:
    """从事件取群名并清洗（非群聊、空名返回空串）。

    首选 AstrBot 标准的 ``event.message_obj.group.group_name``（入站、撤回与
    出站事件都沿用同一事件对象）；群对象存在但名称为空时，再回退消息原始
    字段里的通用群名字段。只认群对象或群 scope，绝不把私聊昵称当群名。
    """
    message_obj = getattr(event, "message_obj", None)
    group = getattr(message_obj, "group", None) if message_obj is not None else None
    if group is None:
        group = getattr(event, "group", None)
    group_id = ""
    if group is not None:
        group_id = str(getattr(group, "group_id", "") or "").strip()
        name = sanitize_group_name(getattr(group, "group_name", None))
        if name:
            return name
    scope = str(getattr(event, "unified_msg_origin", "") or "").strip()
    if group is None and not group_id and not _scope_is_group(scope):
        return ""
    if message_obj is not None:
        name = sanitize_group_name(getattr(message_obj, "group_name", None))
        if name:
            return name
    raw = getattr(message_obj, "raw_message", None) if message_obj is not None else None
    if not isinstance(raw, dict):
        raw = getattr(event, "raw_message", None)
    if isinstance(raw, dict):
        for key in ("room_name", "chatroom_name", "group_name"):
            name = sanitize_group_name(raw.get(key))
            if name:
                return name
    return ""


def _event_time(event: object, now: datetime | None) -> datetime:
    if now is not None:
        return now
    message_obj = getattr(event, "message_obj", None)
    stamp = getattr(message_obj, "timestamp", None)
    try:
        if stamp is not None:
            return datetime.fromtimestamp(float(stamp), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    return datetime.now(timezone.utc)


def _local_moment(event: object, tz: Any, now: datetime | None) -> tuple[datetime, str, float]:
    moment = _event_time(event, now)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(tz)
    day = local.strftime("%Y-%m-%d")
    return local, day, local.timestamp()


def _current_local_moment(
    tz: Any, now: datetime | None
) -> tuple[datetime, str, float]:
    """出站记录用的当前（或显式传入的）本地时间。

    出站回复可能晚于入站事件很多秒甚至跨过午夜，不能用入站事件时间戳，
    否则记录会落在入站日期/时间上。
    """
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    local = moment.astimezone(tz) if tz is not None else moment
    day = local.strftime("%Y-%m-%d")
    return local, day, local.timestamp()


def _event_kind_text(kind: str, archive_event: dict[str, Any]) -> str:
    notice = _text_value(archive_event.get("text"), 200)
    if not notice:
        notice = _text_value(archive_event.get("notice_text"), 200)
    if kind == "recall":
        return f"[撤回] {notice}" if notice else "[撤回消息]"
    return f"[事件:{kind}] {notice}".strip()


def inbound_record(
    event: object,
    *,
    tz: Any,
    now: datetime | None = None,
    self_id: str | None = None,
    media_archiver: Any | None = None,
) -> dict[str, Any] | None:
    """把一条入站事件转成归档记录。

    * 仍优先从标准 AstrBot 消息链取文本与附件，兼容旧 ``memory_person`` 字段；
    * 原始事件透传为有界脱敏的 ``raw_event``；
    * 适配器通过 ``raw_message["archive_event"]`` 可选提供平台中立事件元数据，
      归档只做通用校验/截断并存成 ``archive_event``；
    * 标准消息链为空但 ``raw_event`` 非空（撤回/通知/拍一拍等）也会落一条
      ``text`` 为事件占位的记录，不再依赖任何平台专属事件字段。
    """
    message_obj = getattr(event, "message_obj", None)
    chain = getattr(message_obj, "message", None)
    resolved_self = self_id
    if resolved_self is None:
        getter = getattr(event, "get_self_id", None)
        resolved_self = getter() if callable(getter) else ""
    text, at_bot, types = render_chain(chain, str(resolved_self or ""))
    attachments = collect_attachments(chain)
    if media_archiver is not None:
        attachments = media_archiver.archive_attachments(attachments)
    raw_event = sanitize_raw_event(_event_raw_message(event))
    archive_event = _event_archive_event(event)

    kind = ""
    if archive_event:
        kind = _text_value(archive_event.get("kind"), 64) or "event"
    if not text.strip():
        if archive_event:
            text = _event_kind_text(kind, archive_event)
        elif attachments:
            text = "[附件]"
        elif raw_event is not None:
            text = "[事件]"
            if "event" not in types:
                types.append("event")
        else:
            return None
    if kind and kind not in types:
        types.append(kind)

    sender_id = ""
    sender_name = ""
    get_id = getattr(event, "get_sender_id", None)
    get_name = getattr(event, "get_sender_name", None)
    if callable(get_id):
        sender_id = str(get_id() or "")
    if callable(get_name):
        sender_name = str(get_name() or "")

    local, day, ts = _local_moment(event, tz, now)
    group_name = event_group_name(event)
    record: dict[str, Any] = {
        "at": local.isoformat(timespec="seconds"),
        "ts": ts,
        "day": day,
        "scope": str(getattr(event, "unified_msg_origin", "") or "").strip(),
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_id": str(getattr(message_obj, "message_id", "") or ""),
        "text": text,
        "direction": "in",
        "at_bot": at_bot,
        "types": types,
        "attachments": attachments,
    }
    if group_name:
        record["group_name"] = group_name
    if archive_event:
        record["archive_event"] = archive_event
    if raw_event is not None:
        record["raw_event"] = raw_event
    return record


def outbound_record(
    event: object,
    *,
    tz: Any,
    now: datetime | None = None,
    sender_name: str = "机器人",
    media_archiver: Any | None = None,
) -> dict[str, Any] | None:
    """把机器人发出的回复记成 ``direction=out``，带出站消息链里的附件。"""
    result = getattr(event, "get_result", None)
    chain = getattr(result(), "chain", None) if callable(result) else None
    self_id = ""
    getter = getattr(event, "get_self_id", None)
    if callable(getter):
        self_id = str(getter() or "")
    text, _, types = render_chain(chain, self_id)
    attachments = collect_attachments(chain)
    if media_archiver is not None:
        attachments = media_archiver.archive_attachments(attachments)
    if not text.strip():
        if not attachments:
            return None
        text = "[附件]"
    local, day, ts = _current_local_moment(tz, now)
    group_name = event_group_name(event)
    record: dict[str, Any] = {
        "at": local.isoformat(timespec="seconds"),
        "ts": ts,
        "day": day,
        "scope": str(getattr(event, "unified_msg_origin", "") or "").strip(),
        "sender_id": self_id,
        "sender_name": sender_name,
        "message_id": "",
        "text": text,
        "direction": "out",
        "at_bot": False,
        "types": types,
        "attachments": attachments,
    }
    if group_name:
        record["group_name"] = group_name
    return record
