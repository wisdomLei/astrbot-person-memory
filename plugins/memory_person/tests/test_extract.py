"""Stage 1 抽取：批次、可重试错误与对半拆分。"""

from __future__ import annotations

import asyncio

from memory import extract as extract_module
from memory.extract import extract_day
from memory.llm import LLMError

SCOPE = "123@chatroom"


def records(count: int, prefix: str = "消息"):
    return [
        {
            "at": "2026-12-01T10:00:00+00:00",
            "sender_id": "wxid_member",
            "sender_name": "张三",
            "message_id": f"m-{index}",
            "text": f"{prefix}{index}",
        }
        for index in range(count)
    ]


class SplitLLM:
    def __init__(self):
        self.batch_sizes: list[int] = []

    async def ask_json(self, system, user, *, scope="", timeout=0, temperature=0):
        size = len([line for line in user.splitlines() if line.strip()])
        self.batch_sizes.append(size)
        if size >= 40:
            raise LLMError("这一批太大", retryable=False)
        return {
            "points": [
                {
                    "type": "person",
                    "subject": "张三",
                    "subject_id": "wxid_member",
                    "summary": "一条事实",
                    "content": "原话",
                }
            ]
        }


def test_extract_day_splits_failed_large_batch():
    llm = SplitLLM()
    facts, ok = asyncio.run(
        extract_day(llm, SCOPE, records(50), batch_size=50)
    )
    assert ok is True
    assert len(facts) == 2
    assert llm.batch_sizes[0] == 50
    assert sorted(llm.batch_sizes[1:]) == [25, 25]


class RetryLLM:
    def __init__(self):
        self.calls = 0

    async def ask_json(self, system, user, *, scope="", timeout=0, temperature=0):
        self.calls += 1
        if self.calls == 1:
            raise LLMError("网络抖动", retryable=True)
        return {"points": []}


def test_extract_retries_retryable_error(monkeypatch):
    monkeypatch.setattr(extract_module, "EXTRACTION_RETRY_DELAY", 0.0)
    llm = RetryLLM()
    facts, ok = asyncio.run(extract_day(llm, SCOPE, records(3)))
    assert ok is True
    assert facts == []
    assert llm.calls == 2
