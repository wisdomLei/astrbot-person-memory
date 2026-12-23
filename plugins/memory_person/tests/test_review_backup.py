"""合并备份/undo、复核状态机与旧数据兼容写入。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from memory.backup import backup_scope, list_backups, restore_backup, undo_latest
from memory.dedupe import auto_merge_scope
from memory.model import KIND_ENTITY, Entry, Relation, WriteInput
from memory.review import (
    REVIEW_NO_EVIDENCE_NOTE,
    review_queue,
    run_review_scope,
)
from memory.store import MemoryStore

SCOPE = "123@chatroom"
UTC = timezone.utc


class ReviewLLM:
    def __init__(self, verdict: dict):
        self.verdict = verdict
        self.calls = 0

    async def ask_json(self, system, user, *, scope="", timeout=0, temperature=0):
        assert "复核员" in system
        self.calls += 1
        return self.verdict


def entity(store: MemoryStore, entry_id: str, name: str, **kwargs):
    return store.write_memory(
        SCOPE,
        WriteInput(
            id=entry_id,
            kind=KIND_ENTITY,
            type=kwargs.get("type", "person"),
            name=name,
            aliases=kwargs.get("aliases", []),
            keys=kwargs.get("keys", []),
            summary=kwargs.get("summary", ""),
            content=kwargs.get("content", f"{name}的正文"),
        ),
    )


def point(store: MemoryStore, entry_id: str, entity_id: str):
    return store.write_memory(
        SCOPE,
        WriteInput(
            id=entry_id,
            kind="point",
            type="person",
            name="张三",
            summary="一条证据",
            content="张三说过的原话。",
            entity_ids=[entity_id],
        ),
    )


def test_backup_and_restore_removes_files_created_after_backup(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    first = entity(store, "entry-a-000000000000000000", "张三", keys=["wxid_member"])
    directory = backup_scope(store, SCOPE, "测试备份", now=datetime(2026, 12, 1, tzinfo=UTC))
    entity(store, "entry-b-000000000000000000", "李四")
    point(store, "pt-20261201-abcdef123456", first.id)
    assert len(store.archives(SCOPE)) == 2

    restored = restore_backup(store, directory)
    assert restored == [SCOPE]
    remaining = store.archives(SCOPE)
    assert [item.id for item in remaining] == [first.id]
    # 备份时没有 points/ 目录，恢复后其中新增的文件必须被删除。
    assert not (store.scope_path(SCOPE) / "points").exists()


def test_undo_latest_restores_most_recent_backup(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entity(store, "entry-a-000000000000000000", "张三")
    first = backup_scope(store, SCOPE, "第一份", now=datetime(2026, 12, 1, tzinfo=UTC))
    entity(store, "entry-b-000000000000000000", "李四")
    second = backup_scope(store, SCOPE, "第二份", now=datetime(2026, 12, 2, tzinfo=UTC))
    assert [item.name for item in list_backups(store.root)] == [first.name, second.name]

    restored = undo_latest(store)
    assert restored == [SCOPE]
    assert len(store.archives(SCOPE)) == 2


def test_auto_merge_scope_backs_up_and_undo_restores(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entity(store, "entry-a-000000000000000000", "张三", keys=["wxid_member"])
    entity(store, "entry-b-000000000000000000", "张三", keys=["wxid_member"])

    merged = auto_merge_scope(store, SCOPE, now=datetime(2026, 12, 1, tzinfo=UTC))
    assert len(merged) == 1
    assert merged[0]["score"] >= 0.9
    active = store.archives(SCOPE)
    assert len(active) == 1
    assert list_backups(store.root)

    undo_latest(store)
    assert len(store.archives(SCOPE)) == 2


def test_review_unsupported_twice_archives(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = entity(store, "entry-a-000000000000000000", "张三")
    point(store, "pt-20261201-abcdef123456", entry.id)
    llm = ReviewLLM({"verdict": "unsupported", "confidence": 0.9, "reason": "证据里没有"})

    first = asyncio.run(run_review_scope(llm, store, SCOPE))
    assert first["reviewed"] == 1
    current = store.open(SCOPE, entry.id)
    assert current.review == "unverified"
    assert current.failed_checks == 1
    assert current.archived is False

    second = asyncio.run(run_review_scope(llm, store, SCOPE))
    assert second["reviewed"] == 1
    current = store.open(SCOPE, entry.id)
    assert current.failed_checks == 2
    assert current.archived is True
    assert "自动归档" in current.review_note


def test_review_corrected_applies_patch_and_keeps_revision(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = entity(store, "entry-a-000000000000000000", "张三", content="旧正文")
    point(store, "pt-20261201-abcdef123456", entry.id)
    before = store.open(SCOPE, entry.id)
    llm = ReviewLLM(
        {
            "verdict": "corrected",
            "confidence": 0.8,
            "content": "新正文",
            "reason": "原话推翻了旧表述",
        }
    )
    result = asyncio.run(run_review_scope(llm, store, SCOPE))
    assert result["reviewed"] == 1
    assert result["flagged"] == 0
    current = store.open(SCOPE, entry.id)
    assert current.content == "新正文"
    assert current.review == ""
    assert current.review_patch == ""
    assert current.failed_checks == 0
    assert current.confidence == pytest.approx(0.8)
    assert current.review_note == "复核自动修正：原话推翻了旧表述"
    assert current.checked_at is not None
    assert current.updated_at is not None and current.updated_at >= before.updated_at
    assert current.author == "review"
    revisions = store.revisions(SCOPE, entry.id)
    assert len(revisions) == 1
    restored = store.restore_revision(SCOPE, entry.id, revisions[0])
    assert restored.content == "旧正文"


def test_apply_review_corrected_falls_back_to_summary_patch(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = entity(store, "entry-a-000000000000000000", "张三", content="旧正文")
    updated = store.apply_review(
        SCOPE,
        entry.id,
        "corrected",
        summary_patch="摘要里的新正文",
        reason="证据更正",
    )
    assert updated.content == "摘要里的新正文"
    assert updated.review == ""
    assert updated.review_patch == ""
    assert updated.review_note == "复核自动修正：证据更正"
    assert store.revisions(SCOPE, entry.id)


def test_apply_review_corrected_same_content_only_clears_state(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = entity(store, "entry-a-000000000000000000", "张三", content="同一正文")
    marked = store.mark_review(SCOPE, entry.id, "conflict", "旧冲突")
    marked.review_patch = "同一正文"
    marked = store.write_entry(SCOPE, marked)
    revisions_before = store.revisions(SCOPE, entry.id)
    updated = store.apply_review(
        SCOPE,
        entry.id,
        "corrected",
        content_patch="同一正文",
        confidence=0.7,
        reason="复核",
    )
    assert updated.content == "同一正文"
    assert updated.review == ""
    assert updated.review_patch == ""
    assert updated.failed_checks == 0
    assert updated.review_note == "复核自动修正：复核"
    assert updated.updated_at.replace(microsecond=0) == marked.updated_at.replace(microsecond=0)
    assert store.revisions(SCOPE, entry.id) == revisions_before


def test_review_without_evidence_marks_note_once(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = entity(store, "entry-a-000000000000000000", "张三")
    llm = ReviewLLM({"verdict": "consistent"})

    first = asyncio.run(run_review_scope(llm, store, SCOPE))
    assert first["flagged"] == 1
    assert llm.calls == 0
    current = store.open(SCOPE, entry.id)
    assert current.review == "unverified"
    assert current.review_note == REVIEW_NO_EVIDENCE_NOTE

    second = asyncio.run(run_review_scope(llm, store, SCOPE))
    assert second["flagged"] == 0
    assert llm.calls == 0


def test_review_queue_ranks_unverified_first():
    now = datetime(2026, 12, 13, tzinfo=UTC)
    stale = Entry(
        id="entry-stale-000000000000000",
        kind="entity",
        type="person",
        name="甲",
        review="unverified",
        updated_at=now,
    )
    fresh = Entry(
        id="entry-fresh-000000000000000",
        kind="entity",
        type="person",
        name="乙",
        updated_at=now,
    )
    checked = Entry(
        id="entry-checked-00000000000",
        kind="entity",
        type="person",
        name="丙",
        checked_at=now,
        updated_at=now,
    )
    queue = review_queue([fresh, checked, stale], now=now)
    assert [item.id for item in queue] == ["entry-stale-000000000000000", "entry-fresh-000000000000000"]


def test_write_memory_on_legacy_entry_preserves_fields(legacy_root):
    store = MemoryStore(legacy_root)
    scope = "123@chatroom"
    before = store.open(scope, "ent-a1")
    assert before is not None
    after = store.write_memory(
        scope,
        WriteInput(
            id="ent-a1",
            kind=KIND_ENTITY,
            type="person",
            name="张三",
            summary="新的摘要",
            content="",
            tags=["新标签"],
        ),
    )
    assert after.summary == "新的摘要"
    assert after.content == before.content
    assert set(before.aliases) <= set(after.aliases)
    assert set(before.keys) <= set(after.keys)
    assert after.review == "consistent"
    # 与 Go Write 一致：confidence 来自本次输入，未传时归零。
    assert after.confidence == 0.0
    assert after.created_at == before.created_at
    assert [(relation.to, relation.kind) for relation in before.relations] == [
        (relation.to, relation.kind) for relation in after.relations
    ]
    assert store.revisions(scope, "ent-a1")


def test_merge_repoints_points_and_relations(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    target = entity(store, "entry-a-000000000000000000", "张三", keys=["wxid_member"])
    source = entity(store, "entry-b-000000000000000000", "小张", keys=["wxid_member"])
    point(store, "pt-20261201-abcdef123456", source.id)
    other = entity(store, "entry-c-000000000000000000", "李四")
    store.set_relations(
        SCOPE,
        other.id,
        [Relation(to=source.id, kind="朋友")],
    )

    store.merge(SCOPE, source.id, target.id, "重复")
    assert store.open(SCOPE, source.id).merged_into == target.id
    linked = store.open(SCOPE, "pt-20261201-abcdef123456")
    assert linked.entity_ids == [target.id]
    assert store.open(SCOPE, other.id).relations[0].to == target.id
