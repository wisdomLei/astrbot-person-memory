from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from memory.model import Entry
from memory.search import (
    InvalidArgs,
    MemoryService,
    ScopeNotAllowed,
    estimate_tokens,
    render_injection,
)
from memory.store import MemoryStore

UTC = timezone.utc
BASE = datetime(2026, 11, 22, 7, 27, 46, tzinfo=UTC)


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
    archived: bool = False,
    merged_into: str = "",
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
        archived=archived,
        merged_into=merged_into,
        created_at=BASE + timedelta(minutes=minutes),
        updated_at=BASE + timedelta(minutes=minutes),
    )


@pytest.fixture
def service(store_root: Path) -> MemoryService:
    store = MemoryStore(store_root)
    store.import_entry(
        "umo-a",
        make_entry(
            "ent-a1",
            name="张三",
            summary="喜欢香薰，常聊家电",
            content="张三买了个香薰。",
            aliases=["小张"],
            keys=["wxid_member"],
        ),
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "pt-20261122-0727946cd5cf",
            kind="point",
            type="event",
            name="香薰讨论",
            content="[20:46] 张三说“我也买了个香薰”。",
            minutes=1,
        ),
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "ent-b1",
            type="item",
            name="华为电视",
            summary="群里讨论的电视",
            content="华为电视画质不错。",
            tags=["家电"],
            minutes=2,
        ),
    )
    store.import_entry(
        "umo-b",
        make_entry("ent-other", name="另一个群的香薰", content="只在 B 群出现", minutes=3),
    )
    return MemoryService(store, max_results=8)


def test_chinese_search_and_result_shape(service: MemoryService) -> None:
    result = service.search("umo-a", "香薰")
    ids = [row["id"] for row in result.entries]
    assert "ent-a1" in ids
    assert "pt-20261122-0727946cd5cf" in ids
    assert "ent-other" not in ids
    for row in result.entries:
        assert set(row) == {"id", "type", "name", "summary", "updatedAt"}
    assert result.truncated is False
    assert result.bytes > 0


def test_empty_query_returns_recent_first(service: MemoryService) -> None:
    result = service.search("umo-a", "", limit=2)
    assert len(result.entries) == 2
    assert result.truncated is True
    assert result.entries[0]["id"] == "ent-b1"  # updated_at 最新
    assert service.search("umo-a", "   ").entries[0]["id"] == "ent-b1"


def test_long_query_rejected(service: MemoryService) -> None:
    with pytest.raises(InvalidArgs):
        service.search("umo-a", "长" * 1025)


def test_empty_scope_rejected(service: MemoryService) -> None:
    with pytest.raises(InvalidArgs):
        service.search("", "香薰")


def test_cross_scope_isolation(service: MemoryService) -> None:
    assert service.search("umo-b", "张三").entries == []
    ids = [row["id"] for row in service.search("umo-b", "香薰").entries]
    assert ids == ["ent-other"]
    assert service.get("umo-b", "ent-a1") is None


def test_unauthorized_scope_rejected(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-a1", name="香薰"))
    store.import_entry("umo-b", make_entry("ent-b1", name="香薰"))
    service = MemoryService(store, allowed_scopes=["umo-a"])
    assert service.search("umo-a", "香薰").entries
    with pytest.raises(ScopeNotAllowed):
        service.search("umo-b", "香薰")
    with pytest.raises(ScopeNotAllowed):
        service.get("umo-b", "ent-b1")


def test_archived_excluded(service: MemoryService, store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(
        "umo-a",
        make_entry("ent-archived", name="归档条目", content="绝密香薰", archived=True),
    )
    service.invalidate()
    assert [row["id"] for row in service.search("umo-a", "绝密").entries] == []
    assert service.get("umo-a", "ent-archived") is None


def test_merged_entry_follows_tombstone(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-new", name="新档案", content="香薰新档案"))
    store.import_entry(
        "umo-a", make_entry("ent-old", name="旧档案", content="香薰旧档案", merged_into="ent-new")
    )
    service = MemoryService(store)
    ids = [row["id"] for row in service.search("umo-a", "香薰").entries]
    assert ids == ["ent-new"]
    payload = service.get("umo-a", "ent-old")
    assert payload is not None and payload["id"] == "ent-new"


def test_merge_cycle_is_dropped(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-x", name="甲", merged_into="ent-y"))
    store.import_entry("umo-a", make_entry("ent-y", name="乙", merged_into="ent-x"))
    service = MemoryService(store)
    assert service.search("umo-a", "").entries == []


def test_ranking_name_alias_body(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-body", name="第三个", content="这里提到香薰"))
    store.import_entry("umo-a", make_entry("ent-alias", name="别的", aliases=["香薰"]))
    store.import_entry("umo-a", make_entry("ent-name", name="香薰"))
    service = MemoryService(store)
    ids = [row["id"] for row in service.search("umo-a", "香薰").entries]
    assert ids == ["ent-name", "ent-alias", "ent-body"]


def test_multi_term_is_and(service: MemoryService) -> None:
    ids = [row["id"] for row in service.search("umo-a", "香薰 20:46").entries]
    assert ids == ["pt-20261122-0727946cd5cf"]
    assert service.search("umo-a", "香薰 不存在的词").entries == []


def test_cjk_bigram_recall(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-1", name="电视", content="华为 电视 讨论"))
    service = MemoryService(store)
    assert [row["id"] for row in service.search("umo-a", "华为电视").entries] == ["ent-1"]


def test_result_byte_cap_truncates(store_root: Path) -> None:
    store = MemoryStore(store_root)
    for index in range(30):
        store.import_entry(
            "umo-a",
            make_entry(
                f"ent-{index:02d}",
                name=f"条目{index}",
                summary="长" * 200,
                minutes=index,
            ),
        )
    service = MemoryService(store, max_results=20, max_result_bytes=700)
    result = service.search("umo-a", "")
    assert result.truncated is True
    assert len(result.entries) < 20
    assert len(result.to_json().encode("utf-8")) <= 700


def test_limit_validation(service: MemoryService) -> None:
    with pytest.raises(InvalidArgs):
        service.search("umo-a", "香薰", limit=0)
    with pytest.raises(InvalidArgs):
        service.search("umo-a", "香薰", limit=21)
    # LLM 可能把整数传成浮点/字符串，工具层做一次收敛。
    assert service.search("umo-a", "香薰", limit=1.0).entries
    assert service.search("umo-a", "香薰", limit="1").entries
    with pytest.raises(InvalidArgs):
        service.search("umo-a", "香薰", limit="abc")


def test_get_returns_content_and_caps(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry("umo-a", make_entry("ent-1", name="长文", content="香" * 10000))
    service = MemoryService(store)
    payload = service.get("umo-a", "ent-1")
    assert payload is not None
    assert payload["truncated"] is True
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= 4096
    assert payload["content"].startswith("香")


def test_get_unknown_returns_none(service: MemoryService) -> None:
    assert service.get("umo-a", "ent-missing") is None
    with pytest.raises(InvalidArgs):
        service.get("umo-a", "")


def test_render_injection_budget() -> None:
    entries = [
        make_entry("ent-1", name="张三", summary="喜欢香薰"),
        make_entry("ent-2", name="李四", summary="群友"),
    ]
    assert render_injection(entries, 0) == ""
    text = render_injection(entries, 800)
    assert "张三" in text
    assert "不得原样复述" in text
    tiny = render_injection(entries, 40)
    assert tiny == "" or len(tiny) <= 40
    assert estimate_tokens("香薰") >= 2
