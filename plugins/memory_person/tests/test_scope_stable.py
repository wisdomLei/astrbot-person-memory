"""稳定逻辑 scope：unique_session 切换、旧数据兼容、幂等迁移、管理页归并。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from memory import admin
from memory.config import SettingsError, load_settings
from memory.messages import MessageStore
from memory.model import Entry
from memory.scope import (
    canonical_scope_key,
    is_scope_allowed,
    resolve_event_scope,
    scope_equivalent,
    scope_from_event,
)
from memory.search import MemoryService
from memory.state import StateStore
from memory.store import MemoryStore

UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)

# 同一个微信群（群号 123@chatroom）在不同会话标识下的写法。
GROUP = "123@chatroom"
PLATFORM = "wechat_golem_default"
OLD_UMO = f"{PLATFORM}:GroupMessage:{GROUP}"
UNIQUE_A = f"{PLATFORM}:GroupMessage:alice_{GROUP}"
UNIQUE_B = f"{PLATFORM}:GroupMessage:bob_{GROUP}"
CANONICAL = f"{PLATFORM}:group:{GROUP}"


class FakeEvent:
    """模拟 AstrMessageEvent 的取 scope 方法（含 unique_session 场景）。"""

    def __init__(
        self,
        *,
        platform: str = PLATFORM,
        message_type: str = "GroupMessage",
        group_id: str = "",
        sender_id: str = "",
        session_id: str = "",
        umo: str = "",
    ) -> None:
        self.unified_msg_origin = umo
        self._platform = platform
        self._message_type = message_type
        self._group_id = group_id
        self._sender_id = sender_id
        self.session_id = session_id

    def get_platform_id(self) -> str:
        return self._platform

    def get_message_type(self) -> str:
        return self._message_type

    def get_group_id(self) -> str:
        return self._group_id

    def get_sender_id(self) -> str:
        return self._sender_id


def make_entry(entry_id: str, *, kind: str = "entity", name: str = "", content: str = "") -> Entry:
    return Entry(
        id=entry_id,
        kind=kind,
        type="person" if kind == "entity" else "event",
        name=name or entry_id,
        summary=name or entry_id,
        content=content or name or entry_id,
        created_at=BASE,
        updated_at=BASE,
    )


# ---------- 事件解析 ----------


def test_resolve_event_scope_stable_across_unique_session() -> None:
    old = FakeEvent(group_id=GROUP, umo=f"{PLATFORM}:GroupMessage:{GROUP}")
    a = FakeEvent(
        group_id=GROUP,
        sender_id="alice",
        session_id=f"alice_{GROUP}",
        umo=UNIQUE_A,
    )
    b = FakeEvent(
        group_id=GROUP,
        sender_id="bob",
        session_id=f"bob_{GROUP}",
        umo=UNIQUE_B,
    )
    assert resolve_event_scope(old) == CANONICAL
    assert resolve_event_scope(a) == CANONICAL
    assert resolve_event_scope(b) == CANONICAL
    # 旧行为仍可显式保留。
    assert resolve_event_scope(a, "umo") == UNIQUE_A
    assert scope_from_event(a) == UNIQUE_A


def test_resolve_event_scope_private_uses_sender() -> None:
    event = FakeEvent(
        message_type="FriendMessage",
        sender_id="wxid_owner",
        umo=f"{PLATFORM}:FriendMessage:wxid_owner",
    )
    assert resolve_event_scope(event) == f"{PLATFORM}:private:wxid_owner"


# ---------- 读取兼容：旧 UMO / unique_session → 稳定键 ----------


def test_store_reads_old_umo_via_canonical(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-old", name="张三"))
    store.import_entry(UNIQUE_A, make_entry("pt-20261201-aaaaaaaaaaaa", kind="point", name="香薰"))

    assert store.scope_exists(CANONICAL)
    ids = {entry.id for entry in store.list_entries(CANONICAL, include_archived=True)}
    assert ids == {"ent-old", "pt-20261201-aaaaaaaaaaaa"}
    # 反向：写稳定键后旧 UMO 也能读到。
    store.import_entry(CANONICAL, make_entry("ent-new", name="李四"))
    ids_old = {entry.id for entry in store.list_entries(OLD_UMO, include_archived=True)}
    assert "ent-new" in ids_old


def test_store_prefers_canonical_over_aliases_on_same_id(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-same", name="旧版本", content="旧正文"))
    store.import_entry(CANONICAL, make_entry("ent-same", name="新版本", content="新正文"))

    entries = store.list_entries(CANONICAL, include_archived=True)
    assert len(entries) == 1
    assert entries[0].content == "新正文"


def test_message_store_merges_alias_scopes(tmp_path: Path) -> None:
    messages = MessageStore(tmp_path / "messages")

    def record(message_id: str, text: str) -> dict:
        return {
            "at": "2026-12-01T10:00:00+00:00",
            "ts": 1764583200.0,
            "day": "2026-12-01",
            "scope": OLD_UMO,
            "sender_id": "wxid",
            "sender_name": "张三",
            "message_id": message_id,
            "text": text,
            "direction": "in",
            "at_bot": False,
            "types": ["text"],
            "attachments": [],
        }

    messages.append(OLD_UMO, record("m-1", "旧 UMO 里的消息"))
    messages.append(UNIQUE_A, record("m-2", "unique 里的消息"))
    # 重复消息 ID 只保留一条。
    messages.append(UNIQUE_A, record("m-1", "重复消息"))

    rows = messages.read_day(CANONICAL, "2026-12-01")
    ids = [row["message_id"] for row in rows]
    assert sorted(ids) == ["m-1", "m-2"]
    assert messages.find_message(CANONICAL, "m-1") is not None
    assert messages.bytes_size(CANONICAL) > 0


# ---------- 幂等迁移 ----------


def test_migrate_scope_idempotent_keeps_old_data(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-migrate", name="迁移档案"))
    # 造一条 revision 与 extract 标记。
    scope_path = store.scope_path(OLD_UMO)
    (scope_path / "revisions").mkdir(parents=True, exist_ok=True)
    (scope_path / "revisions" / "ent-migrate.20261201T000000.000000000.md").write_text(
        "---\nid: \"ent-migrate\"\nkind: \"entity\"\ntype: \"person\"\nname: \"迁移档案\"\n"
        "scope: \"" + OLD_UMO + "\"\ncreated_at: \"2026-12-01T00:00:00Z\"\n"
        "updated_at: \"2026-12-01T00:00:00Z\"\n---\n\n旧正文\n",
        encoding="utf-8",
    )
    (scope_path / "extract").mkdir(parents=True, exist_ok=True)
    (scope_path / "extract" / "2026-12-01").write_text("2026-12-02T00:00:00Z\n", encoding="utf-8")

    first = store.migrate_scope(CANONICAL)
    assert first["copied"] == 1
    assert first["revisions"] == 1
    assert first["extract"] == 1
    assert store.scope_path(CANONICAL).is_dir()
    assert store.scope_path(OLD_UMO).is_dir()  # 旧目录保留
    assert store.extracted(CANONICAL, "2026-12-01") is True

    second = store.migrate_scope(CANONICAL)
    assert second["copied"] == 0
    assert second["revisions"] == 0
    assert second["extract"] == 0
    assert second["skipped"] == 1


def test_migrate_does_not_overwrite_canonical(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-keep", name="旧版本", content="旧正文"))
    store.import_entry(CANONICAL, make_entry("ent-keep", name="新版本", content="新正文"))

    report = store.migrate_scope(CANONICAL)
    assert report["copied"] == 0
    assert report["skipped"] == 1
    entries = store.list_entries(CANONICAL, include_archived=True)
    assert entries[0].content == "新正文"


def test_migrate_all_aliases_reports(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-all", name="全部迁移"))
    report = store.migrate_all_aliases()
    assert report["scopes"] == 1
    assert report["copied"] == 1
    assert store.scope_exists(CANONICAL)


# ---------- StateStore 规范化 ----------


def test_state_store_normalizes_legacy_keys(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "scopes": {
                    OLD_UMO: {"enabled": False, "source": "imported", "note": ""},
                    UNIQUE_A: {"enabled": True, "source": "manual", "note": "开启"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    state = StateStore(path)
    # 两个旧键归一到同一稳定键，任一开启即开启。
    assert state.is_enabled(CANONICAL) is True
    assert CANONICAL in state.enabled_scopes()

    state.set_enabled(UNIQUE_B, True)
    assert state.is_enabled(CANONICAL) is True

    raw_path = tmp_path / "raw_state.json"
    raw_path.write_text(
        json.dumps(
            {"version": 1, "scopes": {UNIQUE_A: {"enabled": True, "source": "manual", "note": ""}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    identity = StateStore(raw_path, scope_normalizer=lambda value: value)
    assert identity.is_enabled(UNIQUE_A) is True
    assert not identity.is_enabled(CANONICAL)


def test_state_umo_mode_keeps_raw_keys(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state = StateStore(path, scope_normalizer=lambda value: value)
    state.set_enabled(OLD_UMO, True)
    reloaded = StateStore(path, scope_normalizer=lambda value: value)
    assert reloaded.is_enabled(OLD_UMO) is True
    assert not reloaded.is_enabled(CANONICAL)


# ---------- 配置 ----------


def test_config_scope_mode(tmp_path: Path) -> None:
    settings = load_settings({}, tmp_path)
    assert settings.scope_mode == "canonical"
    assert load_settings({"scope_mode": "umo"}, tmp_path).scope_mode == "umo"
    with pytest.raises(SettingsError):
        load_settings({"scope_mode": "bogus"}, tmp_path)


# ---------- allowed_scopes 等价 ----------


def test_allowed_scopes_matches_across_umo() -> None:
    assert is_scope_allowed(CANONICAL, [OLD_UMO])
    assert is_scope_allowed(OLD_UMO, [CANONICAL])
    assert is_scope_allowed(UNIQUE_A, [CANONICAL])
    assert not is_scope_allowed(CANONICAL, ["other:group:999"])


def test_memory_service_allows_old_scope_for_canonical(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(CANONICAL, make_entry("ent-svc", name="稳定键档案"))
    service = MemoryService(store, allowed_scopes=[OLD_UMO])
    result = service.search(CANONICAL, "稳定键")
    assert result.to_json()
    assert "ent-svc" in result.to_json()


# ---------- 管理页 / 星系页归并 ----------


def _write_scope_names(store: MemoryStore, mapping: dict) -> None:
    from memory.config import resolve_archive_data_dir

    archive_root = resolve_archive_data_dir(store.root.parent)
    archive_root.mkdir(parents=True, exist_ok=True)
    (archive_root / "scope_names.json").write_text(
        json.dumps(mapping, ensure_ascii=False), encoding="utf-8"
    )


def test_scope_rows_merges_unique_session_with_canonical_enabled(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(UNIQUE_A, make_entry("ent-u", name="张三"))
    store.import_entry(OLD_UMO, make_entry("ent-o", name="李四"))
    _write_scope_names(store, {OLD_UMO: {"name": "测试群"}})

    rows = admin.scope_rows(store, [CANONICAL])
    assert [row["id"] for row in rows] == [CANONICAL]
    row = rows[0]
    assert row["enabled"] is True
    assert row["count"] == 2
    assert set(row["aliases"]) >= {CANONICAL, UNIQUE_A, OLD_UMO}
    assert row["label"] == "测试群"

    catalog = admin.graph_catalog(store)["scopes"]
    assert len(catalog) == 1
    assert set(catalog[0]["aliases"]) >= {CANONICAL, UNIQUE_A, OLD_UMO}


def test_scope_rows_keeps_old_id_when_no_canonical(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-old", name="张三"))
    rows = admin.scope_rows(store, [OLD_UMO])
    by_id = {row["id"]: row for row in rows}
    assert OLD_UMO in by_id
    assert by_id[OLD_UMO]["count"] == 1
    assert by_id[OLD_UMO]["enabled"] is True
    # 稳定键作为别名返回，前端按 canonical 请求时仍能匹配。
    assert CANONICAL in by_id[OLD_UMO]["aliases"]


def test_scope_rows_umo_mode_keeps_raw_rows(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(UNIQUE_A, make_entry("ent-u", name="张三"))
    rows = admin.scope_rows(store, [], scope_mode="umo")
    assert [row["id"] for row in rows] == [UNIQUE_A]


def test_admin_edit_and_delete_via_alias(store_root: Path) -> None:
    store = MemoryStore(store_root)
    store.import_entry(OLD_UMO, make_entry("ent-edit", name="张三", content="旧正文"))

    detail = admin.entry_detail(store, CANONICAL, "ent-edit")
    assert detail["content"] == "旧正文"

    admin.edit_entry(store, CANONICAL, "ent-edit", "稳定键编辑后的正文")
    assert store.get_entry(CANONICAL, "ent-edit").content == "稳定键编辑后的正文"

    admin.delete_entry(store, CANONICAL, "ent-edit")
    assert store.get_entry(OLD_UMO, "ent-edit") is None


def test_update_enabled_scopes_normalizes_old_keys() -> None:
    updated = admin.update_enabled_scopes([OLD_UMO], CANONICAL, True)
    assert updated == [CANONICAL]
    updated = admin.update_enabled_scopes([OLD_UMO, CANONICAL], CANONICAL, False)
    assert updated == []
    # umo 模式只操作原字符串。
    assert admin.update_enabled_scopes([OLD_UMO], CANONICAL, True, scope_mode="umo") == sorted(
        [OLD_UMO, CANONICAL]
    )


def test_scope_equivalent_helpers() -> None:
    assert canonical_scope_key(OLD_UMO) == CANONICAL
    assert canonical_scope_key(UNIQUE_A) == CANONICAL
    assert canonical_scope_key("123@chatroom") == "123@chatroom"
    assert scope_equivalent(UNIQUE_A, OLD_UMO)
    assert scope_equivalent(CANONICAL, GROUP)
    assert not scope_equivalent(CANONICAL, f"{PLATFORM}:group:456@chatroom")
