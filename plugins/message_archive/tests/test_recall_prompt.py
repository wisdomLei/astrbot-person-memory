"""LLM 请求的近期撤回事件提示：格式、TTL/数量上限、会话隔离与插件钩子。"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive import assistant
from archive.store import MessageArchiveStore

SCOPE_A = "test_adapter:GroupMessage:room-a@chatroom"
SCOPE_B = "test_adapter:GroupMessage:room-b@chatroom"


def _now_stamp(year=2025, month=12, day=1, hour=10, minute=0) -> float:
    # 朴素本地时间 -> 与记录写入时本地日期/时间戳一致，避免测试受宿主时区影响。
    return datetime(year, month, day, hour, minute).astimezone().timestamp()


NOW = _now_stamp()
DAY = datetime.fromtimestamp(NOW).strftime("%Y-%m-%d")


def _write(
    root: Path,
    scope: str,
    *,
    ts: float,
    message_id: str,
    archive_event: dict | None = None,
    text: str = "普通消息",
    day: str | None = None,
    extra: dict | None = None,
) -> None:
    store = MessageArchiveStore(root)
    record = {
        "at": datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds"),
        "ts": ts,
        "day": day or datetime.fromtimestamp(ts).strftime("%Y-%m-%d"),
        "scope": scope,
        "sender_id": "user_a",
        "sender_name": "用户甲",
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
        "attachments": [],
    }
    if archive_event is not None:
        record["types"] = ["recall"]
        record["archive_event"] = archive_event
    if extra is not None:
        record["extra"] = extra
    assert store.append(scope, record) is not None


def _recall(
    scope: str,
    *,
    ts: float,
    target: str,
    operator: str = "操作者甲",
    author: str = "原作者乙",
    notice: str = "撤回了一条消息",
    message_id: str | None = None,
    **extra,
) -> None:
    _write(
        Path(extra.pop("root")),
        scope,
        ts=ts,
        message_id=message_id or f"evt-{target}",
        text=f"[撤回] {notice}",
        archive_event={
            "kind": "recall",
            "target_message_id": target,
            "text": notice,
            "operator_name": operator,
            "author_name": author,
        },
    )


def test_block_summary_is_platform_neutral_and_points_to_tool(tmp_path):
    root = tmp_path / "messages"
    _recall(
        SCOPE_A,
        root=root,
        ts=NOW - 60,
        target="target-1",
        operator="用户甲",
        author="用户乙",
        notice="用户乙撤回了一条消息",
    )
    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW)
    assert len(events) == 1
    block = assistant.format_recent_recall_block(root, scope=SCOPE_A, now=NOW)
    assert block.startswith(assistant.RECALL_CONTEXT_BLOCK_START)
    assert block.endswith(assistant.RECALL_CONTEXT_BLOCK_END)
    assert "被撤回消息 ID：target-1" in block
    assert "操作者：用户甲" in block
    assert "原作者：用户乙" in block
    assert "撤回提示：用户乙撤回了一条消息" in block
    assert assistant.RECALL_CONTEXT_TOOL in block
    assert "原文" in block and "附件" in block and "原图" in block
    lowered = block.casefold()
    for forbidden in ("golem", "wechat", "微信"):
        assert forbidden not in lowered

    # 操作者与作者相同、无原文时摘要不重复字段，并带未知 ID 兜底。
    _write(
        root,
        SCOPE_A,
        ts=NOW - 30,
        message_id="evt-unknown",
        text="[撤回] 撤回了一条消息",
        archive_event={"kind": "recall", "operator_name": "用户甲"},
    )
    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW)
    unknown = events[-1]
    assert unknown["target_message_id"] == ""
    assert unknown["operator_name"] == "用户甲"


def test_ttl_boundaries_and_future_records(tmp_path):
    root = tmp_path / "messages"
    old = NOW - assistant.RECALL_CONTEXT_TTL_S - 5
    boundary = NOW - assistant.RECALL_CONTEXT_TTL_S
    recent = NOW - 5
    future = NOW + 60
    _recall(SCOPE_A, root=root, ts=old, target="too-old")
    _recall(SCOPE_A, root=root, ts=boundary, target="at-boundary")
    _recall(SCOPE_A, root=root, ts=recent, target="recent")
    _recall(SCOPE_A, root=root, ts=future, target="future")

    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW)
    assert [item["target_message_id"] for item in events] == [
        "at-boundary",
        "recent",
    ]

    # 可配置 TTL 过期后不再返回。
    assert (
        assistant.recent_recall_events(
            root, scope=SCOPE_A, now=NOW + 30, ttl_s=10
        )
        == []
    )
    assert assistant.format_recent_recall_block(
        root, scope=SCOPE_A, now=NOW + 30, ttl_s=10
    ) == ""


def test_max_items_newest_and_deduplicated(tmp_path):
    root = tmp_path / "messages"
    for index in range(7):
        _recall(
            SCOPE_A,
            root=root,
            ts=NOW - 70 + index * 10,
            target=f"target-{index}",
            notice=f"第 {index} 条撤回",
        )
    # 同一目标重复撤回：保留最新一条。
    _recall(
        SCOPE_A,
        root=root,
        ts=NOW - 5,
        target="target-3",
        notice="重复撤回的新提示",
    )
    events = assistant.recent_recall_events(
        root,
        scope=SCOPE_A,
        now=NOW,
        max_items=assistant.RECALL_CONTEXT_MAX_ITEMS,
    )
    assert len(events) == assistant.RECALL_CONTEXT_MAX_ITEMS
    ids = [item["target_message_id"] for item in events]
    # 去重后 target-3 只出现一次且取最新提示；最新 5 条按旧→新排列。
    assert ids.count("target-3") == 1
    assert ids == ["target-2", "target-4", "target-5", "target-6", "target-3"]
    assert events[-1]["notice_text"] == "重复撤回的新提示"
    assert "target-0" not in ids and "target-1" not in ids
    assert events == sorted(events, key=lambda item: item["ts"])

    limited = assistant.recent_recall_events(
        root, scope=SCOPE_A, now=NOW, max_items=2
    )
    assert [item["target_message_id"] for item in limited] == [
        "target-6",
        "target-3",
    ]
    assert assistant.recent_recall_events(
        root, scope=SCOPE_A, now=NOW, max_items=0
    ) == []


def test_sessions_are_isolated_and_old_extra_is_ignored(tmp_path):
    root = tmp_path / "messages"
    _recall(SCOPE_A, root=root, ts=NOW - 20, target="target-a")
    _recall(SCOPE_B, root=root, ts=NOW - 10, target="target-b")
    _write(
        root,
        SCOPE_A,
        ts=NOW - 15,
        message_id="legacy-1",
        text="旧记录",
        extra={"golem_event": {"kind": "recall", "target_message_id": "legacy-target"}},
    )
    _write(
        root,
        SCOPE_A,
        ts=NOW - 5,
        message_id="other-event",
        text="普通通知",
        archive_event={"kind": "notice", "target_message_id": "not-recall"},
    )

    block_a = assistant.format_recent_recall_block(
        root, scope=SCOPE_A, now=NOW
    )
    block_b = assistant.format_recent_recall_block(
        root, scope=SCOPE_B, now=NOW
    )
    assert "target-a" in block_a
    assert "target-b" not in block_a
    assert "legacy-target" not in block_a
    assert "not-recall" not in block_a
    assert "target-b" in block_b
    assert "target-a" not in block_b


def test_no_recall_returns_empty_and_injection_preserves_prompt(tmp_path):
    root = tmp_path / "messages"
    req = SimpleNamespace(system_prompt="BASE")
    assert (
        assistant.inject_recent_recalls_into_request(
            req, root, scope=SCOPE_A, now=NOW
        )
        is False
    )
    assert req.system_prompt == "BASE"

    _write(root, SCOPE_A, ts=NOW - 10, message_id="normal-1", text="普通消息")
    assert (
        assistant.inject_recent_recalls_into_request(
            req, root, scope=SCOPE_A, now=NOW
        )
        is False
    )
    assert req.system_prompt == "BASE"

    _recall(SCOPE_A, root=root, ts=NOW - 5, target="target-a")
    assert (
        assistant.inject_recent_recalls_into_request(
            req, root, scope=SCOPE_A, now=NOW
        )
        is True
    )
    assert req.system_prompt.startswith("BASE\n\n")
    assert assistant.RECALL_CONTEXT_BLOCK_START in req.system_prompt
    first = req.system_prompt
    # 幂等：同一请求已带标记时不重复追加。
    assert (
        assistant.inject_recent_recalls_into_request(
            req, root, scope=SCOPE_A, now=NOW
        )
        is False
    )
    assert req.system_prompt == first

    empty_req = SimpleNamespace(system_prompt=None)
    assert (
        assistant.inject_recent_recalls_into_request(
            empty_req, root, scope=SCOPE_A, now=NOW
        )
        is True
    )
    assert empty_req.system_prompt.startswith(assistant.RECALL_CONTEXT_BLOCK_START)


def test_recall_spanning_midnight_is_found(tmp_path):
    root = tmp_path / "messages"
    now = _now_stamp(2025, 12, 1, 0, 10)
    previous = now - 20 * 60
    _recall(SCOPE_A, root=root, ts=previous, target="midnight-target")
    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=now)
    assert [item["target_message_id"] for item in events] == ["midnight-target"]


def test_corrupt_jsonl_lines_are_skipped(tmp_path):
    root = tmp_path / "messages"
    _recall(SCOPE_A, root=root, ts=NOW - 20, target="target-ok")
    path = root / SCOPE_A.encode("utf-8").hex() / f"{DAY}.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write("{broken\n")
        handle.write('"not-an-object"\n')
    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW)
    assert [item["target_message_id"] for item in events] == ["target-ok"]


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    return plugin


class HookEvent:
    def __init__(self, scope: str) -> None:
        self.unified_msg_origin = scope


@requires_astrbot
def test_plugin_hook_injects_only_current_session_and_respects_switch(
    tmp_path, monkeypatch
):
    plugin = make_plugin(tmp_path, monkeypatch)
    root = tmp_path / "message_archive" / "messages"
    now = __import__("time").time()
    _recall(SCOPE_A, root=root, ts=now - 10, target="target-a")
    _recall(SCOPE_B, root=root, ts=now - 5, target="target-b")

    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(
        plugin.inject_recent_recalls(HookEvent(SCOPE_A), req)
    )
    assert "target-a" in req.system_prompt
    assert "target-b" not in req.system_prompt
    assert assistant.RECALL_CONTEXT_TOOL in req.system_prompt

    other_req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(
        plugin.inject_recent_recalls(HookEvent(SCOPE_B), other_req)
    )
    assert "target-b" in other_req.system_prompt
    assert "target-a" not in other_req.system_prompt

    no_event_req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(
        plugin.inject_recent_recalls(HookEvent("test_adapter:FriendMessage:none"), no_event_req)
    )
    assert no_event_req.system_prompt == "BASE"

    # 关闭 AI 工具时也不注入工具提示。
    disabled = make_plugin(
        tmp_path / "disabled", monkeypatch, {"ai_tools_enabled": False}
    )
    disabled_root = tmp_path / "disabled" / "message_archive" / "messages"
    _recall(SCOPE_A, root=disabled_root, ts=now - 10, target="target-disabled")
    disabled_req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(
        disabled.inject_recent_recalls(HookEvent(SCOPE_A), disabled_req)
    )
    assert disabled_req.system_prompt == "BASE"

    # 即使允许跨会话查询工具，提示注入仍只看当前会话。
    cross = make_plugin(
        tmp_path / "cross", monkeypatch, {"ai_tool_cross_scope": True}
    )
    cross_root = tmp_path / "cross" / "message_archive" / "messages"
    _recall(SCOPE_A, root=cross_root, ts=now - 10, target="target-cross-a")
    _recall(SCOPE_B, root=cross_root, ts=now - 5, target="target-cross-b")
    cross_req = SimpleNamespace(system_prompt="")
    asyncio.run(cross.inject_recent_recalls(HookEvent(SCOPE_A), cross_req))
    assert "target-cross-a" in cross_req.system_prompt
    assert "target-cross-b" not in cross_req.system_prompt

    # 损坏归档文件不会让钩子抛异常。
    corrupt = SimpleNamespace(system_prompt="BASE")
    bad_scope = "test_adapter:GroupMessage:bad@chatroom"
    bad_file = (
        root / bad_scope.encode("utf-8").hex() / f"{DAY}.jsonl"
    )
    bad_file.parent.mkdir(parents=True, exist_ok=True)
    bad_file.write_text("{broken\n", encoding="utf-8")
    asyncio.run(plugin.inject_recent_recalls(HookEvent(bad_scope), corrupt))
    assert corrupt.system_prompt == "BASE"


def test_recent_recall_events_caches_unchanged_day_files(tmp_path, monkeypatch):
    root = tmp_path / "messages"
    _write(root, SCOPE_A, ts=NOW - 30, message_id="normal-1", text="普通消息")
    calls = []
    real = assistant.web._iter_budgeted

    def spy(path, budget):
        calls.append(Path(path))
        return real(path, budget)

    monkeypatch.setattr(assistant.web, "_iter_budgeted", spy)
    assert assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW) == []
    assert len(calls) == 1

    # 当天没有撤回事件也会缓存，文件未变时后续请求只 stat 不重读。
    assert assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW + 1) == []
    assert len(calls) == 1

    # 追加撤回记录后文件签名变化，缓存失效并重新扫描。
    _recall(SCOPE_A, root=root, ts=NOW - 5, target="target-cached")
    events = assistant.recent_recall_events(root, scope=SCOPE_A, now=NOW)
    assert [item["target_message_id"] for item in events] == ["target-cached"]
    assert len(calls) == 2


@requires_astrbot
def test_plugin_recall_injection_runs_off_event_loop(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    root = tmp_path / "message_archive" / "messages"
    now = __import__("time").time()
    _recall(SCOPE_A, root=root, ts=now - 10, target="target-thread")
    seen = []
    real = assistant.inject_recent_recalls_into_request

    def spy(*args, **kwargs):
        seen.append(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(assistant, "inject_recent_recalls_into_request", spy)
    req = SimpleNamespace(system_prompt="BASE")
    asyncio.run(plugin.inject_recent_recalls(HookEvent(SCOPE_A), req))
    assert "target-thread" in req.system_prompt
    assert seen and seen[0] != threading.get_ident()
