"""digest 防混合加固回归：强 key 归属、挂档匹配、写入清洗与别名过滤。"""

from __future__ import annotations

import asyncio
import logging
from datetime import date

from memory.config import load_settings
from memory.digest import (
    DigestEntity,
    DigestRunner,
    Group,
    _find_existing,
    apply_entity,
    attach_existing,
    merge_entities,
)
from memory.messages import MessageStore
from memory.model import Entry, WriteInput
from memory.resolve import group_keys
from memory.state import StateStore
from memory.store import MemoryStore

SCOPE = "123@chatroom"


# ---------- A. group_keys ----------


def test_group_keys_person_does_not_promote_alias_wxids():
    group = Group(
        type="person",
        name="张三",
        subject_id="wxid_member",
        aliases=["小张", "wxid_other", "wechat:default/wxid_other"],
    )
    assert group_keys(group) == ["wxid_member"]

    same = Group(
        type="person",
        name="wxid_member",
        subject_id="wxid_member",
        aliases=["wxid_member", "wxid_other"],
    )
    assert group_keys(same) == ["wxid_member"]

    anonymous = Group(type="person", name="张三", aliases=["wxid_other"])
    assert group_keys(anonymous) == []


def test_group_keys_non_person_keeps_alias_strong_keys():
    topic = Group(type="topic", name="机器人", aliases=["wxid_bot", "123@chatroom"])
    assert group_keys(topic) == ["wxid_bot", "123@chatroom"]


# ---------- B. _find_existing / attach_existing ----------


def test_attach_existing_without_subject_id_skips_keyed_person():
    keyed = Entry(
        id="ent-1",
        kind="entity",
        type="person",
        name="张三",
        keys=["wxid_other"],
        aliases=["wxid_other"],
    )
    group = Group(type="person", name="张三")
    assert _find_existing(group, [keyed]) is None
    assert attach_existing([group], [keyed]) == 0
    assert group.existing is None
    assert group.subject_id == ""


def test_attach_existing_rejects_resolved_id_with_conflicting_wxid():
    keyed = Entry(
        id="ent-1",
        kind="entity",
        type="person",
        name="张三",
        keys=["wxid_other"],
    )
    group = Group(
        type="person",
        name="张三",
        subject_id="wxid_member",
        resolved_id="ent-1",
    )
    assert attach_existing([group], [keyed]) == 0
    assert group.existing is None


def test_find_existing_without_subject_id_prefers_empty_keys():
    legacy = Entry(
        id="ent-a",
        kind="entity",
        type="person",
        name="李四",
        keys=["legacy"],
    )
    empty = Entry(id="ent-b", kind="entity", type="person", name="李四", keys=[])
    group = Group(type="person", name="李四")
    assert _find_existing(group, [legacy, empty]) is empty


def test_find_existing_matches_subject_id_exactly_and_keyless_by_name():
    zhang = Entry(
        id="ent-zhang",
        kind="entity",
        type="person",
        name="张三",
        keys=["wxid_member"],
    )
    other = Entry(
        id="ent-other",
        kind="entity",
        type="person",
        name="张三",
        keys=["wxid_other"],
    )
    group = Group(type="person", name="张三", subject_id="wxid_member")
    assert _find_existing(group, [other, zhang]) is zhang
    assert _find_existing(
        Group(type="person", name="张三", subject_id="wxid_third"), [other, zhang]
    ) is None

    alias_entry = Entry(
        id="ent-alias",
        kind="entity",
        type="person",
        name="阿三",
        aliases=["wxid_alias"],
    )
    alias_group = Group(type="person", name="阿三", subject_id="wxid_alias")
    assert _find_existing(alias_group, [alias_entry]) is alias_entry

    keyless = Entry(id="ent-keyless", kind="entity", type="person", name="李四", keys=[])
    keyless_group = Group(type="person", name="李四")
    assert _find_existing(keyless_group, [zhang, keyless]) is keyless
    assert attach_existing([keyless_group], [zhang, keyless]) == 1
    assert keyless_group.existing is keyless
    assert keyless_group.subject_id == ""


def test_find_existing_non_person_by_name_unchanged():
    event = Entry(
        id="ent-event",
        kind="entity",
        type="event",
        name="香薰讨论",
        keys=["123@chatroom"],
    )
    group = Group(type="event", name="香薰讨论")
    assert _find_existing(group, [event]) is event


def test_numeric_subject_id_matches_person_by_alias_exactly():
    existing = Entry(
        id="ent-qq",
        kind="entity",
        type="person",
        name="QQ用户",
        aliases=["912619889", "另一个昵称"],
        keys=[],
    )
    group = Group(type="person", name="QQ用户", subject_id="912619889")
    assert _find_existing(group, [existing]) is existing
    assert attach_existing([group], [existing]) == 1
    assert group.existing is existing
    assert group.subject_id == "912619889"
    entity = apply_entity(
        group,
        {
            "create": True,
            "name": "QQ用户",
            "aliases": [],
            "summary": "s",
            "content": "c",
        },
        {},
    )
    assert entity.keys == []
    assert "912619889" in entity.aliases

    resolved = Group(
        type="person",
        name="QQ用户",
        subject_id="912619889",
        resolved_id="ent-qq",
    )
    assert attach_existing([resolved], [existing]) == 1
    assert resolved.existing is existing


class _QQDigestLLM:
    async def ask_json(self, system, user, *, scope="", timeout=0, temperature=0):
        if "抽取值得长期保留的原子事实" in system:
            return {
                "points": [
                    {
                        "type": "person",
                        "subject": "QQ用户",
                        "subject_id": "912619889",
                        "summary": "喜欢猫",
                        "content": "QQ用户说喜欢猫。",
                        "durable": True,
                    }
                ]
            }
        if "实体消解器" in system:
            return {
                "links": [
                    {
                        "fact_id": "g0",
                        "entity_id": "ent-qq",
                        "confidence": 0.9,
                        "reason": "同一个人",
                    }
                ]
            }
        if "长期记忆档案整理器" in system:
            return {
                "create": True,
                "name": "QQ用户",
                "aliases": [],
                "summary": "喜欢猫",
                "content": "- 喜欢猫",
                "tags": [],
                "participants": [],
            }
        if "去重器" in system:
            return {"groups": []}
        if "关系整理器" in system:
            return {"relations": []}
        return {"verdict": "consistent", "confidence": 0.9}


def test_digest_numeric_subject_id_reuses_existing_person(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    store.write_memory(
        SCOPE,
        WriteInput(
            id="ent-qq",
            kind="entity",
            type="person",
            name="QQ用户",
            aliases=["912619889"],
            keys=[],
            summary="旧摘要",
            content="旧正文",
        ),
    )
    messages = MessageStore(tmp_path / "messages")
    messages.append(
        SCOPE,
        {
            "at": "2026-12-01T10:00:00+00:00",
            "ts": 1764583200.0,
            "day": "2026-12-01",
            "scope": SCOPE,
            "sender_id": "912619889",
            "sender_name": "QQ用户",
            "message_id": "m-1",
            "text": "我喜欢猫",
            "direction": "in",
            "at_bot": False,
            "types": ["text"],
        },
    )
    state = StateStore(tmp_path / "state.json")
    state.bootstrap([SCOPE])
    runner = DigestRunner(
        store, messages, state, _QQDigestLLM(), load_settings({}, tmp_path)
    )
    results = asyncio.run(runner.run_day(date(2026, 12, 1)))
    assert results[0]["status"] == "done"
    assert results[0]["existing"] == 1
    archives = store.archives(SCOPE)
    assert len(archives) == 1
    assert archives[0].id == "ent-qq"
    assert archives[0].keys == []
    assert "912619889" in archives[0].aliases


# ---------- C. 写入清洗 ----------


def test_write_memory_person_keeps_existing_wxid_and_drops_conflicting(tmp_path, caplog):
    store = MemoryStore(tmp_path / "memory")
    store.write_memory(
        SCOPE,
        WriteInput(
            id="ent-person",
            kind="entity",
            type="person",
            name="张三",
            keys=["wxid_a"],
            aliases=["小张", "wxid_a"],
            summary="s",
            content="c",
        ),
    )
    with caplog.at_level(logging.WARNING, logger="memory_person.store"):
        updated = store.write_memory(
            SCOPE,
            WriteInput(
                id="ent-person",
                kind="entity",
                type="person",
                name="张三",
                keys=["wxid_b"],
                aliases=["wxid_b", "wechat:default/wxid_b", "别人"],
                summary="s2",
                content="c2",
            ),
        )
    assert updated.keys == ["wxid_a"]
    assert "wxid_b" not in updated.keys
    assert "wxid_b" not in updated.aliases
    assert "wechat:default/wxid_b" not in updated.aliases
    assert "wxid_a" in updated.aliases
    assert any("冲突" in record.message for record in caplog.records)


def test_write_memory_new_person_keeps_single_strong_key(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    entry = store.write_memory(
        SCOPE,
        WriteInput(
            id="ent-new",
            kind="entity",
            type="person",
            name="李四",
            keys=["wxid_a", "wxid_b"],
            aliases=["wxid_b", "小四", "wechat:default/wxid_c"],
            summary="s",
            content="c",
        ),
    )
    assert entry.keys == ["wxid_a"]
    assert entry.aliases == ["小四"]


def test_merge_entities_sanitizes_person_keys_and_aliases():
    first = DigestEntity(
        create=True,
        type="person",
        name="张三",
        subject_id="wxid_member",
        keys=["wxid_member", "wxid_other"],
        aliases=["wxid_other", "wechat:default/wxid_other", "小张"],
        content="a",
        facts=1,
    )
    merged, _ = merge_entities([first])
    assert merged[0].keys == ["wxid_member"]
    assert "wxid_other" not in merged[0].aliases
    assert "wechat:default/wxid_other" not in merged[0].aliases
    assert "小张" in merged[0].aliases


# ---------- C/E. 别名过滤 ----------


def test_person_aliases_filter_prefixed_and_foreign_wxid():
    group = Group(
        type="person",
        name="张三",
        subject_id="wxid_member",
        aliases=["小张", "wxid_other", "wechat:default/wxid_other"],
        keys=["wxid_member"],
    )
    entity = apply_entity(
        group,
        {
            "create": True,
            "name": "张三",
            "aliases": ["小张", "wxid_other", "wechat:default/wxid_other", "wxid_member"],
            "summary": "s",
            "content": "c",
        },
        {},
    )
    assert entity.keys == ["wxid_member"]
    assert "小张" in entity.aliases
    assert "wxid_member" in entity.aliases
    assert "wxid_other" not in entity.aliases
    assert "wechat:default/wxid_other" not in entity.aliases


def test_attach_existing_filters_foreign_aliases():
    existing = Entry(
        id="ent-1",
        kind="entity",
        type="person",
        name="张三",
        keys=["wxid_member"],
        aliases=["小张", "wxid_other", "wechat:default/wxid_other"],
    )
    group = Group(type="person", name="张三", subject_id="wxid_member")
    assert attach_existing([group], [existing]) == 1
    assert group.existing is existing
    assert "小张" in group.aliases
    assert "wxid_other" not in group.aliases
    assert "wechat:default/wxid_other" not in group.aliases


# ---------- D. 防御性日志 ----------


def test_digest_warns_on_multiple_person_strong_keys(tmp_path, caplog):
    runner = DigestRunner(None, None, None, None, load_settings({}, tmp_path))
    with caplog.at_level(logging.WARNING, logger="memory_person.digest"):
        runner._warn_conflicting_person_keys(
            SCOPE, "ent-1", "张三", ["wxid_a", "wxid_b"]
        )
    assert any(
        "multiple strong keys" in record.message
        and SCOPE in record.getMessage()
        and "ent-1" in record.getMessage()
        and "张三" in record.getMessage()
        for record in caplog.records
    )
