from __future__ import annotations

import json
from pathlib import Path

import pytest

from memory_test_helpers import SCOPE_A, SCOPE_B, UMO_A, hex_scope, md, write
from memory.frontmatter import decode_entry
from memory.importer import ImportError_, ImportOptions, run_import
from memory.store import MemoryStore


def _options(source: Path, target: Path, **kwargs) -> ImportOptions:
    return ImportOptions(from_dir=str(source), to_dir=str(target), **kwargs)


def test_import_counts_layout_and_fields(legacy_root: Path, tmp_path: Path) -> None:
    target = tmp_path / "plugin_data"
    report = run_import(_options(legacy_root, target))

    assert report.conversations == 3
    assert report.entries == 4
    assert report.revisions == 1
    assert report.skipped == 0
    assert report.ignored == 3  # .index.json + extract 标记 + log.jsonl
    assert report.unmapped_conversations == 3
    assert report.unmapped_entries == 4
    assert str(report) == (
        "conversations=3 entries=4 revisions=1 unmapped_conversations=3 "
        "unmapped_entries=4 skipped=0 ignored=3"
    )

    store = MemoryStore(target / "memory")
    assert store.scopes() == [
        f"legacy:{SCOPE_A}",
        f"legacy:{SCOPE_B}",
    ]
    stats = store.stats()
    assert (stats.scopes, stats.entries, stats.revisions) == (2, 4, 1)

    entity_path = (
        target
        / "memory"
        / hex_scope(f"legacy:{SCOPE_A}")
        / "entities"
        / "ent-a1.md"
    )
    entry = decode_entry(entity_path.read_bytes(), strict=True)
    assert entry.id == "ent-a1"
    assert entry.kind == "entity"
    assert entry.scope == f"legacy:{SCOPE_A}"
    assert entry.keys == ["wxid_member"]
    assert entry.aliases == ["小张", "阿三"]
    assert entry.relations[0].to == "ent-a2"
    assert entry.relations[0].kind == "朋友"
    assert entry.review == "consistent"
    assert entry.review_note == "有原话支持"
    assert entry.confidence == pytest.approx(0.9)
    assert "香薰" in entry.content

    point_path = (
        target
        / "memory"
        / hex_scope(f"legacy:{SCOPE_A}")
        / "points"
        / "20261122"
        / "pt-20261122-0727946cd5cf.md"
    )
    point = decode_entry(point_path.read_bytes(), strict=True)
    assert point.entity_ids == ["ent-a1"]
    assert point.content.startswith("[20:46] 张三")

    revision = (
        target
        / "memory"
        / hex_scope(f"legacy:{SCOPE_A}")
        / "revisions"
        / "ent-a1.20261201T030405.000000000.md"
    )
    assert revision.is_file()


def test_import_with_scope_map(legacy_root: Path, tmp_path: Path) -> None:
    target = tmp_path / "plugin_data"
    report = run_import(_options(legacy_root, target, scope_map={SCOPE_A: UMO_A}))

    assert report.conversations == 3
    assert report.entries == 4
    assert report.unmapped_conversations == 2
    assert report.unmapped_entries == 1
    mapped_dir = target / "memory" / hex_scope(UMO_A)
    assert (mapped_dir / "entities" / "ent-a1.md").is_file()
    assert (mapped_dir / "points" / "20261122" / "pt-20261122-0727946cd5cf.md").is_file()


def test_scope_map_file_and_inline_override(legacy_root: Path, tmp_path: Path) -> None:
    map_file = tmp_path / "conversation-map.json"
    map_file.write_text(
        json.dumps([{"oldConversationId": SCOPE_A, "newConversationId": UMO_A}]),
        encoding="utf-8",
    )
    target = tmp_path / "plugin_data"
    report = run_import(
        _options(
            legacy_root,
            target,
            scope_map_file=str(map_file),
            scope_map={SCOPE_A: "default:GroupMessage:override"},
        )
    )
    assert report.unmapped_conversations == 2
    assert (target / "memory" / hex_scope("default:GroupMessage:override")).is_dir()
    assert not (target / "memory" / hex_scope(UMO_A)).exists()


def test_import_is_idempotent(legacy_root: Path, tmp_path: Path) -> None:
    target = tmp_path / "plugin_data"
    first = run_import(_options(legacy_root, target))
    files_before = sorted(path.relative_to(target) for path in target.rglob("*") if path.is_file())
    second = run_import(_options(legacy_root, target))
    files_after = sorted(path.relative_to(target) for path in target.rglob("*") if path.is_file())
    assert str(first) == str(second)
    assert files_before == files_after


def test_malformed_index_json_is_ignored(legacy_root: Path, tmp_path: Path) -> None:
    index_path = legacy_root / hex_scope(SCOPE_A) / ".index.json"
    index_path.write_text("{not-json", encoding="utf-8")
    target = tmp_path / "plugin_data"
    report = run_import(_options(legacy_root, target))
    assert report.entries == 4
    assert report.skipped == 0
    assert report.ignored == 3
    assert (target / "memory" / hex_scope(f"legacy:{SCOPE_A}") / "entities" / "ent-a1.md").is_file()


def test_missing_revision_and_bad_revision(legacy_root: Path, tmp_path: Path) -> None:
    scope_dir = legacy_root / hex_scope(SCOPE_A)
    (scope_dir / "revisions" / "ent-a1.20261201T030405.000000000.md").unlink()
    target = tmp_path / "plugin_data"
    report = run_import(_options(legacy_root, target))
    assert report.revisions == 0
    assert report.entries == 4

    write(scope_dir / "revisions" / "bad-name.md", "no frontmatter")
    target2 = tmp_path / "plugin_data2"
    report2 = run_import(_options(legacy_root, target2))
    assert report2.revisions == 0
    assert report2.skipped == 1


def test_empty_source_and_empty_scope_dir(tmp_path: Path) -> None:
    empty_source = tmp_path / "empty"
    empty_source.mkdir()
    report = run_import(_options(empty_source, tmp_path / "out"))
    assert (report.conversations, report.entries, report.revisions) == (0, 0, 0)

    one_empty = tmp_path / "one-empty"
    (one_empty / hex_scope("1@chatroom")).mkdir(parents=True)
    report2 = run_import(_options(one_empty, tmp_path / "out2"))
    assert report2.conversations == 1
    assert report2.entries == 0
    assert report2.revisions == 0


def test_unmapped_policies(legacy_root: Path, tmp_path: Path) -> None:
    keep = run_import(_options(legacy_root, tmp_path / "keep", unmapped_policy="keep"))
    assert keep.unmapped_conversations == 3
    assert (tmp_path / "keep" / "memory" / hex_scope(SCOPE_A)).is_dir()

    skip = run_import(_options(legacy_root, tmp_path / "skip", unmapped_policy="skip"))
    assert skip.conversations == 0
    assert skip.entries == 0
    assert skip.unmapped_conversations == 3
    assert not (tmp_path / "skip" / "memory").exists()


def test_duplicate_target_scope_raises(legacy_root: Path, tmp_path: Path) -> None:
    with pytest.raises(ImportError_):
        run_import(
            _options(
                legacy_root,
                tmp_path / "out",
                scope_map={SCOPE_A: UMO_A, SCOPE_B: UMO_A},
            )
        )


def test_target_inside_source_raises(legacy_root: Path) -> None:
    with pytest.raises(ImportError_):
        run_import(_options(legacy_root, legacy_root / "out"))


def test_target_named_memory_is_store_root(legacy_root: Path, tmp_path: Path) -> None:
    target = tmp_path / "store" / "memory"
    run_import(_options(legacy_root, target))
    assert (target / hex_scope(f"legacy:{SCOPE_A}") / "entities" / "ent-a1.md").is_file()
    assert not (target / "memory").exists()


def test_dry_run_writes_nothing(legacy_root: Path, tmp_path: Path) -> None:
    target = tmp_path / "plugin_data"
    report = run_import(_options(legacy_root, target, dry_run=True))
    assert report.entries == 4
    assert not target.exists()


def test_malformed_entry_and_scope_mismatch_are_skipped(legacy_root: Path, tmp_path: Path) -> None:
    write(legacy_root / hex_scope(SCOPE_A) / "entities" / "broken.md", "not a memory file")
    write(
        legacy_root / hex_scope(SCOPE_A) / "entities" / "ent-wrong.md",
        md("ent-wrong", "entity", name="错 scope", scope="999@chatroom"),
    )
    report = run_import(_options(legacy_root, tmp_path / "out"))
    assert report.entries == 4
    assert report.skipped == 2
