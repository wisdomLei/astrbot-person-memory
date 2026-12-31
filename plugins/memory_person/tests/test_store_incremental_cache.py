"""写后增量缓存 + 旧 scope 目录跳过重复读取的回归测试。

每个场景都同时用「增量缓存」的 store 与「全新实例整读磁盘」的 store 对照，
确保增量更新后的 list_entries / get_entry / lookup_* / ScopeIndex 与整清重读
逐字段一致。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from memory.frontmatter import encode_entry
from memory.model import (
    KIND_ENTITY,
    KIND_POINT,
    Entry,
    Relation,
    WriteInput,
    format_time,
)
from memory.store import (
    LEGACY_MARKER_FILENAME,
    MemoryStore,
)

UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)

GROUP = "123@chatroom"
PLATFORM = "wechat_golem_default"
OLD_UMO = f"{PLATFORM}:GroupMessage:{GROUP}"
CANONICAL = f"{PLATFORM}:group:{GROUP}"
SCOPE = CANONICAL


def _entity(
    store: MemoryStore,
    entry_id: str,
    *,
    scope: str = SCOPE,
    name: str = "",
    content: str = "",
    summary: str = "",
    keys: list[str] | None = None,
    aliases: list[str] | None = None,
    relations: list[Relation] | None = None,
) -> Entry:
    return store.write_memory(
        scope,
        WriteInput(
            id=entry_id,
            kind=KIND_ENTITY,
            type="topic",
            name=name or entry_id,
            summary=summary,
            content=content or f"{entry_id} 正文",
            keys=list(keys or []),
            aliases=list(aliases or []),
            relations=list(relations or []),
        ),
    )


def _point(
    store: MemoryStore,
    entry_id: str,
    *,
    scope: str = SCOPE,
    name: str = "",
    content: str = "",
    entity_ids: list[str] | None = None,
) -> Entry:
    return store.write_memory(
        scope,
        WriteInput(
            id=entry_id,
            kind=KIND_POINT,
            type="event",
            name=name or entry_id,
            content=content or f"{entry_id} 内容",
            entity_ids=list(entity_ids or []),
        ),
    )


def _import(store: MemoryStore, scope: str, entry_id: str, kind: str = KIND_ENTITY, **kwargs) -> Entry:
    return store.import_entry(
        scope,
        Entry(
            id=entry_id,
            kind=kind,
            type="event" if kind == KIND_POINT else "topic",
            name=kwargs.get("name", entry_id),
            summary=kwargs.get("name", entry_id),
            content=kwargs.get("content", f"{entry_id} 正文"),
            keys=list(kwargs.get("keys", [])),
            merged_into=kwargs.get("merged_into", ""),
            archived=bool(kwargs.get("archived", False)),
            created_at=BASE,
            updated_at=BASE,
            scope=scope,
        ),
    )


def _entry_view(entry: Entry) -> tuple:
    return (
        entry.id,
        entry.kind,
        entry.type,
        entry.name,
        entry.summary,
        entry.content,
        tuple(entry.aliases),
        tuple(entry.keys),
        tuple(entry.tags),
        tuple(entry.entity_ids),
        tuple((item.to, item.kind, item.note) for item in entry.relations),
        entry.merged_into,
        entry.review,
        entry.archived,
        entry.scope,
        format_time(entry.created_at),
        format_time(entry.effective_updated_at()),
    )


def _entries_view(store: MemoryStore, scope: str, include_archived: bool = True) -> list[tuple]:
    return [_entry_view(entry) for entry in store.list_entries(scope, include_archived=include_archived)]


def _index_view(store: MemoryStore, scope: str) -> dict:
    index = store.scope_index(scope)
    return {
        "ids": sorted(index.by_id),
        "by_key": dict(sorted(index.by_key.items())),
        "by_name": {key: list(value) for key, value in sorted(index.by_name.items())},
        "resolve": {
            entry_id: (index.resolve(entry_id).id if index.resolve(entry_id) else None)
            for entry_id in sorted(index.by_id)
        },
    }


def assert_matches_full_read(store: MemoryStore, *scopes: str) -> None:
    """增量缓存视图必须与全新实例整读磁盘完全一致。"""
    fresh = MemoryStore(store.root)
    for scope in scopes or (SCOPE,):
        assert _entries_view(store, scope) == _entries_view(fresh, scope)
        assert _entries_view(store, scope, include_archived=False) == _entries_view(
            fresh, scope, include_archived=False
        )
        assert _index_view(store, scope) == _index_view(fresh, scope)
        for entry in fresh.list_entries(scope, include_archived=True):
            cached = store.get_entry(scope, entry.id)
            assert cached is not None
            assert _entry_view(cached) == _entry_view(entry)


def assert_matches_read_without_skip(store: MemoryStore, *scopes: str) -> None:
    """跳过旧目录后的结果必须与「不跳过、完整合并读取」逐字段一致。"""
    fresh = MemoryStore(store.root)
    fresh._skipped_alias_scopes = lambda scope, actual_scopes: set()  # type: ignore[method-assign]
    for scope in scopes or (SCOPE,):
        assert _entries_view(store, scope) == _entries_view(fresh, scope)
        assert _index_view(store, scope) == _index_view(fresh, scope)


class _LoadSpy:
    """记录整 scope 重读（_load_entries）次数。"""

    def __init__(self, store: MemoryStore) -> None:
        self.calls: list[str] = []
        self._original = store._load_entries

        def counting(scope: str):
            self.calls.append(scope)
            return self._original(scope)

        store._load_entries = counting  # type: ignore[method-assign]

    def reset(self) -> None:
        self.calls.clear()


class _ReadSpy:
    """记录从磁盘读取的条目文件路径。"""

    def __init__(self, store: MemoryStore) -> None:
        self.paths: list[Path] = []
        self._original = store._read_file

        def spy(path: Path, scope: str):
            self.paths.append(Path(path))
            return self._original(path, scope)

        store._read_file = spy  # type: ignore[method-assign]

    def reset(self) -> None:
        self.paths.clear()


# ---------- 增量缓存 vs 整清重读 ----------


def test_incremental_cache_matches_full_read_for_write_and_overwrite(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    spy = _LoadSpy(store)
    assert store.list_entries(SCOPE) == []  # 预热空缓存
    spy.reset()

    _entity(store, "ent-a", name="张三", content="第一版", keys=["wxid_a"], aliases=["小张"])
    _entity(store, "ent-b", name="李四")
    _point(store, "pt-20261201-0001", name="事件一", entity_ids=["ent-a"])
    # 覆盖写实体与记忆点（含合并集字段）。
    _entity(store, "ent-a", name="张三", content="第二版", keys=["wxid_a"], aliases=["小张"])
    _point(
        store,
        "pt-20261201-0001",
        name="事件一",
        content="事件一补充",
        entity_ids=["ent-a", "ent-b"],
    )
    _entity(store, "ent-c", name="王五", keys=["wxid_c"])

    assert store.get_entry(SCOPE, "ent-a").content == "第二版"
    assert store.open(SCOPE, "pt-20261201-0001").entity_ids == ["ent-a", "ent-b"]
    assert store.lookup_entity(SCOPE, ["wxid_a"]) == "ent-a"
    assert store.lookup_entity(SCOPE, ["wxid_c"]) == "ent-c"
    assert store.lookup_name(SCOPE, "topic", "张三") == "ent-a"
    assert store.lookup_name(SCOPE, "topic", "李四") == "ent-b"
    candidates = store.candidates(SCOPE, "topic", "王五", [], [])
    assert [item["id"] for item in candidates] == ["ent-c"]
    # 全程没有整 scope 重读。
    assert spy.calls == []
    assert_matches_full_read(store, SCOPE)


def test_incremental_cache_matches_full_read_after_delete(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _entity(store, "ent-a", name="甲", keys=["wxid_a"])
    _entity(store, "ent-b", name="乙", keys=["wxid_b"])
    _point(store, "pt-20261201-0001", name="事件", entity_ids=["ent-a"])
    assert len(store.list_entries(SCOPE, include_archived=True)) == 3  # 预热
    spy = _LoadSpy(store)

    store.delete(SCOPE, "ent-a")
    assert store.get_entry(SCOPE, "ent-a") is None
    assert store.lookup_entity(SCOPE, ["wxid_a"]) is None
    assert store.lookup_entity(SCOPE, ["wxid_b"]) == "ent-b"
    assert [entry.id for entry in store.list_entries(SCOPE, include_archived=True)] == [
        "ent-b",
        "pt-20261201-0001",
    ]
    store.delete(SCOPE, "pt-20261201-0001")
    assert [entry.id for entry in store.list_entries(SCOPE, include_archived=True)] == ["ent-b"]
    assert spy.calls == []
    assert_matches_full_read(store, SCOPE)


def test_incremental_cache_matches_full_read_after_merge(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _entity(store, "ent-a", name="甲", keys=["wxid_a"])
    _entity(
        store,
        "ent-b",
        name="乙",
        keys=["wxid_b"],
        relations=[Relation(to="ent-c", kind="朋友")],
    )
    _entity(store, "ent-c", name="丙")
    _entity(store, "ent-d", name="丁", relations=[Relation(to="ent-b", kind="同事")])
    _point(store, "pt-20261201-0001", name="事件", entity_ids=["ent-b"])
    assert len(store.list_entries(SCOPE, include_archived=True)) == 5  # 预热
    spy = _LoadSpy(store)

    store.merge(SCOPE, "ent-b", "ent-a")

    source = store.open(SCOPE, "ent-b")
    assert source is not None and source.archived and source.merged_into == "ent-a"
    target = store.get_entry(SCOPE, "ent-a")
    assert target is not None
    assert "wxid_b" in target.keys
    assert any(item.to == "ent-c" for item in target.relations)
    other = store.get_entry(SCOPE, "ent-d")
    assert other is not None
    assert [(item.to, item.kind) for item in other.relations] == [("ent-a", "同事")]
    point = store.get_entry(SCOPE, "pt-20261201-0001")
    assert point is not None and point.entity_ids == ["ent-a"]
    assert store.scope_index(SCOPE).resolve("ent-b").id == "ent-a"
    assert store.lookup_entity(SCOPE, ["wxid_b"]) == "ent-a"
    assert spy.calls == []
    assert_matches_full_read(store, SCOPE)


def test_incremental_cache_matches_full_read_with_equivalent_scopes(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _import(store, OLD_UMO, "ent-shared", name="旧版本")
    _import(store, OLD_UMO, "ent-old", name="旧目录独有")
    _import(store, CANONICAL, "ent-shared", name="新版本")
    assert {entry.id: entry.name for entry in store.list_entries(CANONICAL, include_archived=True)} == {
        "ent-shared": "新版本",
        "ent-old": "旧目录独有",
    }
    assert {entry.id: entry.name for entry in store.list_entries(OLD_UMO, include_archived=True)} == {
        "ent-shared": "旧版本",
        "ent-old": "旧目录独有",
    }
    spy = _LoadSpy(store)

    # 通过稳定键覆盖写：稳定键缓存桶增量更新，等价旧键缓存桶被丢弃。
    _entity(store, "ent-shared", name="最新版本", content="最新正文")
    assert spy.calls == []
    assert store.get_entry(CANONICAL, "ent-shared").name == "最新版本"
    # 旧键按自己的优先级整读一次（旧目录同 id 仍优先），与全新实例一致。
    assert store.get_entry(OLD_UMO, "ent-shared").name == "旧版本"
    assert spy.calls == [OLD_UMO]
    assert_matches_full_read(store, CANONICAL, OLD_UMO)

    # 通过等价旧键写入新条目：等价稳定键缓存被丢弃，后续读取与全新实例一致。
    spy.reset()
    _entity(store, "ent-old-only", scope=OLD_UMO, name="旧键新增")
    assert [entry.id for entry in store.list_entries(OLD_UMO, include_archived=True)] == [
        entry.id for entry in MemoryStore(store.root).list_entries(OLD_UMO, include_archived=True)
    ]
    assert_matches_full_read(store, CANONICAL, OLD_UMO)


def test_external_file_change_reloads_after_invalidate(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _entity(store, "ent-a", name="原版", content="原正文")
    assert store.get_entry(SCOPE, "ent-a").content == "原正文"  # 预热缓存

    path = store.scope_path(SCOPE) / "entities" / "ent-a.md"
    path.write_text(
        path.read_text(encoding="utf-8").replace("原正文", "外部改的正文"),
        encoding="utf-8",
    )
    # 外部改动未失效前仍命中缓存（缓存契约）。
    assert store.get_entry(SCOPE, "ent-a").content == "原正文"
    store.invalidate(SCOPE)
    assert store.get_entry(SCOPE, "ent-a").content == "外部改的正文"
    assert_matches_full_read(store, SCOPE)

    # 外部新增文件 + 失效后可见。
    external = Entry(
        id="ent-ext",
        kind=KIND_ENTITY,
        type="topic",
        name="外部新增",
        content="外部新增正文",
        created_at=BASE,
        updated_at=BASE,
        scope=SCOPE,
    )
    (store.scope_path(SCOPE) / "entities" / "ent-ext.md").write_bytes(encode_entry(external))
    store.invalidate(SCOPE)
    assert store.get_entry(SCOPE, "ent-ext").name == "外部新增"
    assert_matches_full_read(store, SCOPE)


# ---------- 旧 GroupMessage: 目录跳过重复读取 ----------


def test_legacy_alias_entries_readable_without_marker(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _import(store, OLD_UMO, "ent-legacy-only", name="旧目录独有")
    _import(store, CANONICAL, "ent-new", name="稳定键新数据")
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert {entry.id for entry in entries} == {"ent-legacy-only", "ent-new"}
    assert not (store.scope_path(CANONICAL) / LEGACY_MARKER_FILENAME).exists()


def test_migrated_scope_skips_reading_legacy_directory(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    for index in range(3):
        _import(store, OLD_UMO, f"ent-old-{index}", name=f"旧实体{index}")
    for index in range(2):
        _import(store, OLD_UMO, f"pt-20261201-00{index}", kind=KIND_POINT, name=f"旧记忆点{index}")
    _import(store, OLD_UMO, "ent-shared", name="旧版本")
    _import(store, CANONICAL, "ent-shared", name="新版本")

    report = store.migrate_scope(CANONICAL)
    assert report["copied"] == 5
    assert report["skipped"] == 1
    marker = store.scope_path(CANONICAL) / LEGACY_MARKER_FILENAME
    assert marker.is_file()

    # 再次迁移：只校验指纹（不读旧目录文件），直接跳过。
    reads = _ReadSpy(store)
    again = store.migrate_scope(CANONICAL)
    assert again["copied"] == 0
    assert again["revisions"] == 0
    assert again["extract"] == 0
    assert again["skipped"] == 6
    assert reads.paths == []

    legacy_dir = str(store.scope_path(OLD_UMO))
    canonical_dir = store.scope_path(CANONICAL)
    canonical_files = [
        path
        for sub in ("entities", "points")
        for path in (canonical_dir / sub).rglob("*.md")
    ]
    expected_ids = {"ent-old-0", "ent-old-1", "ent-old-2", "pt-20261201-000", "pt-20261201-001", "ent-shared"}

    # 用稳定键读：跳过旧目录，只读稳定键目录；同 id 保留稳定键新版本。
    store.invalidate()
    reads.reset()
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert {entry.id for entry in entries} == expected_ids
    assert {entry.id: entry.name for entry in entries}["ent-shared"] == "新版本"
    assert not [path for path in reads.paths if str(path).startswith(legacy_dir)]
    assert len(reads.paths) == len(canonical_files)
    assert_matches_full_read(store, CANONICAL)
    assert_matches_read_without_skip(store, CANONICAL)

    # 用旧键读：保持原有合并读取与优先级语义（同 id 旧目录优先），结果与不跳过一致。
    store.invalidate()
    old_entries = store.list_entries(OLD_UMO, include_archived=True)
    assert {entry.id for entry in old_entries} == expected_ids
    assert {entry.id: entry.name for entry in old_entries}["ent-shared"] == "旧版本"
    assert all(entry.scope == OLD_UMO for entry in old_entries)
    assert_matches_read_without_skip(store, OLD_UMO)


def test_manual_canonical_deletion_falls_back_to_legacy(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _import(store, OLD_UMO, "ent-a", name="甲")
    _import(store, OLD_UMO, "ent-b", name="乙")
    store.migrate_scope(CANONICAL)
    assert {entry.id for entry in store.list_entries(CANONICAL, include_archived=True)} == {
        "ent-a",
        "ent-b",
    }

    # 外部单独删掉稳定键目录里的文件（旧目录副本仍在）：目标条目数少于迁移标记记录，
    # 不再跳过旧目录，真实存在的记忆仍能读到。
    (store.scope_path(CANONICAL) / "entities" / "ent-b.md").unlink()
    store.invalidate()
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert {entry.id for entry in entries} == {"ent-a", "ent-b"}
    assert store.get_entry(CANONICAL, "ent-b").name == "乙"


def test_migrate_all_aliases_writes_marker_for_skip(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _import(store, OLD_UMO, "ent-a", name="甲")
    report = store.migrate_all_aliases()
    assert report["copied"] == 1
    assert (store.scope_path(CANONICAL) / LEGACY_MARKER_FILENAME).is_file()
    store.invalidate()
    assert [entry.id for entry in store.list_entries(CANONICAL, include_archived=True)] == ["ent-a"]
    assert_matches_read_without_skip(store, CANONICAL)


def test_legacy_changes_after_migration_are_not_missed(tmp_path: Path) -> None:
    store = MemoryStore(tmp_path / "memory")
    _import(store, OLD_UMO, "ent-a", name="旧版甲")
    report = store.migrate_scope(CANONICAL)
    assert report["copied"] == 1
    assert [entry.id for entry in store.list_entries(CANONICAL, include_archived=True)] == ["ent-a"]

    # 迁移后旧目录新增独有条目（例如旧版本/手工写入）：指纹失配 → 回退合并读，不能漏。
    _import(store, OLD_UMO, "ent-late", name="旧目录后补")
    # 通过旧键写入会推进等价 scope 版本并使稳定键缓存失效。
    assert {entry.id for entry in store.list_entries(CANONICAL, include_archived=True)} == {
        "ent-a",
        "ent-late",
    }

    # 直接改旧目录里的条目文件（大小变化使指纹失配），重新整读也不漏。
    legacy_file = store.scope_path(OLD_UMO) / "entities" / "ent-late.md"
    modified = Entry(
        id="ent-late",
        kind=KIND_ENTITY,
        type="topic",
        name="改过的旧条目",
        summary="改过的旧条目",
        content="新的旧正文（比之前更长一些）",
        created_at=BASE,
        updated_at=BASE,
        scope=OLD_UMO,
    )
    legacy_file.write_bytes(encode_entry(modified))
    store.invalidate()
    reads = _ReadSpy(store)
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert {entry.id for entry in entries} == {"ent-a", "ent-late"}
    # 指纹失配后确实回退读了旧目录。
    assert legacy_file in reads.paths
    assert_matches_full_read(store, CANONICAL)

    # 再迁移一次：补迁旧目录新增条目并重写指纹，之后又能跳过旧目录。
    report = store.migrate_scope(CANONICAL)
    assert report["copied"] == 1
    store.invalidate(CANONICAL)
    reads.reset()
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert {entry.id: entry.name for entry in entries}["ent-late"] == "改过的旧条目"
    assert not [path for path in reads.paths if str(path).startswith(str(store.scope_path(OLD_UMO)))]
    assert_matches_read_without_skip(store, CANONICAL)
