"""证据复核：用原始证据检查老档案是否仍然成立。

参考作者本人的 wx-bot 实现：

- 每 scope 每轮最多复核 25 条；
- 排序：unverified → stale/过期 → 7 天内更新的新档案 → 置信度 >= 0.6
  → 30 天未复核且之后又更新过；conflict / merge 永不复核；
- 模型只能看到 host 选出的 8 条证据与 5 条记忆点；证据优先从
  ``message_archive`` 读取记忆点当天与档案名称/别名相关的原始消息，
  读不到消息（未装归档插件或当天无记录）时降级为只用记忆点；
- 没有证据也没有记忆点时不浪费模型调用，直接标记固定说明；无证据的
  ``unverified`` 在冷却期（7 天）内不再进入复核队列，避免占满 25 条队列；
- corrected 按模型返回的字段写入：有 content 改正文、有 summary 改摘要
  （只给 summary 时不会覆盖正文）；覆盖前保留 revision，可在管理页回滚；
  unsupported 连续两次自动归档。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from . import prompts
from .messages import parse_day, record_attachment_paths
from .model import (
    KIND_ENTITY,
    KIND_POINT,
    Entry,
    clamp_confidence,
    limit_runes,
)
from .store import StoreError, format_time, point_id_day

REVIEW_SCOPE_LIMIT = 25
REVIEW_EVIDENCE_LIMIT = 8
REVIEW_POINT_LIMIT = 5
REVIEW_EVIDENCE_DAYS = 7
REVIEW_TEXT_RUNES = 400
REVIEW_BUDGET = 7 * 60
REVIEW_NO_EVIDENCE_NOTE = "没有可回查的证据消息或记忆点"
REVIEW_NO_EVIDENCE_COOLDOWN = timedelta(days=7)
VERDICTS = ("consistent", "corrected", "unsupported", "time_sensitive")


def _stamp(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min.replace(tzinfo=timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def review_queue(
    entries: list[Entry], now: datetime | None = None, limit: int = REVIEW_SCOPE_LIMIT
) -> list[Entry]:
    """按 Go ``ReviewQueue`` 的 rank 排序，返回本轮要复核的档案。"""
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    ranked: list[tuple[int, datetime, datetime, str, Entry]] = []
    for entry in entries:
        if entry.kind != KIND_ENTITY or entry.archived or entry.merged_into:
            continue
        if entry.review in ("conflict", "merge"):
            continue
        checked = _stamp(entry.checked_at) if entry.checked_at else None
        updated = _stamp(entry.updated_at or entry.created_at)
        if (
            entry.review == "unverified"
            and entry.review_note == REVIEW_NO_EVIDENCE_NOTE
            and (
                checked is None
                or moment - checked < REVIEW_NO_EVIDENCE_COOLDOWN
            )
        ):
            # 无证据的 unverified 冷却期内跳过，避免长期占据队列前 25 条。
            continue
        rank = -1
        if entry.review == "unverified":
            rank = 0
        elif entry.review == "stale":
            rank = 1
        elif entry.stale_after is not None and moment >= _stamp(entry.stale_after):
            rank = 1
        elif checked is None and moment - updated <= timedelta(days=7):
            rank = 2
        elif checked is None and entry.confidence >= 0.6:
            rank = 3
        elif (
            checked is not None
            and updated > checked
            and moment - checked >= timedelta(days=30)
        ):
            rank = 4
        if rank < 0:
            continue
        ranked.append((rank, checked or datetime.min.replace(tzinfo=timezone.utc), updated, entry.id, entry))
    ranked.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    result = [item[4] for item in ranked]
    if limit > 0:
        result = result[:limit]
    return result


def _point_key(entry: Entry) -> datetime:
    return _stamp(entry.created_at or entry.updated_at)


def build_review_task(
    scope: str,
    archive: Entry,
    points: list[Entry],
    evidence: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """构造复核输入；没有证据也没有记忆点时返回 None。"""
    if scope and archive.scope and archive.scope != scope:
        return None
    task: dict[str, Any] = {
        "archive": {
            "type": archive.type,
            "name": archive.name,
            "summary": archive.summary,
            "content": archive.content,
            "tags": list(archive.tags),
            "updated": format_time(archive.updated_at or archive.created_at),
        },
        "evidence": [],
        "points": [],
    }
    for item in (evidence or [])[:REVIEW_EVIDENCE_LIMIT]:
        if isinstance(item, dict):
            task["evidence"].append(dict(item))
    newest = sorted(points, key=_point_key, reverse=True)
    for point in newest:
        if point.scope and point.scope != scope:
            continue
        if len(task["points"]) >= REVIEW_POINT_LIMIT:
            break
        task["points"].append(
            {
                "id": point.id,
                "day": (point.created_at or point.updated_at or datetime.now(timezone.utc)).strftime(
                    "%Y-%m-%d"
                ),
                "summary": point.summary,
                "content": limit_runes(point.content, REVIEW_TEXT_RUNES),
            }
        )
    if not task["points"] and not task["evidence"]:
        return None
    return task


def _evidence_days(points: list[Entry]) -> list[str]:
    """从关联记忆点的 ID / 时间推出要回查的消息日期（新日期优先）。"""
    days: list[str] = []
    for point in points:
        day = point_id_day(point.id)
        if day:
            text = f"{day[:4]}-{day[4:6]}-{day[6:8]}"
        else:
            moment = point.created_at or point.updated_at
            if moment is None:
                continue
            text = moment.strftime("%Y-%m-%d")
        try:
            text = parse_day(text)
        except ValueError:
            continue
        if text not in days:
            days.append(text)
    days.sort(reverse=True)
    return days[:REVIEW_EVIDENCE_DAYS]


def collect_evidence(
    messages: Any,
    scope: str,
    archive: Entry,
    points: list[Entry],
) -> list[dict[str, Any]]:
    """从消息归档里找与档案名称/别名相关的原始消息作为复核证据。

    读不到消息或没有命中时返回空列表（调用方降级为只用 points）。
    """
    if messages is None:
        return []
    terms: list[str] = []
    for value in [archive.name, *archive.aliases]:
        text = str(value or "").strip().lower()
        if len(text) >= 2 and text not in terms:
            terms.append(text)
    if not terms:
        return []
    scored: list[tuple[int, float, int, dict[str, Any]]] = []
    for day in _evidence_days(points):
        try:
            records = messages.read_day(scope, day)
        except Exception:  # noqa: BLE001 - 归档不可读时按无证据降级
            continue
        for index, record in enumerate(records or []):
            if not isinstance(record, dict):
                continue
            text = str(record.get("text") or "").strip()
            if not text:
                continue
            lowered = text.lower()
            score = sum(len(term) for term in terms if term in lowered)
            sender = str(record.get("sender_name") or "").strip().lower()
            if sender and any(term == sender or term in sender for term in terms):
                score += 2
            if score <= 0:
                continue
            item: dict[str, Any] = {
                "id": str(record.get("message_id") or f"{day}#{index}"),
                "day": day,
                "at": str(record.get("at") or ""),
                "sender": str(
                    record.get("sender_name") or record.get("sender_id") or ""
                ).strip(),
                "text": limit_runes(text, REVIEW_TEXT_RUNES),
            }
            attachments = record_attachment_paths(record)
            if attachments:
                item["attachments"] = attachments
            try:
                stamp = float(record.get("ts") or 0)
            except (TypeError, ValueError):
                stamp = 0.0
            scored.append((score, stamp, index, item))
    if not scored:
        return []
    scored.sort(key=lambda row: (row[0], row[1], -row[2]), reverse=True)
    picked = scored[:REVIEW_EVIDENCE_LIMIT]
    picked.sort(key=lambda row: (row[1], row[2]))
    return [row[3] for row in picked]


def sanitize_verdict(raw: Any) -> dict[str, Any] | None:
    """只接受四种 verdict；非法或缺少修正正文时返回 None。"""
    if not isinstance(raw, dict):
        return None
    verdict = str(raw.get("verdict") or "").strip().lower()
    if verdict not in VERDICTS:
        return None
    content = limit_runes(str(raw.get("content") or "").strip(), 4000)
    summary = limit_runes(str(raw.get("summary") or "").strip(), 300)
    if verdict == "corrected" and not content and not summary:
        return None
    if verdict != "corrected":
        content = ""
        summary = ""
    try:
        days = int(raw.get("valid_days") or 0)
    except (TypeError, ValueError):
        days = 0
    days = max(0, min(365, days))
    if verdict != "time_sensitive":
        days = 0
    return {
        "verdict": verdict,
        "confidence": clamp_confidence(raw.get("confidence")),
        "content": content,
        "summary": summary,
        "reason": limit_runes(str(raw.get("reason") or "").strip(), 400),
        "valid_days": days,
    }


async def run_review_scope(
    llm: Any,
    store: Any,
    scope: str,
    *,
    timeout: float = REVIEW_BUDGET,
    limit: int = REVIEW_SCOPE_LIMIT,
    logger: logging.Logger | None = None,
    messages: Any = None,
) -> dict[str, Any]:
    """复核一个 scope 的档案；返回 reviewed / flagged 计数。"""
    log = logger or logging.getLogger("memory_person.review")
    entries = await asyncio.to_thread(
        store.list_entries, scope, include_archived=False
    )
    queue = review_queue(entries, limit=limit)
    if not queue:
        return {"scope": scope, "reviewed": 0, "flagged": 0}

    points: dict[str, list[Entry]] = {}
    for entry in entries:
        if entry.kind != KIND_POINT:
            continue
        for entity_id in entry.entity_ids:
            points.setdefault(entity_id, []).append(entry)

    reviewed = 0
    flagged = 0
    for archive in queue:
        related_points = points.get(archive.id, [])
        evidence = await asyncio.to_thread(
            collect_evidence, messages, scope, archive, related_points
        )
        task = build_review_task(scope, archive, related_points, evidence)
        if task is None:
            already = (
                archive.review == "unverified"
                and archive.review_note == REVIEW_NO_EVIDENCE_NOTE
            )
            try:
                # 冷却期后重新进入队列时刷新 checked_at，避免每轮都占名额。
                await asyncio.to_thread(
                    store.mark_review,
                    scope,
                    archive.id,
                    "unverified",
                    REVIEW_NO_EVIDENCE_NOTE,
                )
                if not already:
                    flagged += 1
            except StoreError as exc:
                log.warning(
                    "memory review flag failed scope=%s id=%s error=%s",
                    scope,
                    archive.id,
                    exc,
                )
            continue
        try:
            payload = await llm.ask_json(
                prompts.review_prompt(),
                json.dumps(task, ensure_ascii=False),
                scope=scope,
                timeout=timeout,
                temperature=0.1,
            )
        except Exception as exc:  # noqa: BLE001 - 单条复核失败不影响其余
            log.warning(
                "memory review call failed scope=%s id=%s error=%s",
                scope,
                archive.id,
                exc,
            )
            continue
        verdict = sanitize_verdict(payload)
        if verdict is None:
            log.warning(
                "memory review verdict rejected scope=%s id=%s", scope, archive.id
            )
            continue
        try:
            updated = await asyncio.to_thread(
                store.apply_review,
                scope,
                archive.id,
                verdict["verdict"],
                confidence=verdict["confidence"],
                summary_patch=verdict["summary"],
                content_patch=verdict["content"],
                reason=verdict["reason"],
                valid_days=verdict["valid_days"],
            )
        except StoreError as exc:
            log.warning(
                "memory review apply failed scope=%s id=%s error=%s",
                scope,
                archive.id,
                exc,
            )
            continue
        reviewed += 1
        if updated.review in ("conflict", "unverified"):
            flagged += 1
    return {"scope": scope, "reviewed": reviewed, "flagged": flagged}
