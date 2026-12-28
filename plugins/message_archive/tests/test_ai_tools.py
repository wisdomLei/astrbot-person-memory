"""AI 归档查询工具：逻辑、隔离、有界输出、多模态图片与降级。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from archive_test_helpers import (
    ASTRBOT_SOURCE_ROOT,
    load_plugin_main,
    requires_astrbot,
)

from archive import assistant

SCOPE_A = "test_adapter:GroupMessage:room-a@chatroom"
SCOPE_B = "test_adapter:FriendMessage:user-b"
DAY1 = "2025-12-01"
DAY2 = "2025-12-02"
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 24


class ToolEvent:
    def __init__(self, scope: str = SCOPE_A) -> None:
        self.unified_msg_origin = scope


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    return plugin


def _record(
    scope: str,
    day: str,
    *,
    ts: float,
    sender_id: str,
    sender_name: str,
    message_id: str,
    text: str,
    **extra,
):
    record = {
        "at": f"{day}T09:00:00+00:00",
        "ts": ts,
        "day": day,
        "scope": scope,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
        "attachments": [],
    }
    record.update(extra)
    return record


@pytest.fixture
def archive(tmp_path, monkeypatch):
    if ASTRBOT_SOURCE_ROOT is None:
        pytest.skip("未找到 AstrBot 源码（可用 ASTRBOT_SOURCE_ROOT 指定）")
    plugin = make_plugin(tmp_path, monkeypatch)
    data_root = tmp_path / "message_archive"
    media_dir = data_root / "media" / "aa"
    media_dir.mkdir(parents=True)
    image_path = media_dir / (hashlib.sha256(PNG_BYTES).hexdigest() + ".png")
    image_path.write_bytes(PNG_BYTES)
    sha = hashlib.sha256(PNG_BYTES).hexdigest()

    def append(scope: str, record: dict) -> None:
        assert plugin.store.append(scope, record) is not None

    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY1,
            ts=100.0,
            sender_id="user_a",
            sender_name="小明",
            message_id="msg-a1",
            text="今天聊了香薰蜡烛",
            group_name="合成测试群",
            types=["text", "image"],
            attachments=[
                {
                    "kind": "image",
                    "name": "photo.png",
                    "path": str(image_path),
                    "archive_path": str(image_path),
                    "archive_sha256": sha,
                    "archive_size": len(PNG_BYTES),
                }
            ],
            raw_event={
                "message_obj": {"raw": {"sender": "user_a"}},
                "token": "synthetic-token-value",
            },
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY1,
            ts=200.0,
            sender_id="system",
            sender_name="系统",
            message_id="evt-recall-1",
            text="[撤回] 撤回了一条消息",
            types=["recall"],
            archive_event={
                "kind": "recall",
                "target_message_id": "msg-a1",
                "text": "撤回了一条消息",
                "operator_name": "操作者",
            },
            raw_event={
                "notice": "recall",
                "authorization": "secret-auth-value",
            },
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=300.0,
            sender_id="user_a",
            sender_name="小明",
            message_id="msg-noimg",
            text="纯文本消息",
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=400.0,
            sender_id="user_a",
            sender_name="小明",
            message_id="msg-badmeta",
            text="损坏附件元数据",
            attachments=["not-a-dict"],
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=500.0,
            sender_id="user_b",
            sender_name="小红",
            message_id="msg-missing",
            text="附件缺失记录",
            types=["image"],
            attachments=[
                {
                    "kind": "image",
                    "name": "gone.png",
                    "archive_path": str(media_dir / "missing.png"),
                    "archive_size": 123,
                }
            ],
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=600.0,
            sender_id="user_c",
            sender_name="旧用户",
            message_id="old-1",
            text="旧记录兼容（含事件附加信息）",
            extra={
                "golem_event": {
                    "kind": "recall",
                    "target_message_id": "old-target",
                    "text": "旧事件",
                },
                "session_token": "synthetic-session-token",
            },
        ),
    )
    append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=700.0,
            sender_id="user_b",
            sender_name="小红",
            message_id="msg-a2",
            text="长消息" + "甲" * 300,
            raw_event={"raw": {"note": "长消息原始副本"}},
        ),
    )
    append(
        SCOPE_B,
        _record(
            SCOPE_B,
            DAY2,
            ts=800.0,
            sender_id="user_b",
            sender_name="小红",
            message_id="msg-b1",
            text="别的会话的秘密",
            group_name="另一个群",
        ),
    )
    return SimpleNamespace(
        plugin=plugin,
        data_root=data_root,
        messages_root=data_root / "messages",
        image_path=image_path,
    )


def _parse(value):
    return json.loads(value)


# ---------------------------------------------------------------- 搜索


def test_search_filters_pagination_and_summary(archive):
    root = archive.messages_root
    result = assistant.search_messages(
        root, current_scope=SCOPE_A, query="香薰"
    )
    assert result["ok"] is True
    assert result["action"] == "search"
    assert result["all_scopes"] is False
    assert [item["message_id"] for item in result["messages"]] == ["msg-a1"]
    item = result["messages"][0]
    assert item["scope"] == SCOPE_A
    assert item["day"] == DAY1
    assert item["sender_id"] == "user_a"
    assert item["sender_name"] == "小明"
    assert item["group_name"] == "合成测试群"
    assert item["is_event"] is False
    assert item["attachment_count"] == 1
    assert item["message_id"] == "msg-a1"
    assert "text" in item and "raw_event" not in item

    by_date = assistant.search_messages(
        root,
        current_scope=SCOPE_A,
        start_date=DAY2,
        end_date=DAY2,
        sender="小红",
    )
    assert by_date["ok"] is True
    ids = [item["message_id"] for item in by_date["messages"]]
    assert ids == ["msg-a2", "msg-missing"]

    long_preview = next(
        item for item in by_date["messages"] if item["message_id"] == "msg-a2"
    )
    assert len(long_preview["text"]) <= assistant.PREVIEW_CHARS
    assert long_preview["text_truncated"] is True

    # 旧数据 extra.golem_event 以通用字符串搜索，不依赖专属分支。
    legacy = assistant.search_messages(
        root, current_scope=SCOPE_A, query="old-target"
    )
    assert [item["message_id"] for item in legacy["messages"]] == ["old-1"]
    assert legacy["messages"][0]["is_event"] is False

    # 关键词匹配 archive_event 文本字段。
    recall = assistant.search_messages(
        root, current_scope=SCOPE_A, query="操作者"
    )
    assert [item["message_id"] for item in recall["messages"]] == ["evt-recall-1"]
    assert recall["messages"][0]["is_event"] is True
    assert recall["messages"][0]["event_kind"] == "recall"

    page1 = assistant.search_messages(
        root, current_scope=SCOPE_A, limit=2, offset=0
    )
    page2 = assistant.search_messages(
        root, current_scope=SCOPE_A, limit=2, offset=2
    )
    assert page1["returned"] == 2
    assert page1["has_more"] is True
    assert page1["truncated"] is True
    assert page1["truncated_reason"] == "more_matches"
    assert "offset" in page1["hint"]
    assert page1["limit"] == 2
    assert page2["offset"] == 2
    all_ids = [item["message_id"] for item in page1["messages"] + page2["messages"]]
    assert len(set(all_ids)) == 4
    # 新→旧：第 2 天的记录排在第 1 天之前。
    assert page1["messages"][0]["day"] == DAY2
    assert page1["messages"][1]["day"] == DAY2
    assert page2["messages"][0]["day"] == DAY2
    assert page2["messages"][1]["day"] == DAY2
    page3 = assistant.search_messages(
        root, current_scope=SCOPE_A, limit=10, offset=4
    )
    assert [item["day"] for item in page3["messages"]] == [DAY2, DAY1, DAY1]
    assert {item["message_id"] for item in page3["messages"]} >= {
        "msg-a1",
        "evt-recall-1",
    }

    # limit 超过上限自动收敛。
    clamped = assistant.search_messages(
        root, current_scope=SCOPE_A, limit=500
    )
    assert clamped["ok"] is True
    assert clamped["limit"] == assistant.MAX_LIMIT


def test_search_output_truncation_is_bounded(archive, monkeypatch):
    monkeypatch.setattr(assistant, "MAX_RESULT_CHARS", 1100)
    result = assistant.search_messages(
        archive.messages_root, current_scope=SCOPE_A, limit=50
    )
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["truncated_reason"] == "output_limit"
    assert "hint" in result
    dumped = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    assert len(dumped) <= 1200
    assert result["returned"] == len(result["messages"])


def test_search_invalid_arguments(archive):
    root = archive.messages_root
    cases = [
        {"query": "x" * (assistant.MAX_QUERY_CHARS + 1)},
        {"query": "bad\x01query"},
        {"sender": "s" * (assistant.MAX_SENDER_CHARS + 1)},
        {"sender": "\x02"},
        {"start_date": "2025-13-01"},
        {"end_date": "not-a-day"},
        {"start_date": "2025-12-02", "end_date": "2025-12-01"},
        {"start_date": "2024-01-01", "end_date": "2025-12-01"},
        {"limit": 0},
        {"limit": "abc"},
        {"offset": -1},
        {"offset": True},
    ]
    for kwargs in cases:
        result = assistant.search_messages(
            root, current_scope=SCOPE_A, **kwargs
        )
        assert result["ok"] is False, kwargs
        assert result["code"] == "invalid_argument"
        assert result["error"]

    # 不存在的归档目录：安全返回空结果。
    empty = assistant.search_messages(
        archive.data_root / "no-such-messages", current_scope=SCOPE_A
    )
    assert empty["ok"] is True
    assert empty["archive_available"] is False
    assert empty["messages"] == []


# ---------------------------------------------------------------- 隔离


def test_scope_isolation_default_and_cross_scope(archive, tmp_path, monkeypatch):
    root = archive.messages_root
    for kwargs in (
        {"scope": SCOPE_B},
        {"scope": "*"},
        {"scope": "all"},
    ):
        denied = assistant.search_messages(
            root, current_scope=SCOPE_A, **kwargs
        )
        assert denied["ok"] is False
        assert "跨会话" in denied["error"]

    no_current = assistant.search_messages(root, current_scope="")
    assert no_current["ok"] is False

    # 默认只能命中当前会话，即使关键词在别的会话里存在。
    other = assistant.search_messages(
        root, current_scope=SCOPE_A, query="别的会话"
    )
    assert other["ok"] is True
    assert other["messages"] == []

    # 按 ID 查别的会话也查不到。
    hidden = assistant.get_message(
        root,
        current_scope=SCOPE_A,
        message_id="msg-b1",
        data_dir=archive.data_root,
    )
    assert hidden["ok"] is False
    assert hidden["code"] == "not_found"

    cross_plugin = make_plugin(
        tmp_path / "cross", monkeypatch, {"ai_tool_cross_scope": True}
    )
    # 跨会话配置下显式指定 scope 可以查询。
    cross_root = archive.messages_root
    found = assistant.search_messages(
        cross_root,
        current_scope=SCOPE_A,
        cross_scope=True,
        scope=SCOPE_B,
    )
    assert found["ok"] is True
    assert [item["message_id"] for item in found["messages"]] == ["msg-b1"]
    assert found["all_scopes"] is False

    everything = assistant.search_messages(
        cross_root,
        current_scope=SCOPE_A,
        cross_scope=True,
        scope="*",
        limit=50,
    )
    assert everything["ok"] is True
    assert everything["all_scopes"] is True
    assert set(everything["scopes"]) == {SCOPE_A, SCOPE_B}
    assert "msg-b1" in {item["message_id"] for item in everything["messages"]}

    got = assistant.get_message(
        cross_root,
        current_scope=SCOPE_A,
        cross_scope=True,
        scope=SCOPE_B,
        message_id="msg-b1",
        data_dir=archive.data_root,
    )
    assert got["ok"] is True
    assert got["record"]["text"] == "别的会话的秘密"
    assert got["record"]["scope"] == SCOPE_B

    # 插件入口读取配置开关（通过工具方法实际调用）。
    cross_plugin.settings = SimpleNamespace(
        messages_dir=cross_root,
        data_dir=archive.data_root,
        ai_tools_enabled=True,
        ai_tool_cross_scope=True,
    )
    raw = asyncio.run(
        cross_plugin.archive_search_messages(
            ToolEvent(SCOPE_A), query="秘密", scope=SCOPE_B
        )
    )
    assert _parse(raw)["ok"] is True

    default_plugin = make_plugin(
        tmp_path / "default", monkeypatch, {"ai_tool_cross_scope": False}
    )
    default_plugin.settings = SimpleNamespace(
        messages_dir=cross_root,
        data_dir=archive.data_root,
        ai_tools_enabled=True,
        ai_tool_cross_scope=False,
    )
    denied_raw = asyncio.run(
        default_plugin.archive_search_messages(
            ToolEvent(SCOPE_A), query="秘密", scope=SCOPE_B
        )
    )
    assert _parse(denied_raw)["ok"] is False


# ---------------------------------------------------------------- 近期/事件


def test_recent_messages_day_and_events_only(archive):
    root = archive.messages_root
    recent = assistant.recent_messages(root, current_scope=SCOPE_A, limit=2)
    assert recent["ok"] is True
    assert recent["action"] == "recent"
    assert recent["returned"] == 2
    assert recent["has_more"] is True
    assert recent["messages"][0]["day"] == DAY2

    day1 = assistant.recent_messages(
        root, current_scope=SCOPE_A, day=DAY1, limit=50
    )
    assert day1["ok"] is True
    assert [item["day"] for item in day1["messages"]] == [DAY1, DAY1]
    assert {item["message_id"] for item in day1["messages"]} == {
        "msg-a1",
        "evt-recall-1",
    }

    events = assistant.recent_messages(
        root, current_scope=SCOPE_A, events_only=True, limit=50
    )
    assert events["ok"] is True
    assert [item["message_id"] for item in events["messages"]] == ["evt-recall-1"]
    assert events["messages"][0]["is_event"] is True
    assert events["events_only"] is True

    paged = assistant.recent_messages(
        root, current_scope=SCOPE_A, limit=1, offset=1
    )
    assert paged["ok"] is True
    assert paged["returned"] == 1
    assert paged["offset"] == 1

    assert assistant.recent_messages(
        root, current_scope=SCOPE_A, day="2025-02-30"
    )["ok"] is False
    assert assistant.recent_messages(
        root, current_scope=SCOPE_A, events_only="maybe"
    )["ok"] is False
    assert assistant.recent_messages(
        root, current_scope=SCOPE_A, limit=0
    )["ok"] is False

    hidden = assistant.recent_messages(
        root, current_scope=SCOPE_A, scope=SCOPE_B
    )
    assert hidden["ok"] is False


# ---------------------------------------------------------------- 按 ID 获取


@requires_astrbot
def test_get_message_returns_full_record_and_multimodal_image(archive):
    plugin = archive.plugin
    result = asyncio.run(
        plugin.archive_get_message(ToolEvent(SCOPE_A), message_id="msg-a1")
    )
    from mcp.types import CallToolResult, ImageContent, TextContent

    assert isinstance(result, CallToolResult)
    assert isinstance(result.content[0], TextContent)
    assert isinstance(result.content[1], ImageContent)
    payload = _parse(result.content[0].text)
    assert payload["ok"] is True
    assert payload["action"] == "get"
    assert payload["images_returned"] == 1
    assert payload["images_available"] is True
    record = payload["record"]
    assert record["scope"] == SCOPE_A
    assert record["group_name"] == "合成测试群"
    assert record["sender_id"] == "user_a"
    assert record["sender_name"] == "小明"
    assert record["message_id"] == "msg-a1"
    assert record["text"] == "今天聊了香薰蜡烛"
    assert record["at"].startswith("2025-12-01")
    assert record["direction"] == "in"
    assert record["types"] == ["text", "image"]
    assert record["is_event"] is False
    assert record["archive_event"] is None
    assert record["raw_event_summary"]["keys"]
    assert "synthetic-token-value" not in json.dumps(
        record["raw_event_summary"], ensure_ascii=False
    )
    assert "[REDACTED]" in record["raw_event_summary"]["preview"]
    assert len(record["attachments"]) == 1
    attachment = record["attachments"][0]
    assert attachment["kind"] == "image"
    assert attachment["is_image"] is True
    assert attachment["available"] is True
    assert attachment["reason"] == ""
    assert attachment["archive_path"] == str(archive.image_path)
    assert attachment["mime"] == "image/png"
    assert attachment["image_returned"] is True
    assert attachment["sha256"] == hashlib.sha256(PNG_BYTES).hexdigest()
    assert result.content[1].mimeType == "image/png"
    assert base64.b64decode(result.content[1].data) == PNG_BYTES
    assert "image_payloads" not in payload


@requires_astrbot
def test_get_message_include_images_false_and_plain_text(archive):
    plugin = archive.plugin
    no_images = asyncio.run(
        plugin.archive_get_message(
            ToolEvent(SCOPE_A), message_id="msg-a1", include_images=False
        )
    )
    assert isinstance(no_images, str)
    payload = _parse(no_images)
    assert payload["ok"] is True
    assert payload["images_returned"] == 0
    assert payload["images_available"] is True
    attachment = payload["record"]["attachments"][0]
    assert attachment["available"] is True
    assert "image_returned" not in attachment
    assert attachment["archive_path"] == str(archive.image_path)

    plain = asyncio.run(
        plugin.archive_get_message(ToolEvent(SCOPE_A), message_id="msg-noimg")
    )
    assert isinstance(plain, str)
    plain_payload = _parse(plain)
    assert plain_payload["ok"] is True
    assert plain_payload["images_returned"] == 0
    assert plain_payload["record"]["attachments"] == []

    clipped = asyncio.run(
        plugin.archive_get_message(ToolEvent(SCOPE_A), message_id="msg-a2")
    )
    clipped_payload = _parse(clipped)
    assert clipped_payload["record"]["text"] == "长消息" + "甲" * 300
    assert clipped_payload["record"]["text_truncated"] is False
    assert clipped_payload["record"]["raw_event_summary"]["preview"]


def test_get_message_event_archive_event_is_sanitized(archive):
    payload = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="evt-recall-1",
        data_dir=archive.data_root,
    )
    assert payload["ok"] is True
    record = payload["record"]
    assert record["is_event"] is True
    assert record["archive_event"]["kind"] == "recall"
    assert record["archive_event"]["target_message_id"] == "msg-a1"
    assert record["archive_event"]["text"] == "撤回了一条消息"
    assert record["archive_event"]["operator_name"] == "操作者"
    summary = record["raw_event_summary"]
    assert summary["keys"]
    assert "secret-auth-value" not in summary["preview"]
    assert "[REDACTED]" in summary["preview"]


def test_get_message_legacy_extra_and_missing_or_bad_attachments(archive):
    legacy = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="old-1",
        data_dir=archive.data_root,
    )
    assert legacy["ok"] is True
    record = legacy["record"]
    assert record["text"] == "旧记录兼容（含事件附加信息）"
    assert record["extra_summary"]["keys"]
    assert "synthetic-session-token" not in record["extra_summary"]["preview"]
    assert "旧事件" in record["extra_summary"]["preview"]
    assert "[REDACTED]" in record["extra_summary"]["preview"]

    missing = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="msg-missing",
        data_dir=archive.data_root,
    )
    assert missing["ok"] is True
    assert missing["images_returned"] == 0
    assert missing["images_available"] is False
    attachment = missing["record"]["attachments"][0]
    assert attachment["available"] is False
    assert attachment["reason"] == "not_found"
    assert attachment["archive_path"].endswith("missing.png")

    bad_meta = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="msg-badmeta",
        data_dir=archive.data_root,
    )
    assert bad_meta["ok"] is True
    assert bad_meta["record"]["attachments"][0]["available"] is False
    assert bad_meta["record"]["attachments"][0]["reason"] == "invalid_metadata"


def test_get_message_survives_corrupt_jsonl_lines(archive):
    path = (
        archive.messages_root
        / SCOPE_A.encode("utf-8").hex()
        / f"{DAY1}.jsonl"
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{broken json\n")
        handle.write('"not-an-object"\n')
    payload = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="msg-a1",
        data_dir=archive.data_root,
    )
    assert payload["ok"] is True
    assert payload["record"]["text"] == "今天聊了香薰蜡烛"

    found = assistant.search_messages(
        archive.messages_root, current_scope=SCOPE_A, query="香薰"
    )
    assert found["ok"] is True
    assert [item["message_id"] for item in found["messages"]] == ["msg-a1"]


def test_get_message_invalid_arguments_and_not_found(archive):
    root = archive.messages_root
    for kwargs in (
        {"message_id": ""},
        {"message_id": "x" * (assistant.MAX_MESSAGE_ID_CHARS + 1)},
        {"message_id": "bad\x00id"},
        {"message_id": "msg-a1", "include_images": "maybe"},
        {"message_id": "msg-a1", "scope": "\x01"},
    ):
        result = assistant.get_message(
            root,
            current_scope=SCOPE_A,
            data_dir=archive.data_root,
            **kwargs,
        )
        assert result["ok"] is False, kwargs
        assert result["error"]

    not_found = assistant.get_message(
        root,
        current_scope=SCOPE_A,
        message_id="does-not-exist",
        data_dir=archive.data_root,
    )
    assert not_found["ok"] is False
    assert not_found["code"] == "not_found"
    assert "scan" in not_found


def test_get_message_output_is_bounded(archive):
    plugin = archive.plugin
    attachments = [
        {
            "kind": "file",
            "name": "附件名称" * 60 + f"-{index}.txt",
            "path": "",
            "archive_path": "",
        }
        for index in range(30)
    ]
    plugin.store.append(
        SCOPE_A,
        _record(
            SCOPE_A,
            DAY2,
            ts=900.0,
            sender_id="user_a",
            sender_name="小明",
            message_id="msg-huge",
            text="很长正文" * 2000,
            attachments=attachments,
            archive_event={"kind": "note", "text": "事件" * 1000},
            raw_event={"note": "原始" * 2000},
        ),
    )
    payload = assistant.get_message(
        archive.messages_root,
        current_scope=SCOPE_A,
        message_id="msg-huge",
        include_images=False,
        data_dir=archive.data_root,
    )
    assert payload["ok"] is True
    assert payload["output_truncated"] is True
    record = payload["record"]
    assert record["text_truncated"] is True
    assert record["attachments_truncated"] is True
    assert len(record["attachments"]) <= assistant.MAX_ATTACHMENTS
    dumped = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert len(dumped) <= assistant.MAX_GET_CHARS + 500


# ---------------------------------------------------------------- 注册/关闭


@requires_astrbot
def test_tools_registered_with_astrbot_and_disabled_switch(archive, tmp_path, monkeypatch):
    from astrbot.core.provider.register import llm_tools

    expected = {
        "archive_search_messages": {
            "query",
            "start_date",
            "end_date",
            "sender",
            "scope",
            "limit",
            "offset",
        },
        "archive_get_message": {"message_id", "scope", "include_images"},
        "archive_recent_messages": {
            "day",
            "scope",
            "limit",
            "offset",
            "events_only",
        },
    }
    for name, params in expected.items():
        tool = llm_tools.get_func(name)
        assert tool is not None, name
        properties = tool.parameters.get("properties", {})
        assert params <= set(properties), (name, properties)
        assert tool.description

    disabled = make_plugin(
        tmp_path / "disabled", monkeypatch, {"ai_tools_enabled": False}
    )
    event = ToolEvent(SCOPE_A)
    for coro in (
        disabled.archive_search_messages(event, query="x"),
        disabled.archive_get_message(event, message_id="msg-a1"),
        disabled.archive_recent_messages(event),
    ):
        payload = _parse(asyncio.run(coro))
        assert payload["ok"] is False
        assert payload["code"] == "tool_error"
        assert "ai_tools_enabled" in payload["error"]

    # 插件初始化/卸载可重复调用，工具方法在重载后仍正常。
    enabled = make_plugin(tmp_path / "lifecycle", monkeypatch)

    async def lifecycle():
        await enabled.initialize()
        await enabled.terminate()
        await enabled.initialize()
        result = await enabled.archive_recent_messages(ToolEvent(SCOPE_A))
        await enabled.terminate()
        return result

    # 未写入任何数据的新目录：返回空列表而不是异常。
    payload = _parse(asyncio.run(lifecycle()))
    assert payload["ok"] is True
    assert payload["messages"] == []
    assert payload["archive_available"] is False


# ---------------------------------------------------------------- 旧记录 emoji 伪附件

from archive.store import MessageArchiveStore  # noqa: E402


def test_legacy_emoji_attachment_ignored_in_ai_tools(tmp_path):
    """旧记录里 kind=emoji 的伪附件不应出现在 AI 工具的附件列表/计数中。"""
    root = tmp_path / "messages"
    store = MessageArchiveStore(root)
    base = {
        "at": f"{DAY1}T09:00:00+00:00",
        "ts": 1.0,
        "day": DAY1,
        "scope": SCOPE_A,
        "sender_id": "user_a",
        "sender_name": "小明",
        "direction": "in",
        "at_bot": False,
    }
    store.append(
        SCOPE_A,
        {
            **base,
            "message_id": "emoji-1",
            "text": "性压抑人群[表情]",
            "types": ["text", "emoji"],
            "attachments": [
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 14}
            ],
        },
    )
    store.append(
        SCOPE_A,
        {
            **base,
            "message_id": "mixed-1",
            "text": "图[图片][表情]",
            "types": ["text", "image", "emoji"],
            "attachments": [
                {"kind": "image", "path": "", "file": "", "name": "", "size": 0},
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 7},
            ],
        },
    )

    result = assistant.search_messages(root, current_scope=SCOPE_A, query="")
    items = {item["message_id"]: item for item in result["messages"]}
    assert items["emoji-1"]["attachment_count"] == 0
    assert items["mixed-1"]["attachment_count"] == 1

    emoji_payload = assistant.get_message(
        root, current_scope=SCOPE_A, message_id="emoji-1", data_dir=tmp_path
    )
    assert emoji_payload["ok"] is True
    assert emoji_payload["record"]["attachments"] == []
    mixed_payload = assistant.get_message(
        root, current_scope=SCOPE_A, message_id="mixed-1", data_dir=tmp_path
    )
    assert mixed_payload["ok"] is True
    assert len(mixed_payload["record"]["attachments"]) == 1
    assert mixed_payload["record"]["attachments"][0]["kind"] == "image"


def test_iter_day_desc_reads_file_backwards_in_chunks(tmp_path, monkeypatch):
    from archive import web

    path = tmp_path / "day.jsonl"
    records = [{"i": index, "text": "甲" * 40} for index in range(12)]
    # 故意不写末尾换行，覆盖最后一块按 remainder 拼接行的路径。
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in records),
        encoding="utf-8",
    )
    monkeypatch.setattr(assistant, "_REVERSE_CHUNK_BYTES", 23)

    budget = web._new_budget(1000, 1024 * 1024, 5.0)
    got = [item["i"] for item in assistant._iter_day_desc(path, budget)]
    assert got == list(reversed(range(12)))
    assert budget["records"] == 12
    assert budget["truncated"] is False

    limited = web._new_budget(3, 1024 * 1024, 5.0)
    newest = [item["i"] for item in assistant._iter_day_desc(path, limited)]
    assert newest == [11, 10, 9]
    assert limited["truncated"] is True
    assert limited["reason"] == "records"


def test_ai_tool_search_runs_off_event_loop(archive, monkeypatch):
    seen = []
    real = assistant.search_messages

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(assistant, "search_messages", spy)
    payload = _parse(
        asyncio.run(archive.plugin.archive_search_messages(ToolEvent(SCOPE_A), query="香薰"))
    )
    assert payload["ok"] is True
    assert payload["messages"]
    assert seen and seen[0] != threading.get_ident()
