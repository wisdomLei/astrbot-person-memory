"""消息读取：读取 message_archive 归档，读不到时回退旧 memory_person 路径。"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone

from memory.messages import (
    MessageStore,
    parse_day,
    render_chain,
    transcript_lines,
)

UTC = timezone.utc
SCOPE = "123@chatroom"


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class At:
    def __init__(self, qq: str, name: str = "") -> None:
        self.qq = qq
        self.name = name


class Image:
    pass


class File:
    def __init__(self, name: str) -> None:
        self.name = name


class Reply:
    def __init__(self, sender: str, text: str) -> None:
        self.sender_nickname = sender
        self.message_str = text


def make_record(message_id: str, text: str, *, day: str = "2026-12-01") -> dict:
    return {
        "at": f"{day}T10:00:00+00:00",
        "ts": 1764583200.0,
        "day": day,
        "scope": SCOPE,
        "sender_id": "wxid_sender",
        "sender_name": "张三",
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
        "attachments": [],
    }


def test_render_chain_records_types_and_at_bot():
    chain = [Reply("李四", "原话"), Plain("你好 "), At("wxid_bot"), Image(), File("周报.pdf")]
    text, at_bot, types = render_chain(chain, "wxid_bot")
    assert at_bot is True
    assert "@机器人" in text
    assert "[图片]" in text
    assert "[文件 周报.pdf]" in text
    assert "[引用 李四：原话]" in text
    assert types == ["reply", "text", "at", "image", "file"]


def test_message_store_roundtrip_and_range(tmp_path):
    store = MessageStore(tmp_path / "messages")
    first = make_record("m-1", "第一条")
    second = make_record("m-2", "第二条", day="2026-12-02")
    assert store.append(SCOPE, first) is not None
    assert store.append(SCOPE, second) is not None
    assert store.append(SCOPE, dict(first, text="")) is None

    assert store.has_messages(SCOPE, "2026-12-01") is True
    assert store.has_messages(SCOPE, "2026-12-03") is False
    assert store.days(SCOPE) == ["2026-12-01", "2026-12-02"]
    assert store.scopes() == [SCOPE]
    assert [item["message_id"] for item in store.read_day(SCOPE, date(2026, 12, 1))] == ["m-1"]
    assert [item["message_id"] for item in store.iter_range(SCOPE, "2026-12-01", "2026-12-02")] == [
        "m-1",
        "m-2",
    ]
    assert store.bytes_size(SCOPE) > 0
    # 设计约定：永久保留，不得提供 TTL/清理入口。
    assert not hasattr(store, "cleanup")
    assert not hasattr(store, "prune")
    path = store.day_path(SCOPE, "2026-12-01")
    assert path.is_file()
    line = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert line["scope"] == SCOPE


def test_message_store_prefers_archive_then_falls_back_to_legacy(tmp_path):
    archive = tmp_path / "message_archive" / "messages"
    legacy_memory = tmp_path / "memory_person" / "memory" / "messages"
    legacy_short = tmp_path / "memory_person" / "messages"

    MessageStore(legacy_memory).append(SCOPE, make_record("m-legacy", "旧副本消息"))
    MessageStore(legacy_short).append(
        SCOPE, make_record("m-short", "简写目录消息", day="2026-12-03")
    )
    store = MessageStore(archive, fallbacks=[legacy_memory, legacy_short])

    # 归档没有当天文件时回退到旧目录。
    assert [item["message_id"] for item in store.read_day(SCOPE, "2026-12-01")] == [
        "m-legacy"
    ]
    assert store.has_messages(SCOPE, "2026-12-01") is True
    assert store.days(SCOPE) == ["2026-12-01", "2026-12-03"]
    assert store.scopes() == [SCOPE]
    assert [item["message_id"] for item in store.read_day(SCOPE, "2026-12-03")] == [
        "m-short"
    ]

    # 归档同一天有数据时优先用归档，不混入旧副本。
    store.append(SCOPE, make_record("m-archive", "归档消息"))
    assert [item["message_id"] for item in store.read_day(SCOPE, "2026-12-01")] == [
        "m-archive"
    ]
    assert [item["message_id"] for item in store.iter_range(SCOPE, "2026-12-01", "2026-12-03")] == [
        "m-archive",
        "m-short",
    ]


def test_transcript_lines_shape():
    records = [
        {
            "at": "2026-12-01T09:05:00+00:00",
            "sender_name": "张三",
            "sender_id": "wxid_sender",
            "text": "早上好",
        }
    ]
    assert transcript_lines(records) == "[09:05] 张三（wxid_sender） => 早上好\n"


def test_parse_day_accepts_compact_and_iso():
    assert parse_day("20261201") == "2026-12-01"
    assert parse_day(date(2026, 12, 1)) == "2026-12-01"
    assert parse_day(datetime(2026, 12, 1, 8, 0, tzinfo=UTC)) == "2026-12-01"


def test_message_store_find_message_prefers_archive_and_supports_attachments(tmp_path):
    from memory.messages import attachment_path, record_attachment_paths

    archive = tmp_path / "message_archive" / "messages"
    legacy = tmp_path / "memory_person" / "memory" / "messages"
    MessageStore(legacy).append(
        SCOPE,
        make_record("m-old", "旧证据", day="2026-11-01"),
    )
    archive_store = MessageStore(archive)
    image_record = make_record("m-new", "新证据", day="2026-12-01")
    image_record["attachments"] = [
        {
            "kind": "image",
            "path": str(tmp_path / "legacy-component.png"),
            "archive_path": str(tmp_path / "media" / "ab" / "abc.png"),
        },
        {"kind": "file", "path": str(tmp_path / "doc.pdf")},
    ]
    archive_store.append(SCOPE, image_record)
    # 同一 message_id 在旧目录也有副本时优先返回归档记录。
    MessageStore(legacy).append(
        SCOPE,
        make_record("m-new", "旧副本", day="2026-12-01"),
    )

    store = MessageStore(archive, fallbacks=[legacy])
    found = store.find_message(SCOPE, ["m-new"])
    assert found is not None
    assert found["text"] == "新证据"
    assert record_attachment_paths(found, kinds=("image",)) == [
        str(tmp_path / "media" / "ab" / "abc.png")
    ]
    assert record_attachment_paths(found) == [
        str(tmp_path / "media" / "ab" / "abc.png"),
        str(tmp_path / "doc.pdf"),
    ]

    # 归档没有的消息回退旧目录。
    legacy_found = store.find_message(SCOPE, "m-old")
    assert legacy_found is not None
    assert legacy_found["text"] == "旧证据"
    assert store.find_message(SCOPE, ["missing"]) is None

    # 旧记录缺 archive_path 时回退组件原 path。
    assert attachment_path({"kind": "image", "path": "x.png"}) == "x.png"
    assert attachment_path({"kind": "image", "archive_path": "", "path": "x.png"}) == "x.png"
    assert attachment_path({"kind": "image", "file": "https://example.test/a.png"}) == ""
