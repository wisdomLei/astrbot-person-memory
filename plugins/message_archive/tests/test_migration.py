"""旧 memory_person 消息副本迁移：幂等、不覆盖、不删源、坏文件跳过。"""

from __future__ import annotations

import json
import logging

from archive.migration import (
    legacy_messages_roots,
    migrate_from_memory_person,
)
from archive.query import encode_scope, read_day

SCOPE = "test_adapter:GroupMessage:123@chatroom"


def write_jsonl(path, records=None, *, raw_text=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw_text is not None:
        path.write_text(raw_text, encoding="utf-8")
        return path
    lines = [json.dumps(item, ensure_ascii=False) for item in records or []]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def record(message_id: str, text: str, *, day="2026-12-01"):
    return {
        "at": f"{day}T10:00:00+00:00",
        "ts": 1764583200.0,
        "day": day,
        "scope": SCOPE,
        "sender_id": "wxid_sender",
        "sender_name": "合成昵称",
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
    }


def test_legacy_roots_follow_memory_person_config(tmp_path):
    data = tmp_path / "data"
    plugin_data = data / "plugin_data" / "memory_person"
    config_dir = data / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "memory_person_config.json").write_text(
        json.dumps({"messages_dir": "chat"}, ensure_ascii=False),
        encoding="utf-8",
    )
    expected = plugin_data / "chat"
    expected.mkdir(parents=True)
    (plugin_data / "memory" / "messages").mkdir(parents=True)
    roots = legacy_messages_roots(plugin_data)
    assert [item.resolve() for item in roots] == [
        expected.resolve(),
        (plugin_data / "memory" / "messages").resolve(),
    ]


def test_migrate_copies_jsonl_and_keeps_source(tmp_path):
    legacy = tmp_path / "memory_person" / "memory" / "messages"
    source_file = write_jsonl(
        legacy / encode_scope(SCOPE) / "2026-12-01.jsonl",
        [record("m-1", "第一条")],
    )
    target = tmp_path / "message_archive" / "messages"
    logs: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            logs.append(record.getMessage())

    handler = Capture()
    logger = logging.getLogger("test.migration")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    try:
        report = migrate_from_memory_person(target, source_roots=[legacy], logger=logger)
    finally:
        logger.removeHandler(handler)

    assert report.copied == 1
    assert report.skipped_existing == 0
    assert report.skipped_bad == 0
    assert report.failed == 0
    assert source_file.is_file()
    assert [item["message_id"] for item in read_day(target, SCOPE, "2026-12-01")] == [
        "m-1"
    ]
    assert any("复制 1 个文件" in message for message in logs)
    # 不留临时文件
    assert not list((target / encode_scope(SCOPE)).glob("*.tmp"))


def test_migrate_is_idempotent_and_does_not_overwrite(tmp_path):
    legacy = tmp_path / "legacy"
    write_jsonl(
        legacy / encode_scope(SCOPE) / "2026-12-01.jsonl",
        [record("m-old", "旧内容")],
    )
    target = tmp_path / "archive" / "messages"
    write_jsonl(
        target / encode_scope(SCOPE) / "2026-12-01.jsonl",
        [record("m-new", "已存在内容")],
    )

    first = migrate_from_memory_person(target, source_roots=[legacy])
    assert first.copied == 0
    assert first.skipped_existing == 1
    assert [item["message_id"] for item in read_day(target, SCOPE, "2026-12-01")] == [
        "m-new"
    ]

    empty_target = tmp_path / "archive2" / "messages"
    copied = migrate_from_memory_person(empty_target, source_roots=[legacy])
    assert copied.copied == 1
    second = migrate_from_memory_person(empty_target, source_roots=[legacy])
    assert second.copied == 0
    assert second.skipped_existing == 1


def test_migrate_skips_bad_files_and_bad_scope_dirs(tmp_path):
    legacy = tmp_path / "legacy"
    scope_dir = legacy / encode_scope(SCOPE)
    write_jsonl(scope_dir / "2026-12-01.jsonl", [record("m-1", "正常")])
    write_jsonl(scope_dir / "2026-12-02.jsonl", raw_text="{not json\n")
    write_jsonl(scope_dir / "2026-12-03.jsonl", raw_text="[]\n")
    write_jsonl(scope_dir / "notes.txt", raw_text="ignored\n")
    write_jsonl(legacy / "not-a-hex-scope" / "2026-12-01.jsonl", [record("m-2", "坏目录")])
    target = tmp_path / "archive" / "messages"

    report = migrate_from_memory_person(target, source_roots=[legacy])
    assert report.copied == 1
    assert report.skipped_bad == 4
    assert [item["message_id"] for item in read_day(target, SCOPE, "2026-12-01")] == [
        "m-1"
    ]
    assert not (target / "not-a-hex-scope").exists()
    assert not (target / encode_scope(SCOPE) / "2026-12-02.jsonl").exists()


def test_migrate_uses_multiple_sources_without_duplicate(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    content = [record("m-1", "来自 A")]
    write_jsonl(first / encode_scope(SCOPE) / "2026-12-01.jsonl", content)
    write_jsonl(second / encode_scope(SCOPE) / "2026-12-01.jsonl", [record("m-2", "来自 B")])
    write_jsonl(second / encode_scope(SCOPE) / "2026-12-02.jsonl", [record("m-3", "B 第二天")])
    target = tmp_path / "archive" / "messages"
    report = migrate_from_memory_person(target, source_roots=[first, second])
    assert report.copied == 2
    assert report.skipped_existing == 1
    assert [item["message_id"] for item in read_day(target, SCOPE, "2026-12-01")] == [
        "m-1"
    ]
    assert [item["message_id"] for item in read_day(target, SCOPE, "2026-12-02")] == [
        "m-3"
    ]


def test_migrate_without_sources_is_noop(tmp_path):
    target = tmp_path / "archive" / "messages"
    report = migrate_from_memory_person(target, memory_plugin_data=None)
    assert report.copied == 0
    assert report.sources == []
    assert not target.exists()
