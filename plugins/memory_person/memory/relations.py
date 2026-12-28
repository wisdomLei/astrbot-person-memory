"""Stage 3：档案之间的关系边。

参考作者本人的 wx-bot 实现：

- 只有当天真正写过的档案才在候选列表里（档案超过 120 条时按 ``links`` 过滤）；
- 聊天记录按 150 条一批；
- 模型给出的 from/to 必须是候选里的 name/alias；强 ID 优先走索引；
- 每批同一档案最多 20 条边，跨批去重；失败不影响当天的记忆点。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Iterable

from . import prompts
from .model import Relation, merge_relations
from .resolve import is_strong_key

RELATION_BATCH_SIZE = 150
RELATION_MAX_EDGES = 20
RELATION_MAX_OFFERED = 120
RELATION_BUDGET = 7 * 60

_KIND_LIMIT = 40
_NOTE_LIMIT = 200
_NAME_LIMIT = 80


def _clock(record: dict[str, Any]) -> str:
    moment = str(record.get("at") or "")
    if len(moment) >= 16 and moment[10] == "T":
        return moment[11:16]
    return "--:--"


def _transcript(records: Iterable[dict[str, Any]]) -> str:
    lines: list[str] = []
    for record in records:
        text = str(record.get("text") or "").strip()
        if not text:
            continue
        name = str(record.get("sender_name") or "").strip()
        sender = str(record.get("sender_id") or "").strip()
        label = name if name and sender else (name or sender)
        if name and sender:
            label = f"{name}（{sender}）"
        lines.append(f"[{_clock(record)}] {label} => {text}")
    return "\n".join(lines) + ("\n" if lines else "")


def _clean(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text[:limit]


def _sanitize(
    raw: Any, offered: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """只保留端点确实在候选里的关系；与插件端 sanitizeRelations 一致。"""
    known: set[str] = set()
    for item in offered:
        name = str(item.get("name") or "").strip().lower()
        if name:
            known.add(name)
        for alias in item.get("aliases") or []:
            alias = str(alias or "").strip().lower()
            if alias:
                known.add(alias)
    if not isinstance(raw, dict):
        return []
    relations = raw.get("relations")
    if not isinstance(relations, list):
        return []
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for relation in relations:
        if not isinstance(relation, dict):
            continue
        source = _clean(relation.get("from"), _NAME_LIMIT)
        target = _clean(relation.get("to"), _NAME_LIMIT)
        kind = _clean(relation.get("kind"), _KIND_LIMIT)
        if not source or not target or not kind or source == target:
            continue
        if source.lower() not in known or target.lower() not in known:
            continue
        key = source + "\x00" + target + "\x00" + kind
        if key in seen:
            continue
        seen.add(key)
        result.append(
            {
                "from": source,
                "from_id": _clean(relation.get("from_id"), _NAME_LIMIT),
                "to": target,
                "to_id": _clean(relation.get("to_id"), _NAME_LIMIT),
                "kind": kind,
                "note": _clean(relation.get("note"), _NOTE_LIMIT),
            }
        )
        if len(result) >= 40:
            break
    return result


async def _endpoint(
    store: Any, scope: str, by_name: dict[str, str], name: str, subject_id: str
) -> str:
    if is_strong_key(subject_id):
        found = await asyncio.to_thread(store.lookup_entity, scope, [subject_id])
        if found:
            return found
    return by_name.get((name or "").strip().lower(), "")


async def run_relations(
    llm: Any,
    store: Any,
    scope: str,
    records: list[dict[str, Any]],
    link_ids: Iterable[str],
    *,
    timeout: float = RELATION_BUDGET,
    logger: logging.Logger | None = None,
) -> int:
    """写入当天的关系边，返回新增边数。"""
    log = logger or logging.getLogger("memory_person.relations")
    archives = await asyncio.to_thread(store.archives, scope)
    if len(archives) < 2 or not records:
        return 0

    by_name: dict[str, str] = {}
    offered: list[dict[str, Any]] = []
    for entry in archives:
        offered.append(
            {
                "type": entry.type,
                "name": entry.name,
                "aliases": list(entry.aliases),
                "summary": entry.summary,
            }
        )
        for name in [entry.name] + list(entry.aliases):
            key = (name or "").strip().lower()
            if key:
                by_name[key] = entry.id
    if len(offered) > RELATION_MAX_OFFERED:
        keep = {str(value) for value in link_ids if value}
        offered = [
            item
            for item in offered
            if by_name.get(str(item["name"]).strip().lower()) in keep
        ]
    if len(offered) < 2:
        return 0

    encoded = json.dumps(offered, ensure_ascii=False)
    seen: set[str] = set()
    added = 0
    for start in range(0, len(records), RELATION_BATCH_SIZE):
        chunk = records[start : start + RELATION_BATCH_SIZE]
        transcript = _transcript(chunk)
        if not transcript.strip():
            continue
        user = "已有档案：\n" + encoded + "\n\n聊天记录：\n" + transcript
        try:
            payload = await llm.ask_json(
                prompts.relation_prompt(),
                user,
                scope=scope,
                timeout=timeout,
                temperature=0.1,
            )
        except Exception as exc:  # noqa: BLE001 - 关系失败不阻塞记忆点
            log.warning("memory relation batch failed scope=%s error=%s", scope, exc)
            continue
        edges: dict[str, list[Relation]] = {}
        for relation in _sanitize(payload, offered):
            source = await _endpoint(
                store, scope, by_name, relation["from"], relation["from_id"]
            )
            target = await _endpoint(
                store, scope, by_name, relation["to"], relation["to_id"]
            )
            if not source or not target or source == target:
                continue
            key = source + "\x00" + target + "\x00" + relation["kind"]
            if key in seen:
                continue
            seen.add(key)
            edges.setdefault(source, []).append(
                Relation(
                    to=target,
                    kind=relation["kind"],
                    note=relation["note"],
                )
            )
        for entry_id, relations in edges.items():
            relations = relations[:RELATION_MAX_EDGES]
            current = await asyncio.to_thread(store.open, scope, entry_id)
            if current is None or current.merged_into or current.archived:
                continue
            merged = merge_relations(current.relations, relations)
            if len(merged) == len(current.relations):
                continue
            try:
                await asyncio.to_thread(store.set_relations, scope, entry_id, merged)
            except Exception as exc:  # noqa: BLE001
                log.warning(
                    "memory relation store failed scope=%s id=%s error=%s",
                    scope,
                    entry_id,
                    exc,
                )
                continue
            added += len(merged) - len(current.relations)
    return added
