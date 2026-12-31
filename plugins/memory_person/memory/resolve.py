"""Stage 2a：实体消解。

强 key（wxid / @chatroom / @openim / @app）直接查索引，不花模型调用；其余
按 12 个一组交给模型，只接受提示里提供过的候选 ID。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from . import prompts
from .model import clean_list, limit_runes

RESOLVE_BATCH_SIZE = 12
RESOLVE_CANDIDATES_PER_FACT = 5
RESOLVE_BUDGET = 7 * 60


def is_strong_key(value: str) -> bool:
    lower = (value or "").strip().lower()
    return (
        lower.startswith("wxid_")
        or lower.endswith("@chatroom")
        or lower.endswith("@openim")
        or lower.endswith("@app")
    )


def is_prefixed_wxid(value: str) -> bool:
    """形如 ``wechat:default/wxid_…`` 的带前缀 wxid 别名。"""
    lower = (value or "").strip().lower()
    return "wxid_" in lower and not lower.startswith("wxid_")


def group_keys(group: Any) -> list[str]:
    """从对象名/别名/SubjectID 里挑出强 key；person 只认 subject_id。"""
    keys: list[str] = []

    def add(value: str) -> None:
        value = (value or "").strip()
        if not value or not is_strong_key(value):
            return
        if any(existing.lower() == value.lower() for existing in keys):
            return
        keys.append(value)

    subject_id = (getattr(group, "subject_id", "") or "").strip()
    add(subject_id)
    if (getattr(group, "type", "") or "").strip().lower() == "person":
        # person 的强 key 只能是 subject_id：只接受与 subject_id 相同的值。
        subject_lower = subject_id.lower()
        if subject_lower:
            name = (getattr(group, "name", "") or "").strip()
            if name.lower() == subject_lower:
                add(name)
            for alias in getattr(group, "aliases", []) or []:
                if (alias or "").strip().lower() == subject_lower:
                    add(alias)
        return keys

    add(getattr(group, "name", ""))
    for alias in getattr(group, "aliases", []) or []:
        add(alias)
    return keys


def group_summary(group: Any, limit: int = 60) -> str:
    parts: list[str] = []
    for fact in getattr(group, "facts", []) or []:
        text = (fact.summary or "").strip() or (fact.content or "").strip()
        if not text:
            continue
        parts.append(limit_runes(text, limit))
        if len(parts) == 3:
            break
    return "；".join(parts)


def _sanitize_links(raw: Any, fact_ids: set[str], offered: set[str]) -> list[dict]:
    if not isinstance(raw, dict):
        return []
    links = raw.get("links")
    if not isinstance(links, list):
        return []
    result: list[dict] = []
    seen: set[str] = set()
    for link in links:
        if not isinstance(link, dict):
            continue
        fact_id = str(link.get("fact_id") or "").strip()
        if fact_id not in fact_ids or fact_id in seen:
            continue
        entity_id = str(link.get("entity_id") or "").strip()
        if entity_id and entity_id not in offered:
            entity_id = ""
        new_entity = link.get("new")
        if isinstance(new_entity, dict):
            new_type = str(new_entity.get("type") or "").strip().lower()
            new_name = limit_runes(str(new_entity.get("name") or "").strip(), 80)
            new_entity = (
                {
                    "type": new_type,
                    "name": new_name,
                    "keys": clean_list(new_entity.get("keys"), 5, 80),
                }
                if new_type in ("person", "event", "topic", "place", "item") and new_name
                else None
            )
        else:
            new_entity = None
        if not entity_id and not new_entity:
            continue
        try:
            confidence = max(0.0, min(1.0, float(link.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            confidence = 0.0
        seen.add(fact_id)
        result.append(
            {
                "fact_id": fact_id,
                "entity_id": entity_id,
                "new": new_entity,
                "confidence": confidence,
                "reason": limit_runes(str(link.get("reason") or "").strip(), 200),
            }
        )
    return result


async def resolve_groups(
    llm: Any,
    store: Any,
    scope: str,
    groups: list[Any],
    *,
    batch_size: int = RESOLVE_BATCH_SIZE,
    candidates_per_fact: int = RESOLVE_CANDIDATES_PER_FACT,
    timeout: float = RESOLVE_BUDGET,
) -> int:
    """给 groups 填 ``resolved_id``；返回强 key/模型命中的组数。"""
    if not groups:
        return 0
    resolved = 0
    pending: list[Any] = []
    for group in groups:
        group.keys = group_keys(group)
        if group.__dict__.get("keys"):
            found = await asyncio.to_thread(store.lookup_entity, scope, group.keys)
            if found:
                group.resolved_id = found
                resolved += 1
                continue
        pending.append(group)

    for start in range(0, len(pending), batch_size):
        chunk = pending[start : start + batch_size]
        facts_payload: list[dict] = []
        candidates_payload: list[dict] = []
        offered: set[str] = set()
        fact_ids: set[str] = set()
        for offset, group in enumerate(chunk):
            fact_id = f"g{start + offset}"
            fact_ids.add(fact_id)
            facts_payload.append(
                {
                    "id": fact_id,
                    "type": group.type,
                    "subject": group.name,
                    "subject_id": group.subject_id,
                    "summary": group_summary(group),
                    "keys": list(group.keys),
                }
            )
            candidates = await asyncio.to_thread(
                store.candidates,
                scope,
                group.type,
                group.name,
                group.keys,
                list(group.aliases),
                candidates_per_fact,
            )
            for candidate in candidates:
                if candidate["id"] in offered:
                    continue
                offered.add(candidate["id"])
                candidates_payload.append(candidate)
        if not candidates_payload:
            continue
        payload = {"facts": facts_payload, "candidates": candidates_payload}
        try:
            raw = await llm.ask_json(
                prompts.resolve_prompt(),
                json.dumps(payload, ensure_ascii=False),
                scope=scope,
                timeout=timeout,
                temperature=0.1,
            )
        except Exception:  # noqa: BLE001 - 消解失败不阻塞建档
            continue
        for link in _sanitize_links(raw, fact_ids, offered):
            try:
                number = int(link["fact_id"][1:])
            except (ValueError, IndexError):
                continue
            if number < start or number >= start + len(chunk):
                continue
            if not link["entity_id"]:
                continue
            group = chunk[number - start]
            if group.resolved_id:
                continue
            group.resolved_id = link["entity_id"]
            group.link_confidence = link["confidence"]
            group.link_reason = link["reason"]
            resolved += 1
    return resolved
