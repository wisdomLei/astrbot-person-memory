"""后端性能/缓存相关回归测试：ScopeIndex 惰性倒排、store 版本缓存、管理页缓存、
消息字节去重、LLM temperature 透传。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from memory import admin
from memory.index import ScopeIndex
from memory.llm import LLMClient
from memory.messages import MessageStore
from memory.model import KIND_ENTITY, Entry, WriteInput
from memory.store import MemoryStore

SCOPE = "123@chatroom"
UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)


def _entity(store: MemoryStore, entry_id: str = "ent-a", **kwargs) -> Entry:
    return store.write_memory(
        SCOPE,
        WriteInput(
            id=entry_id,
            kind=KIND_ENTITY,
            type=kwargs.get("type", "person"),
            name=kwargs.get("name", "张三"),
            summary=kwargs.get("summary", "喜欢香薰"),
            content=kwargs.get("content", "张三喜欢香薰。"),
            keys=kwargs.get("keys", ["wxid_zhangsan"]),
            aliases=kwargs.get("aliases", ["小张"]),
        ),
    )


def test_scope_index_tokens_are_built_lazily():
    entry = Entry(
        id="ent-a",
        kind="entity",
        type="person",
        name="张三",
        summary="喜欢香薰",
        content="张三喜欢香薰。",
        keys=["wxid_zhangsan"],
    )
    index = ScopeIndex([entry])
    assert index._tokens is None
    # lookup / candidates 路径不构建 bigram 倒排。
    assert index.lookup_name("person", "张三") == "ent-a"
    assert index.lookup_key(["wxid_zhangsan"]) == "ent-a"
    assert index.candidates("person", "张三", [], [], 5)
    assert index._tokens is None
    # 只有显式访问 tokens 才构建。
    assert "香薰" in index.tokens
    assert index._tokens is not None


def test_store_scope_index_cached_and_invalidated_on_write(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory")
    entry = _entity(store)
    first = store.scope_index(SCOPE)
    assert store.scope_index(SCOPE) is first
    assert first._tokens is None
    assert store.lookup_name(SCOPE, "person", "张三") == entry.id
    assert first._tokens is None

    _entity(store, content="更新后的正文")
    second = store.scope_index(SCOPE)
    assert second is not first
    assert store.get_entry(SCOPE, entry.id).content == "更新后的正文"


def test_store_cache_version_shared_between_instances(tmp_path: Path):
    root = tmp_path / "memory"
    writer = MemoryStore(root)
    reader = MemoryStore(root)
    entry = _entity(writer)
    before = reader.scope_index(SCOPE)
    assert reader.lookup_name(SCOPE, "person", "张三") == entry.id

    _entity(writer, summary="新摘要", content="新正文")
    after = reader.scope_index(SCOPE)
    assert after is not before
    assert reader.get_entry(SCOPE, entry.id).content == "新正文"


def test_get_entry_returns_copy_so_cache_is_not_mutated(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory")
    entry = _entity(store)
    fetched = store.get_entry(SCOPE, entry.id)
    fetched.content = "被调用方改坏"
    fetched.aliases.append("坏别名")
    assert store.get_entry(SCOPE, entry.id).content == "张三喜欢香薰。"
    assert "坏别名" not in store.get_entry(SCOPE, entry.id).aliases
    assert store.lookup_name(SCOPE, "person", "张三") == entry.id


def test_admin_list_and_graph_cache_invalidate_with_version(tmp_path: Path):
    store = MemoryStore(tmp_path / "memory")
    entry = _entity(store)
    first = admin.list_entries(store, SCOPE)
    first["entries"][0]["name"] = "被改坏"
    second = admin.list_entries(store, SCOPE)
    assert second["entries"][0]["name"] == "张三"

    _entity(store, summary="新摘要", content="新正文")
    third = admin.list_entries(store, SCOPE)
    assert third["entries"][0]["summary"] == "新摘要"

    graph1 = admin.graph_payload(store, SCOPE, now=BASE)
    graph1["scopes"].clear()
    graph2 = admin.graph_payload(store, SCOPE, now=BASE)
    assert len(graph2["scopes"]) == 1
    nodes_before = {node["id"]: node for node in graph2["scopes"][0]["nodes"]}
    node_id = next(key for key, value in nodes_before.items() if value.get("summary") == "新摘要")

    _entity(store, summary="更新后的摘要", content="更新后的正文")
    graph3 = admin.graph_payload(store, SCOPE, now=BASE)
    nodes_after = {node["id"]: node for node in graph3["scopes"][0]["nodes"]}
    assert nodes_after[node_id]["summary"] == "更新后的摘要"


def test_messages_bytes_size_dedupes_resolved_paths(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = Path("messages")
    store = MessageStore(root)
    store.append(
        SCOPE,
        {
            "at": "2026-12-01T10:00:00+00:00",
            "ts": 1764583200.0,
            "day": "2026-12-01",
            "scope": SCOPE,
            "sender_id": "wxid_member",
            "sender_name": "张三",
            "message_id": "m-1",
            "text": "你好",
        },
    )
    absolute = tmp_path / "messages"
    # root 是相对路径、fallback 是绝对路径，指向同一个文件：只计一次。
    duplicated = MessageStore(root, [absolute])
    single = MessageStore(absolute)
    assert duplicated.bytes_size(SCOPE) == single.bytes_size(SCOPE)
    assert single.bytes_size(SCOPE) > 0


class _NoTempProvider:
    def __init__(self):
        self.received: dict = {}

    async def text_chat(self, prompt, system_prompt, contexts):
        self.received = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "contexts": contexts,
        }
        return SimpleNamespace(completion_text="ok")


class _TempProvider:
    def __init__(self):
        self.temperature: float | None = None

    async def text_chat(self, prompt, system_prompt, contexts, temperature=0.0):
        self.temperature = temperature
        return SimpleNamespace(completion_text="ok")


class _Context:
    def __init__(self, provider):
        self.provider = provider

    async def get_using_provider_async(self, umo=None):
        return self.provider


def test_llm_ask_passes_temperature_only_when_provider_declares_it():
    settings = SimpleNamespace(digest_provider_id="")

    no_temp = _NoTempProvider()
    client = LLMClient(_Context(no_temp), settings)
    assert asyncio.run(client.ask("sys", "user", temperature=0.35)) == "ok"
    assert "temperature" not in no_temp.received

    with_temp = _TempProvider()
    client = LLMClient(_Context(with_temp), settings)
    assert asyncio.run(client.ask("sys", "user", temperature=0.35)) == "ok"
    assert with_temp.temperature == 0.35
