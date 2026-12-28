"""归档记录构造：文本摘要、附件提取、通用 raw_event 与 archive_event。"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from archive.records import (
    collect_attachments,
    inbound_record,
    outbound_record,
    render_chain,
    visible_attachments,
)

UTC = timezone.utc
SCOPE = "test_adapter:GroupMessage:123@chatroom"


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class At:
    def __init__(self, qq: str, name: str = "") -> None:
        self.qq = qq
        self.name = name


class Image:
    def __init__(
        self,
        *,
        path: str = "",
        file: str = "",
        url: str = "",
        name: str = "",
    ) -> None:
        self.path = path
        self.file = file
        self.url = url
        self.name = name


class Record:
    def __init__(self, *, path: str = "", file: str = "", url: str = "") -> None:
        self.path = path
        self.file = file
        self.url = url


class Video:
    def __init__(self, *, path: str = "", file: str = "", url: str = "") -> None:
        self.path = path
        self.file = file
        self.url = url


class File:
    def __init__(self, name: str, *, file_: str = "", url: str = "") -> None:
        self.name = name
        self.file_ = file_
        self.url = url


class FileDownloadGuard:
    def __init__(self, name: str, *, url: str = "") -> None:
        self.name = name
        self.file_ = ""
        self.url = url

    @property
    def file(self):
        raise AssertionError("归档采集不应触发 File.file 下载属性")


FileDownloadGuard.__name__ = "File"


class Face:
    def __init__(self, face_id: int) -> None:
        self.id = face_id


class Reply:
    def __init__(self, sender: str, text: str, chain=None) -> None:
        self.sender_nickname = sender
        self.message_str = text
        self.chain = chain or []


class MessageObject:
    def __init__(
        self,
        chain,
        message_id: str = "m-1",
        timestamp: float | None = None,
        raw_message=None,
    ):
        self.message = chain
        self.message_id = message_id
        self.timestamp = timestamp
        self.raw_message = raw_message


class FakeEvent:
    def __init__(
        self,
        chain,
        *,
        schema_scope: str = SCOPE,
        sender_id="wxid_sender",
        sender_name="合成昵称",
        self_id="wxid_bot",
        raw_message=None,
        message_id="m-1",
    ):
        self.message_obj = MessageObject(
            chain,
            message_id=message_id,
            timestamp=1764550800.0,
            raw_message=raw_message,
        )
        self.unified_msg_origin = schema_scope
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._self_id = self_id
        self._result = None

    def get_sender_id(self):
        return self._sender_id

    def get_sender_name(self):
        return self._sender_name

    def get_self_id(self):
        return self._self_id

    def get_result(self):
        return self._result


class Result:
    def __init__(self, chain):
        self.chain = chain


def test_render_chain_records_types_and_at_bot():
    chain = [
        Reply("合成成员", "原话"),
        Plain("你好 "),
        At("wxid_bot"),
        Image(),
        Face(14),
        File("周报.pdf"),
    ]
    text, at_bot, types = render_chain(chain, "wxid_bot")
    assert at_bot is True
    assert "@机器人" in text
    assert "[图片]" in text
    assert "[文件 周报.pdf]" in text
    assert "[引用 合成成员：原话]" in text
    assert types == ["reply", "text", "at", "image", "emoji", "file"]


def test_collect_attachments_include_media_fields_and_reply_chain(tmp_path):
    image_file = tmp_path / "photo.bin"
    image_file.write_bytes(b"1234567890")
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"12345")
    reply_image = tmp_path / "quoted.bin"
    reply_image.write_bytes(b"abc")

    chain = [
        Plain("看看"),
        Image(path=str(image_file), file=image_file.as_uri(), url="https://example.invalid/a"),
        Record(path="", file="", url="https://example.invalid/voice.amr"),
        Video(path=str(video_file), file=video_file.as_uri()),
        File("报告.pdf", file_=str(image_file)),
        Face(7),
        Reply(
            "合成成员",
            "引用",
            [
                Plain("被引用"),
                Image(path=str(reply_image), file=reply_image.as_uri()),
            ],
        ),
    ]
    attachments = collect_attachments(chain)
    kinds = [item["kind"] for item in attachments]
    # Face 表情不产生附件：只保留 image/voice/video/file 与引用里的 image。
    assert kinds == ["image", "voice", "video", "file", "image"]
    assert "emoji" not in kinds
    first = attachments[0]
    assert first["kind"] == "image"
    assert first["path"] == str(image_file.resolve())
    assert first["file"] == image_file.as_uri()
    assert first["url"] == "https://example.invalid/a"
    assert first["size"] == 10
    assert "source" not in first
    assert attachments[1]["kind"] == "voice"
    assert attachments[1]["url"] == "https://example.invalid/voice.amr"
    assert attachments[1]["size"] == 0
    assert attachments[2]["path"] == str(video_file.resolve())
    assert attachments[2]["size"] == 5
    assert attachments[3]["kind"] == "file"
    assert attachments[3]["name"] == "报告.pdf"
    assert attachments[3]["path"] == str(image_file.resolve())
    quoted = attachments[4]
    assert quoted["source"] == "reply"
    assert quoted["path"] == str(reply_image.resolve())
    assert quoted["size"] == 3


def test_face_component_does_not_create_attachment():
    # Face 仍保留在 types（emoji）与文本占位（[表情]），但绝不生成附件。
    chain = [Plain("性压抑人群"), Face(14)]
    text, _, types = render_chain(chain, "wxid_bot")
    assert text == "性压抑人群[表情]"
    assert types == ["text", "emoji"]
    assert collect_attachments(chain) == []
    event = FakeEvent(chain)
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["attachments"] == []
    assert record["types"] == ["text", "emoji"]
    assert record["text"] == "性压抑人群[表情]"


def test_visible_attachments_filters_legacy_emoji():
    # 旧记录可能把 Face 写成 kind=emoji（path 为空）的伪附件，读取侧应忽略。
    record = {
        "attachments": [
            {"kind": "image", "path": "/tmp/a.png", "size": 3},
            {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 14},
        ]
    }
    visible = visible_attachments(record)
    assert [item["kind"] for item in visible] == ["image"]
    # 非 dict 历史坏数据原样保留，交由上层处理。
    mixed = {"attachments": [{"kind": "emoji"}, "not-a-dict"]}
    assert visible_attachments(mixed) == ["not-a-dict"]
    assert visible_attachments({}) == []


def test_collect_attachments_does_not_touch_file_download_property():
    attachments = collect_attachments(
        [FileDownloadGuard("远端文件.pdf", url="https://example.invalid/file")]
    )
    assert len(attachments) == 1
    assert attachments[0]["kind"] == "file"
    assert attachments[0]["name"] == "远端文件.pdf"
    assert attachments[0]["path"] == ""
    assert attachments[0]["url"] == "https://example.invalid/file"


def test_inbound_record_fields_and_attachments(tmp_path):
    image_file = tmp_path / "photo.bin"
    image_file.write_bytes(b"1234")
    event = FakeEvent([Plain("今天聊了香薰"), Image(path=str(image_file))])
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["scope"] == SCOPE
    assert record["direction"] == "in"
    assert record["sender_id"] == "wxid_sender"
    assert record["sender_name"] == "合成昵称"
    assert record["message_id"] == "m-1"
    assert record["day"] == "2025-12-01"
    assert record["ts"] > 0
    assert record["text"] == "今天聊了香薰[图片]"
    assert record["types"] == ["text", "image"]
    assert record["attachments"][0]["kind"] == "image"
    assert record["attachments"][0]["size"] == 4
    assert "extra" not in record


def test_inbound_recall_event_uses_neutral_archive_event_and_raw_event():
    long_text = "撤" * 900
    raw = {
        "archive_event": {
            "kind": "recall",
            "target_message_id": "9001",
            "operator_id": "wxid_sender",
            "operator_name": "操作者" * 100,
            "text": "撤回了一条消息",
            "member_revoke": False,
            "recalled_text": long_text,
            "recalled_sender_name": "原作者",
            "raw_xml": "<sysmsg>" + "不该写入" * 200 + "</sysmsg>",
            "huge": {"nested": "不应保存"},
            "session_token": "archive-secret",
        },
        "raw_notice": {
            "notice_type": "recall",
            "token": "raw-secret",
            "items": list(range(50)),
            "text": "x" * 1000,
        },
        "untouched": {"nested": ["a"]},
    }
    event = FakeEvent([], message_id="evt-1", raw_message=raw)
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["direction"] == "in"
    assert record["text"] == "[撤回] 撤回了一条消息"
    assert record["types"] == ["recall"]
    assert record["attachments"] == []
    assert "extra" not in record
    meta = record["archive_event"]
    assert meta["target_message_id"] == "9001"
    assert meta["recalled_text"] == "撤" * 500
    assert len(meta["recalled_text"]) == 500
    assert len(meta["raw_xml"]) == 300
    assert len(meta["operator_name"]) == 120
    assert meta["member_revoke"] is False
    assert meta["session_token"] == "[REDACTED]"
    assert len(json.dumps(meta, ensure_ascii=False)) < 4096
    raw_event = record["raw_event"]
    assert raw_event["raw_notice"]["token"] == "[REDACTED]"
    assert len(raw_event["raw_notice"]["items"]) <= 16
    assert len(raw_event["raw_notice"]["text"]) <= 500
    assert "archive_event" in raw_event
    # 原始对象不被修改。
    assert raw["archive_event"]["session_token"] == "archive-secret"
    assert raw["raw_notice"]["items"] == list(range(50))
    assert raw["untouched"]["nested"] == ["a"]


def test_inbound_archive_event_other_kind_uses_placeholder_and_limit():
    raw = {
        "archive_event": {
            "kind": "member_join",
            "text": "长" * 500,
            "count": 2,
        }
    }
    record = inbound_record(FakeEvent([], raw_message=raw), tz=UTC)
    assert record is not None
    assert record["text"].startswith("[事件:member_join]")
    assert len(record["text"]) <= len("[事件:member_join] ") + 200
    assert record["types"] == ["member_join"]
    assert record["archive_event"]["text"] == "长" * 500
    assert record["archive_event"]["count"] == 2


def test_inbound_raw_only_event_without_chain_is_recorded():
    raw = {"notice_type": "poke", "user": {"id": "u-1"}}
    event = FakeEvent([], message_id="evt-raw", raw_message=raw)
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["text"] == "[事件]"
    assert record["types"] == ["event"]
    assert record["raw_event"] == raw
    assert "archive_event" not in record

    attr_event = FakeEvent([], message_id="evt-attr")
    attr_event.raw_message = {"ping": 1}
    attr_record = inbound_record(attr_event, tz=UTC)
    assert attr_record is not None
    assert attr_record["raw_event"] == {"ping": 1}


def test_empty_chain_and_empty_raw_returns_none():
    assert inbound_record(FakeEvent([]), tz=UTC) is None
    assert inbound_record(FakeEvent([], raw_message={}), tz=UTC) is None
    assert inbound_record(FakeEvent([], raw_message=""), tz=UTC) is None


def test_raw_event_is_bounded_redacted_and_json_safe():
    class RaisingStr:
        def __str__(self):
            raise RuntimeError("no str")

    class LongStr:
        def __str__(self):
            return "Z" * 2000

    raw = {
        "token": "secret-value",
        "password": "p-value",
        "Authorization": "Bearer abc",
        "cookie": "sid-value",
        "api_key": "k-value",
        "secret_key": "sk-value",
        "nested": {
            "password": "nested-secret",
            "list": list(range(100)),
            "deep": {"a": {"b": {"c": {"d": "too deep"}}}},
        },
        "many": {f"k{index}": index for index in range(100)},
        "long": "L" * 2000,
        "weird": RaisingStr(),
        "long_obj": LongStr(),
    }
    record = inbound_record(FakeEvent([Plain("hi")], raw_message=raw), tz=UTC)
    assert record is not None
    safe = record["raw_event"]
    dumped = json.dumps(safe, ensure_ascii=False)
    assert len(dumped) <= 4000
    assert "secret-value" not in dumped
    assert "p-value" not in dumped
    assert "Bearer abc" not in dumped
    assert "sid-value" not in dumped
    assert "k-value" not in dumped
    assert "sk-value" not in dumped
    assert "nested-secret" not in dumped
    assert safe["token"] == "[REDACTED]"
    assert safe["password"] == "[REDACTED]"
    assert safe["Authorization"] == "[REDACTED]"
    assert safe["cookie"] == "[REDACTED]"
    assert safe["api_key"] == "[REDACTED]"
    assert safe["secret_key"] == "[REDACTED]"
    assert safe["nested"]["password"] == "[REDACTED]"
    assert len(safe["nested"]["list"]) <= 16
    assert safe["nested"]["deep"]["a"]["b"] == "[TRUNCATED]"
    assert len(safe["many"]) <= 32
    assert len(safe["long"]) <= 500
    assert isinstance(safe["weird"], str)
    assert len(safe["long_obj"]) <= 500
    # 不修改原对象。
    assert raw["token"] == "secret-value"
    assert raw["password"] == "p-value"
    assert raw["nested"]["list"] == list(range(100))
    assert raw["nested"]["password"] == "nested-secret"


def test_raw_event_non_dict_values_degrade_safely():
    list_record = inbound_record(
        FakeEvent([Plain("列表事件")], raw_message=["a"] * 100),
        tz=UTC,
    )
    assert list_record is not None
    assert len(list_record["raw_event"]) <= 16

    str_record = inbound_record(
        FakeEvent([], raw_message="x" * 5000),
        tz=UTC,
    )
    assert str_record is not None
    assert str_record["text"] == "[事件]"
    assert len(str_record["raw_event"]["value"]) <= 500


def test_archive_event_and_raw_event_limits_serialized_size():
    raw = {
        "archive_event": {
            "kind": "recall",
            "text": "x" * 1000,
            "recalled_text": "y" * 5000,
            "operator_name": "z" * 1000,
            "count": 3,
            "flags": ["f"] * 30,
        },
        "raw_event": {
            "token": "t" * 50,
            "text": "q" * 5000,
            "nested": {"a": {"b": {"c": {"d": "deep"}}}},
        },
    }
    record = inbound_record(FakeEvent([], raw_message=raw), tz=UTC)
    assert record is not None
    meta = record["archive_event"]
    assert len(meta["text"]) == 500
    assert len(meta["recalled_text"]) == 500
    assert len(meta["operator_name"]) == 120
    assert meta["count"] == 3
    assert len(meta["flags"]) <= 16
    assert len(json.dumps(meta, ensure_ascii=False)) < 4096
    nested_raw = record["raw_event"]["raw_event"]
    assert nested_raw["token"] == "[REDACTED]"
    assert len(nested_raw["text"]) <= 500
    dumped_raw = json.dumps(record["raw_event"], ensure_ascii=False)
    assert "t" * 50 not in dumped_raw
    assert len(dumped_raw) <= 4000


def test_inbound_and_outbound_record_group_name_is_clean_and_limited():
    from types import SimpleNamespace

    event = FakeEvent([Plain("群里消息")])
    event.message_obj.group = SimpleNamespace(
        group_id="123@chatroom",
        group_name="  测试群\n甲\t乙  ",
    )
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["group_name"] == "测试群 甲 乙"

    long_event = FakeEvent([Plain("长群名")])
    long_event.message_obj.group = SimpleNamespace(
        group_id="123@chatroom", group_name="群" * 200
    )
    long_record = inbound_record(long_event, tz=UTC)
    assert len(long_record["group_name"]) == 120

    out_event = FakeEvent([Plain("触发回复")])
    out_event.message_obj.group = SimpleNamespace(
        group_id="123@chatroom", group_name="测试群 乙"
    )
    out_event._result = Result([Plain("机器人回复")])
    out_record = outbound_record(out_event, tz=UTC)
    assert out_record is not None
    assert out_record["group_name"] == "测试群 乙"

    # 出站包装事件只在 event.group 上暴露群对象时也能取到。
    event_group = FakeEvent([Plain("触发回复")])
    event_group.group = SimpleNamespace(group_id="123@chatroom", group_name="出站群名")
    event_group._result = Result([Plain("机器人回复")])
    assert outbound_record(event_group, tz=UTC)["group_name"] == "出站群名"

    # 非群聊、群名为空或仅控制字符：省略 group_name，不把私聊昵称写进去。
    private_event = FakeEvent([Plain("私聊")], schema_scope="test_adapter:FriendMessage:peer-one")
    private_record = inbound_record(private_event, tz=UTC)
    assert private_record is not None
    assert "group_name" not in private_record
    empty_group = FakeEvent([Plain("空群名")])
    empty_group.message_obj.group = SimpleNamespace(group_id="123@chatroom", group_name=" \n\t")
    empty_record = inbound_record(empty_group, tz=UTC)
    assert empty_record is not None
    assert "group_name" not in empty_record


def test_outbound_record_uses_current_local_time_and_honors_explicit_now():
    event = FakeEvent([Plain("触发回复")])
    event._result = Result([Plain("机器人回复")])

    before = datetime.now(UTC)
    record = outbound_record(event, tz=UTC)
    after = datetime.now(UTC)
    assert record is not None
    # 不再沿用入站事件的旧 timestamp（2025-12-01）。
    assert record["day"] == before.strftime("%Y-%m-%d")
    assert record["day"] != "2025-12-01"
    recorded_ts = float(record["ts"])
    assert before.timestamp() - 5 <= recorded_ts <= after.timestamp() + 5
    assert abs(recorded_ts - time.time()) < 5

    # 显式传入 now 时仍以调用方时间为准。
    fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    fixed_record = outbound_record(event, tz=UTC, now=fixed)
    assert fixed_record is not None
    assert fixed_record["day"] == "2026-01-02"
    assert fixed_record["at"].startswith("2026-01-02T03:04:05")
