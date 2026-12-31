"""插件入口：生命周期、迁移、入站/出站采集、失败不影响对话。"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive.store import MessageArchiveStore

SCOPE = "test_adapter:GroupMessage:123@chatroom"
DAY = "2025-12-01"


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class Image:
    def __init__(self, *, path: str = "") -> None:
        self.path = path
        self.file = ""
        self.url = ""


class MessageObject:
    def __init__(self, chain, *, message_id="m-1", timestamp=1764550800.0, raw_message=None):
        self.message = chain
        self.message_id = message_id
        self.timestamp = timestamp
        self.raw_message = raw_message


class FakeEvent:
    def __init__(self, chain, *, raw_message=None):
        self.message_obj = MessageObject(chain, raw_message=raw_message)
        self.unified_msg_origin = SCOPE
        self._result = None

    def get_sender_id(self):
        return "wxid_sender"

    def get_sender_name(self):
        return "合成昵称"

    def get_self_id(self):
        return "wxid_bot"

    def get_result(self):
        return self._result


class Result:
    def __init__(self, chain):
        self.chain = chain


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    return plugin


def test_metadata_and_schema_are_valid():
    import pytest

    plugin_root = Path(__file__).resolve().parents[1]
    schema = json.loads((plugin_root / "_conf_schema.json").read_text(encoding="utf-8"))
    assert schema["capture_enabled"]["default"] is True
    assert schema["data_dir"]["default"] == ""
    assert schema["media_archive_enabled"]["default"] is True
    assert schema["media_max_mb"]["default"] == 50
    assert schema["retention_days"]["default"] == 0
    assert schema["retention_auto"]["default"] is False
    assert schema["ai_tools_enabled"]["default"] is True
    assert schema["ai_tool_cross_scope"]["default"] is False
    yaml = pytest.importorskip("yaml")
    metadata = yaml.safe_load((plugin_root / "metadata.yaml").read_text(encoding="utf-8"))
    assert metadata["name"] == "message_archive"
    assert metadata["version"] == "0.4.6"
    assert metadata["astrbot_version"] == ">=4.30,<5"
    assert metadata["desc"]
    assert "不调用 LLM" in metadata["desc"] or "不调 LLM" in metadata["desc"]


@requires_astrbot
def test_capture_inbound_runs_before_stop_event_handlers():
    load_plugin_main()  # 按路径加载插件入口时注册 handler
    from astrbot.core.star.star_handler import EventType, star_handlers_registry

    handlers = star_handlers_registry.get_handlers_by_event_type(
        EventType.AdapterMessageEvent
    )
    capture = next(h for h in handlers if h.handler_name == "capture_inbound")
    # 其它插件可能 stop_event()；归档采集必须排在最前面。
    assert capture.extras_configs.get("priority", 0) >= 1000


@requires_astrbot
def test_capture_inbound_and_outbound(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    plugin.tz = timezone.utc
    # 入站普通消息
    asyncio.run(plugin.capture_inbound(FakeEvent([Plain("今天聊了香薰")])))
    # 入站撤回通知（空消息链 + 平台中立 archive_event + 通用原始事件）
    recall_event = FakeEvent(
        [],
        raw_message={
            "archive_event": {
                "kind": "recall",
                "target_message_id": "target-1",
                "text": "撤回了一条消息",
                "operator_name": "操作者",
            },
            "raw_notice": {"notice_type": "recall", "session_token": "should-redact"},
        },
    )
    recall_event.message_obj.message_id = "evt-1"
    asyncio.run(plugin.capture_inbound(recall_event))
    # 出站回复
    outbound_event = FakeEvent([Plain("我记住了")])
    outbound_event.message_obj.message_id = "m-2"
    outbound_event._result = Result([Plain("我记得你")])
    asyncio.run(plugin.capture_outbound(outbound_event))

    root = tmp_path / "message_archive" / "messages"
    assert plugin.store.root == root
    inbound_records = plugin.store.read_day(SCOPE, DAY)
    assert [item["direction"] for item in inbound_records] == ["in", "in"]
    assert inbound_records[0]["text"] == "今天聊了香薰"
    assert inbound_records[1]["text"] == "[撤回] 撤回了一条消息"
    assert inbound_records[1]["types"] == ["recall"]
    assert inbound_records[1]["archive_event"]["target_message_id"] == "target-1"
    assert inbound_records[1]["archive_event"]["operator_name"] == "操作者"
    assert "extra" not in inbound_records[1]
    assert inbound_records[1]["raw_event"]["raw_notice"]["session_token"] == "[REDACTED]"
    # 出站记录使用出站当时的本地时间（这里 tz=UTC），不再沿用入站事件日期。
    out_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    outbound_records = plugin.store.read_day(SCOPE, out_day)
    assert [item["text"] for item in outbound_records] == ["我记得你"]
    assert outbound_records[0]["direction"] == "out"


@requires_astrbot
def test_capture_disabled_does_nothing(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch, {"capture_enabled": False})
    plugin.tz = timezone.utc
    asyncio.run(plugin.capture_inbound(FakeEvent([Plain("不该落盘")])))
    assert plugin.store.scopes() == []
    assert not (tmp_path / "message_archive" / "messages").exists()


@requires_astrbot
def test_capture_failure_does_not_raise(tmp_path, monkeypatch):
    main = load_plugin_main()

    plugin = make_plugin(tmp_path, monkeypatch)
    plugin.tz = timezone.utc

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(plugin.store, "append", boom)
    asyncio.run(plugin.capture_inbound(FakeEvent([Plain("hello")])))
    outbound = FakeEvent([Plain("hello")])
    outbound._result = Result([Plain("reply")])
    asyncio.run(plugin.capture_outbound(outbound))


@requires_astrbot
def test_data_dir_override(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch, {"data_dir": "custom"})
    assert plugin.store.root == tmp_path / "message_archive" / "custom" / "messages"


@requires_astrbot
def test_initialize_migrates_legacy_messages_once(tmp_path, monkeypatch):
    main = load_plugin_main()

    legacy_file = (
        tmp_path
        / "memory_person"
        / "memory"
        / "messages"
        / SCOPE.encode("utf-8").hex()
        / f"{DAY}.jsonl"
    )
    legacy_file.parent.mkdir(parents=True)
    legacy_record = {
        "at": "2025-12-01T09:00:00+00:00",
        "ts": 1764550800.0,
        "day": DAY,
        "scope": SCOPE,
        "sender_id": "wxid_sender",
        "sender_name": "合成昵称",
        "message_id": "old-1",
        "text": "旧副本消息",
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
    }
    legacy_file.write_text(
        json.dumps(legacy_record, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), {})
    asyncio.run(plugin.initialize())
    target_file = (
        tmp_path
        / "message_archive"
        / "messages"
        / SCOPE.encode("utf-8").hex()
        / f"{DAY}.jsonl"
    )
    assert target_file.is_file()
    assert legacy_file.is_file()
    assert [item["text"] for item in plugin.store.read_day(SCOPE, DAY)] == ["旧副本消息"]

    # 再启动一次：幂等，不重复追加/不覆盖。
    asyncio.run(plugin.initialize())
    assert len(plugin.store.read_day(SCOPE, DAY)) == 1


@requires_astrbot
def test_archive_status_command_reports_stats(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    plugin.tz = timezone.utc
    asyncio.run(plugin.capture_inbound(FakeEvent([Plain("你好")])))

    class CommandEvent:
        def __init__(self):
            self.replies = []

        def plain_result(self, text):
            self.replies.append(text)
            return text

    async def collect():
        return [item async for item in plugin.archive_status(command_event)]

    command_event = CommandEvent()
    results = asyncio.run(collect())
    assert results
    text = results[0]
    assert "消息归档目录" in text
    assert "会话 1 个" in text


@requires_astrbot
def test_archive_status_runs_scans_off_event_loop(tmp_path, monkeypatch):
    main = load_plugin_main()

    plugin = make_plugin(tmp_path, monkeypatch)
    plugin.tz = timezone.utc
    asyncio.run(plugin.capture_inbound(FakeEvent([Plain("你好")])))
    seen = []
    real = main.archive_stats

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(main, "archive_stats", spy)

    class CommandEvent:
        def plain_result(self, text):
            return text

    async def collect():
        return [item async for item in plugin.archive_status(CommandEvent())]

    results = asyncio.run(collect())
    assert results and "消息归档目录" in results[0]
    assert seen and seen[0] != threading.get_ident()


@requires_astrbot
def test_retention_once_failure_returns_false_and_retries(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    settings = SimpleNamespace(retention_days=30, retention_auto_dry_run=False)
    calls = []

    def fake_prune(days=None, *, dry_run=True, now=None):
        calls.append(dry_run)
        if len(calls) == 1:
            raise RuntimeError("disk busy")
        return {
            "messages": {"deleted_files": 0},
            "media": {"deleted_files": 0},
            "retention_days": days,
            "cutoff": "2026-01-01",
            "dry_run": dry_run,
        }

    monkeypatch.setattr(plugin, "prune", fake_prune)
    assert asyncio.run(plugin._retention_once(settings)) is False
    assert calls == [True]
    # 失败后再次调用仍会重试，成功后返回 True。
    assert asyncio.run(plugin._retention_once(settings)) is True
    assert calls == [True, True, False]

    # 干跑模式：只预演一次即视为完成。
    dry_settings = SimpleNamespace(retention_days=30, retention_auto_dry_run=True)
    assert asyncio.run(plugin._retention_once(dry_settings)) is True
    assert calls == [True, True, False, True]
