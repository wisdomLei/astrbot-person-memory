"""群名写入、scope_names 索引原子更新与采集/启动回填。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive import query
from archive.scope_names import (
    ScopeNameIndex,
    backfill_scope_names,
    sanitize_group_name,
)
from archive.store import MessageArchiveStore

SCOPE_GROUP = "test_adapter:GroupMessage:123@chatroom"
SCOPE_PRIVATE = "test_adapter:FriendMessage:peer-one"
DAY = "2025-12-01"
UTC = timezone.utc


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class MessageObject:
    def __init__(
        self,
        chain,
        *,
        message_id="m-1",
        timestamp=1764550800.0,
        raw_message=None,
        group=None,
    ):
        self.message = chain
        self.message_id = message_id
        self.timestamp = timestamp
        self.raw_message = raw_message
        self.group = group


class FakeEvent:
    def __init__(self, chain, *, scope=SCOPE_GROUP, group=None, raw_message=None):
        self.message_obj = MessageObject(chain, group=group, raw_message=raw_message)
        self.unified_msg_origin = scope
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


def group(group_name: str | None, group_id="123@chatroom"):
    return SimpleNamespace(group_id=group_id, group_name=group_name)


def test_scope_name_index_update_is_atomic_latest_wins_and_keeps_entries(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    index = ScopeNameIndex(data_dir)
    first_time = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)
    second_time = datetime(2026, 12, 2, 4, 0, 0, tzinfo=UTC)

    assert index.update(SCOPE_GROUP, " 测试群\n甲 ", now=first_time) is True
    assert index.update(SCOPE_PRIVATE, "私聊", now=first_time) is True
    assert index.update(SCOPE_GROUP, "测试群新名", now=second_time) is True
    # 空名称忽略，不清掉已有条目。
    assert index.update(SCOPE_GROUP, " \n\t", now=second_time) is False

    path = data_dir / "scope_names.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw[SCOPE_GROUP]["name"] == "测试群新名"
    assert raw[SCOPE_GROUP]["updated_at"] == "2026-12-02T04:00:00+00:00"
    assert raw[SCOPE_PRIVATE]["name"] == "私聊"
    # 原子写入：没有遗留临时文件。
    assert not [item for item in data_dir.iterdir() if item.name.endswith(".tmp")]

    assert query.scope_names(messages) == {
        SCOPE_GROUP: "测试群新名",
        SCOPE_PRIVATE: "私聊",
    }
    assert query.scope_name(messages, SCOPE_GROUP) == "测试群新名"
    assert query.scope_name(messages, "missing") == ""


def test_scope_name_index_tolerates_bad_json_and_sanitizes():
    # sanitize：控制字符/多余空白折叠，限长。
    assert sanitize_group_name("  测试群\n甲\t乙  ") == "测试群 甲 乙"
    assert len(sanitize_group_name("群" * 200)) == 120
    assert sanitize_group_name(None) == ""
    assert sanitize_group_name(123) == ""


def test_scope_name_readers_tolerate_missing_and_corrupt_index(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    messages.mkdir(parents=True)
    assert query.scope_names(messages) == {}
    assert query.scope_name(messages, SCOPE_GROUP) == ""

    path = data_dir / "scope_names.json"
    path.write_text("{broken", encoding="utf-8")
    assert query.scope_names(messages) == {}
    # 坏索引读取不抛异常，更新时重写为合法 JSON。
    index = ScopeNameIndex(data_dir)
    assert index.update(SCOPE_GROUP, "测试群") is True
    assert query.scope_names(messages) == {SCOPE_GROUP: "测试群"}

    # 单条畸形记录跳过，其余仍可读。
    path.write_text(
        json.dumps(
            {
                "bad": {"name": ""},
                "bad2": 42,
                SCOPE_GROUP: {"name": " 测试群\n", "updated_at": 123},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    names = query.scope_names(messages)
    assert names == {SCOPE_GROUP: "测试群"}
    assert query.scope_name(messages, "bad") == ""


def test_backfill_scope_names_uses_latest_record_name(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    store = MessageArchiveStore(messages)
    store.append(
        SCOPE_GROUP,
        {
            "at": "2026-12-01T10:00:00+00:00",
            "ts": 1764583200.0,
            "day": "2026-12-01",
            "scope": SCOPE_GROUP,
            "text": "旧消息",
            "group_name": "测试群旧名",
        },
    )
    store.append(
        SCOPE_GROUP,
        {
            "at": "2026-12-02T10:00:00+00:00",
            "ts": 1764669600.0,
            "day": "2026-12-02",
            "scope": SCOPE_GROUP,
            "text": "新消息",
            "group_name": "测试群新名",
        },
    )
    store.append(
        SCOPE_GROUP,
        {
            "at": "2026-12-02T11:00:00+00:00",
            "ts": 1764673200.0,
            "day": "2026-12-02",
            "scope": SCOPE_GROUP,
            "text": "当天更晚消息",
            "group_name": "测试群最终名",
        },
    )
    index = ScopeNameIndex(data_dir)
    assert backfill_scope_names(index, messages) == 1
    assert query.scope_name(messages, SCOPE_GROUP) == "测试群最终名"
    # 再次回填名称不变，不重复写入。
    assert backfill_scope_names(index, messages) == 0


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    plugin.tz = UTC
    return plugin


@requires_astrbot
def test_capture_writes_group_name_and_updates_index(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    asyncio.run(
        plugin.capture_inbound(
            FakeEvent([Plain("群消息")], group=group(" 测试群 "))
        )
    )
    # 私聊/空群名不写入索引。
    asyncio.run(
        plugin.capture_inbound(
            FakeEvent([Plain("私聊消息")], scope=SCOPE_PRIVATE, group=None)
        )
    )
    outbound_event = FakeEvent(
        [Plain("触发回复")], group=group("测试群改名")
    )
    outbound_event._result = Result([Plain("机器人回复")])
    asyncio.run(plugin.capture_outbound(outbound_event))

    root = tmp_path / "message_archive"
    records = plugin.store.read_day(SCOPE_GROUP, DAY)
    assert records[0]["group_name"] == "测试群"
    out_day = datetime.now(UTC).strftime("%Y-%m-%d")
    outbound_records = plugin.store.read_day(SCOPE_GROUP, out_day)
    assert outbound_records[0]["direction"] == "out"
    assert outbound_records[0]["group_name"] == "测试群改名"
    private_records = plugin.store.read_day(SCOPE_PRIVATE, DAY)
    assert "group_name" not in private_records[0]

    names = query.scope_names(root / "messages")
    assert names == {SCOPE_GROUP: "测试群改名"}
    raw = json.loads((root / "scope_names.json").read_text(encoding="utf-8"))
    assert raw[SCOPE_GROUP]["name"] == "测试群改名"
    assert raw[SCOPE_GROUP]["updated_at"]


@requires_astrbot
def test_initialize_backfills_scope_names_from_existing_records(tmp_path, monkeypatch):
    main = load_plugin_main()

    archive_root = tmp_path / "message_archive"
    store = MessageArchiveStore(archive_root / "messages")
    store.append(
        SCOPE_GROUP,
        {
            "at": "2025-12-01T09:00:00+00:00",
            "ts": 1764550800.0,
            "day": DAY,
            "scope": SCOPE_GROUP,
            "text": "已有记录",
            "group_name": "测试群已有名",
        },
    )
    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), {})
    asyncio.run(plugin.initialize())
    assert query.scope_name(archive_root / "messages", SCOPE_GROUP) == "测试群已有名"


@requires_astrbot
def test_capture_survives_scope_name_index_failure(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)

    def boom(*args, **kwargs):
        raise OSError("index disk full")

    monkeypatch.setattr(plugin.scope_names, "update", boom)
    asyncio.run(
        plugin.capture_inbound(FakeEvent([Plain("仍要归档")], group=group("测试群")))
    )
    records = plugin.store.read_day(SCOPE_GROUP, DAY)
    assert [item["text"] for item in records] == ["仍要归档"]
    assert records[0]["group_name"] == "测试群"


def test_scope_names_read_is_cached_until_file_signature_changes(tmp_path, monkeypatch):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    messages.mkdir(parents=True)
    index = ScopeNameIndex(data_dir)
    assert index.update(SCOPE_GROUP, "测试群") is True

    reads = []
    real_read_text = Path.read_text

    def spy_read_text(self, *args, **kwargs):
        if self.name == "scope_names.json":
            reads.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", spy_read_text)
    # update() 写入后已更新进程内缓存，读取命中缓存不应再读盘。
    assert query.scope_names(messages) == {SCOPE_GROUP: "测试群"}
    assert query.scope_name(messages, SCOPE_GROUP) == "测试群"
    assert reads == []

    # 外部改写文件（大小变化）后按签名失效并重新读取。
    path = data_dir / "scope_names.json"
    path.write_text(
        json.dumps(
            {SCOPE_GROUP: {"name": "外部改写后的更长群名", "updated_at": ""}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert query.scope_name(messages, SCOPE_GROUP) == "外部改写后的更长群名"
    assert len(reads) == 1
    assert query.scope_names(messages) == {SCOPE_GROUP: "外部改写后的更长群名"}
    assert len(reads) == 1
