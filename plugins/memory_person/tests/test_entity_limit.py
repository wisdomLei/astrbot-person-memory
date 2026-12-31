"""实体上限只约束活跃实体（不把归档 / 合并墓碑计入 MAX_ENTITIES）。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from memory import admin
from memory.model import (
    KIND_ENTITY,
    MAX_ENTITIES,
    Entry,
    Relation,
    WriteInput,
)
from memory.store import EntityLimitError, MemoryStore

SCOPE = "wechat_golem_default:group:123@chatroom"
UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)


def _seed(
    store: MemoryStore,
    entry_id: str,
    *,
    archived: bool = False,
    merged_into: str = "",
    relations: list[Relation] | None = None,
    name: str = "",
) -> Entry:
    return store.import_entry(
        SCOPE,
        Entry(
            id=entry_id,
            kind=KIND_ENTITY,
            type="topic",
            name=name or entry_id,
            summary=name or entry_id,
            content=name or entry_id,
            relations=list(relations or []),
            merged_into=merged_into,
            archived=archived,
            created_at=BASE,
            updated_at=BASE,
        ),
    )


def _new_entity(store: MemoryStore, entry_id: str = "", name: str = "新实体") -> Entry:
    return store.write_memory(
        SCOPE,
        WriteInput(id=entry_id, kind=KIND_ENTITY, type="topic", name=name, content="正文"),
    )


def test_active_entity_limit_raises_and_update_still_allowed(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    for index in range(MAX_ENTITIES):
        _seed(store, f"ent-{index:04d}")
    assert store._count_active_entities(SCOPE) == MAX_ENTITIES

    with pytest.raises(EntityLimitError):
        _new_entity(store)

    # 已存在的实体覆盖写不受上限阻塞。
    updated = _new_entity(store, entry_id="ent-0000", name="改名后的实体")
    assert updated.id == "ent-0000"
    assert store.get_entry(SCOPE, "ent-0000").name == "改名后的实体"

    # 归档一条后腾出名额，可以继续新建活跃实体。
    store.set_archived(SCOPE, "ent-0001", True)
    created = _new_entity(store, name="腾出名额后的新实体")
    assert store.get_entry(SCOPE, created.id).name == "腾出名额后的新实体"
    assert store._count_active_entities(SCOPE) == MAX_ENTITIES


def test_archived_and_merged_tombstones_do_not_consume_limit(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    # 对齐线上最大群：500 个实体文件 = 300 活跃 + 190 合并墓碑 + 10 手动归档。
    for index in range(300):
        relations = (
            [Relation(to="ent-0001", kind="朋友")] if index == 2 else None
        )
        _seed(store, f"ent-{index:04d}", relations=relations)
    for index in range(300, 490):
        _seed(
            store,
            f"ent-{index:04d}",
            archived=True,
            merged_into=f"ent-{index - 300:04d}",
        )
    for index in range(490, 500):
        _seed(store, f"ent-{index:04d}", archived=True)

    entities_dir = store.scope_path(SCOPE) / "entities"
    assert len(list(entities_dir.glob("*.md"))) == MAX_ENTITIES
    assert store._count_active_entities(SCOPE) == 300

    # 归档墓碑不占上限：仍可继续写新实体。
    created = _new_entity(store, name="墓碑占满文件数后仍可新建")
    assert len(list(entities_dir.glob("*.md"))) == MAX_ENTITIES + 1
    assert store._count_active_entities(SCOPE) == 301

    # 归档实体可读、墓碑链可解析、活跃列表不包含归档。
    tombstone = store.open(SCOPE, "ent-0300")
    assert tombstone is not None
    assert tombstone.archived is True
    assert tombstone.merged_into == "ent-0000"
    assert store.scope_index(SCOPE).resolve("ent-0300").id == "ent-0000"
    active_ids = {entry.id for entry in store.list_entries(SCOPE)}
    assert "ent-0300" not in active_ids
    assert created.id in active_ids
    assert len(store.list_entries(SCOPE, include_archived=True)) == 501

    # 新合并：墓碑增加、活跃数减少，引用被重指向，归档计数保持一致。
    store.merge(SCOPE, "ent-0002", "ent-0001")
    merged_source = store.open(SCOPE, "ent-0002")
    assert merged_source is not None
    assert merged_source.archived is True
    assert merged_source.merged_into == "ent-0001"
    assert store.scope_index(SCOPE).resolve("ent-0002").id == "ent-0001"
    assert store._count_active_entities(SCOPE) == 300

    rows = admin.scope_rows(store, [])
    assert rows[0]["count"] == 501
    graph = admin.graph_payload(store, SCOPE, now=BASE)
    # 图谱实体不含 merged_into 墓碑：501 - 191 个墓碑 = 310；其中手动归档 10 个。
    assert graph["scopes"][0]["stats"]["entities"] == 310
    assert graph["scopes"][0]["stats"]["archived"] == 10
