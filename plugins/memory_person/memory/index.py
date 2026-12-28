"""scope 级内存索引。

启动/首次查询时扫描一个 scope 的 markdown，建立：

- ``by_id``：id → Entry；
- ``by_key``：强标识（``wxid_*``、``*@chatroom``）→ id；
- ``by_name``：``type|归一化名称`` → id 列表；
- ``tokens``：token → id 集合（name/aliases/tags/summary/body 的倒排），
  只在首次访问时按需构建；lookup/candidates 路径不构建 bigram 倒排。

索引永远不是事实来源，删掉只会触发一次重建。检索的匹配与打分在
``search.py``；这里只提供候选和墓碑跳转。
"""

from __future__ import annotations

import unicodedata
from collections import defaultdict
from typing import Any

from .model import KIND_ENTITY, Entry

MAX_MERGE_HOPS = 8

_PUNCTUATION = "　「」《》“”‘’()（）【】[]\"'"


def normalize_text(value: str) -> str:
    """NFKC + 小写 + 去首尾空白；CJK 不分词。"""
    return unicodedata.normalize("NFKC", value or "").lower().strip()


def normalize_name(value: str) -> str:
    """名称归一化：大小写、全半角、空白和常见引号/括号都不参与区分。"""
    text = normalize_text(value)
    for character in _PUNCTUATION:
        text = text.replace(character, "")
    return "".join(text.split())


def normalize_key(value: str) -> str:
    return normalize_text(value)


def _cjk_runs(word: str) -> list[str]:
    runs: list[str] = []
    current: list[str] = []
    for character in word:
        if "一" <= character <= "鿿":
            current.append(character)
        elif current:
            runs.append("".join(current))
            current = []
    if current:
        runs.append("".join(current))
    return runs


def text_tokens(value: str) -> set[str]:
    """空白词 + CJK bigram，作为倒排表的 token。"""
    tokens: set[str] = set()
    normalized = normalize_text(value)
    for word in normalized.split():
        if not word:
            continue
        tokens.add(word)
        for run in _cjk_runs(word):
            if len(run) == 1:
                tokens.add(run)
            for index in range(len(run) - 1):
                tokens.add(run[index : index + 2])
    return tokens


def _entry_tokens(entry: Entry) -> set[str]:
    tokens: set[str] = set()
    for value in (
        entry.name,
        entry.summary,
        entry.content,
        entry.type,
        entry.kind,
        entry.id,
    ):
        tokens |= text_tokens(value)
    for value in (
        list(entry.aliases)
        + list(entry.tags)
        + list(entry.participants)
        + list(entry.keys)
    ):
        tokens |= text_tokens(value)
    return tokens


def name_key(entry_type: str, name: str) -> str:
    return f"{normalize_text(entry_type)}|{normalize_name(name)}"


class ScopeIndex:
    """一个 scope 的不可变快照。"""

    def __init__(self, entries: list[Entry]) -> None:
        self.by_id: dict[str, Entry] = {}
        self.by_key: dict[str, str] = {}
        self.by_name: dict[str, list[str]] = defaultdict(list)
        self._entries = [entry for entry in entries if entry.id]
        self._tokens: dict[str, set[str]] | None = None

        for entry in entries:
            if not entry.id:
                continue
            self.by_id[entry.id] = entry

        for entry in entries:
            if not entry.id or entry.kind != KIND_ENTITY or entry.merged_into:
                continue
            for key in entry.keys:
                normalized = normalize_key(key)
                if normalized and normalized not in self.by_key:
                    self.by_key[normalized] = entry.id
            self.by_name[name_key(entry.type, entry.name)].append(entry.id)

    @property
    def tokens(self) -> dict[str, set[str]]:
        """按需构建 token 倒排（lookup 路径不会触发）。"""
        if self._tokens is None:
            tokens: dict[str, set[str]] = defaultdict(set)
            for entry in self._entries:
                for token in _entry_tokens(entry):
                    tokens[token].add(entry.id)
            self._tokens = tokens
        return self._tokens

    def __len__(self) -> int:
        return len(self.by_id)

    def resolve(self, entry_id: str) -> Entry | None:
        """跟随 ``merged_into`` 墓碑，最多 8 跳；目标缺失或成环返回 None。"""
        current = entry_id
        seen: set[str] = set()
        for _ in range(MAX_MERGE_HOPS + 1):
            if not current or current in seen:
                return None
            seen.add(current)
            entry = self.by_id.get(current)
            if entry is None:
                return None
            if not entry.merged_into:
                return entry
            current = entry.merged_into
        return None

    # ---------- 写入链路用的查找与候选 ----------

    def active_entities(self) -> list[Entry]:
        result: list[Entry] = []
        for entry in self.by_id.values():
            if entry.kind != KIND_ENTITY or entry.merged_into or entry.archived:
                continue
            result.append(entry)
        return result

    def lookup_key(self, keys: list[str]) -> str | None:
        """任一强 key 命中的档案 ID；与 Go ``Index.LookupKey`` 一致。"""
        for key in keys or []:
            normalized = normalize_key(key)
            if normalized and normalized in self.by_key:
                return self.by_key[normalized]
        return None

    def lookup_name(self, entry_type: str, name: str) -> str | None:
        """同类型 + 归一化名称唯一命中才返回；同名多条交给消解器。"""
        ids = self.by_name.get(name_key(entry_type, name)) or []
        return ids[0] if len(ids) == 1 else None

    def candidates(
        self,
        entry_type: str,
        name: str,
        keys: list[str],
        terms: list[str],
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """按 120/80/60/40/20 评分阶梯给模型提供候选。"""
        typed = normalize_text(entry_type)
        normalized = normalize_name(name)
        key_set = {normalize_key(key) for key in keys or [] if normalize_key(key)}
        term_set = [
            normalize_name(term) for term in terms or [] if normalize_name(term)
        ]
        result: list[dict[str, Any]] = []
        for entry in self.active_entities():
            score = 0
            for key in entry.keys:
                if normalize_key(key) in key_set:
                    score = 120
                    break
            same_type = not typed or normalize_text(entry.type) == typed
            if score == 0 and same_type:
                entry_name = normalize_name(entry.name)
                if normalized and entry_name == normalized:
                    score = 80
                else:
                    if normalized and any(
                        normalize_name(alias) == normalized for alias in entry.aliases
                    ):
                        score = 60
                    if score == 0 and normalized and entry_name:
                        if entry_name in normalized or normalized in entry_name:
                            score = 40
            if score == 0 and same_type:
                for term in term_set:
                    entry_name = normalize_name(entry.name)
                    if entry_name and (term in entry_name or entry_name in term):
                        score = 40
                        break
                    if term in normalize_name(entry.summary):
                        score = 20
                        break
            if score == 0:
                continue
            result.append(
                {
                    "id": entry.id,
                    "type": entry.type,
                    "name": entry.name,
                    "aliases": list(entry.aliases),
                    "keys": list(entry.keys),
                    "summary": entry.summary,
                    "score": float(score),
                }
            )
        result.sort(key=lambda item: (-item["score"], item["id"]))
        if limit > 0:
            result = result[:limit]
        return result
