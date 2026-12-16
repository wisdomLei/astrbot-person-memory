"""旧会话 ID → AstrBot ``unified_msg_origin`` 的映射规则。

规则（按旧会话自动映射）::

    wechat:default/<room>@chatroom  ->  wechat_golem_default:GroupMessage:<room>@chatroom
    wechat:default/wxid_xxx         ->  wechat_golem_default:FriendMessage:wxid_xxx

说明：

- 新平台实例 ID 取 ``wechat_golem_default``；
- AstrBot 的 ``MessageType`` 枚举字符串是 ``GroupMessage`` / ``FriendMessage``，
  ``unified_msg_origin`` 的格式是 ``platform_id:message_type:session_id``；
- **规则之外一律不猜**：无法识别的旧 ID 返回 ``None``，由调用方列入
  ``ScopePlan.unknown`` 并在报告里打印；
- 已经是 ``wechat_golem_default:`` 开头的 ID 视为已迁移，原样返回并记入
  ``ScopePlan.already_new``。
"""

from __future__ import annotations

from dataclasses import dataclass, field

LEGACY_PREFIX = "wechat:default/"
PLATFORM_ID = "wechat_golem_default"
GROUP_TYPE = "GroupMessage"
FRIEND_TYPE = "FriendMessage"
GROUP_SUFFIX = "@chatroom"
FRIEND_PREFIX = "wxid_"


def map_legacy_scope(old_id: str) -> str | None:
    """把一条旧会话 ID 映射成新 UMO；无法识别返回 ``None``。

    只接受两种形状，其余（含 ``wechat:default/xxx@openim``、带额外 ``/`` 或
    ``:`` 的值、空串）都不做猜测。
    """
    text = (old_id or "").strip()
    if not text:
        return None

    if text.startswith(f"{PLATFORM_ID}:"):
        return text

    if not text.startswith(LEGACY_PREFIX):
        return None

    rest = text[len(LEGACY_PREFIX) :]
    if not rest or "/" in rest or ":" in rest:
        return None

    if rest.endswith(GROUP_SUFFIX):
        room = rest[: -len(GROUP_SUFFIX)]
        if not room or any(character.isspace() for character in room):
            return None
        return f"{PLATFORM_ID}:{GROUP_TYPE}:{rest}"

    if rest.startswith(FRIEND_PREFIX) and len(rest) > len(FRIEND_PREFIX):
        if any(character.isspace() for character in rest):
            return None
        return f"{PLATFORM_ID}:{FRIEND_TYPE}:{rest}"

    return None


def is_legacy_group(old_id: str) -> bool:
    """旧 ID 是否是群会话（只用于报告分组，不参与映射判断）。"""
    text = (old_id or "").strip()
    return text.startswith(LEGACY_PREFIX) and text.endswith(GROUP_SUFFIX)


@dataclass
class ScopePlan:
    """一次导入里收集到的会话映射计划。"""

    mapping: dict[str, str] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    already_new: list[str] = field(default_factory=list)

    def add(self, old_id: str) -> str | None:
        """登记一个旧 ID；返回映射结果（无法识别返回 ``None``）。"""
        text = (old_id or "").strip()
        if not text:
            return None
        new_id = map_legacy_scope(text)
        if new_id is None:
            if text not in self.unknown:
                self.unknown.append(text)
            return None
        if new_id == text:
            if text not in self.already_new:
                self.already_new.append(text)
            return new_id
        self.mapping[text] = new_id
        return new_id

    def owners(self) -> dict[str, list[str]]:
        """新 UMO → 指向它的旧 ID 列表（用于发现多对一）。"""
        result: dict[str, list[str]] = {}
        for old_id, new_id in self.mapping.items():
            result.setdefault(new_id, []).append(old_id)
        for old_id in self.already_new:
            result.setdefault(old_id, []).append(old_id)
        return result

    def scope_map(self) -> dict[str, str]:
        """给导入器用的完整映射；已迁移的 UMO 以恒等映射保留。"""
        result = dict(self.mapping)
        for old_id in self.already_new:
            result[old_id] = old_id
        return result

    def duplicate_targets(self) -> list[tuple[str, list[str]]]:
        """返回被多个旧 ID 指向的新 UMO；正常数据应为空。"""
        return [
            (new_id, sorted(old_ids))
            for new_id, old_ids in sorted(self.owners().items())
            if len(old_ids) > 1
        ]


__all__ = [
    "FRIEND_PREFIX",
    "FRIEND_TYPE",
    "GROUP_SUFFIX",
    "GROUP_TYPE",
    "LEGACY_PREFIX",
    "PLATFORM_ID",
    "ScopePlan",
    "is_legacy_group",
    "map_legacy_scope",
]
