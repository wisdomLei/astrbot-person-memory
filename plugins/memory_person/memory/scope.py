"""会话 scope 解析、稳定逻辑键与旧 scope 兼容。

旧数据的目录名是 ``hex(会话 ID)``（如 ``123@chatroom``）。本插件用
AstrBot 的 ``unified_msg_origin``（``platform_id:message_type:session_id``）
作为历史 scope，因此导入时必须显式映射；映射不做任何猜测。

AstrBot 开启 ``unique_session`` 后群会话的 ``session_id`` 会变成
``<发送者>_<群号>``（不同适配器分隔符不同），同一群在不同发送者/不同设置下
会得到不同 UMO，旧记忆因此找不到或错位。运行时默认改用与当前 UMO 解耦的
稳定逻辑键（``scope_mode=canonical``）：

- 群：``<platform_id>:group:<群号>``
- 私聊：``<platform_id>:private:<用户 ID>``

旧 UMO / 旧 bare id / ``legacy:`` 数据仍可通过 :func:`scope_equivalent`
等价匹配读取；``scope_mode=umo`` 保留旧的「直接用 UMO」行为。

映射来源（按优先级从低到高）：

1. ``scope_map_file``：``conversation-map.json``（数组，元素含
   ``oldConversationId`` / ``newConversationId``）；
2. ``scope_map`` 配置：WebUI 的键值编辑器，或 JSON 对象/数组、``旧=新`` 行文本。

未命中的旧会话按 ``unmapped_policy`` 处理：

- ``legacy``（默认）：映射到 ``legacy:<旧ID>`` 只读 scope；
- ``keep``：保留旧 ID 原样；
- ``skip``：不导入。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

MAX_SCOPE_BYTES = 256
UNMAPPED_POLICIES = ("legacy", "keep", "skip")
SCOPE_MODE_CANONICAL = "canonical"
SCOPE_MODE_UMO = "umo"
VALID_SCOPE_MODES = (SCOPE_MODE_CANONICAL, SCOPE_MODE_UMO)


@dataclass(frozen=True)
class ParsedScope:
    """scope 的结构化视图；无法识别的字符串保留 raw。"""

    raw: str
    platform: str = ""
    kind: str = "unknown"  # group / private / other / unknown
    session: str = ""
    structured: bool = False
    legacy: bool = False


def parse_scope(scope: str) -> ParsedScope | None:
    """把 ``platform:type:session`` / 旧 bare id / ``legacy:`` 拆成结构化信息。"""
    text = (scope or "").strip()
    if not text:
        return None
    if text.lower().startswith("legacy:"):
        body = text[len("legacy:") :].strip()
        if not body:
            return None
        kind = "group" if body.endswith("@chatroom") else "unknown"
        return ParsedScope(
            raw=text, kind=kind, session=body, structured=False, legacy=True
        )
    parts = text.split(":", 2)
    if len(parts) == 3:
        platform, message_type, session = (
            parts[0].strip(),
            parts[1].strip(),
            parts[2].strip(),
        )
        if platform and message_type and session:
            lowered = message_type.lower()
            if lowered in ("group", "groupmessage") or "group" in lowered:
                kind = "group"
            elif lowered in ("private", "friend", "friendmessage") or any(
                token in lowered for token in ("friend", "private", "direct")
            ):
                kind = "private"
            else:
                kind = "other"
            return ParsedScope(
                raw=text,
                platform=platform,
                kind=kind,
                session=session,
                structured=True,
            )
    if text.endswith("@chatroom"):
        return ParsedScope(raw=text, kind="group", session=text)
    return ParsedScope(raw=text, kind="unknown", session=text)


def logical_group_id(session: str) -> str:
    """从旧 UMO 的 session 里还原稳定群号。

    ``unique_session`` 在 aiocqhttp/slack/qq_official 用 ``<sender>_<group>``，
    lark 用 ``<sender>%<group>``，matrix 用 ``<sender>_<group>``；只对可识别
    的形态取后缀，识别不了时原样返回，不跨群猜测。
    """
    text = (session or "").strip()
    if not text:
        return ""
    if "%" in text:
        head, _, tail = text.rpartition("%")
        if head and tail:
            return tail
    if "_" in text:
        head, _, tail = text.rpartition("_")
        if head and tail:
            if tail.isdigit():
                return tail
            suffix = "@chatroom"
            if tail.endswith(suffix) and tail[: -len(suffix)].isdigit():
                return tail
    return text


def canonical_scope_key(scope: str) -> str:
    """把 UMO 形状的 scope 规范成稳定逻辑键；其它形状原样返回。"""
    text = (scope or "").strip()
    info = parse_scope(text)
    if info is None:
        return ""
    if info.legacy or not info.structured:
        return info.raw
    if info.kind == "group":
        return f"{info.platform}:group:{logical_group_id(info.session)}"
    if info.kind == "private":
        return f"{info.platform}:private:{info.session}"
    return info.raw


def normalize_scope_key(scope: str, mode: str = SCOPE_MODE_CANONICAL) -> str:
    """按 ``scope_mode`` 计算运行时/存储键；``umo`` 模式原样返回。"""
    text = (scope or "").strip()
    if not text:
        return ""
    if mode == SCOPE_MODE_UMO:
        return text
    return canonical_scope_key(text)


def _session_suffix_match(left: str, right: str) -> bool:
    """unique_session 的 session 后缀匹配（只认 _ / % 分隔且前缀非空）。"""
    for separator in ("_", "%"):
        if left.endswith(separator + right) and len(left) > len(right) + 1:
            return True
        if right.endswith(separator + left) and len(right) > len(left) + 1:
            return True
    return False


def scope_equivalent(left: str, right: str) -> bool:
    """判断两个 scope 是否指向同一逻辑会话（兼容 UMO / unique_session / legacy）。"""
    a = (left or "").strip()
    b = (right or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    pa = parse_scope(a)
    pb = parse_scope(b)
    if pa is None or pb is None:
        return False
    if pa.kind == "other" or pb.kind == "other":
        return False
    if pa.structured and pb.structured and pa.platform != pb.platform:
        return False
    if pa.kind != "unknown" and pb.kind != "unknown" and pa.kind != pb.kind:
        return False
    if pa.kind == "group" and pb.kind == "group":
        group_a = logical_group_id(pa.session)
        group_b = logical_group_id(pb.session)
        if group_a == group_b:
            return True
        return _session_suffix_match(pa.session, pb.session)
    if pa.kind == "group" or pb.kind == "group":
        group_side = (
            logical_group_id(pa.session) if pa.kind == "group" else logical_group_id(pb.session)
        )
        other_side = pb.session if pa.kind == "group" else pa.session
        return other_side == group_side
    return pa.session == pb.session


class ScopeMapError(ValueError):
    """映射配置不合法。"""


def validate_scope_value(value: str, *, what: str = "scope") -> str:
    text = (value or "").strip()
    if not text:
        raise ScopeMapError(f"{what} 不能为空")
    if any(character in text for character in ("\x00", "\r", "\n")):
        raise ScopeMapError(f"{what} 含控制字符")
    if len(text.encode("utf-8")) > MAX_SCOPE_BYTES:
        raise ScopeMapError(f"{what} 超过 {MAX_SCOPE_BYTES} 字节")
    return text


def _from_pairs(pairs: list[tuple[str, str]]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for old, new in pairs:
        old = validate_scope_value(old, what="oldConversationId")
        new = validate_scope_value(new, what="newConversationId")
        if old in mapping:
            raise ScopeMapError(f"映射里重复的旧会话 ID：{old}")
        mapping[old] = new
    return mapping


def _from_json(value: object) -> dict[str, str]:
    if isinstance(value, dict):
        pairs: list[tuple[str, str]] = []
        for old, new in value.items():
            if not isinstance(old, str) or not isinstance(new, str):
                raise ScopeMapError("映射对象的键和值都必须是字符串")
            pairs.append((old, new))
        return _from_pairs(pairs)
    if isinstance(value, list):
        pairs = []
        for item in value:
            if not isinstance(item, dict):
                raise ScopeMapError("映射数组的元素必须是对象")
            old = item.get("oldConversationId")
            new = item.get("newConversationId")
            if not isinstance(old, str) or not isinstance(new, str):
                raise ScopeMapError(
                    "映射数组的元素必须含字符串 oldConversationId/newConversationId"
                )
            pairs.append((old, new))
        return _from_pairs(pairs)
    raise ScopeMapError("映射必须是 JSON 对象或数组")


def parse_scope_map(raw: object) -> dict[str, str]:
    """解析配置里的 scope 映射；空值返回空字典。"""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return _from_json(raw)
    if isinstance(raw, (list, tuple)):
        return _from_json(list(raw))
    if not isinstance(raw, str):
        raise ScopeMapError("scope_map 必须是对象或文本")
    text = raw.strip()
    if not text:
        return {}
    if text[0] in "[{":
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ScopeMapError(f"scope_map 不是合法 JSON：{exc}") from exc
        return _from_json(value)

    pairs: list[tuple[str, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line:
            old, _, new = line.partition("=")
        elif "->" in line:
            old, _, new = line.partition("->")
        else:
            raise ScopeMapError(f"scope_map 第 {number} 行缺少 = 或 ->")
        pairs.append((old.strip(), new.strip()))
    return _from_pairs(pairs)


def load_scope_map_file(path: str | Path) -> dict[str, str]:
    """读取 conversation-map.json；空路径返回空字典。"""
    text = str(path or "").strip()
    if not text:
        return {}
    file_path = Path(text)
    if not file_path.is_file():
        raise ScopeMapError(f"scope_map_file 不存在：{file_path}")
    try:
        value = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ScopeMapError(f"scope_map_file 读取失败：{exc}") from exc
    return _from_json(value)


def merge_scope_maps(*maps: dict[str, str]) -> dict[str, str]:
    """后面的映射覆盖前面的同名旧会话 ID。"""
    merged: dict[str, str] = {}
    for mapping in maps:
        merged.update(mapping)
    return merged


def resolve_scope(
    old_id: str,
    mapping: dict[str, str],
    unmapped_policy: str = "legacy",
) -> str | None:
    """旧会话 ID → 新 scope；``skip`` 策略下返回 None。"""
    mapped = mapping.get(old_id, "").strip()
    if mapped:
        return mapped
    if unmapped_policy == "keep":
        return old_id
    if unmapped_policy == "skip":
        return None
    return f"legacy:{old_id}"


def scope_from_event(event: object) -> str:
    """从 AstrMessageEvent 取当前会话的 unified_msg_origin（原始 UMO）。"""
    umo = getattr(event, "unified_msg_origin", "") or ""
    return str(umo).strip()


def _call_event(event: object, name: str) -> str:
    getter = getattr(event, name, None)
    if not callable(getter):
        return ""
    try:
        value = getter()
    except Exception:  # noqa: BLE001 - 事件对象形态不一，取不到就当空
        return ""
    return "" if value is None else str(value).strip()


def _message_type_text(value: object) -> str:
    if value is None:
        return ""
    enum_value = getattr(value, "value", None)
    return str(enum_value if enum_value is not None else value).strip()


def _event_platform_id(event: object, umo: str) -> str:
    platform = _call_event(event, "get_platform_id")
    if platform:
        return platform
    meta = getattr(event, "platform_meta", None)
    if meta is not None:
        platform = str(getattr(meta, "id", "") or "").strip()
        if platform:
            return platform
    parsed = parse_scope(umo)
    if parsed is not None and parsed.structured and parsed.platform:
        return parsed.platform
    return ""


def _event_conversation(event: object, umo: str) -> tuple[str, str]:
    """返回 (group/private, 稳定会话 ID)；无法判断时返回空串。"""
    parsed = parse_scope(umo)
    message_type = _call_event(event, "get_message_type")
    if not message_type:
        message_obj = getattr(event, "message_obj", None)
        message_type = _message_type_text(getattr(message_obj, "type", None))
    if not message_type:
        session_obj = getattr(event, "session", None)
        message_type = _message_type_text(getattr(session_obj, "message_type", None))
    if not message_type and parsed is not None and parsed.structured:
        message_type = parsed.raw.split(":", 2)[1]
    lowered = message_type.lower()
    kind = ""
    if "group" in lowered:
        kind = "group"
    elif any(token in lowered for token in ("friend", "private", "direct")):
        kind = "private"

    message_obj = getattr(event, "message_obj", None)
    group_id = _call_event(event, "get_group_id")
    if not group_id and message_obj is not None:
        group_id = str(getattr(message_obj, "group_id", "") or "").strip()
        if not group_id:
            group = getattr(message_obj, "group", None)
            if group is not None:
                group_id = str(getattr(group, "group_id", "") or "").strip()
    if group_id:
        return "group", group_id
    if kind == "group":
        if parsed is not None and parsed.kind == "group":
            return "group", logical_group_id(parsed.session)
        session_id = str(getattr(event, "session_id", "") or "").strip()
        if session_id:
            return "group", logical_group_id(session_id)
        return "", ""
    if kind == "private":
        sender_id = _call_event(event, "get_sender_id")
        if not sender_id and message_obj is not None:
            sender = getattr(message_obj, "sender", None)
            if sender is not None:
                sender_id = str(getattr(sender, "user_id", "") or "").strip()
        if not sender_id:
            sender_id = str(getattr(event, "session_id", "") or "").strip()
        if not sender_id and parsed is not None and parsed.kind == "private":
            sender_id = parsed.session
        return ("private", sender_id) if sender_id else ("", "")
    return "", ""


def resolve_event_scope(event: object, mode: str = SCOPE_MODE_CANONICAL) -> str:
    """从事件计算运行时 scope：默认稳定逻辑键，``umo`` 模式保留原始 UMO。"""
    umo = scope_from_event(event)
    if mode == SCOPE_MODE_UMO:
        return umo
    platform = _event_platform_id(event, umo)
    kind, identifier = _event_conversation(event, umo)
    if platform and kind and identifier:
        return f"{platform}:{kind}:{identifier}"
    return umo


def is_scope_allowed(scope: str, allowed_scopes: list[str] | None) -> bool:
    allowed = [item.strip() for item in (allowed_scopes or []) if item.strip()]
    if not allowed:
        return True
    text = (scope or "").strip()
    if not text:
        return False
    return any(scope_equivalent(text, item) for item in allowed)
