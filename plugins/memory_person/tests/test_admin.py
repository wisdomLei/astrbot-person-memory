from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from memory_test_helpers import requires_astrbot, load_plugin_main
from memory import admin
from memory.config import resolve_archive_data_dir
from memory.dedupe import dedupe_pairs, score_pair
from memory.graph import build_graph, catalog_scope
from memory.model import Entry, Relation
from memory.search import MemoryService
from memory.state import StateStore
from memory.store import MemoryStore, StoreError

UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)


def make_entry(
    entry_id: str,
    *,
    kind: str = "entity",
    type: str = "person",
    name: str = "",
    summary: str = "",
    content: str = "",
    aliases: list[str] | None = None,
    keys: list[str] | None = None,
    tags: list[str] | None = None,
    entity_ids: list[str] | None = None,
    relations: list[dict] | None = None,
    merged_into: str = "",
    review: str = "",
    review_note: str = "",
    archived: bool = False,
    day: int = 1,
) -> Entry:
    entry = Entry(
        id=entry_id,
        kind=kind,
        type=type,
        name=name,
        summary=summary,
        content=content,
        aliases=aliases or [],
        keys=keys or [],
        tags=tags or [],
        entity_ids=entity_ids or [],
        relations=[Relation.from_dict(item) for item in (relations or [])],
        merged_into=merged_into,
        review=review,
        review_note=review_note,
        archived=archived,
        created_at=BASE.replace(day=day),
        updated_at=BASE.replace(day=day),
    )
    entry.clean_relations()
    return entry


@pytest.fixture
def store(store_root: Path) -> MemoryStore:
    store = MemoryStore(store_root)
    store.import_entry(
        "umo-a",
        make_entry(
            "ent-zhangsan",
            name="张三",
            summary="喜欢香薰",
            content="张三买了个香薰。",
            aliases=["小张"],
            keys=["wxid_zhangsan"],
            tags=["群友"],
        ),
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "pt-20261201-111111111111",
            kind="point",
            type="event",
            name="香薰讨论",
            content="张三说他也买了个香薰。",
            entity_ids=["ent-zhangsan"],
            day=1,
        ),
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "pt-20261202-222222222222",
            kind="point",
            type="topic",
            content="没有归属的记忆点",
            day=2,
        ),
    )
    return store


# ---------- 存储写操作 ----------


def test_edit_records_revision_and_restore(store: MemoryStore) -> None:
    assert store.revisions("umo-a", "ent-zhangsan") == []
    store.edit_body("umo-a", "ent-zhangsan", "新的正文")
    assert store.get_entry("umo-a", "ent-zhangsan").content == "新的正文"
    revisions = store.revisions("umo-a", "ent-zhangsan")
    assert len(revisions) == 1

    store.restore_revision("umo-a", "ent-zhangsan", revisions[0])
    assert store.get_entry("umo-a", "ent-zhangsan").content == "张三买了个香薰。"
    # 回滚前又保存了一份当前版本。
    assert len(store.revisions("umo-a", "ent-zhangsan")) == 2


def test_archive_and_delete_remove_revisions(store: MemoryStore) -> None:
    store.edit_body("umo-a", "ent-zhangsan", "第二版")
    store.set_archived("umo-a", "ent-zhangsan", True)
    assert store.get_entry("umo-a", "ent-zhangsan").archived is True
    assert store.revisions("umo-a", "ent-zhangsan")

    store.delete("umo-a", "ent-zhangsan")
    assert store.get_entry("umo-a", "ent-zhangsan") is None
    assert store.revisions("umo-a", "ent-zhangsan") == []


def test_mark_review_keeps_updated_at(store: MemoryStore) -> None:
    before = store.get_entry("umo-a", "ent-zhangsan")
    entry = store.mark_review("umo-a", "ent-zhangsan", "conflict", "需要人工确认")
    assert entry.review == "conflict"
    assert entry.review_note == "需要人工确认"
    assert entry.updated_at == before.updated_at
    assert store.revisions("umo-a", "ent-zhangsan") == []

    # 冲突保留 patch；换成其他状态或清空时丢弃 patch。
    entry.review_patch = "修正稿"
    store.write_entry("umo-a", entry)
    store.mark_review("umo-a", "ent-zhangsan", "conflict", "冲突")
    assert store.get_entry("umo-a", "ent-zhangsan").review_patch == "修正稿"
    store.mark_review("umo-a", "ent-zhangsan", "unverified", "证据不足")
    assert store.get_entry("umo-a", "ent-zhangsan").review_patch == ""
    store.mark_review("umo-a", "ent-zhangsan", "", "")
    assert store.get_entry("umo-a", "ent-zhangsan").review == ""


def test_apply_review_corrected_updates_admin_detail_and_graph(store: MemoryStore) -> None:
    store.apply_review(
        "umo-a",
        "ent-zhangsan",
        "corrected",
        content_patch="张三的新正文",
        confidence=0.9,
        reason="原话",
    )
    detail = admin.entry_detail(store, "umo-a", "ent-zhangsan")
    assert detail["content"] == "张三的新正文"
    assert detail["review"] == ""
    assert detail["reviewPatch"] == ""
    assert detail["reviewNote"] == "复核自动修正：原话"
    assert detail["revisions"]

    entries = store.list_entries("umo-a", include_archived=True)
    scope = build_graph("umo-a", "群 A", entries, now=BASE)
    review_items = [item for item in scope["inbox"] if item["kind"] == "review"]
    assert not any(
        item["target"] == "e|umo-a|ent-zhangsan" for item in review_items
    )


def test_attach_entity_ids_dedupes(store: MemoryStore) -> None:
    entry = store.attach_entity_ids(
        "umo-a",
        "pt-20261202-222222222222",
        ["ent-zhangsan", "ent-zhangsan", " ", "ent-other"],
    )
    assert entry.entity_ids == ["ent-zhangsan", "ent-other"]


def test_merge_tombstone_and_repointing(store: MemoryStore) -> None:
    store.import_entry(
        "umo-a",
        make_entry("ent-target", name="张三（合并后）", keys=["wxid_zhangsan"]),
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "ent-linker",
            name="关系人",
            relations=[{"to": "ent-zhangsan", "kind": "朋友"}],
        ),
    )
    store.merge("umo-a", "ent-zhangsan", "ent-target", "重复档案")

    source = store.get_entry("umo-a", "ent-zhangsan")
    assert source.archived is True
    assert source.merged_into == "ent-target"
    assert source.review_note == "重复档案"

    linker = store.get_entry("umo-a", "ent-linker")
    assert [relation.to for relation in linker.relations] == ["ent-target"]
    point = store.get_entry("umo-a", "pt-20261201-111111111111")
    assert point.entity_ids == ["ent-target"]

    # 已经指向幸存者的源再次合并是幂等的。
    store.merge("umo-a", "ent-zhangsan", "ent-target")
    with pytest.raises(StoreError):
        store.merge("umo-a", "ent-target", "ent-zhangsan")
    with pytest.raises(StoreError):
        store.merge("umo-a", "ent-target", "ent-missing")


def test_merge_rejects_points(store: MemoryStore) -> None:
    store.import_entry("umo-a", make_entry("ent-p", name="另一个档案"))
    with pytest.raises(StoreError):
        store.merge("umo-a", "pt-20261202-222222222222", "ent-p")


# ---------- 去重评分 ----------


def test_dedupe_score_table() -> None:
    same_key = score_pair(
        make_entry("a", keys=["wxid_zhangsan"], name="张三"),
        make_entry("b", keys=["wxid_zhangsan"], name="张三"),
    )
    assert same_key[0] == pytest.approx(1.0)

    name_only = score_pair(
        make_entry("a", name="香薰"),
        make_entry("b", name="香薰"),
    )
    # 同类型 0.10 + 名称相同 0.50 + 同一天创建 0.10。
    assert name_only[0] == pytest.approx(0.7)
    assert "名称相同" in name_only[1]

    assert score_pair(
        make_entry("a", keys=["wxid_zhangsan"]),
        make_entry("b", keys=["wxid_other"]),
    ) == (0.0, [])

    assert score_pair(
        make_entry("a", type="person", name="甲"),
        make_entry("b", type="item", name="甲"),
    ) == (0.0, [])


def test_dedupe_pairs_skip_tombstones_and_archived(store: MemoryStore) -> None:
    store.import_entry("umo-a", make_entry("ent-dup", name="张三"))
    pairs = dedupe_pairs(store.list_entries("umo-a", include_archived=True))
    assert any({pair.a, pair.b} == {"ent-zhangsan", "ent-dup"} for pair in pairs)


# ---------- 图谱 ----------


def test_graph_structure(store: MemoryStore) -> None:
    store.import_entry("umo-a", make_entry("ent-archived", name="旧档案", archived=True))
    store.import_entry(
        "umo-a", make_entry("ent-tomb", name="墓碑", merged_into="ent-zhangsan")
    )
    entries = store.list_entries("umo-a", include_archived=True)
    scope = build_graph("umo-a", "群 A", entries, now=BASE)

    assert scope["id"] == "umo-a"
    assert scope["kind"] == "direct"
    assert scope["stats"]["entities"] == 2  # 张三 + 旧档案（墓碑不算）
    assert scope["stats"]["points"] == 2
    assert scope["stats"]["linked"] == 1
    assert scope["stats"]["loose"] == 1
    assert scope["stats"]["archived"] == 1
    assert scope["stats"]["days"] == ["2026-12-01", "2026-12-02"]

    node_ids = {node["id"] for node in scope["nodes"]}
    assert "r|umo-a" in node_ids
    assert "t|umo-a|person" in node_ids
    assert "t|umo-a|topic" in node_ids
    # 已挂靠的 event 记忆点归属到 person 类型，不再单独建 event 类型节点。
    assert "t|umo-a|event" not in node_ids
    assert "e|umo-a|ent-zhangsan" in node_ids
    assert "e|umo-a|ent-tomb" not in node_ids
    assert "p|umo-a|pt-20261201-111111111111" in node_ids
    assert "p|umo-a|pt-20261202-222222222222" in node_ids

    edge_kinds = {edge["kind"] for edge in scope["edges"]}
    assert {"layer", "mention", "loose"} <= edge_kinds
    mention = next(edge for edge in scope["edges"] if edge["kind"] == "mention")
    assert mention["source"] == "e|umo-a|ent-zhangsan"
    loose = next(edge for edge in scope["edges"] if edge["kind"] == "loose")
    assert loose["source"] == "t|umo-a|topic"

    root = next(node for node in scope["nodes"] if node["layer"] == 0)
    assert root["archived"] is False
    assert root["counts"] == {"l2": 2, "l3": 2, "loose": 1}

    loose_item = scope["inbox"][0]
    assert loose_item["kind"] == "unlinked"
    assert loose_item["type"] == "topic"
    assert loose_item["count"] == 1.0


def test_graph_relation_edge_follows_tombstone(store: MemoryStore) -> None:
    store.import_entry("umo-a", make_entry("ent-survivor", name="幸存者"))
    store.import_entry(
        "umo-a", make_entry("ent-gone", name="被合并", merged_into="ent-survivor")
    )
    store.import_entry(
        "umo-a",
        make_entry(
            "ent-src",
            name="源档案",
            relations=[{"to": "ent-gone", "kind": "同事", "note": "同一部门"}],
        ),
    )
    entries = store.list_entries("umo-a", include_archived=True)
    scope = build_graph("umo-a", "群 A", entries, now=BASE)
    relation = next(edge for edge in scope["edges"] if edge["kind"] == "relation")
    assert relation["target"] == "e|umo-a|ent-survivor"
    assert relation["label"] == "同事"


def test_graph_catalog_zero_values() -> None:
    scope = catalog_scope("umo-a", "群 A")
    assert scope["id"] == "umo-a"
    assert scope["stats"]["days"] is None
    assert scope["nodes"] is None


# ---------- 管理服务 ----------


def test_scope_rows_union(store: MemoryStore) -> None:
    rows = admin.scope_rows(store, ["umo-a", "umo-empty"])
    by_id = {row["id"]: row for row in rows}
    assert by_id["umo-a"]["enabled"] is True
    assert by_id["umo-a"]["count"] == 3
    assert by_id["umo-empty"]["enabled"] is True
    assert by_id["umo-empty"]["count"] == 0


def test_list_entries_search_and_paging(store: MemoryStore) -> None:
    result = admin.list_entries(store, "umo-a", query="香薰", limit=10, offset=0)
    assert result["total"] == 2
    assert {row["id"] for row in result["entries"]} == {
        "ent-zhangsan",
        "pt-20261201-111111111111",
    }
    page = admin.list_entries(store, "umo-a", limit=1, offset=1)
    assert page["total"] == 3
    assert len(page["entries"]) == 1
    assert "content" not in page["entries"][0]


def test_entry_detail_has_revisions(store: MemoryStore) -> None:
    store.edit_body("umo-a", "ent-zhangsan", "第二版")
    detail = admin.entry_detail(store, "umo-a", "ent-zhangsan")
    assert detail["content"] == "第二版"
    assert len(detail["revisions"]) == 1
    assert detail["revisionTotal"] == 1


def test_admin_validation() -> None:
    with pytest.raises(admin.AdminError):
        admin.validate_scope("")
    with pytest.raises(admin.AdminError):
        admin.validate_id("///")
    with pytest.raises(admin.AdminError):
        admin.validate_query("长" * 1025)
    assert admin.page_args("abc", "-1", 50) == (50, 0)
    assert admin.page_args(9999, "3", 50, ) == (200, 3)


def test_is_admin() -> None:
    assert admin.is_admin("alei", "alei") is True
    assert admin.is_admin("alei", "other") is False
    assert admin.is_admin(None, "alei") is False
    assert admin.is_admin("alei", "") is False


# ---------- Web API handler（需要 AstrBot） ----------


class FakeQuery:
    def __init__(self, values: dict[str, str]) -> None:
        self._values = values

    def get(self, key: str, default=None, type=None):  # noqa: A002
        value = self._values.get(key, default)
        if type is not None and value not in (None, ""):
            return type(value)
        return value


class FakeRequest:
    def __init__(
        self,
        *,
        username: str | None = "admin",
        query: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> None:
        self.username = username
        self.query = FakeQuery(query or {})
        self._body = body or {}

    async def json(self, default=None):
        return self._body

    async def form(self):
        return self._body


def _make_plugin(tmp_path: Path, store: MemoryStore, *, username: str = "admin"):
    main = load_plugin_main()

    plugin = object.__new__(main.MemoryPersonPlugin)
    plugin.settings = main.Settings(enabled=True, data_dir=tmp_path)
    plugin.service = MemoryService(store)
    plugin.state = StateStore(tmp_path / "state.json")
    plugin.setup_error = ""
    plugin.context = SimpleNamespace(
        get_config=lambda: {"dashboard": {"username": "admin"}}
    )
    plugin._kv = ["umo-a"]

    async def get_kv_data(key, default):
        return list(plugin._kv)

    async def put_kv_data(key, value):
        plugin._kv = list(value)

    plugin.get_kv_data = get_kv_data
    plugin.put_kv_data = put_kv_data
    return plugin


def _body(response) -> dict:
    return json.loads(bytes(response.body).decode("utf-8"))


@requires_astrbot
def test_api_requires_login(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    monkeypatch.setattr(main, "request", FakeRequest(username=None))
    response = asyncio.run(plugin.api_entries())
    assert response.status_code == 401


@requires_astrbot
def test_api_write_requires_admin(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    monkeypatch.setattr(
        main,
        "request",
        FakeRequest(username="guest", body={"scope": "umo-a", "id": "ent-zhangsan", "content": "x"}),
    )
    response = asyncio.run(plugin.api_edit())
    assert response.status_code == 403
    assert store.get_entry("umo-a", "ent-zhangsan").content == "张三买了个香薰。"


@requires_astrbot
def test_api_entries_and_graph(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    monkeypatch.setattr(
        main,
        "request",
        FakeRequest(query={"scope": "umo-a", "q": "香薰", "limit": "5"}),
    )
    payload = _body(asyncio.run(plugin.api_entries()))
    assert payload["total"] == 2

    monkeypatch.setattr(main, "request", FakeRequest(query={"scope": "umo-a"}))
    graph = _body(asyncio.run(plugin.api_graph()))
    assert graph["scopes"][0]["id"] == "umo-a"
    assert graph["scopes"][0]["nodes"]

    monkeypatch.setattr(main, "request", FakeRequest(query={"catalog": "1"}))
    catalog = _body(asyncio.run(plugin.api_graph()))
    assert [scope["id"] for scope in catalog["scopes"]] == ["umo-a"]


@requires_astrbot
def test_api_scope_toggle(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    plugin._kv = ["umo-a"]
    monkeypatch.setattr(
        main, "request", FakeRequest(body={"scope": "umo-a", "enabled": False})
    )
    payload = _body(asyncio.run(plugin.api_scope()))
    assert payload["ok"] is True
    # StateStore 是事实源：关掉后 is_enabled 为 False，KV 仅保留兼容镜像。
    assert plugin.state.is_enabled("umo-a") is False
    assert plugin.state.legacy_kv_migrated is True
    assert plugin._kv == []

    monkeypatch.setattr(
        main, "request", FakeRequest(body={"scope": "umo-new", "enabled": True})
    )
    asyncio.run(plugin.api_scope())
    assert plugin.state.is_enabled("umo-new") is True
    assert plugin._kv == ["umo-new"]

    # 重新加载状态文件后仍然保持管理页的开关（不会被旧 KV 或配置覆盖）。
    reloaded = StateStore(tmp_path / "state.json")
    assert reloaded.is_enabled("umo-a") is False
    assert reloaded.is_enabled("umo-new") is True
    assert reloaded.legacy_kv_migrated is True


@requires_astrbot
def test_api_scope_toggle_disables_tools_and_guidance(
    tmp_path: Path, store: MemoryStore, monkeypatch
) -> None:
    """管理页关掉 scope 后：工具、每轮注入/引导都停止生效。"""
    main = load_plugin_main()
    from astrbot.api.provider import ProviderRequest

    plugin = _make_plugin(tmp_path, store)
    plugin.settings = main.Settings(
        enabled=True, data_dir=tmp_path, inject_count=1, inject_budget_chars=800
    )
    plugin.state.bootstrap(["umo-a"])
    event = SimpleNamespace(unified_msg_origin="umo-a", message_str="香薰")

    monkeypatch.setattr(
        main, "request", FakeRequest(body={"scope": "umo-a", "enabled": False})
    )
    asyncio.run(plugin.api_scope())
    assert plugin.state.is_enabled("umo-a") is False

    assert "error" in json.loads(asyncio.run(plugin.memory_search(event, "香薰")))
    assert "error" in json.loads(asyncio.run(plugin.memory_open(event, "ent-zhangsan")))
    req = ProviderRequest()
    asyncio.run(plugin.inject_memory(event, req))
    assert req.extra_user_content_parts == []
    assert "当前会话启用了长期记忆" not in req.system_prompt


@requires_astrbot
def test_api_edit_and_restore(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    monkeypatch.setattr(
        main,
        "request",
        FakeRequest(body={"scope": "umo-a", "id": "ent-zhangsan", "content": "改过的正文"}),
    )
    assert _body(asyncio.run(plugin.api_edit()))["ok"] is True
    assert store.get_entry("umo-a", "ent-zhangsan").content == "改过的正文"

    monkeypatch.setattr(
        main, "request", FakeRequest(query={"scope": "umo-a", "id": "ent-zhangsan"})
    )
    detail = _body(asyncio.run(plugin.api_entry()))
    revision = detail["revisions"][0]

    monkeypatch.setattr(
        main,
        "request",
        FakeRequest(
            body={"scope": "umo-a", "id": "ent-zhangsan", "revision": revision}
        ),
    )
    assert _body(asyncio.run(plugin.api_restore()))["ok"] is True
    assert store.get_entry("umo-a", "ent-zhangsan").content == "张三买了个香薰。"


@requires_astrbot
def test_api_bad_params_return_400(tmp_path: Path, store: MemoryStore, monkeypatch) -> None:
    main = load_plugin_main()

    plugin = _make_plugin(tmp_path, store)
    monkeypatch.setattr(main, "request", FakeRequest(query={"scope": "", "id": "x"}))
    assert asyncio.run(plugin.api_entry()).status_code == 400

    monkeypatch.setattr(
        main, "request", FakeRequest(body={"scope": "umo-a", "id": "", "content": "x"})
    )
    assert asyncio.run(plugin.api_edit()).status_code == 400


def test_graph_merge_inbox_uses_dedupe_pair_attributes(store: MemoryStore) -> None:
    """有疑重复对时 build_graph/_graph_inbox 与 graph_payload 不能抛 TypeError。"""
    store.import_entry("umo-a", make_entry("ent-dup", name="张三", summary="重复档案"))
    entries = store.list_entries("umo-a", include_archived=True)
    pairs = dedupe_pairs(entries)
    assert any({pair.a, pair.b} == {"ent-zhangsan", "ent-dup"} for pair in pairs)

    scope = build_graph("umo-a", "群 A", entries, now=BASE)
    assert scope["stats"]["dupPairs"] >= 1
    merge_items = [item for item in scope["inbox"] if item["kind"] == "merge"]
    assert merge_items
    item = merge_items[0]
    assert {item["target"], item["target2"]} == {
        "e|umo-a|ent-zhangsan",
        "e|umo-a|ent-dup",
    }
    assert item["score"] >= 0.6
    assert item["count"] == item["score"]
    assert "评分" in item["note"]
    assert "名称相同" in item["note"]
    assert item["id"].startswith("inbox-merge|umo-a|")

    payload = admin.graph_payload(store, "umo-a", now=BASE)
    assert len(payload["scopes"]) == 1
    payload_merge = [
        entry for entry in payload["scopes"][0]["inbox"] if entry["kind"] == "merge"
    ]
    assert payload_merge and payload_merge[0]["target"] in {
        "e|umo-a|ent-zhangsan",
        "e|umo-a|ent-dup",
    }


# ---------- scope 标签：message_archive 群名索引 ----------


def _write_scope_names(store: MemoryStore, mapping: dict) -> None:
    archive_root = resolve_archive_data_dir(store.root.parent)
    archive_root.mkdir(parents=True, exist_ok=True)
    (archive_root / "scope_names.json").write_text(
        json.dumps(mapping, ensure_ascii=False), encoding="utf-8"
    )


def test_scope_labels_use_archive_scope_names_index(store: MemoryStore) -> None:
    canonical = "wechat_golem_default:GroupMessage:123@chatroom"
    store.import_entry(
        canonical, make_entry("ent-canon", name="群友", summary="在测试群里")
    )
    _write_scope_names(
        store,
        {
            "umo-a": {"name": "测试群", "updated_at": "2026-12-01T00:00:00+00:00"},
            canonical: {"name": "测试群B", "updated_at": "2026-12-01T00:00:00+00:00"},
        },
    )

    rows = {row["id"]: row for row in admin.scope_rows(store, ["umo-a"])}
    assert rows["umo-a"]["label"] == "测试群"
    assert rows[canonical]["label"] == "测试群B"

    catalog = {
        row["id"]: row for row in admin.graph_catalog(store, now=BASE)["scopes"]
    }
    assert catalog["umo-a"]["label"] == "测试群"
    assert catalog[canonical]["label"] == "测试群B"

    payload = admin.graph_payload(store, "umo-a", now=BASE)
    assert payload["scopes"][0]["label"] == "测试群"
    payload_c = admin.graph_payload(store, canonical, now=BASE)
    assert payload_c["scopes"][0]["label"] == "测试群B"


def test_scope_label_fallback_missing_or_bad_index(store: MemoryStore) -> None:
    canonical = "wechat_golem_default:GroupMessage:demo-group"
    assert admin.scope_label(canonical) == "群 demo-group"
    rows = {row["id"]: row for row in admin.scope_rows(store, [canonical])}
    assert rows[canonical]["label"] == "群 demo-group"

    archive_root = resolve_archive_data_dir(store.root.parent)
    archive_root.mkdir(parents=True, exist_ok=True)
    (archive_root / "scope_names.json").write_text("{broken", encoding="utf-8")
    rows = {row["id"]: row for row in admin.scope_rows(store, [canonical])}
    assert rows[canonical]["label"] == "群 demo-group"
    catalog = admin.graph_catalog(store, now=BASE)
    assert catalog["scopes"][0]["label"] != ""
    # 旧/无索引时保持既有短 id 回退，不抛异常。
    assert admin.scope_label("wechat_golem_default:FriendMessage:peer-one") == "私聊 peer-one"


def test_scope_label_normalizes_old_and_canonical_without_cross_group_mismatch(
    store: MemoryStore,
) -> None:
    canonical = "wechat_golem_default:GroupMessage:123@chatroom"
    other = "wechat_golem_default:GroupMessage:456@chatroom"
    _write_scope_names(
        store,
        {
            canonical: {"name": "测试群", "updated_at": "2026-12-01T00:00:00+00:00"},
            other: {"name": "别的群", "updated_at": "2026-12-01T00:00:00+00:00"},
        },
    )
    # 旧格式群 id 能匹配唯一 canonical 群名。
    assert admin.scope_label("123@chatroom", names=admin.read_archive_scope_names(store)) == "测试群"
    # 不同群不能错配。
    assert (
        admin.scope_label("789@chatroom", names=admin.read_archive_scope_names(store))
        == "789@chatroom"
    )
    assert (
        admin.scope_label(
            "wechat_golem_default:GroupMessage:789@chatroom",
            names=admin.read_archive_scope_names(store),
        )
        == "群 789@chatroom"
    )
    # scope_map 映射优先。
    mapped = admin.scope_label(
        "123@chatroom",
        names={canonical: "测试群"},
        scope_map={"123@chatroom": canonical},
    )
    assert mapped == "测试群"
    # 多平台同会话名歧义时不猜，回退短 id。
    ambiguous = admin.scope_label(
        "123@chatroom",
        names={
            "platform_a:GroupMessage:123@chatroom": "甲群",
            "platform_b:GroupMessage:123@chatroom": "乙群",
        },
    )
    assert ambiguous == "123@chatroom"
