"""旧版记忆导入工具：映射、干跑、幂等、异常降级。

样本仿照旧库结构裁剪出的 3 个 markdown（1 entity / 1 point / 1 revision；账号、群号、
人名均为合成值），外加一个合成的私聊样本、一个无法识别的桶和一个损坏文件。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from memory_test_helpers import md, write
from tools import import_relaybot_legacy as tool

from tools.legacy_import import map_legacy_scope
from memory.store import MemoryStore, encode_scope

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "relaybot_memory"
GROUP_OLD = "wechat:default/890@chatroom"
GROUP_UMO = "wechat_golem_default:GroupMessage:890@chatroom"
PRIVATE_OLD = "wechat:default/wxid_owner"
PRIVATE_UMO = "wechat_golem_default:FriendMessage:wxid_owner"
UNKNOWN_OLD = "telegram:default/12345"


def test_map_rules_are_exact_and_never_guess() -> None:
    assert map_legacy_scope("wechat:default/123@chatroom") == (
        "wechat_golem_default:GroupMessage:123@chatroom"
    )
    assert map_legacy_scope("wechat:default/wxid_abc123") == (
        "wechat_golem_default:FriendMessage:wxid_abc123"
    )
    # 已经是新 UMO：原样返回
    assert (
        map_legacy_scope("wechat_golem_default:GroupMessage:123@chatroom")
        == "wechat_golem_default:GroupMessage:123@chatroom"
    )
    # 规则之外一律 None
    for value in (
        "",
        "wechat:default/",
        "wechat:default/wxid_",
        "wechat:default/abc@openim",
        "wechat:default/a/b@chatroom",
        "wechat:default/a:b@chatroom",
        "qq:default/123@chatroom",
        "telegram:default/12345",
    ):
        assert map_legacy_scope(value) is None, value


def test_scan_maps_buckets_and_lists_unknown() -> None:
    scan = tool.scan_buckets(FIXTURE)
    assert scan.buckets == 3
    assert scan.plan.mapping == {GROUP_OLD: GROUP_UMO, PRIVATE_OLD: PRIVATE_UMO}
    assert scan.plan.unknown == [UNKNOWN_OLD]
    assert scan.undecodable == []


def test_dry_run_counts_and_writes_nothing(tmp_path: Path) -> None:
    target = tmp_path / "plugin_data" / "memory_person"
    result = tool.run(FIXTURE, target, dry_run=True)

    assert result["import"]["entries"] == 3  # group entity + point + private entity
    assert result["import"]["revisions"] == 1
    assert result["import"]["skipped"] == 2  # broken.md + unknown bucket
    assert result["skipped_entries"] == 1  # broken.md；未知桶是目录级跳过
    assert result["ignored_top_dirs"] == []
    assert result["import"]["unmapped_conversations"] == 1
    assert result["unknown_scopes"] == [UNKNOWN_OLD]
    assert result["before"] == {"scopes": 0, "entries": 0, "revisions": 0}
    assert result["after"] == result["before"]
    assert not target.exists()


def test_write_is_idempotent_and_keeps_unknown_out(tmp_path: Path) -> None:
    target = tmp_path / "plugin_data" / "memory_person"
    first = tool.run(FIXTURE, target)

    assert first["import"]["entries"] == 3
    assert first["import"]["revisions"] == 1
    assert first["after"] == {"scopes": 2, "entries": 3, "revisions": 1}

    store = MemoryStore(target / "memory")
    assert set(store.scopes()) == {GROUP_UMO, PRIVATE_UMO}
    assert not (target / "memory" / encode_scope(UNKNOWN_OLD)).exists()

    private_entries = store.list_entries(PRIVATE_UMO)
    assert [entry.id for entry in private_entries] == ["ent-private01"]
    assert private_entries[0].scope == PRIVATE_UMO

    files_before = sorted(
        path.relative_to(target).as_posix()
        for path in target.rglob("*")
        if path.is_file()
    )
    second = tool.run(FIXTURE, target)
    files_after = sorted(
        path.relative_to(target).as_posix()
        for path in target.rglob("*")
        if path.is_file()
    )

    assert second["import"] == first["import"]
    assert second["before"] == first["after"]
    assert second["after"] == first["after"]
    assert files_after == files_before


def test_backups_dir_is_reported_but_not_an_entry_skip(tmp_path: Path) -> None:
    source = tmp_path / "source"
    shutil.copytree(FIXTURE, source)
    (source / "backups").mkdir()

    result = tool.run(source, tmp_path / "out", dry_run=True)
    assert result["ignored_top_dirs"] == ["backups"]
    assert result["import"]["skipped"] == 3  # broken + unknown + backups 目录
    assert result["skipped_entries"] == 1  # 只有 broken.md 是条目级跳过


def test_already_new_scope_is_imported_as_is(tmp_path: Path) -> None:
    new_umo = "wechat_golem_default:GroupMessage:888@chatroom"
    source = tmp_path / "source"
    write(
        source / encode_scope(new_umo) / "entities" / "ent-new01.md",
        md("ent-new01", "entity", name="已迁移会话", scope=new_umo),
    )

    dry = tool.run(source, tmp_path / "out", dry_run=True)
    assert dry["mapping"] == {}
    assert dry["already_new"] == [new_umo]
    assert dry["import"]["entries"] == 1
    assert dry["unknown_scopes"] == []

    target = tmp_path / "plugin_data" / "memory_person"
    tool.run(source, target)
    assert MemoryStore(target / "memory").scopes() == [new_umo]


def test_duplicate_targets_raise(tmp_path: Path) -> None:
    source = tmp_path / "source"
    for scope in ("wechat:default/111@chatroom", "wechat:default/222@chatroom"):
        bucket = source / encode_scope(scope)
        bucket.mkdir(parents=True)

    from tools import legacy_import as mapping_module

    original = mapping_module.map_legacy_scope

    def fake(value: str) -> str | None:
        if value in ("wechat:default/111@chatroom", "wechat:default/222@chatroom"):
            return "wechat_golem_default:GroupMessage:same@chatroom"
        return original(value)

    mapping_module.map_legacy_scope = fake
    try:
        with pytest.raises(tool.ImportError_):
            tool.run(source, tmp_path / "out", dry_run=True)
    finally:
        mapping_module.map_legacy_scope = original
