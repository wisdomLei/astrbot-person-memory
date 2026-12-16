from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from memory_test_helpers import requires_astrbot, load_plugin_main
from memory.model import Entry
from memory.search import MemoryService
from memory.store import MemoryStore


def _make_store(root: Path) -> MemoryStore:
    store = MemoryStore(root)
    store.import_entry(
        "umo-a",
        Entry(
            id="ent-a1",
            kind="entity",
            type="person",
            name="张三",
            summary="喜欢香薰",
            content="张三买了个香薰。",
        ),
    )
    return store


def test_metadata_and_schema_are_valid() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    schema = json.loads((plugin_root / "_conf_schema.json").read_text(encoding="utf-8"))
    for key in (
        "enabled",
        "scope_map",
        "max_results",
        "inject_count",
        "inject_budget_chars",
        "guidance_enabled",
        "page_size",
        "graph_enabled",
        "backup_keep",
    ):
        assert key in schema
        assert "default" in schema[key]

    yaml = pytest.importorskip("yaml")
    metadata = yaml.safe_load((plugin_root / "metadata.yaml").read_text(encoding="utf-8"))
    assert metadata["name"] == "memory_person"
    assert metadata["astrbot_version"] == ">=4.30,<5"
    for key in ("author", "version", "desc"):
        assert metadata[key]
    assert metadata["views"][0]["name"] == "memory"
    assert metadata["views"][0]["target"] == "plugin_page"
    view_root = plugin_root / "views" / "memory"
    assert (view_root / "index.html").is_file()
    assert (view_root / "galaxy.html").is_file()
    assert (view_root / "assets" / "memory-galaxy.js").is_file()
    assert (view_root / "assets" / "vendor" / "three.min.js").is_file()
    assert (view_root / "assets" / "vendor" / "3d-force-graph.min.js").is_file()


@requires_astrbot
def test_import_main_and_tool_handlers(tmp_path: Path) -> None:
    main = load_plugin_main()

    assert hasattr(main, "MemoryPersonPlugin")
    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(enabled=True, data_dir=tmp_path)
    plugin.service = MemoryService(_make_store(tmp_path))
    plugin.setup_error = ""

    event = SimpleNamespace(unified_msg_origin="umo-a")
    search_payload = json.loads(asyncio.run(plugin.memory_search(event, "香薰")))
    assert [row["id"] for row in search_payload["entries"]] == ["ent-a1"]

    get_payload = json.loads(asyncio.run(plugin.memory_get(event, "ent-a1")))
    assert get_payload["name"] == "张三"
    assert "香薰" in get_payload["content"]

    missing = json.loads(asyncio.run(plugin.memory_get(event, "ent-missing")))
    assert "error" in missing

    # 模型不能传 scope：事件里没有 UMO 时直接报错，而不是查全部。
    no_scope = json.loads(
        asyncio.run(plugin.memory_search(SimpleNamespace(unified_msg_origin=""), "香薰"))
    )
    assert "error" in no_scope


@requires_astrbot
def test_disabled_plugin_returns_error(tmp_path: Path) -> None:
    main = load_plugin_main()

    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(enabled=False, data_dir=tmp_path)
    plugin.service = None
    plugin.setup_error = ""
    event = SimpleNamespace(unified_msg_origin="umo-a")
    payload = json.loads(asyncio.run(plugin.memory_search(event, "香薰")))
    assert "error" in payload


@requires_astrbot
def test_optional_injection(tmp_path: Path) -> None:
    from astrbot.api.provider import ProviderRequest

    main = load_plugin_main()

    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(
        enabled=True,
        data_dir=tmp_path,
        inject_count=2,
        inject_budget_chars=800,
    )
    plugin.service = MemoryService(_make_store(tmp_path))
    plugin.setup_error = ""

    req = ProviderRequest()
    asyncio.run(plugin.inject_memory(SimpleNamespace(unified_msg_origin="umo-a"), req))
    assert len(req.extra_user_content_parts) == 1
    assert "香薰" in req.extra_user_content_parts[0].text
    assert "不得原样复述" in req.extra_user_content_parts[0].text

    # inject_count=0 时完全不注入（引导语仍在系统提示里）
    plugin.settings.inject_count = 0
    req2 = ProviderRequest()
    asyncio.run(plugin.inject_memory(SimpleNamespace(unified_msg_origin="umo-a"), req2))
    assert req2.extra_user_content_parts == []
    assert "当前会话启用了长期记忆" in req2.system_prompt
