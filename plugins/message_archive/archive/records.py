"""把 AstrBot 事件转成归档记录：文本摘要、组件类型、附件与事件元数据。

不导入 AstrBot，按组件类名和普通属性读取，方便纯 Python 单测构造假组件。
字段与旧 ``memory_person`` 的 JSONL 完全向后兼容，并在末尾追加
``attachments`` / ``extra``。
"""

from __future__ import annotations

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
    "Face": "emoji",
}

MAX_FIELD_CHARS = 2048
MAX_EXTRA_KEYS = 32
MAX_EXTRA_TOTAL_CHARS = 4000
_EXTRA_FIELD_LIMITS = {
    "recalled_text": 500,
    "text": 200,
    "notice_text": 200,
    "recalled_sender_name": 120,
    "operator_name": 120,
    "author_name": 120,
}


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
    elif name == "Face":
        attachment = {
            "kind": "emoji",
            "path": "",
            "file": "",
            "name": "",
            "size": 0,
        }
        face_id = _raw_field(component, "id")
        if face_id is not None:
            attachment["id"] = face_id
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


def _sanitize_golem_event(value: Any) -> dict[str, Any]:
    """限制 golem_event 的字段数与字符串长度，避免把大段原始报文写进归档。"""
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    used_chars = 0
    for key, item in value.items():
        if len(result) >= MAX_EXTRA_KEYS:
            break
        key_text = str(key or "").strip()[:64]
        if not key_text:
            continue
        limit = int(_EXTRA_FIELD_LIMITS.get(key_text, 300))
        if isinstance(item, str):
            text = item[:limit]
            if used_chars + len(text) > MAX_EXTRA_TOTAL_CHARS:
                text = text[: max(0, MAX_EXTRA_TOTAL_CHARS - used_chars)]
            if text or item == "":
                result[key_text] = text
                used_chars += len(text)
        elif isinstance(item, bool) or item is None:
            result[key_text] = item
        elif isinstance(item, int):
            result[key_text] = item
        elif isinstance(item, float):
            if item == item and item not in (float("inf"), float("-inf")):
                result[key_text] = item
        elif isinstance(item, (list, tuple)):
            cleaned: list[Any] = []
            for entry in list(item)[:16]:
                if isinstance(entry, str):
                    cleaned.append(entry[:100])
                elif isinstance(entry, bool) or entry is None:
                    cleaned.append(entry)
                elif isinstance(entry, (int, float)) and not isinstance(entry, bool):
                    cleaned.append(entry)
            result[key_text] = cleaned
    return result


def _golem_event(event: object) -> dict[str, Any] | None:
    message_obj = getattr(event, "message_obj", None)
    raw = getattr(message_obj, "raw_message", None)
    if not isinstance(raw, dict):
        raw = getattr(event, "raw_message", None)
    if not isinstance(raw, dict):
        return None
    value = raw.get("golem_event")
    if isinstance(value, dict) and value:
        return value
    return None


def _scope_is_group(scope: str) -> bool:
    text = (scope or "").strip()
    if not text:
        return False
    parts = text.split(":")
    if len(parts) >= 3:
        message_type = parts[1].lower()
        return "group" in message_type or parts[2].endswith("@chatroom")
    return text.endswith("@chatroom")


def event_group_name(event: object) -> str:
    """从事件取群名并清洗（非群聊、空名返回空串）。

    首选 AstrBot 标准的 ``event.message_obj.group.group_name``（入站、撤回与
    出站事件都沿用同一事件对象）；群对象存在但名称为空时，再回退消息原始
    字段里的可靠群名字段。只认群对象或群 scope，绝不把私聊昵称当群名。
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
        golem_event = raw.get("golem_event")
        if isinstance(golem_event, dict):
            for key in ("room_name", "chatroom_name", "group_name"):
                name = sanitize_group_name(golem_event.get(key))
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


def _event_kind_text(kind: str, golem_event: dict[str, Any]) -> str:
    notice = _text_value(golem_event.get("text"), 200)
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
    """把一条入站消息转成归档记录。

    空消息链但带有 ``raw_message["golem_event"]``（撤回等通知）时仍会生成一条
    ``direction=in`` 的记录，``text`` 用事件摘要占位，``types`` 含事件 kind，
    ``extra.golem_event`` 保留限长后的事件元数据。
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
    golem_event = _golem_event(event)

    if not text.strip():
        if golem_event is not None:
            kind = _text_value(golem_event.get("kind"), 64) or "event"
            text = _event_kind_text(kind, golem_event)
            if kind not in types:
                types.append(kind)
        elif attachments:
            text = "[附件]"
        else:
            return None

    extra: dict[str, Any] | None = None
    if golem_event is not None:
        sanitized = _sanitize_golem_event(golem_event)
        if sanitized:
            extra = {"golem_event": sanitized}
            kind = _text_value(golem_event.get("kind"), 64)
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
    if extra:
        record["extra"] = extra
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
    local, day, ts = _local_moment(event, tz, now)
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
    golem_event = _golem_event(event)
    if golem_event is not None:
        sanitized = _sanitize_golem_event(golem_event)
        if sanitized:
            record["extra"] = {"golem_event": sanitized}
    return record
