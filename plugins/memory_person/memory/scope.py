"""旧 scope → AstrBot scope 的映射规则。

旧数据的目录名是 ``hex(会话 ID)``（如 ``123@chatroom``）。本插件用
AstrBot 的 ``unified_msg_origin``（``platform_id:message_type:session_id``）
作为新 scope，因此导入时必须显式映射；映射不做任何猜测。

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
from pathlib import Path

MAX_SCOPE_BYTES = 256
UNMAPPED_POLICIES = ("legacy", "keep", "skip")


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
    """从 AstrMessageEvent 取当前会话的 unified_msg_origin。"""
    umo = getattr(event, "unified_msg_origin", "") or ""
    return str(umo).strip()


def is_scope_allowed(scope: str, allowed_scopes: list[str] | None) -> bool:
    allowed = [item.strip() for item in (allowed_scopes or []) if item.strip()]
    return not allowed or scope in allowed
