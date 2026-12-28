"""群名补存 / 回填：scope 解析、事件/平台取群名、采集后台补存、管理员回填。

纯函数部分不依赖 AstrBot；插件相关用例用 ``requires_astrbot`` 标记。
"""

from __future__ import annotations

import asyncio
from datetime import timezone
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive import group_names
from archive.scope_names import read_scope_names

SCOPE = "qq_protocol_trial:GroupMessage:100200300"
SCOPE2 = "qq_protocol_trial:GroupMessage:222"
DAY = "2025-12-01"


# ---------------------------------------------------------------- 纯解析


def test_scope_helpers():
    assert group_names.scope_is_group(SCOPE) is True
    assert group_names.scope_platform_id(SCOPE) == "qq_protocol_trial"
    assert group_names.scope_group_id(SCOPE) == "100200300"
    assert group_names.scope_is_group("x:FriendMessage:peer-one") is False
    assert group_names.scope_parts("bad") == ("bad", "", "")
    assert group_names.scope_group_id("bad") == ""


class AsyncGroupEvent:
    def __init__(self, name=None, *, error=False):
        self._name = name
        self._error = error
        self.calls = 0

    async def get_group(self, group_id=None, **kwargs):
        self.calls += 1
        if self._error:
            raise RuntimeError("api down")
        return SimpleNamespace(group_name=self._name)


class SyncGroupEvent:
    def get_group(self):
        return SimpleNamespace(group_name="同步群")


def test_resolve_group_name_from_event():
    assert (
        asyncio.run(group_names.resolve_group_name_from_event(AsyncGroupEvent("测试群")))
        == "测试群"
    )
    assert asyncio.run(group_names.resolve_group_name_from_event(AsyncGroupEvent(None))) == ""
    # 取群名抛异常：静默返回空串
    assert asyncio.run(group_names.resolve_group_name_from_event(AsyncGroupEvent(error=True))) == ""
    # 没有 get_group 方法
    assert asyncio.run(group_names.resolve_group_name_from_event(object())) == ""
    # 同步返回也兼容
    assert asyncio.run(group_names.resolve_group_name_from_event(SyncGroupEvent())) == "同步群"


class PlatformWithGetGroup:
    def __init__(self, name, *, error=False):
        self._name = name
        self._error = error
        self.calls = 0

    async def get_group(self, group_id=None, **kwargs):
        self.calls += 1
        if self._error:
            raise RuntimeError("boom")
        return SimpleNamespace(group_id=group_id, group_name=self._name)


class FakeClient:
    def __init__(self, info):
        self._info = info
        self.calls = []

    async def call_action(self, action, **params):
        self.calls.append((action, params))
        return self._info


class PlatformWithClient:
    def __init__(self, info):
        self.client = FakeClient(info)

    def get_client(self):
        return self.client


def test_resolve_group_name_from_platform():
    assert (
        asyncio.run(
            group_names.resolve_group_name_from_platform(PlatformWithGetGroup("群A"), "123")
        )
        == "群A"
    )
    # get_group 抛异常 → 回退 get_client().call_action
    fallback = PlatformWithGetGroup("", error=True)
    # 该对象没有 get_client，取不到
    assert asyncio.run(group_names.resolve_group_name_from_platform(fallback, "123")) == ""

    onebot = PlatformWithClient({"group_name": "群B"})
    assert asyncio.run(group_names.resolve_group_name_from_platform(onebot, "456")) == "群B"
    assert onebot.client.calls == [("get_group_info", {"group_id": 456})]

    # call_action 返回非 dict / 空群名
    assert (
        asyncio.run(group_names.resolve_group_name_from_platform(PlatformWithClient({}), "456"))
        == ""
    )
    assert asyncio.run(group_names.resolve_group_name_from_platform(None, "456")) == ""
    assert asyncio.run(group_names.resolve_group_name_from_platform(onebot, "")) == ""


# ---------------------------------------------------------------- 插件采集


class Plain:
    def __init__(self, text):
        self.text = text


class MessageObject:
    def __init__(self, chain):
        self.message = chain
        self.message_id = "m-1"
        self.timestamp = 1764550800.0
        self.raw_message = None


class GroupEvent:
    def __init__(self, name=None, *, error=False):
        self.message_obj = MessageObject([Plain("群消息")])
        self.unified_msg_origin = SCOPE
        self._name = name
        self._error = error

    def get_sender_id(self):
        return "u1"

    def get_sender_name(self):
        return "昵称"

    def get_self_id(self):
        return "bot"

    def get_result(self):
        return None

    async def get_group(self, group_id=None, **kwargs):
        if self._error:
            raise RuntimeError("api down")
        return SimpleNamespace(group_name=self._name)


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    plugin.tz = timezone.utc
    return plugin


async def _capture_and_wait(plugin, event):
    await plugin.capture_inbound(event)
    for task in list(plugin._group_name_tasks):
        await task


@requires_astrbot
def test_capture_backfill_group_name(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    asyncio.run(_capture_and_wait(plugin, GroupEvent("真群名")))
    # 后台已把群名写进 scope_names.json
    assert read_scope_names(plugin.settings.data_dir).get(SCOPE) == "真群名"

    # 第二条消息命中进程内缓存，落盘记录带 group_name
    asyncio.run(_capture_and_wait(plugin, GroupEvent("真群名")))
    records = plugin.store.read_day(SCOPE, DAY)
    assert len(records) == 2
    assert records[-1].get("group_name") == "真群名"


@requires_astrbot
def test_capture_group_name_failure_is_silent(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    asyncio.run(_capture_and_wait(plugin, GroupEvent(error=True)))
    # 取失败不写索引，也不影响落盘
    assert read_scope_names(plugin.settings.data_dir).get(SCOPE) is None
    assert len(plugin.store.read_day(SCOPE, DAY)) == 1


@requires_astrbot
def test_capture_event_without_get_group_does_not_schedule(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)

    class PlainEvent:
        def __init__(self):
            self.message_obj = MessageObject([Plain("hi")])
            self.unified_msg_origin = SCOPE

        def get_sender_id(self):
            return "u1"

        def get_sender_name(self):
            return "昵称"

        def get_self_id(self):
            return "bot"

        def get_result(self):
            return None

    asyncio.run(plugin.capture_inbound(PlainEvent()))
    assert not plugin._group_name_tasks
    assert len(plugin.store.read_day(SCOPE, DAY)) == 1


# ---------------------------------------------------------------- 管理员回填


class FakePlatformContext:
    def __init__(self, mapping):
        self._mapping = mapping

    def get_platform_inst(self, platform_id):
        return self._mapping.get(platform_id)


def _append_plain(plugin, scope):
    plugin.store.append(
        scope,
        {
            "at": f"{DAY}T10:00:00+00:00",
            "ts": 1764550800.0,
            "day": DAY,
            "scope": scope,
            "sender_id": "u1",
            "sender_name": "昵称",
            "message_id": "m",
            "text": "历史消息",
            "direction": "in",
            "at_bot": False,
            "types": ["text"],
            "attachments": [],
        },
    )


@requires_astrbot
def test_refresh_group_names_backfills_missing(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    _append_plain(plugin, SCOPE)
    _append_plain(plugin, SCOPE2)
    plugin.context = FakePlatformContext(
        {"qq_protocol_trial": PlatformWithGetGroup("回填群名")}
    )

    result = asyncio.run(plugin.refresh_group_names())
    assert result["ok"] is True
    assert result["scanned"] == 2
    assert result["updated"] == 2
    assert result["skipped"] == 0
    names = read_scope_names(plugin.settings.data_dir)
    assert names.get(SCOPE) == "回填群名"
    assert names.get(SCOPE2) == "回填群名"

    # 再刷一次：默认只补缺失，已命名的不再处理
    again = asyncio.run(plugin.refresh_group_names())
    assert again["scanned"] == 0


@requires_astrbot
def test_refresh_group_names_skips_without_platform(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    _append_plain(plugin, SCOPE)
    plugin.context = FakePlatformContext({})

    result = asyncio.run(plugin.refresh_group_names())
    assert result["scanned"] == 1
    assert result["skipped"] == 1
    assert result["updated"] == 0
    # 取不到保留原样（无名称）
    assert read_scope_names(plugin.settings.data_dir).get(SCOPE) is None


@requires_astrbot
def test_refresh_group_names_ignores_private_scope(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    private_scope = "qq_protocol_trial:FriendMessage:peer-one"
    _append_plain(plugin, private_scope)
    plugin.context = FakePlatformContext({})

    result = asyncio.run(plugin.refresh_group_names())
    assert result["scanned"] == 0
