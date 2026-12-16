"""归档记录构造：文本摘要、附件提取（含 Reply.chain）与 golem_event。"""

from __future__ import annotations

import json
from datetime import timezone

from archive.records import (
    collect_attachments,
    inbound_record,
    outbound_record,
    render_chain,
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
    assert kinds == ["image", "voice", "video", "file", "emoji", "image"]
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
    assert attachments[4] == {
        "kind": "emoji",
        "path": "",
        "file": "",
        "name": "",
        "size": 0,
        "id": 7,
    }
    quoted = attachments[5]
    assert quoted["source"] == "reply"
    assert quoted["path"] == str(reply_image.resolve())
    assert quoted["size"] == 3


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


def test_inbound_recall_event_without_chain_is_recorded():
    long_text = "撤" * 900
    raw = {
        "golem_event": {
            "kind": "recall",
            "target_message_id": "9001",
            "operator_id": "wxid_sender",
            "operator_name": "操作者",
            "text": "撤回了一条消息",
            "member_revoke": False,
            "recalled_text": long_text,
            "recalled_sender_name": "原作者",
            "recalled_message_type": "text",
            "recalled_at": "2025-12-01T10:00:00+08:00",
            "recalled_source": "message_archive",
            "raw_xml": "<sysmsg>" + "不该写入" * 200 + "</sysmsg>",
            "huge": {"nested": "不应保存"},
        }
    }
    event = FakeEvent([], message_id="evt-1", raw_message=raw)
    record = inbound_record(event, tz=UTC)
    assert record is not None
    assert record["direction"] == "in"
    assert record["text"] == "[撤回] 撤回了一条消息"
    assert record["types"] == ["recall"]
    assert record["attachments"] == []
    extra = record["extra"]["golem_event"]
    assert extra["target_message_id"] == "9001"
    assert extra["recalled_text"] == "撤" * 500
    assert len(extra["recalled_text"]) == 500
    assert len(extra["raw_xml"]) == 300
    assert "huge" not in extra


def test_inbound_event_other_kind_uses_placeholder_and_limit():
    raw = {
        "golem_event": {
            "kind": "member_join",
            "text": "长" * 500,
            "count": 2,
        }
    }
    record = inbound_record(
        FakeEvent([], raw_message=raw),
        tz=UTC,
    )
    assert record is not None
    assert record["text"].startswith("[事件:member_join]")
    assert len(record["text"]) <= len("[事件:member_join] ") + 200
    assert record["types"] == ["member_join"]
    assert record["extra"]["golem_event"]["text"] == "长" * 200
    assert record["extra"]["golem_event"]["count"] == 2


def test_empty_chain_without_event_returns_none():
    assert inbound_record(FakeEvent([]), tz=UTC) is None


def test_outbound_record_uses_result_chain_with_attachments(tmp_path):
    image_file = tmp_path / "reply.bin"
    image_file.write_bytes(b"123456")
    event = FakeEvent([Plain("我记住了")])
    event._result = Result(
        [Plain("我记住了"), Image(path=str(image_file), file=image_file.as_uri())]
    )
    record = outbound_record(event, tz=UTC, sender_name="机器人")
    assert record is not None
    assert record["direction"] == "out"
    assert record["sender_id"] == "wxid_bot"
    assert record["message_id"] == ""
    assert record["text"] == "我记住了[图片]"
    assert record["attachments"][0]["kind"] == "image"
    assert record["attachments"][0]["size"] == 6


def test_extra_limits_serialized_size():
    raw = {
        "golem_event": {
            "kind": "recall",
            "text": "x" * 1000,
            "recalled_text": "y" * 5000,
            "operator_name": "z" * 1000,
        }
    }
    record = inbound_record(FakeEvent([], raw_message=raw), tz=UTC)
    assert record is not None
    extra = record["extra"]["golem_event"]
    assert len(extra["text"]) == 200
    assert len(extra["recalled_text"]) == 500
    assert len(extra["operator_name"]) == 120
    assert len(json.dumps(record["extra"], ensure_ascii=False)) < 4096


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
