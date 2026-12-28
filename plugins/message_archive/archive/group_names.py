"""群名补存与回填的纯逻辑（不依赖 AstrBot 具体适配器）。

按鸭子类型探测事件 / 平台对象上的取群名能力：

* 事件：``await event.get_group()``（AstrBot 平台事件子类可重写，例如会调用
  平台接口 ``get_group_info`` 回填群名）。
* 平台适配器：优先 ``await platform.get_group(group_id)``；否则尝试 OneBot 风格
  ``platform.get_client().call_action("get_group_info", group_id=...)``。

这些函数只负责「读群名 + 清洗」，不写文件；缓存、去重、写 ``scope_names.json``
由调用方（插件）负责。任何异常都被吞掉并返回空串，保证绝不影响采集主流程。
"""

from __future__ import annotations

from typing import Any

from .records import is_group_scope
from .scope_names import sanitize_group_name

__all__ = [
    "GROUP_NAME_RETRY_SECONDS",
    "MAX_CACHED_GROUP_NAMES",
    "scope_parts",
    "scope_is_group",
    "scope_platform_id",
    "scope_group_id",
    "group_name_from_object",
    "resolve_group_name_from_event",
    "resolve_group_name_from_platform",
]

# 同一 scope 取群名失败/成功后，隔多久才再次尝试（避免每条消息都打平台接口）。
GROUP_NAME_RETRY_SECONDS = 600.0
# 进程内群名缓存上限（超出按插入顺序淘汰最旧）。
MAX_CACHED_GROUP_NAMES = 2000


def scope_parts(scope: str) -> tuple[str, str, str]:
    """把 ``platform:MessageType:session`` 拆成三段；不足三段时缺失段为空串。"""
    text = str(scope or "").strip()
    parts = text.split(":")
    if len(parts) >= 3:
        return parts[0], parts[1], parts[2]
    return (parts[0] if parts else "", "", "")


def scope_is_group(scope: str) -> bool:
    """scope 是否为群聊。"""
    return is_group_scope(scope)


def scope_platform_id(scope: str) -> str:
    """scope 里的平台适配器 id（umo 第一段）。"""
    return scope_parts(scope)[0].strip()


def scope_group_id(scope: str) -> str:
    """scope 里的会话 / 群 id（umo 第三段）。"""
    return scope_parts(scope)[2].strip()


def group_name_from_object(group: Any) -> str:
    """从 Group 对象读 ``group_name`` 并清洗；空对象/空名返回空串。"""
    if group is None:
        return ""
    return sanitize_group_name(getattr(group, "group_name", None))


async def _await_maybe(value: Any) -> Any:
    """兼容同步/异步返回：可等待时 await，否则原样返回。"""
    if hasattr(value, "__await__"):
        return await value
    return value


def _api_group_id(group_id: str) -> Any:
    """OneBot ``get_group_info`` 的 group_id 通常是整数，纯数字时转 int。"""
    text = str(group_id or "").strip()
    if text.isdigit():
        try:
            return int(text)
        except ValueError:
            return text
    return text


async def resolve_group_name_from_event(event: Any) -> str:
    """从事件取群名：``await event.get_group()``；没有该方法或失败返回空串。"""
    getter = getattr(event, "get_group", None)
    if not callable(getter):
        return ""
    try:
        group = await _await_maybe(getter())
    except Exception:  # noqa: BLE001 - 取群名失败不影响采集
        return ""
    return group_name_from_object(group)


async def resolve_group_name_from_platform(platform: Any, group_id: str) -> str:
    """从平台适配器取群名（用于无事件的历史会话回填）。

    先尝试适配器自有的 ``get_group``，再尝试 OneBot 风格的
    ``get_client().call_action("get_group_info")``；都拿不到返回空串。
    """
    if platform is None:
        return ""
    resolved_id = str(group_id or "").strip()
    if not resolved_id:
        return ""

    getter = getattr(platform, "get_group", None)
    if callable(getter):
        try:
            group = await _await_maybe(getter(resolved_id))
            name = group_name_from_object(group)
            if name:
                return name
        except Exception:  # noqa: BLE001 - 换下一种方式
            pass

    get_client = getattr(platform, "get_client", None)
    client = None
    if callable(get_client):
        try:
            client = await _await_maybe(get_client())
        except Exception:  # noqa: BLE001
            client = None
    if client is not None:
        call = getattr(client, "call_action", None)
        if callable(call):
            try:
                info = await _await_maybe(
                    call("get_group_info", group_id=_api_group_id(resolved_id))
                )
            except Exception:  # noqa: BLE001
                info = None
            if isinstance(info, dict):
                name = sanitize_group_name(info.get("group_name"))
                if name:
                    return name
    return ""
