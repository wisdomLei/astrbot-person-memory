"""插件入口：消息采集钩子与 memory_remember。"""

from __future__ import annotations

import asyncio
import json
from datetime import timezone
from types import SimpleNamespace
from typing import Any

import pytest

from memory_test_helpers import hex_scope, requires_astrbot, load_plugin_main
from memory.search import MemoryService
from memory.store import MemoryStore


class Plain:
    def __init__(self, text: str) -> None:
        self.text = text


def fake_event(text: str, sender_id: str = "wxid_sender", sender_name: str = "张三"):
    return SimpleNamespace(
        unified_msg_origin="umo-a",
        message_obj=SimpleNamespace(
            message=[Plain(text)],
            message_id="m-1",
            timestamp=1764550800.0,
        ),
        get_sender_id=lambda: sender_id,
        get_sender_name=lambda: sender_name,
        get_self_id=lambda: "wxid_bot",
        get_result=lambda: None,
    )


@requires_astrbot
def test_plugin_no_longer_registers_message_capture():
    main = load_plugin_main()

    assert not hasattr(main.MemoryPersonPlugin, "capture_inbound")
    assert not hasattr(main.MemoryPersonPlugin, "capture_outbound")


@requires_astrbot
def test_memory_remember_respects_switch(tmp_path):
    main = load_plugin_main()

    store = MemoryStore(tmp_path / "memory")
    event = fake_event("你好")
    settings = main.Settings(enabled=True, data_dir=tmp_path, remember_enabled=False)
    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = settings
    plugin.service = MemoryService(store)
    plugin.setup_error = ""
    plugin.tz = timezone.utc

    payload = json.loads(asyncio.run(plugin.memory_remember(event, "张三喜欢香薰")))
    assert "error" in payload
    assert store.list_entries("umo-a") == []

    settings.remember_enabled = True
    payload = json.loads(
        asyncio.run(
            plugin.memory_remember(
                event,
                "张三喜欢香薰",
                type="person",
                name="张三",
                summary="喜欢香薰",
            )
        )
    )
    assert payload["ok"] is True
    entries = store.list_entries("umo-a")
    assert len(entries) == 1
    assert entries[0].kind == "point"
    assert entries[0].name == "张三"
    assert entries[0].summary == "喜欢香薰"


@requires_astrbot
def test_memory_remember_rejects_bad_type(tmp_path):
    main = load_plugin_main()

    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(
        enabled=True, data_dir=tmp_path, remember_enabled=True
    )
    plugin.service = MemoryService(MemoryStore(tmp_path / "memory"))
    plugin.setup_error = ""
    plugin.tz = timezone.utc
    payload = json.loads(
        asyncio.run(plugin.memory_remember(fake_event("x"), "内容", type="bogus"))
    )
    assert "error" in payload


@requires_astrbot
def test_setup_builds_archive_reader_and_digest_runtime(tmp_path, monkeypatch):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MemoryPersonPlugin(SimpleNamespace(), {"digest_enabled": True})
    plugin.setup_error = ""
    plugin._setup()
    assert plugin.settings is not None
    assert plugin.messages is not None
    assert plugin.messages.root == tmp_path / "message_archive" / "messages"
    assert plugin.messages.fallbacks == [
        tmp_path / "memory_person" / "memory" / "messages",
        tmp_path / "memory_person" / "messages",
    ]
    assert plugin.state is not None
    assert plugin.runner is not None
    assert plugin.scheduler is not None
    assert plugin.setup_error == ""


@requires_astrbot
def test_setup_reads_archive_and_falls_back_to_legacy_messages(tmp_path, monkeypatch):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    legacy_file = (
        tmp_path
        / "memory_person"
        / "memory"
        / "messages"
        / hex_scope("umo-a")
        / "2025-12-01.jsonl"
    )
    legacy_file.parent.mkdir(parents=True)
    record = {
        "at": "2025-12-01T09:00:00+00:00",
        "ts": 1764550800.0,
        "day": "2025-12-01",
        "scope": "umo-a",
        "sender_id": "wxid_sender",
        "sender_name": "张三",
        "message_id": "m-1",
        "text": "旧目录消息",
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
    }
    legacy_file.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")

    plugin = main.MemoryPersonPlugin(SimpleNamespace(), {"digest_enabled": False})
    plugin.setup_error = ""
    plugin._setup()
    assert [item["text"] for item in plugin.messages.read_day("umo-a", "2025-12-01")] == [
        "旧目录消息"
    ]

    archive_file = (
        tmp_path
        / "message_archive"
        / "messages"
        / hex_scope("umo-a")
        / "2025-12-01.jsonl"
    )
    archive_file.parent.mkdir(parents=True)
    archive_record = dict(record, text="归档消息", message_id="m-2")
    archive_file.write_text(
        json.dumps(archive_record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    assert [item["text"] for item in plugin.messages.read_day("umo-a", "2025-12-01")] == [
        "归档消息"
    ]


@requires_astrbot
def test_setup_with_digest_disabled_still_builds_archive_reader(tmp_path, monkeypatch):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MemoryPersonPlugin(
        SimpleNamespace(), {"digest_enabled": False, "capture_enabled": True}
    )
    plugin.setup_error = ""
    plugin._setup()
    assert plugin.messages is not None
    assert plugin.runner is None
    assert plugin.scheduler is None


def test_schema_has_stage01_keys():
    from pathlib import Path

    plugin_root = Path(__file__).resolve().parents[1]
    schema = json.loads((plugin_root / "_conf_schema.json").read_text(encoding="utf-8"))
    for key, default in (
        ("capture_enabled", False),
        ("digest_enabled", True),
        ("digest_hour", 4),
        ("digest_minute", 0),
        ("digest_provider_id", ""),
        ("scope_enabled", {}),
        ("remember_enabled", False),
    ):
        assert key in schema
        assert schema[key]["default"] == default
        assert schema[key].get("description")
