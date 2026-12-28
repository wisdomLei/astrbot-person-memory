"""事实清洗、分组、合并与摘要流水线。"""

from __future__ import annotations

import asyncio
import json
from datetime import date

from memory.config import load_settings
from memory.digest import (
    build_groups,
    combine_entities,
    compact_key,
    DigestEntity,
    DigestRunner,
    display_name,
    Group,
    merge_entities,
    process_facts,
)
from memory.dedupe import score_pair
from memory.extract import Fact, sanitize_facts
from memory.ids import stable_point_id
from memory.llm import LLMError
from memory.messages import MessageStore
from memory.model import Entry, WriteInput
from memory.state import StateStore
from memory.store import MemoryStore

SCOPE = "123@chatroom"
DAY = date(2026, 12, 1)


def record(text: str, *, sender_id="wxid_member", sender_name="张三", message_id="m-1", clock="10:00"):
    return {
        "at": f"2026-12-01T{clock}:00+00:00",
        "ts": 1764583200.0,
        "day": "2026-12-01",
        "scope": SCOPE,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
    }


class FakeLLM:
    """按 system prompt 里的任务名返回预设 JSON，并记录调用。"""

    def __init__(
        self,
        *,
        facts=None,
        links=None,
        consolidation=None,
        dedupe=None,
        relations=None,
        review=None,
        fail_first_facts=False,
    ):
        self.facts = facts or []
        self.links = links or {"links": []}
        self.consolidation = consolidation or {
            "create": True,
            "name": "张三",
            "aliases": [],
            "summary": "喜欢香薰",
            "content": "- 喜欢香薰",
            "tags": [],
            "participants": [],
        }
        self.dedupe = dedupe or {"groups": []}
        self.relations = relations or {"relations": []}
        self.review = review or {"verdict": "consistent", "confidence": 0.9}
        self.fail_first_facts = fail_first_facts
        self.calls: list[str] = []

    async def ask_json(self, system, user, *, scope="", timeout=0, temperature=0):
        if "抽取值得长期保留的原子事实" in system:
            self.calls.append("facts")
            if self.fail_first_facts:
                self.fail_first_facts = False
                raise LLMError("暂时失败", retryable=False)
            return {"points": self.facts}
        if "实体消解器" in system:
            self.calls.append("resolve")
            return self.links
        if "长期记忆档案整理器" in system:
            self.calls.append("consolidation")
            return self.consolidation
        if "去重器" in system:
            self.calls.append("dedupe")
            return self.dedupe
        if "关系整理器" in system:
            self.calls.append("relations")
            return self.relations
        if "复核员" in system:
            self.calls.append("review")
            return self.review
        raise AssertionError("未知提示词")


def make_runner(tmp_path, llm, *, facts=None):
    store = MemoryStore(tmp_path / "memory")
    messages = MessageStore(tmp_path / "messages")
    state = StateStore(tmp_path / "state.json")
    state.bootstrap([SCOPE])
    settings = load_settings({}, tmp_path)
    return store, messages, state, DigestRunner(store, messages, state, llm, settings)


def test_sanitize_facts_drops_invalid_and_caps():
    raw = {
        "points": [
            {"type": "person", "subject": "张三", "subject_id": "wxid_member", "summary": "喜欢香薰", "content": "原话"},
            {"type": "bogus", "subject": "李四", "summary": "x", "content": "y"},
            {"type": "person", "subject": "", "summary": "无主体", "content": "z"},
            {"type": "person", "subject": "王五", "summary": "空正文"},
        ]
    }
    facts = sanitize_facts(raw)
    assert len(facts) == 2
    assert facts[0].subject == "张三"
    assert facts[0].subject_id == "wxid_member"
    assert [fact.subject for fact in facts] == ["张三", "王五"]


def test_process_facts_filters_nickname_and_fixes_owner():
    facts = [
        Fact(type="person", subject="张三", subject_id="wxid_member", summary="2026-01-01 喜欢香薰", content="原话"),
        Fact(type="person", subject="减肥中", subject_id="wxid_member", summary="昵称写着减肥中", content="短"),
        Fact(type="person", subject="华为电视", subject_id="wxid_member", summary="画质不错", content="华为电视画质不错"),
        Fact(type="item", subject="华为电视", summary="群里讨论电视", content="讨论"),
        Fact(type="person", subject="张三", summary="重复事实", content="重复"),
    ]
    by_id = {"wxid_member": ["张三"]}
    by_name = {"张三": ["wxid_member"]}
    processed, stats = process_facts(facts, by_id, by_name, {})
    assert stats["raw"] == 5
    assert stats["nickname"] == 1
    # 非人物名称不会被当成新人物；同名事实归到唯一 wxid。
    assert processed[0].summary == "喜欢香薰"
    assert all(fact.subject != "减肥中" for fact in processed)
    assert processed[1].type == "item"
    assert processed[1].subject_id == ""
    renamed = next(fact for fact in processed if fact.summary == "重复事实")
    assert renamed.subject_id == "wxid_member"
    assert stats["duplicate"] >= 0


def test_build_groups_and_display_name():
    facts = [
        Fact(type="person", subject="张三", subject_id="wxid_member", summary="a", content="a", batch=0),
        Fact(type="person", subject="小张", subject_id="wxid_member", summary="b", content="b", batch=1),
        Fact(type="person", subject="张三", subject_id="wxid_member", summary="c", content="c", batch=2),
        Fact(type="event", subject="香薰讨论", summary="d", content="d", batch=0),
    ]
    groups = build_groups(facts)
    person = next(group for group in groups if group.type == "person")
    # 别名去重后计数相同，按字典序取显示名。
    assert person.name == "小张"
    assert "张三" in person.aliases
    assert "wxid_member" in person.keys
    assert len(person.facts) == 3


def test_merge_entities_respects_conflicting_wxid():
    first = DigestEntity(create=True, type="person", name="张三", subject_id="wxid_member", content="a")
    second = DigestEntity(create=True, type="person", name="张三", subject_id="wxid_other", content="b")
    merged, count = merge_entities([first, second])
    assert count == 0
    assert len(merged) == 2


def test_merge_entities_combines_same_subject():
    first = DigestEntity(create=True, type="person", name="张三", subject_id="wxid_member", content="短", facts=1)
    second = DigestEntity(
        create=True,
        type="person",
        name="小张",
        subject_id="wxid_member",
        aliases=["张三"],
        content="更长的正文",
        facts=2,
    )
    merged, count = merge_entities([first, second])
    assert count == 1
    assert len(merged) == 1
    assert merged[0].facts == 3
    assert "更长的正文" in merged[0].content


def test_score_pair_rejects_conflicting_person_keys():
    left = Entry(id="a", kind="entity", type="person", name="张三", keys=["wxid_member"])
    right = Entry(id="b", kind="entity", type="person", name="张三", keys=["wxid_other"])
    assert score_pair(left, right) == (0.0, [])


def test_digest_pipeline_writes_entity_point_and_marker(tmp_path):
    facts = [
        {
            "type": "person",
            "subject": "张三",
            "subject_id": "wxid_member",
            "summary": "喜欢香薰",
            "content": "张三说他自己喜欢香薰。",
            "participants": ["张三（wxid_member）"],
            "durable": True,
        }
    ]
    llm = FakeLLM(facts=facts)
    store, messages, state, runner = make_runner(tmp_path, llm)
    messages.append(SCOPE, record("我喜欢香薰"))

    results = asyncio.run(runner.run_day(DAY))
    assert len(results) == 1
    assert results[0]["status"] == "done"
    assert results[0]["written"] == 2

    entities = store.archives(SCOPE)
    assert len(entities) == 1
    entity = entities[0]
    assert entity.type == "person"
    assert entity.name == "张三"
    assert "wxid_member" in entity.aliases
    assert store.extracted(SCOPE, DAY) is True

    points = [entry for entry in store.list_entries(SCOPE) if entry.kind == "point"]
    assert len(points) == 1
    assert points[0].id == stable_point_id(DAY, SCOPE, "\x00".join(["person", "张三", "喜欢香薰", "张三说他自己喜欢香薰。"]))
    assert points[0].entity_ids == [entity.id]
    assert points[0].content.startswith("张三说")
    assert points[0].evidence == 0

    # 已标记的天不重复跑；forced 重跑产生 revision，但 point ID 稳定不重复。
    assert asyncio.run(runner.run_day(DAY)) == []
    results = asyncio.run(runner.run_day(DAY, force=True))
    assert results[0]["status"] == "done"
    points = [entry for entry in store.list_entries(SCOPE) if entry.kind == "point"]
    assert len(points) == 1
    assert len(store.archives(SCOPE)) == 1
    assert store.revisions(SCOPE, entity.id)


def test_digest_incomplete_extraction_leaves_day_unmarked(tmp_path):
    llm = FakeLLM(facts=[], fail_first_facts=True)
    store, messages, _, runner = make_runner(tmp_path, llm)
    messages.append(SCOPE, record("一句话"))
    results = asyncio.run(runner.run_day(DAY))
    assert results[0]["status"] == "extraction_failed"
    assert not store.extracted(SCOPE, DAY)
    assert store.list_entries(SCOPE) == []


def test_digest_skips_scope_without_opt_in(tmp_path):
    llm = FakeLLM()
    store = MemoryStore(tmp_path / "memory")
    messages = MessageStore(tmp_path / "messages")
    state = StateStore(tmp_path / "state.json")  # 不 bootstrap，保持 opt-in
    messages.append(SCOPE, record("你好"))
    runner = DigestRunner(store, messages, state, llm, load_settings({}, tmp_path))
    assert asyncio.run(runner.run_day(DAY)) == []
    assert llm.calls == []


def test_digest_enabled_scopes_follow_state_toggle(tmp_path):
    store = MemoryStore(tmp_path / "memory")
    messages = MessageStore(tmp_path / "messages")
    state = StateStore(tmp_path / "state.json")
    state.bootstrap([SCOPE])
    runner = DigestRunner(store, messages, state, FakeLLM(), load_settings({}, tmp_path))
    assert SCOPE in runner.enabled_scopes()
    state.set_enabled(SCOPE, False)
    assert SCOPE not in runner.enabled_scopes()


def test_digest_relation_edge_written(tmp_path):
    facts = [
        {
            "type": "person",
            "subject": "张三",
            "subject_id": "wxid_member",
            "summary": "和(customer)是朋友",
            "content": "张三说李四是他的朋友。",
            "durable": True,
        }
    ]
    # 预置另一个档案，让关系阶段有两个端点。
    store = MemoryStore(tmp_path / "memory")
    store.write_memory(
        SCOPE,
        WriteInput(
            id="friend-entry-0000000000000000",
            kind="entity",
            type="person",
            name="李四",
            aliases=["wxid_friend"],
            keys=["wxid_friend"],
            summary="张三的朋友",
            content="李四住在附近。",
        ),
    )
    messages = MessageStore(tmp_path / "messages")
    messages.append(SCOPE, record("张三说李四是他的朋友"))
    state = StateStore(tmp_path / "state.json")
    state.bootstrap([SCOPE])
    llm = FakeLLM(
        facts=facts,
        relations={
            "relations": [
                {
                    "from": "张三",
                    "from_id": "wxid_member",
                    "to": "李四",
                    "to_id": "wxid_friend",
                    "kind": "朋友",
                    "note": "李四是他的朋友",
                }
            ]
        },
    )
    runner = DigestRunner(store, messages, state, llm, load_settings({}, tmp_path))
    results = asyncio.run(runner.run_day(DAY))
    assert results[0]["status"] == "done"
    zhang = next(entry for entry in store.archives(SCOPE) if entry.name == "张三")
    li = next(entry for entry in store.archives(SCOPE) if entry.name == "李四")
    assert any(relation.to == li.id and relation.kind == "朋友" for relation in zhang.relations)


def test_combine_entities_absorbs_existing_and_merged_ids():
    existing_x = Entry(id="ent-x", kind="entity", type="person", name="X")
    existing_y = Entry(id="ent-y", kind="entity", type="person", name="Y")
    first = DigestEntity(
        create=True,
        type="person",
        name="张三",
        content="短",
        facts=1,
        resolved_id="ent-a",
        existing=[existing_x],
        merged_ids=["ent-old"],
    )
    second = DigestEntity(
        create=True,
        type="person",
        name="小张",
        content="更长的正文",
        facts=2,
        resolved_id="ent-b",
        existing=[existing_x, existing_y],
        merged_ids=["ent-z"],
    )
    combined = combine_entities([first, second])
    assert combined.resolved_id == "ent-a"
    assert [item.id for item in combined.existing] == ["ent-x", "ent-y"]
    assert "ent-b" in combined.merged_ids
    assert "ent-old" in combined.merged_ids
    assert "ent-z" in combined.merged_ids
    assert "ent-a" not in combined.merged_ids


def test_event_dedupe_absorbs_existing_and_merged_ids(tmp_path):
    existing_x = Entry(id="ent-x", kind="entity", type="event", name="X")
    existing_y = Entry(id="ent-y", kind="entity", type="event", name="Y")
    first = DigestEntity(
        create=True,
        type="event",
        name="事件 A",
        content="经过 A",
        facts=1,
        resolved_id="ent-a",
        existing=[existing_x],
    )
    second = DigestEntity(
        create=True,
        type="event",
        name="事件 B",
        content="更详细的经过 B",
        facts=2,
        resolved_id="ent-b",
        existing=[existing_x, existing_y],
        merged_ids=["ent-z"],
    )
    llm = FakeLLM(dedupe={"groups": [[0, 1]]})
    store = MemoryStore(tmp_path / "memory")
    runner = DigestRunner(
        store,
        MessageStore(tmp_path / "messages"),
        StateStore(tmp_path / "state.json"),
        llm,
        load_settings({}, tmp_path),
    )
    result = asyncio.run(runner._dedupe_entities(SCOPE, "events", [first, second]))
    assert len(result) == 1
    kept = result[0]
    assert kept.resolved_id == "ent-a"
    assert [item.id for item in kept.existing] == ["ent-x", "ent-y"]
    assert "ent-b" in kept.merged_ids
    assert "ent-z" in kept.merged_ids
    assert kept.content == "更详细的经过 B"
    assert "事件 B" in kept.aliases


def test_dedupe_pass_respects_backup_keep_zero_and_runs_off_loop(tmp_path, monkeypatch):
    import threading

    import memory.digest as digest_module

    captured: dict = {}
    main_thread = threading.current_thread()

    def fake_auto_merge(store, scope, *, auto_merge_score=0.9, backup_keep=10, now=None):
        captured["backup_keep"] = backup_keep
        captured["thread"] = threading.current_thread()
        return []

    monkeypatch.setattr(digest_module, "auto_merge_scope", fake_auto_merge)
    store = MemoryStore(tmp_path / "memory")
    state = StateStore(tmp_path / "state.json")
    state.bootstrap([SCOPE])
    runner = DigestRunner(
        store,
        MessageStore(tmp_path / "messages"),
        state,
        FakeLLM(),
        load_settings({"backup_keep": 0}, tmp_path),
    )
    assert asyncio.run(runner.dedupe_pass()) == []
    # backup_keep=0 表示不清理，不能被 `or 10` 改回 10。
    assert captured["backup_keep"] == 0
    # 同步文件 IO 在线程池执行，不阻塞事件循环。
    assert captured["thread"] is not main_thread
