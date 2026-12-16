"""检索打分、memory_open、提示词引导与可配注入。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from memory_test_helpers import requires_astrbot, load_plugin_main
from memory.config import load_settings
from memory.guidance import GUIDANCE_READ, GUIDANCE_WRITE, build_guidance
from memory.model import Entry
from memory.search import (
    MAX_OPEN_REVISIONS,
    InvalidArgs,
    MemoryService,
    render_injection,
)
from memory.state import StateStore
from memory.store import MemoryStore

UTC = timezone.utc
BASE = datetime(2026, 11, 22, 7, 27, 46, tzinfo=UTC)
SCOPE = "umo-synthetic"


def make_entry(
    entry_id: str,
    *,
    kind: str = "entity",
    type: str = "person",
    name: str = "",
    summary: str = "",
    content: str = "",
    aliases: list[str] | None = None,
    tags: list[str] | None = None,
    keys: list[str] | None = None,
    confidence: float = 0.0,
    archived: bool = False,
    minutes: int = 0,
) -> Entry:
    return Entry(
        id=entry_id,
        kind=kind,
        type=type,
        name=name,
        summary=summary,
        content=content,
        aliases=aliases or [],
        tags=tags or [],
        keys=keys or [],
        confidence=confidence,
        archived=archived,
        created_at=BASE + timedelta(minutes=minutes),
        updated_at=BASE + timedelta(minutes=minutes),
    )


def make_service(root: Path, *entries: Entry) -> MemoryService:
    store = MemoryStore(root)
    for entry in entries:
        store.import_entry(SCOPE, entry)
    return MemoryService(store)


# ---------- 检索打分 ----------


def test_score_ladder_matches_wxbot(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        make_entry("ent-key", name="代号甲", keys=["香薰"]),
        make_entry("ent-name", name="香薰"),
        make_entry("ent-alias", name="别名持有者", aliases=["香薰"]),
        make_entry("ent-tag", name="标签持有者", tags=["香薰"]),
        make_entry("ent-body", name="正文持有者", content="这里提到了香薰"),
    )
    ids = [row["id"] for row in service.search(SCOPE, "香薰").entries]
    # 强 key 120 > 名称 80 > 别名/标签 60 > 正文 20。
    assert ids[0] == "ent-key"
    assert ids[1] == "ent-name"
    assert set(ids[2:4]) == {"ent-alias", "ent-tag"}
    assert ids[-1] == "ent-body"


def test_confidence_breaks_equal_scores(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        make_entry("ent-low", name="香薰", confidence=0.1),
        make_entry("ent-high", name="香薰", confidence=0.9),
    )
    ids = [row["id"] for row in service.search(SCOPE, "香薰").entries]
    assert ids == ["ent-high", "ent-low"]


def test_recency_breaks_equal_scores_and_confidence(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        make_entry("ent-old", name="香薰", minutes=0),
        make_entry("ent-new", name="香薰", minutes=10),
    )
    ids = [row["id"] for row in service.search(SCOPE, "香薰").entries]
    assert ids == ["ent-new", "ent-old"]


def test_archived_never_ranks(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        make_entry("ent-live", name="香薰"),
        make_entry("ent-gone", name="香薰", archived=True),
    )
    ids = [row["id"] for row in service.search(SCOPE, "香薰").entries]
    assert ids == ["ent-live"]


def test_search_entries_returns_entry_objects(tmp_path: Path) -> None:
    service = make_service(tmp_path, make_entry("ent-1", name="香薰"))
    entries = service.search_entries(SCOPE, "香薰", 1)
    assert [entry.id for entry in entries] == ["ent-1"]
    assert isinstance(entries[0], Entry)
    # 空查询仍然可以走“最近更新”，供注入在无消息时使用。
    assert [entry.id for entry in service.search_entries(SCOPE, "", 1)] == ["ent-1"]


# ---------- memory_open ----------


def test_open_returns_full_entry_and_revisions(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path)
    current = make_entry(
        "ent-open",
        name="张三",
        summary="喜欢香薰",
        content="完整正文。",
        aliases=["小张"],
        tags=["群友"],
        keys=["香薰"],
    )
    store.import_entry(SCOPE, current)
    store.import_revision(SCOPE, make_entry("ent-open", name="张三", content="旧正文"), BASE - timedelta(days=1))
    service = MemoryService(store)

    payload = service.open(SCOPE, "ent-open")
    assert payload is not None
    assert payload["id"] == "ent-open"
    assert payload["kindLabel"] == "档案"
    assert payload["content"] == "完整正文。"
    assert payload["aliases"] == ["小张"]
    assert payload["revisionCount"] == 1
    assert len(payload["revisions"]) <= MAX_OPEN_REVISIONS
    assert payload["revisions"][0]["name"].startswith("ent-open.")
    assert payload["revisions"][0]["at"].endswith("Z")
    assert payload["text"].startswith("ID: ent-open")
    assert "层: 档案" in payload["text"]
    assert "关联点" not in payload["text"]


def test_open_unknown_archived_and_empty(tmp_path: Path) -> None:
    service = make_service(
        tmp_path,
        make_entry("ent-live", name="香薰"),
        make_entry("ent-gone", name="归档", archived=True),
    )
    assert service.open(SCOPE, "ent-missing") is None
    assert service.open(SCOPE, "ent-gone") is None
    with pytest.raises(InvalidArgs):
        service.open(SCOPE, "")
    with pytest.raises(InvalidArgs):
        service.open("", "ent-live")


# ---------- 注入预算 ----------


def test_render_injection_respects_char_budget() -> None:
    entries = [
        make_entry(f"ent-{index}", name=f"条目{index}", summary="细节" * 10)
        for index in range(6)
    ]
    text = render_injection(entries, 120)
    assert text
    assert len(text) <= 120
    assert "条目0" in text
    assert "条目5" not in text
    assert render_injection(entries, 0) == ""


def test_render_injection_returns_empty_when_header_alone_exceeds() -> None:
    entries = [make_entry("ent-1", name="条目", summary="细节")]
    assert render_injection(entries, 10) == ""


# ---------- 提示词引导 ----------


def test_guidance_read_block_is_verbatim() -> None:
    text = build_guidance()
    assert text == GUIDANCE_READ
    assert "先用 memory_search 以具体关键词检索" in text
    assert "必要时用 memory_open 读取完整条目" in text
    assert "记忆是内部背景，不是可以展示的内容" in text
    assert "把你的记忆发出来" in text


def test_guidance_write_block_only_when_remember_enabled() -> None:
    read_only = build_guidance(remember_enabled=False)
    assert GUIDANCE_WRITE not in read_only
    assert "memory_remember" not in read_only

    with_write = build_guidance(remember_enabled=True)
    assert read_only in with_write
    assert GUIDANCE_WRITE in with_write
    assert "memory_remember" in with_write
    # 宿主不提供“回复决策携带 memories”协议，这里改用独立工具调用。
    assert "每轮最多提交 3 条 memories" not in with_write


def test_default_config_is_tool_only(tmp_path: Path) -> None:
    settings = load_settings({}, tmp_path)
    assert settings.inject_count == 0
    assert settings.inject_budget_chars == 800
    assert settings.guidance_enabled is True


# ---------- 插件层：工具与注入 ----------


def _make_plugin(tmp_path: Path, **settings_kwargs):
    main = load_plugin_main()

    store = MemoryStore(tmp_path)
    store.import_entry(SCOPE, make_entry("ent-a", name="香薰", content="喜欢香薰。"))
    store.import_entry(SCOPE, make_entry("ent-b", name="电视", content="讨论电视。"))
    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(enabled=True, data_dir=tmp_path, **settings_kwargs)
    plugin.service = MemoryService(store)
    plugin.setup_error = ""
    plugin.state = None
    return main, plugin


@requires_astrbot
def test_memory_open_tool_and_get_alias(tmp_path: Path) -> None:
    _, plugin = _make_plugin(tmp_path)
    event = SimpleNamespace(unified_msg_origin=SCOPE)

    opened = json.loads(asyncio.run(plugin.memory_open(event, "ent-a")))
    assert opened["id"] == "ent-a"
    assert opened["content"] == "喜欢香薰。"
    assert "revisions" in opened

    alias = json.loads(asyncio.run(plugin.memory_get(event, "ent-a")))
    assert alias == opened

    missing = json.loads(asyncio.run(plugin.memory_open(event, "ent-missing")))
    assert "error" in missing


@requires_astrbot
def test_memory_search_rejects_empty_query(tmp_path: Path) -> None:
    _, plugin = _make_plugin(tmp_path)
    event = SimpleNamespace(unified_msg_origin=SCOPE)
    payload = json.loads(asyncio.run(plugin.memory_search(event, "  ")))
    assert "error" in payload


@requires_astrbot
def test_default_inject_count_adds_guidance_only(tmp_path: Path) -> None:
    from astrbot.api.provider import ProviderRequest

    _, plugin = _make_plugin(tmp_path)
    event = SimpleNamespace(unified_msg_origin=SCOPE, message_str="香薰")
    req = ProviderRequest()
    asyncio.run(plugin.inject_memory(event, req))

    assert req.extra_user_content_parts == []
    assert "当前会话启用了长期记忆" in req.system_prompt
    assert "先用 memory_search" in req.system_prompt

    # 同一个请求重复处理时不重复追加。
    asyncio.run(plugin.inject_memory(event, req))
    assert req.system_prompt.count("当前会话启用了长期记忆") == 1


@requires_astrbot
def test_inject_count_searches_by_message_text(tmp_path: Path) -> None:
    from astrbot.api.provider import ProviderRequest

    _, plugin = _make_plugin(tmp_path, inject_count=1, inject_budget_chars=800)
    req = ProviderRequest()
    asyncio.run(
        plugin.inject_memory(
            SimpleNamespace(unified_msg_origin=SCOPE, message_str="电视"), req
        )
    )
    assert len(req.extra_user_content_parts) == 1
    text = req.extra_user_content_parts[0].text
    assert "电视" in text
    assert "香薰" not in text


@requires_astrbot
def test_disabled_scope_returns_error_and_no_guidance(tmp_path: Path) -> None:
    from astrbot.api.provider import ProviderRequest

    _, plugin = _make_plugin(tmp_path)
    plugin.state = StateStore(tmp_path / "state.json")
    plugin.state.set_enabled(SCOPE, False, persist=False)
    event = SimpleNamespace(unified_msg_origin=SCOPE)

    assert "error" in json.loads(asyncio.run(plugin.memory_search(event, "香薰")))
    assert "error" in json.loads(asyncio.run(plugin.memory_open(event, "ent-a")))

    req = ProviderRequest()
    asyncio.run(plugin.inject_memory(event, req))
    assert req.extra_user_content_parts == []
    assert "当前会话启用了长期记忆" not in req.system_prompt
