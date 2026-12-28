"""媒体文件按 sha256 去重归档与附件字段契约。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import timezone
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive.config import load_settings
from archive.media import MediaArchiver, attachment_source_path
from archive.query import (
    attachment_archive_path,
    attachment_path,
    iter_all_records,
    record_attachment_paths,
)
from archive.records import inbound_record, outbound_record

SCOPE = "test_adapter:GroupMessage:123@chatroom"
DAY = "2025-12-01"


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


class Image:
    def __init__(self, *, path: str = "", file: str = "", url: str = "") -> None:
        self.path = path
        self.file = file
        self.url = url


class File:
    def __init__(self, name: str, *, file: str = "", url: str = "") -> None:
        self.name = name
        self.file = file
        self.url = url


class Reply:
    def __init__(self, chain, *, sender="合成昵称", text="原话") -> None:
        self.chain = chain
        self.sender_nickname = sender
        self.message_str = text


class MessageObject:
    def __init__(self, chain, *, message_id="m-1", timestamp=1764550800.0):
        self.message = chain
        self.message_id = message_id
        self.timestamp = timestamp


class FakeEvent:
    def __init__(self, chain):
        self.message_obj = MessageObject(chain)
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
    plugin.tz = timezone.utc
    return plugin


def test_archive_file_copies_dedupes_and_names_by_sha(tmp_path, caplog):
    media_root = tmp_path / "media"
    archiver = MediaArchiver(media_root)
    source_a = tmp_path / "a" / "photo.PNG"
    source_a.parent.mkdir()
    payload = b"\x89PNG synthetic media a"
    source_a.write_bytes(payload)

    first = archiver.archive_file(source_a)
    digest = hashlib.sha256(payload).hexdigest()
    target = media_root / digest[:2] / f"{digest}.png"
    assert first == {
        "archive_path": str(target.resolve()),
        "archive_sha256": digest,
        "archive_size": len(payload),
    }
    assert target.read_bytes() == payload
    assert source_a.is_file()

    source_b = tmp_path / "b.jpg"
    source_b.write_bytes(payload)
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        second = archiver.archive_file(source_b)
    assert second == first
    assert sorted(path for path in media_root.rglob("*") if path.is_file()) == [target]
    assert not [p for p in media_root.rglob(".media-*.tmp")]
    assert archiver.stats() == {"files": 1, "bytes": len(payload), "temp_files": 0}


def test_archive_file_rejects_oversize_missing_and_logs_warning(tmp_path, caplog):
    media_root = tmp_path / "media"
    archiver = MediaArchiver(media_root, max_bytes=4)
    source = tmp_path / "big.bin"
    source.write_bytes(b"12345")
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        result = archiver.archive_file(source)
    assert result == {"archive_path": "", "archive_sha256": "", "archive_size": 0}
    assert not media_root.exists() or not any(media_root.rglob("*"))
    assert any("超过大小上限" in item.message for item in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        missing = archiver.archive_file(tmp_path / "nope.png")
    assert missing["archive_path"] == ""
    assert any("不存在" in item.message for item in caplog.records)


def test_archive_attachment_adds_contract_fields_and_skips_non_media(tmp_path):
    archiver = MediaArchiver(tmp_path / "media")
    image = tmp_path / "pic.png"
    image.write_bytes(b"image-bytes")
    remote = {"kind": "image", "path": "", "file": "", "url": "https://example.test/x.png"}
    link = {"kind": "image", "path": "", "file": image.as_uri(), "url": ""}
    emoji = {"kind": "emoji", "path": str(image)}
    attachments = archiver.archive_attachments(
        [
            {"kind": "image", "path": str(image), "name": "pic.png", "url": ""},
            remote,
            link,
            emoji,
        ]
    )
    archived = attachments[0]
    assert archived["name"] == "pic.png"
    assert archived["archive_sha256"] == hashlib.sha256(b"image-bytes").hexdigest()
    assert archived["archive_size"] == len(b"image-bytes")
    assert Path(archived["archive_path"]).is_file()

    assert remote["archive_path"] == ""
    assert remote["archive_sha256"] == ""
    assert remote["archive_size"] == 0
    assert link["archive_path"] == archived["archive_path"]
    # emoji 等非媒体 kind 不复制，但字段仍补齐。
    assert emoji["archive_path"] == "" and emoji["archive_size"] == 0
    assert attachment_source_path({"path": "x", "file": "y"}) == "x"
    assert attachment_source_path({"file": "https://example.test/a.png"}) == ""


def test_disabled_archiver_only_fills_empty_fields(tmp_path):
    archiver = MediaArchiver(tmp_path / "media", enabled=False)
    image = tmp_path / "pic.png"
    image.write_bytes(b"abc")
    item = archiver.archive_attachment({"kind": "image", "path": str(image)})
    assert item["archive_path"] == ""
    assert item["archive_sha256"] == ""
    assert item["archive_size"] == 0
    assert not (tmp_path / "media").exists()


def test_records_archive_inbound_reply_chain_and_outbound_media(tmp_path):
    archiver = MediaArchiver(tmp_path / "media")
    quoted = tmp_path / "quoted.png"
    quoted.write_bytes(b"quoted-media")
    direct = tmp_path / "direct.jpg"
    direct.write_bytes(b"direct-media")
    outbound = tmp_path / "reply.png"
    outbound.write_bytes(b"outbound-media")

    event = FakeEvent(
        [
            Reply([Image(path=str(quoted))]),
            Image(path=str(direct)),
        ]
    )
    record = inbound_record(event, tz=timezone.utc, media_archiver=archiver)
    assert record is not None
    attachments = record["attachments"]
    assert len(attachments) == 2
    assert attachments[0]["source"] == "reply"
    for item, source in zip(attachments, (quoted, direct)):
        assert item["path"] == str(source)
        assert item["archive_sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
        assert Path(item["archive_path"]).is_file()
        assert item["archive_size"] == source.stat().st_size

    outbound_event = FakeEvent([Plain("这是回复")])
    outbound_event._result = Result([Plain("看图"), Image(path=str(outbound))])
    out_record = outbound_record(outbound_event, tz=timezone.utc, media_archiver=archiver)
    assert out_record is not None
    assert out_record["attachments"][0]["archive_path"]
    assert Path(out_record["attachments"][0]["archive_path"]).read_bytes() == b"outbound-media"

    # 不传 archiver 时保持旧记录形状（没有 archive_* 字段）。
    plain_record = inbound_record(event, tz=timezone.utc)
    assert "archive_path" not in plain_record["attachments"][0]


def test_query_helpers_prefer_archive_path_and_fallback_to_legacy(tmp_path):
    archived = str(tmp_path / "media" / "ab" / "abc.png")
    legacy = str(tmp_path / "legacy.png")
    new_attachment = {"kind": "image", "path": legacy, "archive_path": archived}
    old_attachment = {"kind": "image", "path": legacy}
    assert attachment_archive_path(new_attachment) == archived
    assert attachment_archive_path(old_attachment) == ""
    assert attachment_path(new_attachment) == archived
    assert attachment_path(old_attachment) == legacy
    record = {
        "message_id": "m-1",
        "attachments": [
            new_attachment,
            old_attachment,
            {"kind": "file", "path": "doc.pdf"},
        ],
    }
    assert record_attachment_paths(record) == [archived, legacy, "doc.pdf"]
    assert record_attachment_paths(record, kinds=("image",)) == [archived, legacy]

    messages_root = tmp_path / "messages"
    scope_dir = messages_root / SCOPE.encode("utf-8").hex()
    scope_dir.mkdir(parents=True)
    (scope_dir / f"{DAY}.jsonl").write_text(
        json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    items = list(iter_all_records(messages_root))
    assert len(items) == 1
    assert items[0][0] == SCOPE
    assert items[0][1] == DAY
    assert items[0][2]["message_id"] == "m-1"


@requires_astrbot
def test_plugin_capture_archives_media_and_survives_missing_file(tmp_path, monkeypatch, caplog):
    plugin = make_plugin(tmp_path, monkeypatch)
    image = tmp_path / "in.png"
    image.write_bytes(b"inbound-media")
    missing = tmp_path / "missing.png"
    event = FakeEvent([Image(path=str(image))])
    with caplog.at_level(logging.WARNING, logger="message_archive.media"):
        asyncio.run(plugin.capture_inbound(event))
    asyncio.run(plugin.capture_inbound(FakeEvent([Image(path=str(missing))])))

    records = plugin.store.read_day(SCOPE, DAY)
    assert len(records) == 2
    first = records[0]["attachments"][0]
    assert Path(first["archive_path"]).is_file()
    assert first["archive_sha256"]
    second = records[1]["attachments"][0]
    assert second["archive_path"] == ""
    assert second["archive_sha256"] == ""
    assert second["archive_size"] == 0


@requires_astrbot
def test_plugin_media_disabled_and_config_override(tmp_path, monkeypatch):
    plugin = make_plugin(
        tmp_path,
        monkeypatch,
        {
            "data_dir": "custom",
            "media_archive_enabled": False,
            "media_max_mb": 1,
            "retention_days": 30,
            "retention_auto": True,
        },
    )
    assert plugin.settings.messages_dir == tmp_path / "message_archive" / "custom" / "messages"
    assert plugin.settings.media_dir == tmp_path / "message_archive" / "custom" / "media"
    assert not hasattr(plugin.settings, "forward_records_dir")
    assert plugin.settings.ai_tools_enabled is True
    assert plugin.settings.ai_tool_cross_scope is False
    assert plugin.settings.media_max_bytes == 1024 * 1024
    assert plugin.settings.retention_days == 30
    assert plugin.settings.retention_auto is True
    image = tmp_path / "in.png"
    image.write_bytes(b"x")
    asyncio.run(plugin.capture_inbound(FakeEvent([Image(path=str(image))])))
    attachment = plugin.store.read_day(SCOPE, DAY)[0]["attachments"][0]
    assert attachment["archive_path"] == ""
    assert plugin.media.stats()["files"] == 0


def test_load_settings_clamps_and_defaults():
    settings = load_settings({}, Path("/tmp/archive-plugin-data"))
    assert settings.media_archive_enabled is True
    assert settings.media_max_bytes == 50 * 1024 * 1024
    assert settings.retention_days == 0
    assert settings.retention_auto is False
    clamped = load_settings(
        {"media_max_mb": 0, "retention_days": -5}, Path("/tmp/archive-plugin-data")
    )
    assert clamped.media_max_bytes == 1024 * 1024
    assert clamped.retention_days == 0


def test_phase2a_media_contract_is_compatible_with_web_preview(tmp_path):
    """2A 写入的附件字段与 2B 管理页 resolve_attachment 的契约兼容核对。"""
    from archive import web
    from archive.store import MessageArchiveStore

    data_dir = tmp_path / "archive-data"
    store = MessageArchiveStore(data_dir / "messages")
    archiver = MediaArchiver(data_dir / "media")
    image = tmp_path / "photo.png"
    image.write_bytes(b"compatible-media-bytes")
    legacy = tmp_path / "legacy.png"
    legacy.write_bytes(b"legacy-media-bytes")

    record = inbound_record(
        FakeEvent([Image(path=str(image))]),
        tz=timezone.utc,
        media_archiver=archiver,
    )
    assert record is not None
    archived_attachment = record["attachments"][0]
    # 归档路径位于 <data_dir>/media 内，在 2B 允许根目录白名单中。
    assert Path(archived_attachment["archive_path"]).is_relative_to(data_dir / "media")
    store.append(SCOPE, record)

    # 1) 正常入库附件：2B 预览能读到，source=archive_path，大小/sha 一致。
    info = web.resolve_attachment(data_dir, record, 0)
    assert info["available"] is True
    assert info["source"] == "archive_path"
    assert info["size"] == len(b"compatible-media-bytes")
    assert info["sha256"] == archived_attachment["archive_sha256"]

    # 2) archive_path 有值但文件丢失：报 not_found，不静默回退旧 path。
    missing_inside = dict(archived_attachment, archive_path=str(data_dir / "media" / "gone.png"))
    missing_record = dict(record, attachments=[missing_inside])
    assert web.resolve_attachment(data_dir, missing_record, 0)["reason"] == "not_found"

    # 3) archive_path 指向归档目录之外：报 outside_archive。
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"outside")
    outside_record = dict(
        record,
        attachments=[dict(archived_attachment, archive_path=str(outside))],
    )
    assert web.resolve_attachment(data_dir, outside_record, 0)["reason"] == "outside_archive"

    # 4) 旧记录（无 archive_* 字段）：回退组件原 path。
    old_record = dict(
        record,
        attachments=[{"kind": "image", "path": str(legacy), "size": legacy.stat().st_size}],
    )
    old_info = web.resolve_attachment(data_dir, old_record, 0)
    assert old_info["available"] is True
    assert old_info["source"] == "path"
    assert Path(old_info["_path"]) == legacy.resolve()

    # 5) 新记录未入库（archive_path 为空串）：同样回退原 path。
    unarchived_record = dict(
        record,
        attachments=[
            {
                "kind": "image",
                "path": str(legacy),
                "archive_path": "",
                "archive_sha256": "",
                "archive_size": 0,
            }
        ],
    )
    unarchived_info = web.resolve_attachment(data_dir, unarchived_record, 0)
    assert unarchived_info["available"] is True
    assert unarchived_info["source"] == "path"
