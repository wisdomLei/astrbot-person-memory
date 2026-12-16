"""Stage 1：把一天的聊天记录抽成原子事实。

批量、重试与对半拆分的策略参考作者本人的 wx-bot：

- 每批最多 150 条消息；
- 调用失败先重试（可重试错误最多 3 次），仍失败且批次 > 40 条就对半拆；
- 解析失败（非法 JSON）不重试同一条请求，直接拆批；
- 记忆点 ID 用 ``ids.stable_point_id``，同一内容重跑覆盖同一文件。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Iterable

from . import prompts
from .ids import stable_point_id
from .llm import LLMError
from .messages import transcript_lines
from .model import TYPES, clean_list, limit_runes

EXTRACTION_BATCH = 150
EXTRACTION_SPLIT_MIN = 40
EXTRACTION_ATTEMPTS = 3
EXTRACTION_BUDGET = 7 * 60
EXTRACTION_RETRY_DELAY = 10.0


@dataclass
class Fact:
    type: str = ""
    subject: str = ""
    subject_id: str = ""
    summary: str = ""
    content: str = ""
    participants: list[str] = field(default_factory=list)
    durable: bool = False
    batch: int = 0
    related: list[dict[str, str]] = field(default_factory=list)

    def point_content(self) -> str:
        return "\x00".join([self.type, self.subject, self.summary, self.content])

    def point_id(self, day: date | datetime | str, scope: str) -> str:
        return stable_point_id(day, scope, self.point_content())


def sanitize_facts(raw: Any) -> list[Fact]:
    """过滤非法类型与空事实，并按限额裁剪。"""
    if isinstance(raw, dict):
        items = raw.get("points")
        if items is None:
            items = raw.get("facts")
        if items is None:
            return []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    result: list[Fact] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        fact_type = str(item.get("type") or "").strip().lower()
        if fact_type not in TYPES:
            continue
        subject = limit_runes(str(item.get("subject") or "").strip(), 80)
        summary = limit_runes(str(item.get("summary") or "").strip(), 200)
        content = limit_runes(str(item.get("content") or "").strip(), 800)
        if not subject or (not summary and not content):
            continue
        subject_id = limit_runes(str(item.get("subject_id") or "").strip(), 80)
        if fact_type != "person":
            subject_id = ""
        related: list[dict[str, str]] = []
        for relation in item.get("related") or []:
            if not isinstance(relation, dict):
                continue
            rel_type = str(relation.get("type") or "").strip().lower()
            rel_subject = limit_runes(str(relation.get("subject") or "").strip(), 80)
            if rel_type not in TYPES or not rel_subject:
                continue
            related.append(
                {
                    "type": rel_type,
                    "subject": rel_subject,
                    "subject_id": limit_runes(
                        str(relation.get("subject_id") or "").strip(), 80
                    ),
                }
            )
            if len(related) >= 4:
                break
        result.append(
            Fact(
                type=fact_type,
                subject=subject,
                subject_id=subject_id,
                summary=summary,
                content=content,
                participants=clean_list(item.get("participants"), 20, 80),
                durable=bool(item.get("durable")),
                related=related,
            )
        )
    return result


async def _extract_once(
    llm: Any,
    scope: str,
    messages: list[dict[str, Any]],
    *,
    timeout: float,
) -> list[Fact]:
    transcript = transcript_lines(messages)
    if not transcript.strip():
        return []
    payload = await llm.ask_json(
        prompts.facts_prompt(),
        transcript,
        scope=scope,
        timeout=timeout,
    )
    return sanitize_facts(payload)


async def _extract_batch(
    llm: Any,
    scope: str,
    messages: list[dict[str, Any]],
    *,
    timeout: float,
) -> tuple[list[Fact], bool]:
    """返回 (事实, 是否成功)；成功后重试/拆分逻辑与 Go 对齐。"""
    if not messages:
        return [], True
    last_error: Exception | None = None
    for attempt in range(1, EXTRACTION_ATTEMPTS + 1):
        try:
            return await _extract_once(llm, scope, messages, timeout=timeout), True
        except LLMError as exc:
            last_error = exc
            if not exc.retryable or attempt >= EXTRACTION_ATTEMPTS:
                break
            await asyncio.sleep(EXTRACTION_RETRY_DELAY * (attempt - 1))
        except Exception as exc:  # noqa: BLE001 - 单批失败不能拖垮整天
            last_error = exc
            break

    retryable = isinstance(last_error, LLMError) and last_error.retryable
    if not retryable and len(messages) > EXTRACTION_SPLIT_MIN:
        middle = len(messages) // 2
        left, left_ok = await _extract_batch(
            llm, scope, messages[:middle], timeout=timeout
        )
        right, right_ok = await _extract_batch(
            llm, scope, messages[middle:], timeout=timeout
        )
        return left + right, left_ok and right_ok
    return [], False


async def extract_day(
    llm: Any,
    scope: str,
    messages: Iterable[dict[str, Any]],
    *,
    batch_size: int = EXTRACTION_BATCH,
    timeout: float = EXTRACTION_BUDGET,
) -> tuple[list[Fact], bool]:
    """按批抽取一天的事实；返回 (事实列表, 是否全部成功)。"""
    items = [message for message in messages if str(message.get("text") or "").strip()]
    facts: list[Fact] = []
    ok = True
    index = 0
    for start in range(0, len(items), batch_size):
        chunk = items[start : start + batch_size]
        batch_facts, batch_ok = await _extract_batch(llm, scope, chunk, timeout=timeout)
        if not batch_ok:
            ok = False
        for fact in batch_facts:
            fact.batch = index
        facts.extend(batch_facts)
        index += 1
    return facts, ok


def facts_to_payload(facts: list[Fact]) -> str:
    """调试/日志用：事实的紧凑 JSON。"""
    return json.dumps(
        [
            {
                "type": fact.type,
                "subject": fact.subject,
                "subject_id": fact.subject_id,
                "summary": fact.summary,
                "content": fact.content,
                "participants": fact.participants,
                "durable": fact.durable,
            }
            for fact in facts
        ],
        ensure_ascii=False,
    )
