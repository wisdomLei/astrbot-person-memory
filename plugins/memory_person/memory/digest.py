"""每日摘要 Stage 1→3 的编排。

流程移植自作者本人的 wx-bot：

1. 当天消息分批抽成原子事实（Stage 1）；
2. 过滤昵称噪音、重复事实、错误归属；
3. 按主体分组，附加 related 主体；
4. 强 key + 模型消解挂到已有档案；
5. 按主体并发 3 路重写档案（只接受模型返回的 name/别名，ID 由 host 决定）；
6. 同日事件/对象去重；
7. union-find 合并同义档案；
8. 先写实体并合并被吸收档案，全部成功后才写 L3 记忆点；
9. 关系边。

所有覆盖写先存 revision；合并前由调用方备份。任何阶段失败都不写半成品：
未完成的天不写天标记，下次启动补跑（point ID 稳定，重跑是覆盖）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from . import prompts
from .dedupe import auto_merge_scope
from .extract import EXTRACTION_BATCH, EXTRACTION_BUDGET, Fact, extract_day
from .ids import new_id
from .model import (
    KIND_ENTITY,
    KIND_POINT,
    WriteInput,
    clean_list,
    limit_runes,
)
from .resolve import group_keys, is_prefixed_wxid, is_strong_key, resolve_groups
from .store import EntityLimitError

DIGEST_WORKERS = 3
DIGEST_FACTS_PER_GROUP = 60
DIGEST_MAX_GROUPS = 120
DIGEST_STAGE_BUDGET = 90 * 60
DIGEST_CONSOLIDATE_BUDGET = 7 * 60
DIGEST_DEDUPE_BUDGET = 7 * 60
CONSOLIDATE_ATTEMPTS = 3
CONSOLIDATE_RETRY_DELAY = 10.0

_NICKNAME_PATTERN = re.compile(r"群昵称|昵称显示|昵称中标注|昵称含|昵称写着")
_BRACKET_PATTERN = re.compile(r"[（(][^）)]*[）)]")
_DATE_PREFIX_PATTERN = re.compile(r"^20\d{2}[-/.年][0-9xX]{1,2}[-/.月][0-9xX]{1,2}日?[ \t]*")
_PUNCTUATION = "，。！？、；：“”‘’（）()【】[]…·—-,.!?;:'\"`~@#$%^&*+=|\\/<>"


@dataclass
class Group:
    type: str = ""
    name: str = ""
    subject_id: str = ""
    aliases: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    participants: list[str] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    existing: Any = None
    resolved_id: str = ""
    link_confidence: float = 0.0
    link_reason: str = ""


@dataclass
class DigestEntity:
    create: bool = False
    type: str = ""
    name: str = ""
    subject_id: str = ""
    summary: str = ""
    content: str = ""
    aliases: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    participants: list[str] = field(default_factory=list)
    keys: list[str] = field(default_factory=list)
    resolved_id: str = ""
    facts: int = 0
    reason: str = ""
    merged_ids: list[str] = field(default_factory=list)
    existing: list[Any] = field(default_factory=list)


# ---------------------------------------------------------------- 清洗工具


def normalize(value: str) -> str:
    return " ".join((value or "").strip().lower().split())


def compact_key(value: str) -> str:
    value = _BRACKET_PATTERN.sub("", (value or "").strip())
    result: list[str] = []
    for character in value.lower():
        if character.isspace() or character in _PUNCTUATION:
            continue
        result.append(character)
    return "".join(result)


def add_unique(values: list[str], value: str) -> list[str]:
    value = (value or "").strip()
    if not value or value in values:
        return values
    return values + [value]


def merge_list(values: list[str], extra: list[str]) -> list[str]:
    result = list(values)
    for value in extra or []:
        result = add_unique(result, value)
    return result


def remove_string(values: list[str], target: str) -> list[str]:
    return [value for value in values if value != target]


def sender_names(records: list[dict[str, Any]]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    by_id: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    for record in records:
        name = str(record.get("sender_name") or "").strip()
        sender = str(record.get("sender_id") or "").strip()
        if not name or not sender:
            continue
        by_id[sender] = add_unique(by_id.get(sender, []), name)
        by_name[name] = add_unique(by_name.get(name, []), sender)
    return by_id, by_name


def _name_used_by(names: list[str], subject: str) -> bool:
    if not names:
        return True
    key = compact_key(subject)
    return any(compact_key(name) == key for name in names)


def _nickname_only(fact: Fact) -> bool:
    if fact.type != "person":
        return False
    if not _NICKNAME_PATTERN.search(fact.summary + "\n" + fact.content):
        return False
    return len(fact.content) < 300


def _dedupe_key(fact: Fact) -> str:
    subject = (fact.subject_id or "").strip()
    if fact.type != "person" or not subject:
        subject = compact_key(fact.subject)
    summary = compact_key(fact.summary)
    limit = 60
    if not summary:
        summary = compact_key(fact.content)
        limit = 200
    return fact.type + "|" + subject + "|" + summary[:limit]


def process_facts(
    facts: list[Fact],
    by_id: dict[str, list[str]],
    by_name: dict[str, list[str]],
    members: dict[str, list[str]],
) -> tuple[list[Fact], dict[str, int]]:
    """昵称噪音过滤 + 重复合并 + 归属修正。"""
    stats = {"raw": len(facts), "nickname": 0, "duplicate": 0}
    for member_id, names in members.items():
        for name in names:
            by_id[member_id] = add_unique(by_id.get(member_id, []), name)
            by_name[name] = add_unique(by_name.get(name, []), member_id)

    non_person_names: dict[str, str] = {}
    for fact in facts:
        if fact.type != "person":
            key = compact_key(fact.subject)
            if key:
                non_person_names[key] = fact.type
    owner: dict[str, str] = {}
    for name, ids in by_name.items():
        if len(ids) == 1:
            owner[compact_key(name)] = ids[0]

    result: list[Fact] = []
    seen: dict[str, int] = {}
    for fact in facts:
        fact.summary = _DATE_PREFIX_PATTERN.sub("", (fact.summary or "").strip()).strip()
        fact.content = _DATE_PREFIX_PATTERN.sub("", (fact.content or "").strip()).strip()
        key = compact_key(fact.subject)
        if fact.type == "person":
            if fact.subject_id and not _name_used_by(by_id.get(fact.subject_id, []), fact.subject):
                if key in non_person_names:
                    fact.type = non_person_names[key]
                    fact.subject_id = ""
            if key in owner and fact.subject_id != owner[key]:
                fact.subject_id = owner[key]

        if _nickname_only(fact):
            stats["nickname"] += 1
            continue
        dedupe = _dedupe_key(fact)
        if dedupe in seen:
            if fact.durable and not result[seen[dedupe]].durable:
                result[seen[dedupe]].durable = True
            stats["duplicate"] += 1
            continue
        seen[dedupe] = len(result)
        result.append(fact)
    return result, stats


# ---------------------------------------------------------------- 分组


def group_key(fact: Fact) -> str:
    subject = normalize(fact.subject)
    if not subject:
        return ""
    if fact.type == "person" and fact.subject_id:
        return "person|" + fact.subject_id.strip()
    return fact.type + "|" + subject


def display_name(group: Group) -> str:
    counts: dict[str, int] = {}
    for alias in group.aliases:
        counts[alias] = counts.get(alias, 0) + 1
    best = group.name
    best_count = -1
    for name, count in counts.items():
        if count > best_count or (count == best_count and name < best):
            best, best_count = name, count
    return best


def build_groups(facts: list[Fact]) -> list[Group]:
    by_key: dict[str, Group] = {}
    for fact in facts:
        key = group_key(fact)
        if not key:
            continue
        group = by_key.get(key)
        if group is None:
            group = Group(type=fact.type, name=fact.subject)
            by_key[key] = group
        if fact.type == "person" and fact.subject_id:
            group.subject_id = fact.subject_id
        group.aliases = add_unique(group.aliases, fact.subject)
        group.participants = merge_list(group.participants, fact.participants)
        group.facts.append(fact)

    for fact in facts:
        for related in fact.related:
            name = (related.get("subject") or "").strip()
            entry_type = (related.get("type") or "").strip().lower()
            if not name or not entry_type:
                continue
            if entry_type == fact.type and compact_key(name) == compact_key(fact.subject):
                continue
            subject_id = (related.get("subject_id") or "").strip()
            key = entry_type + "|" + normalize(name)
            if entry_type == "person" and subject_id:
                key = "person|" + subject_id
            group = by_key.get(key)
            if group is None:
                group = Group(type=entry_type, name=name)
                by_key[key] = group
            if entry_type == "person" and subject_id:
                group.subject_id = subject_id
            group.aliases = add_unique(group.aliases, name)
            group.facts.append(fact)

    groups: list[Group] = []
    for group in by_key.values():
        group.name = display_name(group)
        group.aliases = remove_string(group.aliases, group.name)
        group.keys = group_keys(group)
        group.facts.sort(key=lambda fact: fact.batch)
        if len(group.facts) > DIGEST_FACTS_PER_GROUP:
            group.facts = group.facts[-DIGEST_FACTS_PER_GROUP:]
        groups.append(group)
    groups.sort(key=lambda group: (group.type, group.name))
    return groups


# ---------------------------------------------------------------- 挂已有档案


def archive_subject_id(entry: Any) -> str:
    for key in entry.keys:
        if is_strong_key(key):
            return key.strip()
    for alias in entry.aliases:
        if alias.strip().lower().startswith("wxid_"):
            return alias.strip()
    return ""


def _person_matches_subject_id(entry: Any, subject_id: str) -> bool:
    subject = (subject_id or "").strip().casefold()
    if not subject:
        return False
    for value in list(entry.keys) + list(entry.aliases):
        text = (value or "").strip()
        if text and text.casefold() == subject:
            return True
    return False


def _entry_has_no_strong_key(entry: Any) -> bool:
    if archive_subject_id(entry):
        return False
    return not any(is_strong_key(key) for key in entry.keys)


def _existing_allowed(group: Group, existing: Any) -> bool:
    if group.type != "person":
        return True
    if existing.type != "person":
        return False
    if (group.subject_id or "").strip():
        return _person_matches_subject_id(existing, group.subject_id)
    return _entry_has_no_strong_key(existing)


def _find_existing(group: Group, entries: list[Any]) -> Any:
    if group.type == "person":
        if (group.subject_id or "").strip():
            for entry in entries:
                if entry.type != "person":
                    continue
                if _person_matches_subject_id(entry, group.subject_id):
                    return entry
            return None
        keys = {
            compact_key(name)
            for name in [group.name] + list(group.aliases)
            if compact_key(name)
        }
        candidates = [
            entry
            for entry in entries
            if entry.type == "person" and _entry_has_no_strong_key(entry)
        ]
        # 同名多个候选时优先 keys 为空的实体。
        candidates.sort(key=lambda entry: (1 if entry.keys else 0, entry.id))
        for entry in candidates:
            if compact_key(entry.name) in keys:
                return entry
        for entry in candidates:
            if any(compact_key(alias) in keys for alias in entry.aliases):
                return entry
        return None

    keys = {
        compact_key(name)
        for name in [group.name] + list(group.aliases)
        if compact_key(name)
    }
    for entry in entries:
        if entry.type == group.type and compact_key(entry.name) in keys:
            return entry
    for entry in entries:
        if entry.type != group.type:
            continue
        if any(compact_key(alias) in keys for alias in entry.aliases):
            return entry
    return None


def attach_existing(groups: list[Group], entries: list[Any]) -> int:
    by_id = {entry.id: entry for entry in entries}
    matched = 0
    for group in groups:
        existing = by_id.get(group.resolved_id) if group.resolved_id else None
        if existing is not None and not _existing_allowed(group, existing):
            existing = None
        if existing is None:
            existing = _find_existing(group, entries)
        if existing is None:
            continue
        group.existing = existing
        group.type = existing.type
        group.name = existing.name
        group.aliases = merge_list(
            group.aliases,
            [
                alias
                for alias in existing.aliases
                if not is_strong_key(alias) and not is_prefixed_wxid(alias)
            ],
        )
        group.aliases = remove_string(group.aliases, group.name)
        matched += 1
    return matched


def eligible(group: Group) -> bool:
    if group.type == "event":
        return True
    if any(fact.durable for fact in group.facts):
        return True
    return len(group.facts) >= 2


# ---------------------------------------------------------------- 合并


def sanitize_person_identity(
    subject_id: str, keys: list[str], aliases: list[str]
) -> tuple[list[str], list[str]]:
    """person 实体清洗：强 key 只能等于 subject_id，别名不带他人 wxid。"""
    subject = (subject_id or "").strip()
    subject_lower = subject.lower() if subject and is_strong_key(subject) else ""
    cleaned_keys: list[str] = []
    for key in keys or []:
        value = (key or "").strip()
        if not value:
            continue
        if is_strong_key(value):
            if subject_lower and value.lower() == subject_lower:
                cleaned_keys = add_unique(cleaned_keys, value)
            continue
        cleaned_keys = add_unique(cleaned_keys, value)
    cleaned_aliases: list[str] = []
    for alias in aliases or []:
        value = (alias or "").strip()
        if not value:
            continue
        if is_prefixed_wxid(value):
            continue
        if is_strong_key(value):
            if subject_lower and value.lower() == subject_lower:
                cleaned_aliases = add_unique(cleaned_aliases, value)
            continue
        cleaned_aliases = add_unique(cleaned_aliases, value)
    return cleaned_keys, cleaned_aliases


def filter_person_aliases(
    aliases: list[str], group: Group, members: dict[str, list[str]]
) -> list[str]:
    if group.type != "person":
        return aliases
    allowed: set[str] = set()

    def add(value: str) -> None:
        key = compact_key(value)
        if key:
            allowed.add(key)

    for name in group.aliases:
        add(name)
    add(group.name)
    add(group.subject_id)
    for name in members.get(group.subject_id, []):
        add(name)
    subject_lower = (group.subject_id or "").strip().lower()
    result: list[str] = []
    for alias in aliases:
        if compact_key(alias) not in allowed:
            continue
        if is_prefixed_wxid(alias):
            continue
        if is_strong_key(alias) and alias.strip().lower() != subject_lower:
            continue
        result.append(alias)
    return result


def apply_entity(
    group: Group, candidate: dict[str, Any], members: dict[str, list[str]]
) -> DigestEntity:
    entity = DigestEntity(
        create=bool(candidate.get("create")),
        type=group.type,
        name=(candidate.get("name") or "").strip(),
        subject_id=group.subject_id,
        summary=candidate.get("summary") or "",
        content=candidate.get("content") or "",
        aliases=clean_list(candidate.get("aliases"), 20, 80),
        tags=clean_list(candidate.get("tags"), 20, 80),
        participants=clean_list(candidate.get("participants"), 20, 80),
        keys=list(group.keys),
        resolved_id=group.resolved_id,
        facts=len(group.facts),
        reason=candidate.get("reason") or "",
    )
    if not entity.name or group.existing is not None:
        entity.name = group.name
    entity.aliases = merge_list(entity.aliases, [group.name] + list(group.aliases))
    if group.subject_id:
        entity.aliases = merge_list(entity.aliases, [group.subject_id])
    if group.existing is not None:
        entity.existing = [group.existing]
    entity.aliases = filter_person_aliases(entity.aliases, group, members)
    entity.aliases = remove_string(entity.aliases, entity.name)
    if entity.type == "person":
        entity.keys, entity.aliases = sanitize_person_identity(
            entity.subject_id, entity.keys, entity.aliases
        )
    entity.participants = merge_list(entity.participants, group.participants)
    return entity


def join_content(base: str, extra: str) -> str:
    base = (base or "").strip()
    extra = (extra or "").strip()
    if not base:
        return extra
    if not extra or extra in base:
        return base
    if base in extra:
        return extra
    return (base + "\n\n" + extra)[:4000]


def _absorb_existing(target: DigestEntity, other: DigestEntity) -> None:
    """把被合并实体携带的 existing 与 merged_ids 一并吸收，避免丢合并关系。"""
    for existing in other.existing:
        if not any(kept.id == existing.id for kept in target.existing):
            target.existing.append(existing)
    for merged_id in other.merged_ids:
        if merged_id and merged_id != target.resolved_id:
            target.merged_ids = add_unique(target.merged_ids, merged_id)
    if other.resolved_id and other.resolved_id != target.resolved_id:
        if not target.resolved_id:
            target.resolved_id = other.resolved_id
        else:
            target.merged_ids = add_unique(target.merged_ids, other.resolved_id)
    target.merged_ids = [
        item for item in target.merged_ids if item and item != target.resolved_id
    ]


def absorb_entity(base: DigestEntity, other: DigestEntity) -> None:
    """把 ``other`` 合并进 ``base``（同日事件去重使用，保留 existing/merged_ids）。"""
    base.aliases = merge_list(base.aliases, [other.name] + list(other.aliases))
    base.participants = merge_list(base.participants, other.participants)
    base.tags = merge_list(base.tags, other.tags)
    base.keys = merge_list(base.keys, other.keys)
    base.facts += other.facts
    if len(other.content) > len(base.content):
        base.content = other.content
    _absorb_existing(base, other)
    base.aliases = remove_string(base.aliases, base.name)


def combine_entities(members: list[DigestEntity]) -> DigestEntity:
    base = members[0]
    for item in members[1:]:
        if len(item.content) > len(base.content):
            base = item
    priority = {"person": 0, "place": 1, "item": 2, "topic": 3, "event": 4}
    out = DigestEntity(**{**base.__dict__})
    best_type, best_score = out.type, -1
    for item in members:
        if item.type in priority and priority[item.type] > best_score:
            best_type, best_score = item.type, priority[item.type]
    if best_type:
        out.type = best_type
    out.facts = 0
    if not out.subject_id:
        for item in members:
            if item.subject_id:
                out.subject_id = item.subject_id
                break
    out.existing = []
    out.keys = []
    out.merged_ids = []
    out.aliases = []
    out.participants = []
    out.tags = []
    out.content = ""
    resolved = ""
    for item in members:
        out.aliases = merge_list(out.aliases, [item.name] + list(item.aliases))
        out.participants = merge_list(out.participants, item.participants)
        out.tags = merge_list(out.tags, item.tags)
        out.keys = merge_list(out.keys, item.keys)
        out.facts += item.facts
        out.content = join_content(out.content, item.content)
        for existing in item.existing:
            if not any(kept.id == existing.id for kept in out.existing):
                out.existing.append(existing)
        for merged_id in item.merged_ids:
            if merged_id and merged_id != resolved:
                out.merged_ids = add_unique(out.merged_ids, merged_id)
        if not resolved and item.resolved_id:
            resolved = item.resolved_id
        elif item.resolved_id and item.resolved_id != resolved:
            out.merged_ids = add_unique(out.merged_ids, item.resolved_id)
    out.resolved_id = resolved
    out.merged_ids = [
        item for item in out.merged_ids if item and item != out.resolved_id
    ]
    out.aliases = remove_string(out.aliases, out.name)
    return out


def merge_entities(entities: list[DigestEntity]) -> tuple[list[DigestEntity], int]:
    parent = list(range(len(entities)))

    def find(value: int) -> int:
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left: int, right: int) -> None:
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    def compatible(left: int, right: int) -> bool:
        a, b = entities[left], entities[right]
        if (
            a.type == "person"
            and b.type == "person"
            and a.subject_id
            and b.subject_id
            and a.subject_id != b.subject_id
        ):
            return False
        return True

    primary: dict[str, int] = {}
    typed: dict[str, int] = {}
    for index, item in enumerate(entities):
        if item.type == "event":
            continue
        key = compact_key(item.name)
        if key:
            if key in primary:
                if compatible(index, primary[key]):
                    union(index, primary[key])
            else:
                primary[key] = index
        for name in [item.name] + list(item.aliases):
            name_key = compact_key(name)
            if not name_key:
                continue
            slot = item.type + "|" + name_key
            if slot in typed:
                if compatible(index, typed[slot]):
                    union(index, typed[slot])
            else:
                typed[slot] = index

    clusters: dict[int, list[int]] = {}
    order: list[int] = []
    for index in range(len(entities)):
        root = find(index)
        if root not in clusters:
            order.append(root)
        clusters.setdefault(root, []).append(index)

    result: list[DigestEntity] = []
    merged = 0
    for root in order:
        members = clusters[root]
        if len(members) == 1:
            result.append(entities[members[0]])
            continue
        merged += 1
        result.append(combine_entities([entities[index] for index in members]))

    primary_names: dict[str, int] = {}
    for index, item in enumerate(result):
        key = compact_key(item.name)
        if key and key not in primary_names:
            primary_names[key] = index
    for index, item in enumerate(result):
        kept: list[str] = []
        for alias in item.aliases:
            owner = primary_names.get(compact_key(alias))
            if owner is not None and owner != index:
                continue
            kept.append(alias)
        item.aliases = kept
    for item in result:
        if item.type == "person":
            item.keys, item.aliases = sanitize_person_identity(
                item.subject_id, item.keys, item.aliases
            )
            item.aliases = remove_string(item.aliases, item.name)
    result.sort(key=lambda item: (item.type, item.name))
    return result, merged


def link_key(entry_type: str, name: str) -> str:
    return (entry_type or "").strip().lower() + "|" + compact_key(name)


class DigestRunner:
    """每日摘要的实际执行者；不依赖 astrbot，便于单测注入假 LLM。"""

    def __init__(
        self,
        store: Any,
        messages: Any,
        state: Any,
        llm: Any,
        settings: Any,
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self.store = store
        self.messages = messages
        self.state = state
        self.llm = llm
        self.settings = settings
        self.logger = logger or logging.getLogger("memory_person.digest")
        self._locks: dict[str, asyncio.Lock] = {}
        self.last_results: dict[str, Any] = {}

    # ---------- 调度入口 ----------

    def enabled_scopes(self) -> list[str]:
        scopes = []
        for scope in self.state.enabled_scopes():
            if scope.startswith("legacy:"):
                continue
            scopes.append(scope)
        return scopes

    def _lock(self, scope: str) -> asyncio.Lock:
        lock = self._locks.get(scope)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[scope] = lock
        return lock

    def _warn_conflicting_person_keys(
        self, scope: str, entry_id: str, name: str, keys: list[str]
    ) -> None:
        strong: list[str] = []
        for key in keys or []:
            value = (key or "").strip()
            if not is_strong_key(value):
                continue
            if any(existing.lower() == value.lower() for existing in strong):
                continue
            strong.append(value)
        if len(strong) > 1:
            self.logger.warning(
                "memory digest person entity has multiple strong keys scope=%s id=%s name=%s keys=%s",
                scope,
                entry_id,
                name,
                ",".join(strong),
            )

    async def run_day(self, day: date, *, force: bool = False) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not getattr(self.settings, "digest_enabled", True):
            return results
        for scope in await asyncio.to_thread(self.enabled_scopes):
            if not force and await asyncio.to_thread(self.store.extracted, scope, day):
                continue
            if not await asyncio.to_thread(self.messages.has_messages, scope, day):
                continue
            async with self._lock(scope):
                try:
                    result = await self.run_scope(scope, day, force=force)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 单个 scope 失败不影响其余
                    self.logger.exception(
                        "memory digest scope crashed scope=%s day=%s",
                        scope,
                        day.isoformat(),
                    )
                    result = {
                        "scope": scope,
                        "day": day.isoformat(),
                        "status": "error",
                    }
            results.append(result)
            self.last_results[scope] = result
            if result.get("status") == "done":
                self.logger.info(
                    "memory digest scope done scope=%s day=%s written=%s",
                    scope,
                    day.isoformat(),
                    result.get("written"),
                )
            elif result.get("status") not in ("no_messages", "skipped"):
                self.logger.warning(
                    "memory digest scope incomplete scope=%s day=%s status=%s",
                    scope,
                    day.isoformat(),
                    result.get("status"),
                )
        return results

    async def run_scope(self, scope: str, day: date, *, force: bool = False) -> dict[str, Any]:
        if scope.startswith("legacy:"):
            return {"scope": scope, "day": day.isoformat(), "status": "skipped", "reason": "legacy"}
        if not force and await asyncio.to_thread(self.store.extracted, scope, day):
            return {"scope": scope, "day": day.isoformat(), "status": "skipped"}
        records = await asyncio.to_thread(self.messages.read_day, scope, day)
        if not records:
            return {"scope": scope, "day": day.isoformat(), "status": "no_messages"}

        archives = await asyncio.to_thread(self.store.archives, scope)
        facts, extraction_ok = await extract_day(
            self.llm,
            scope,
            records,
            batch_size=EXTRACTION_BATCH,
            timeout=EXTRACTION_BUDGET,
        )
        if not extraction_ok:
            return {
                "scope": scope,
                "day": day.isoformat(),
                "status": "extraction_failed",
                "facts": len(facts),
            }

        by_id, by_name = sender_names(records)
        processed, stats = process_facts(facts, by_id, by_name, {})
        points = [
            fact for fact in processed if fact.content or fact.summary
        ]
        if not points:
            await asyncio.to_thread(self.store.mark_extracted, scope, day)
            return {
                "scope": scope,
                "day": day.isoformat(),
                "status": "done",
                "facts": 0,
                "written": 0,
            }

        groups = build_groups(points)
        await resolve_groups(self.llm, self.store, scope, groups)
        matched = attach_existing(groups, archives)
        entities, stage_failed = await self._consolidate(scope, groups, by_id)

        if len(entities) >= 2 and getattr(self.settings, "dedupe_enabled", True):
            entities = await self._dedupe_entities(scope, "events", entities)
            entities = await self._dedupe_entities(scope, "objects", entities)
        entities, merged = merge_entities(entities)

        written = 0
        links: dict[str, str] = {}
        link_ids: set[str] = set()
        for entity in entities:
            entity_id = entity.resolved_id.strip() or new_id()
            if entity.type == "person":
                self._warn_conflicting_person_keys(
                    scope, entity_id, entity.name, entity.keys
                )
            try:
                entry = await asyncio.to_thread(
                    self.store.write_memory,
                    scope,
                    WriteInput(
                        id=entity_id,
                        kind=KIND_ENTITY,
                        type=entity.type,
                        name=entity.name,
                        aliases=entity.aliases,
                        keys=entity.keys,
                        summary=entity.summary,
                        content=entity.content,
                        tags=entity.tags,
                        participants=entity.participants,
                        author="每日记忆提取",
                        source="digest",
                    ),
                )
            except EntityLimitError:
                self.logger.warning(
                    "memory digest archive limit reached scope=%s name=%s",
                    scope,
                    entity.name,
                )
                continue
            except Exception as exc:  # noqa: BLE001 - 单个档案失败不拖垮整天
                self.logger.warning(
                    "memory digest store archive failed scope=%s name=%s error=%s",
                    scope,
                    entity.name,
                    exc,
                )
                stage_failed = True
                continue
            if entry.type == "person":
                self._warn_conflicting_person_keys(
                    scope, entry.id, entry.name, entry.keys
                )
            written += 1
            link_ids.add(entry.id)
            links[link_key(entry.type, entry.name)] = entry.id
            for alias in entry.aliases:
                links[link_key(entry.type, alias)] = entry.id
            absorbed = [item.id for item in entity.existing] + list(entity.merged_ids)
            for absorbed_id in absorbed:
                if not absorbed_id or absorbed_id == entry.id:
                    continue
                try:
                    await asyncio.to_thread(
                        self.store.merge, scope, absorbed_id, entry.id, "同日重复档案合并"
                    )
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning(
                        "memory digest merge absorbed failed scope=%s id=%s into=%s error=%s",
                        scope,
                        absorbed_id,
                        entry.id,
                        exc,
                    )

        if stage_failed:
            return {
                "scope": scope,
                "day": day.isoformat(),
                "status": "consolidation_failed",
                "facts": len(points),
                "written": written,
            }

        for fact in points:
            entity_ids: list[str] = []
            primary = links.get(link_key(fact.type, fact.subject))
            if primary:
                entity_ids.append(primary)
            point_keys: list[str] = []
            if is_strong_key(fact.subject_id):
                point_keys.append(fact.subject_id.strip())
            if not entity_ids and point_keys:
                found = await asyncio.to_thread(
                    self.store.lookup_entity, scope, point_keys
                )
                if found:
                    entity_ids.append(found)
            for related in fact.related:
                related_id = await self._related_archive_id(
                    scope, links, fact, related
                )
                if related_id and related_id not in entity_ids:
                    entity_ids.append(related_id)
            try:
                await asyncio.to_thread(
                    self.store.write_memory,
                    scope,
                    WriteInput(
                        id=fact.point_id(day, scope),
                        kind=KIND_POINT,
                        type=fact.type,
                        name=fact.subject,
                        summary=fact.summary,
                        content=fact.content or fact.summary,
                        participants=fact.participants,
                        entity_ids=entity_ids,
                        keys=point_keys,
                        evidence=0,
                        author="每日记忆提取",
                        source="digest",
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                self.logger.warning(
                    "memory digest store point failed scope=%s error=%s", scope, exc
                )
                stage_failed = True
                continue
            written += 1

        if not stage_failed:
            if getattr(self.settings, "relations_enabled", True) and link_ids:
                from .relations import run_relations

                await run_relations(
                    self.llm,
                    self.store,
                    scope,
                    records,
                    link_ids,
                    timeout=DIGEST_CONSOLIDATE_BUDGET,
                    logger=self.logger,
                )
            await asyncio.to_thread(self.store.mark_extracted, scope, day)

        return {
            "scope": scope,
            "day": day.isoformat(),
            "status": "done" if not stage_failed else "points_failed",
            "facts": len(points),
            "groups": len(groups),
            "existing": matched,
            "archives": len(entities),
            "merged": merged,
            "written": written,
            "stats": stats,
        }

    # ---------- Stage 2 ----------

    async def _consolidate(
        self,
        scope: str,
        groups: list[Group],
        members: dict[str, list[str]],
    ) -> tuple[list[DigestEntity], bool]:
        candidates = [group for group in groups if eligible(group)]
        if not candidates:
            return [], False
        if len(candidates) > DIGEST_MAX_GROUPS:
            candidates.sort(key=lambda group: len(group.facts), reverse=True)
            self.logger.warning(
                "memory digest group cap reached scope=%s eligible=%s cap=%s",
                scope,
                len(candidates),
                DIGEST_MAX_GROUPS,
            )
            candidates = candidates[:DIGEST_MAX_GROUPS]

        workers = int(getattr(self.settings, "digest_workers", DIGEST_WORKERS) or 1)
        semaphore = asyncio.Semaphore(max(1, min(8, workers)))
        deadline = time.monotonic() + DIGEST_STAGE_BUDGET
        failed = False
        entities: list[DigestEntity] = []
        rejected = 0
        skipped = 0
        lock = asyncio.Lock()

        async def work(group: Group) -> None:
            nonlocal failed, rejected, skipped
            if time.monotonic() >= deadline:
                async with lock:
                    skipped += 1
                return
            async with semaphore:
                try:
                    candidate = await self._consolidate_group(scope, group)
                except Exception as exc:  # noqa: BLE001
                    self.logger.warning(
                        "memory digest consolidate group failed scope=%s type=%s name=%s error=%s",
                        scope,
                        group.type,
                        group.name,
                        exc,
                    )
                    async with lock:
                        failed = True
                    return
                async with lock:
                    if candidate.get("create"):
                        entities.append(apply_entity(group, candidate, members))
                    else:
                        rejected += 1

        await asyncio.gather(*(work(group) for group in candidates))
        if rejected:
            self.logger.info(
                "memory digest groups rejected scope=%s rejected=%s", scope, rejected
            )
        if skipped:
            self.logger.warning(
                "memory digest stage budget reached scope=%s skipped=%s", scope, skipped
            )
        return entities, failed

    async def _consolidate_group(self, scope: str, group: Group) -> dict[str, Any]:
        task = {
            "type": group.type,
            "name": group.name,
            "subject_id": group.subject_id,
            "aliases": remove_string(group.aliases, group.name),
            "participants": group.participants,
            "facts": [
                {
                    "type": fact.type,
                    "subject": fact.subject,
                    "subject_id": fact.subject_id,
                    "summary": fact.summary,
                    "content": fact.content,
                    "participants": fact.participants,
                    "durable": fact.durable,
                    "related": fact.related,
                }
                for fact in group.facts
            ],
            "existing": None,
        }
        if group.existing is not None:
            task["existing"] = {
                "type": group.existing.type,
                "name": group.existing.name,
                "summary": group.existing.summary,
                "content": group.existing.content,
                "tags": list(group.existing.tags),
                "updated": (
                    group.existing.updated_at.strftime("%Y-%m-%d")
                    if group.existing.updated_at
                    else ""
                ),
            }
        system = prompts.consolidation_prompt(group.type)
        user = prompts.consolidation_input(task)
        last_error: Exception | None = None
        for attempt in range(1, CONSOLIDATE_ATTEMPTS + 1):
            try:
                payload = await self.llm.ask_json(
                    system,
                    user,
                    scope=scope,
                    timeout=DIGEST_CONSOLIDATE_BUDGET,
                )
                if not isinstance(payload, dict):
                    raise ValueError("consolidation returned non-object JSON")
                if payload.get("create"):
                    if not str(payload.get("name") or "").strip():
                        payload["name"] = group.name
                    if not str(payload.get("content") or "").strip() and not str(
                        payload.get("summary") or ""
                    ).strip():
                        raise ValueError("consolidation returned no content")
                return payload
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if attempt >= CONSOLIDATE_ATTEMPTS:
                    break
                await asyncio.sleep(CONSOLIDATE_RETRY_DELAY * attempt)
        raise last_error or RuntimeError("consolidation failed")

    async def _dedupe_entities(
        self, scope: str, kind: str, entities: list[DigestEntity]
    ) -> list[DigestEntity]:
        events = kind == "events"
        indexes = [
            index
            for index, item in enumerate(entities)
            if (
                item.type == "event"
                if events
                else item.type not in ("person", "event")
            )
        ]
        if len(indexes) < 2:
            return entities
        lines: list[str] = []
        for index in indexes:
            item = entities[index]
            if events:
                lines.append(
                    "[{}] 名称={}｜参与者={}｜摘要={}｜正文={}".format(
                        index,
                        item.name,
                        "、".join(item.participants),
                        item.summary,
                        limit_runes((item.content or "").replace("\n", " "), 200),
                    )
                )
            else:
                lines.append(
                    "[{}] 类型={}｜名称={}｜别名={}｜摘要={}".format(
                        index,
                        item.type,
                        item.name,
                        "、".join(item.aliases),
                        item.summary,
                    )
                )
        try:
            payload = await self.llm.ask_json(
                prompts.dedupe_prompt(events),
                "\n".join(lines),
                scope=scope,
                timeout=DIGEST_DEDUPE_BUDGET,
            )
        except Exception as exc:  # noqa: BLE001 - 去重失败保留原样
            self.logger.warning(
                "memory digest dedupe failed scope=%s kind=%s error=%s", scope, kind, exc
            )
            return entities
        groups = payload.get("groups") if isinstance(payload, dict) else None
        if not isinstance(groups, list) or not groups:
            return entities

        seen: set[int] = set()
        merged: set[int] = set()
        for group in groups:
            if not isinstance(group, list):
                continue
            valid: list[int] = []
            for slot in group:
                if not isinstance(slot, int) or slot < 0 or slot >= len(indexes):
                    continue
                if slot in seen:
                    continue
                seen.add(slot)
                valid.append(indexes[slot])
            if len(valid) < 2:
                continue
            if events:
                base = valid[0]
                for index in valid[1:]:
                    absorb_entity(entities[base], entities[index])
                    merged.add(index)
                continue
            entities[valid[0]] = combine_entities([entities[index] for index in valid])
            for index in valid[1:]:
                merged.add(index)
        if not merged:
            return entities
        return [item for index, item in enumerate(entities) if index not in merged]

    # ---------- 后续维护 pass ----------

    async def dedupe_pass(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        if not getattr(self.settings, "dedupe_enabled", True):
            return results
        threshold = float(getattr(self.settings, "auto_merge_score", 0.9) or 0.9)
        raw_keep = getattr(self.settings, "backup_keep", 10)
        keep = 10 if raw_keep is None else int(raw_keep)
        for scope in await asyncio.to_thread(self.enabled_scopes):
            async with self._lock(scope):
                merged = await asyncio.to_thread(
                    auto_merge_scope,
                    self.store,
                    scope,
                    auto_merge_score=threshold,
                    backup_keep=keep,
                )
            if merged:
                results.append({"scope": scope, "merged": merged})
        return results

    async def review_pass(self) -> list[dict[str, Any]]:
        if not getattr(self.settings, "review_enabled", True):
            return []
        from .review import run_review_scope

        results: list[dict[str, Any]] = []
        for scope in await asyncio.to_thread(self.enabled_scopes):
            async with self._lock(scope):
                result = await run_review_scope(
                    self.llm,
                    self.store,
                    scope,
                    timeout=DIGEST_CONSOLIDATE_BUDGET,
                    logger=self.logger,
                    messages=self.messages,
                )
            if result.get("reviewed") or result.get("flagged"):
                results.append(result)
        return results

    async def _related_archive_id(
        self,
        scope: str,
        links: dict[str, str],
        fact: Fact,
        related: dict[str, str],
    ) -> str:
        entry_type = (related.get("type") or "").strip().lower()
        name = (related.get("subject") or "").strip()
        if not entry_type or not name:
            return ""
        if entry_type == fact.type and compact_key(name) == compact_key(fact.subject):
            return ""
        found = links.get(link_key(entry_type, name))
        if found:
            return found
        subject_id = (related.get("subject_id") or "").strip()
        if entry_type == "person" and is_strong_key(subject_id):
            lookup = await asyncio.to_thread(
                self.store.lookup_entity, scope, [subject_id]
            )
            if lookup:
                return lookup
        return (
            await asyncio.to_thread(
                self.store.lookup_name, scope, entry_type, name
            )
            or ""
        )
