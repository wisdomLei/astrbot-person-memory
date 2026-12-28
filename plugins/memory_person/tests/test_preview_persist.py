"""预览服务写操作持久化（覆盖层）的单元测试。

覆盖：写入后重载仍存在、损坏文件降级、TTL 清理、与正式记忆库 / 快照数据隔离。
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from memory.preview_overlay import DEFAULT_OVERLAY_TTL_SECONDS, PreviewOverlayStore

from test_galaxy_declutter import (  # noqa: E402 - 复用同目录测试夹具
    BASE,
    _fake_snapshot,
    _load_preview_module,
    _tree_fingerprint,
)


def _overlay_path(state_dir: Path, pv) -> Path:
    return Path(state_dir) / pv.PREVIEW_OVERLAY_FILENAME


def _first_ids(state, pv) -> tuple[str, str]:
    """返回主 scope 里第一个实体和第一个记忆点的 id。"""
    entities = state.list_entries({"scope": pv.MAIN_SCOPE, "kind": "entity", "limit": 5})["entries"]
    points = state.list_entries({"scope": pv.MAIN_SCOPE, "kind": "point", "limit": 5})["entries"]
    return entities[0]["id"], points[0]["id"]


def test_overlay_persist_survives_restart(tmp_path: Path) -> None:
    pv = _load_preview_module()
    state_dir = tmp_path / "preview_state"
    clock = lambda: BASE  # 固定时钟，避免真实时间影响 TTL

    state = pv.PreviewState(now=BASE, state_dir=state_dir, overlay_clock=clock)
    entity_id, point_id = _first_ids(state, pv)
    # 再挑一个实体用于删除。
    entity_rows = state.list_entries({"scope": pv.MAIN_SCOPE, "kind": "entity", "limit": 5})["entries"]
    delete_id = entity_rows[1]["id"]

    state.mutate("edit", {"scope": pv.MAIN_SCOPE, "id": entity_id, "content": "持久化编辑正文"})
    state.mutate("archive", {"scope": pv.MAIN_SCOPE, "id": point_id, "archived": True})
    state.mutate("delete", {"scope": pv.MAIN_SCOPE, "id": delete_id})

    overlay_file = _overlay_path(state_dir, pv)
    assert overlay_file.is_file()
    payload = json.loads(overlay_file.read_text(encoding="utf-8"))
    assert payload["version"] >= 1
    assert payload["updatedAt"]
    # 原子写不应留下临时文件。
    leftovers = [p.name for p in state_dir.iterdir() if p.name.startswith(".preview-")]
    assert leftovers == []

    # 模拟重启：用同一个 state_dir 重建。
    reloaded = pv.PreviewState(now=BASE, state_dir=state_dir, overlay_clock=clock)
    detail = reloaded.entry_detail({"scope": pv.MAIN_SCOPE, "id": entity_id})
    assert detail["content"] == "持久化编辑正文"
    archived = reloaded.entry_detail({"scope": pv.MAIN_SCOPE, "id": point_id})
    assert archived["archived"] is True
    with pytest.raises(KeyError):
        reloaded.entry_detail({"scope": pv.MAIN_SCOPE, "id": delete_id})

    # 全新预览状态（内存里无编辑）+ 同一覆盖层，效果应与重启一致。
    assert reloaded._overlay is not None
    assert reloaded._overlay_summary()["entries"] >= 3


def test_overlay_scope_toggle_and_created_scope_persist(tmp_path: Path) -> None:
    pv = _load_preview_module()
    state_dir = tmp_path / "preview_state"
    clock = lambda: BASE
    new_scope = "preview_demo:GroupMessage:brand-new-room"

    state = pv.PreviewState(now=BASE, state_dir=state_dir, overlay_clock=clock)
    state.mutate("scope", {"scope": pv.MAIN_SCOPE, "enabled": False})
    state.mutate("scope", {"scope": new_scope, "enabled": True})

    reloaded = pv.PreviewState(now=BASE, state_dir=state_dir, overlay_clock=clock)
    scopes = {row["id"]: row for row in reloaded.scopes_payload()["scopes"]}
    assert scopes[pv.MAIN_SCOPE]["enabled"] is False
    assert new_scope in scopes and scopes[new_scope]["enabled"] is True


def test_overlay_corrupt_file_degrades(tmp_path: Path) -> None:
    pv = _load_preview_module()
    state_dir = tmp_path / "preview_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    overlay_file = _overlay_path(state_dir, pv)
    overlay_file.write_text("{ this is not valid json", encoding="utf-8")

    # 直接构造 store：损坏时回退空态，corrupted=True，不抛异常。
    store = PreviewOverlayStore(overlay_file, source="synthetic")
    assert store.corrupted is True
    assert store.has_data() is False

    # PreviewState 仍能正常工作，且不应用任何（不存在的）编辑。
    baseline = pv.PreviewState(now=BASE)
    entity_id, _ = _first_ids(baseline, pv)
    base_content = baseline.entry_detail({"scope": pv.MAIN_SCOPE, "id": entity_id})["content"]

    damaged = pv.PreviewState(now=BASE, state_dir=state_dir)
    assert damaged.entry_detail({"scope": pv.MAIN_SCOPE, "id": entity_id})["content"] == base_content
    assert damaged.scope_graph(pv.MAIN_SCOPE) is not None
    assert damaged._overlay_summary()["corrupted"] is True


def test_overlay_ttl_cleanup(tmp_path: Path) -> None:
    path = tmp_path / "preview_state" / "preview_overlay.json"
    t0 = BASE

    store = PreviewOverlayStore(path, ttl_seconds=3600, clock=lambda: t0, source="synthetic")
    store.record_entry("scope-a", "e1", {"content": "草稿"}, entry_updated_at=t0)
    assert store.has_data() is True

    # TTL 内重载：记录仍在。
    within = PreviewOverlayStore(
        path, ttl_seconds=3600, clock=lambda: t0 + timedelta(minutes=30), source="synthetic"
    )
    assert within.entry_overrides("scope-a").get("e1")

    # 超过 TTL 重载：记录被清理，安全性保证不崩。
    expired = PreviewOverlayStore(
        path, ttl_seconds=3600, clock=lambda: t0 + timedelta(hours=2), source="synthetic"
    )
    assert expired.has_data() is False
    expired.save()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["scopes"] == {}

    # ttl<=0 表示不过期。
    persist_path = tmp_path / "keep" / "preview_overlay.json"
    keeper = PreviewOverlayStore(persist_path, ttl_seconds=0, clock=lambda: t0, source="synthetic")
    keeper.record_entry("scope-b", "e2", {"content": "长期草稿"}, entry_updated_at=t0)
    far_future = PreviewOverlayStore(
        persist_path, ttl_seconds=0, clock=lambda: t0 + timedelta(days=9999), source="synthetic"
    )
    assert far_future.entry_overrides("scope-b").get("e2")

    # 默认 TTL 是 7 天。
    assert DEFAULT_OVERLAY_TTL_SECONDS == 7 * 24 * 3600


def test_overlay_source_mismatch_is_ignored(tmp_path: Path) -> None:
    path = tmp_path / "preview_overlay.json"
    writer = PreviewOverlayStore(path, clock=lambda: BASE, source="synthetic")
    writer.record_entry("scope-a", "e1", {"content": "来自合成模式的草稿"}, entry_updated_at=BASE)

    # 不同来源（例如切到某个快照）的覆盖层不能被套用，避免跨源污染。
    other = PreviewOverlayStore(path, clock=lambda: BASE, source="snapshot:/some/where")
    assert other.has_data() is False


def test_overlay_isolated_from_official_store(tmp_path: Path) -> None:
    pv = _load_preview_module()
    snapshot, main_scope, _alias_scope, _plain_scope = _fake_snapshot(tmp_path)
    before = _tree_fingerprint(snapshot)
    state_dir = tmp_path / "outside_preview_state"

    state = pv.PreviewState(now=BASE, snapshot=snapshot, state_dir=state_dir)
    assert state.read_only is True
    entries = state.list_entries({"scope": main_scope, "limit": 10})["entries"]
    entity = next(row for row in entries if row["kind"] == "entity")
    point = next(row for row in entries if row["kind"] == "point")

    result = state.mutate("edit", {"scope": main_scope, "id": entity["id"], "content": "只读草稿持久编辑"})
    assert result["ok"] is True and result["readOnly"] is True
    state.mutate("delete", {"scope": main_scope, "id": point["id"]})

    # 1) 快照目录（正式数据）一个字节都不能变。
    assert _tree_fingerprint(snapshot) == before

    # 2) 覆盖层落在状态目录，与快照物理隔离。
    overlay_file = _overlay_path(state_dir, pv)
    assert overlay_file.is_file()
    assert snapshot.resolve() not in overlay_file.resolve().parents

    # 3) 重启后草稿仍在（从快照重新加载 + 叠加覆盖层）。
    reloaded = pv.PreviewState(now=BASE, snapshot=snapshot, state_dir=state_dir)
    assert reloaded.entry_detail({"scope": main_scope, "id": entity["id"]})["content"] == "只读草稿持久编辑"
    with pytest.raises(KeyError):
        reloaded.entry_detail({"scope": main_scope, "id": point["id"]})

    # 4) 正式 markdown 记忆库内容未被预览写操作污染。
    from memory.store import MemoryStore

    disk = MemoryStore(snapshot / "memory_person")
    disk_entity = disk.get_entry(main_scope, entity["id"])
    assert disk_entity is not None and disk_entity.content != "只读草稿持久编辑"
    assert disk.get_entry(main_scope, point["id"]) is not None


def test_overlay_disabled_by_default(tmp_path: Path) -> None:
    pv = _load_preview_module()
    state = pv.PreviewState(now=BASE)
    assert state._overlay is None
    assert state._overlay_summary() == {"enabled": False}
    # 无 state_dir 时写操作只在内存，仍不落盘（保持既有只读/合成语义）。
    entity_id, _ = _first_ids(state, pv)
    state.mutate("edit", {"scope": pv.MAIN_SCOPE, "id": entity_id, "content": "仅内存"})
    assert state.entry_detail({"scope": pv.MAIN_SCOPE, "id": entity_id})["content"] == "仅内存"
    assert not list(tmp_path.rglob("preview_overlay.json"))
