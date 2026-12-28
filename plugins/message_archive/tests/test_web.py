"""Dashboard 归档管理页后端：统计/列表/分页/过滤/查找/附件安全/导出/鉴权。

全部使用临时目录与合成数据。
"""

from __future__ import annotations

from archive_test_helpers import load_plugin_main, requires_astrbot

import asyncio
import base64
import json
import threading
from pathlib import Path

import pytest

from archive import query, web
from archive.config import Settings
from archive.store import MessageArchiveStore

SCOPE_A = "test_adapter:GroupMessage:1001@chatroom"
SCOPE_B = "test_adapter:FriendMessage:peer-one"
SCOPE_C = "test_adapter:GroupMessage:2002@chatroom"
DAY = "2026-12-01"
DAY2 = "2026-12-02"

# 1x1 透明 PNG（合成字节）
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def make_record(
    scope: str,
    *,
    message_id: str = "",
    text: str = "合成消息",
    day: str = DAY,
    ts: float = 1764583200.0,
    direction: str = "in",
    sender_id: str = "sender-1",
    sender_name: str = "合成发送者",
    types: list[str] | None = None,
    attachments: list[dict] | None = None,
    extra: dict | None = None,
    **fields,
):
    record = {
        "at": f"{day}T10:00:00+00:00",
        "ts": ts,
        "day": day,
        "scope": scope,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "message_id": message_id,
        "text": text,
        "direction": direction,
        "at_bot": False,
        "types": types if types is not None else ["text"],
        "attachments": attachments if attachments is not None else [],
    }
    if extra is not None:
        record["extra"] = extra
    record.update(fields)
    return record


@pytest.fixture()
def archive(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    store = MessageArchiveStore(messages)
    settings = Settings(
        capture_enabled=True,
        data_dir=data_dir,
        messages_dir=messages,
        plugin_data_dir=tmp_path / "plugin-data",
    )
    return data_dir, messages, store, settings


def write_media(data_dir: Path, name: str, content: bytes) -> Path:
    path = data_dir / "media" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ---------- 概览 / 会话 / 按天汇总 ----------


def test_overview_sessions_and_days(archive):
    data_dir, messages, store, settings = archive
    media_file = write_media(data_dir, "2026-12-01/pic.png", TINY_PNG)

    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="mid-a1",
            text="群里的第一条消息",
            day=DAY,
            ts=1764583201.0,
            group_name="合成测试群",
            attachments=[
                {
                    "kind": "image",
                    "path": "",
                    "file": "",
                    "name": "",
                    "size": 0,
                    "archive_path": str(media_file),
                    "archive_size": len(TINY_PNG),
                    "archive_sha256": "deadbeef",
                }
            ],
            types=["text", "image"],
        ),
    )
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="mid-a2",
            text="群里的第二条消息",
            day=DAY2,
            ts=1764669601.0,
            group_name="合成测试群",
        ),
    )
    store.append(
        SCOPE_B,
        make_record(
            SCOPE_B,
            message_id="mid-b1",
            text="私聊消息",
            day=DAY,
            sender_name="合成私聊对象",
        ),
    )
    store.append(
        SCOPE_C,
        make_record(
            SCOPE_C,
            message_id="mid-c1",
            text="没有可读群名的会话",
            day=DAY,
        ),
    )
    write_media(data_dir, "other.bin", b"abc")

    overview = web.archive_overview(data_dir, settings=settings)
    assert overview["stats"]["scopes"] == 3
    assert overview["stats"]["days"] == 2
    assert overview["stats"]["files"] == 4
    assert overview["stats"]["bytes"] > 0
    assert overview["media"]["files"] == 2
    assert overview["media"]["bytes"] == len(TINY_PNG) + 3
    assert overview["counts"]["records"] == 4
    assert overview["counts"]["attachments"] == 1
    assert overview["counts"]["with_attachments"] == 1
    assert overview["capture_enabled"] is True
    assert overview["data_dir"] == str(data_dir)
    assert overview["scan"]["truncated"] is False
    assert len(overview["by_scope"]) == 3
    assert {row["day"] for row in overview["by_day"]} == {DAY, DAY2}
    assert overview["migration"]["source"] == "recomputed"
    assert overview["migration"]["legacy_available"] is False

    sessions = web.list_sessions(data_dir)
    rows = {row["id"]: row for row in sessions["sessions"]}
    assert sessions["total"] == 3
    assert rows[SCOPE_A]["label"] == "合成测试群"
    assert rows[SCOPE_A]["label_source"] == "record_name"
    assert rows[SCOPE_A]["day_count"] == 2
    assert rows[SCOPE_A]["message_count"] == 2
    assert rows[SCOPE_A]["attachment_count"] == 1
    assert rows[SCOPE_A]["days"] == [DAY2, DAY]
    # 私聊从发送者字段取可读标签；群聊没有群名时不猜，标签留空。
    assert rows[SCOPE_B]["label"] == "合成私聊对象"
    assert rows[SCOPE_B]["label_source"] == "sender_name"
    assert rows[SCOPE_C]["label"] == ""
    assert rows[SCOPE_C]["label_source"] == ""

    days = web.day_summaries(data_dir, SCOPE_A)
    day_rows = {row["day"]: row for row in days["days"]}
    assert days["scope"] == SCOPE_A
    assert days["label"] == "合成测试群"
    assert day_rows[DAY]["counts"] == {
        "total": 1,
        "in": 1,
        "out": 0,
        "with_attachments": 1,
        "attachments": 1,
    }
    assert day_rows[DAY2]["counts"]["total"] == 1
    assert days["truncated"] is False


def test_legacy_emoji_attachment_ignored_in_display_and_counts(archive):
    data_dir, messages, store, settings = archive
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="mid-emoji",
            text="性压抑人群[表情]",
            day=DAY,
            group_name="合成测试群",
            types=["text", "emoji"],
            attachments=[
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 14}
            ],
        ),
    )
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="mid-img-emoji",
            text="图[图片][表情]",
            day=DAY,
            types=["text", "image", "emoji"],
            attachments=[
                {"kind": "image", "path": "", "file": "", "name": "", "size": 0},
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 7},
            ],
        ),
    )

    overview = web.archive_overview(data_dir, settings=settings)
    # 旧记录里的 emoji 伪附件不计入附件数/含附件消息数。
    assert overview["counts"]["attachments"] == 1
    assert overview["counts"]["with_attachments"] == 1

    rows = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    assert rows[SCOPE_A]["attachment_count"] == 1

    day_rows = {row["day"]: row for row in web.day_summaries(data_dir, SCOPE_A)["days"]}
    assert day_rows[DAY]["counts"]["attachments"] == 1
    assert day_rows[DAY]["counts"]["with_attachments"] == 1

    # 展示层：纯 emoji 旧记录不再渲染「附件 1」；混合记录只展示真实图片。
    by_id = {item["message_id"]: item for item in store.read_day(SCOPE_A, DAY)}
    emoji_public = web._public_record(
        data_dir, by_id["mid-emoji"], ref=0, scope=SCOPE_A, day=DAY
    )
    assert emoji_public["attachments"] == []
    mixed_public = web._public_record(
        data_dir, by_id["mid-img-emoji"], ref=1, scope=SCOPE_A, day=DAY
    )
    assert len(mixed_public["attachments"]) == 1
    assert mixed_public["attachments"][0]["kind"] == "image"


def test_sessions_prefer_latest_record_name_then_scope_names(archive):
    data_dir, messages, store, settings = archive
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="a1", day=DAY, group_name="旧群名"),
    )
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="a2", day=DAY, group_name="当天早先群名"),
    )
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="a3", day=DAY2, group_name="当天群名一"),
    )
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="a4", day=DAY2, group_name="当天群名二"),
    )
    # 旧记录没有 group_name：应退回 scope_names 索引。
    store.append(SCOPE_C, make_record(SCOPE_C, message_id="c1", day=DAY))
    # 私聊没有索引也没有记录名时仍用最近发送者名。
    store.append(
        SCOPE_B,
        make_record(SCOPE_B, message_id="b1", day=DAY, sender_name="合成私聊对象"),
    )
    index_path = data_dir / "scope_names.json"
    index_path.write_text(
        json.dumps(
            {
                SCOPE_A: {"name": "索引旧名", "updated_at": "2026-12-01T00:00:00+00:00"},
                SCOPE_C: {"name": "合成测试群C", "updated_at": "2026-12-02T00:00:00+00:00"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    rows = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    # 记录中的最新群名优先于索引。
    assert rows[SCOPE_A]["label"] == "当天群名二"
    assert rows[SCOPE_A]["label_source"] == "record_name"
    # 旧记录无 group_name 时退回索引。
    assert rows[SCOPE_C]["label"] == "合成测试群C"
    assert rows[SCOPE_C]["label_source"] == "scope_names"
    assert rows[SCOPE_B]["label"] == "合成私聊对象"
    assert rows[SCOPE_B]["label_source"] == "sender_name"

    days_a = web.day_summaries(data_dir, SCOPE_A)
    assert days_a["label"] == "当天群名二"
    assert days_a["label_source"] == "record_name"
    days_c = web.day_summaries(data_dir, SCOPE_C)
    assert days_c["label"] == "合成测试群C"
    assert days_c["label_source"] == "scope_names"

    overview = web.archive_overview(data_dir, settings=settings)
    by_scope = {row["scope"]: row for row in overview["by_scope"]}
    assert by_scope[SCOPE_A]["label"] == "当天群名二"
    assert by_scope[SCOPE_C]["label"] == "合成测试群C"


def test_sessions_scope_names_index_missing_or_bad_json_fallback(archive):
    data_dir, messages, store, _ = archive
    store.append(SCOPE_C, make_record(SCOPE_C, message_id="c1", day=DAY))
    store.append(
        SCOPE_B,
        make_record(SCOPE_B, message_id="b1", day=DAY, sender_name="合成私聊对象"),
    )

    # 索引缺失：不报错，回退原有逻辑（群聊无名为空，私聊用发送者名）。
    rows = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    assert rows[SCOPE_C]["label"] == ""
    assert rows[SCOPE_C]["label_source"] == ""
    assert rows[SCOPE_B]["label"] == "合成私聊对象"
    assert query.scope_names(messages) == {}
    assert query.scope_name(messages, SCOPE_C) == ""

    # 坏 JSON：按缺失处理，不抛异常。
    (data_dir / "scope_names.json").write_text("{not-json", encoding="utf-8")
    rows = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    assert rows[SCOPE_C]["label"] == ""
    assert rows[SCOPE_B]["label"] == "合成私聊对象"
    assert query.scope_names(messages) == {}
    assert web.day_summaries(data_dir, SCOPE_C)["label"] == ""


def test_overview_migration_recomputed_and_record(tmp_path, monkeypatch):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    store = MessageArchiveStore(messages)
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="mid-1", day=DAY))

    legacy = tmp_path / "memory-data" / "memory" / "messages"
    legacy_scope = legacy / SCOPE_A.encode("utf-8").hex()
    legacy_scope.mkdir(parents=True)
    (legacy_scope / f"{DAY}.jsonl").write_text(
        json.dumps(make_record(SCOPE_A, message_id="mid-legacy", day=DAY), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (legacy_scope / f"{DAY2}.jsonl").write_text(
        json.dumps(make_record(SCOPE_A, message_id="mid-pending", day=DAY2), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    status = web.migration_status(data_dir, legacy.parents[1])
    assert status["source"] == "recomputed"
    assert status["legacy_available"] is True
    assert status["legacy_files"] == 2
    assert status["present_in_archive"] == 1
    assert status["pending"] == 1

    (data_dir / "migration_report.json").write_text(
        json.dumps({"copied": 2, "skipped_existing": 1, "failed": 0, "skipped_bad": 0}),
        encoding="utf-8",
    )
    recorded = web.migration_status(data_dir)
    assert recorded["source"] == "record"
    assert recorded["record_file"] == "migration_report.json"
    assert recorded["record"]["copied"] == 2


# ---------- 消息分页 / 过滤 ----------


def test_messages_pagination_and_empty_day(archive):
    data_dir, _, store, _ = archive
    for index in range(5):
        store.append(
            SCOPE_A,
            make_record(
                SCOPE_A,
                message_id=f"mid-{index}",
                text=f"第 {index} 条消息",
                ts=1764583200.0 + index,
            ),
        )

    # 默认最新在前（倒序）；分页 offset/limit 不重不漏。
    first = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, limit=2, offset=0)
    assert first["total"] == 5
    assert first["exists"] is True
    assert first["sort"] == "desc"
    assert [row["ref"] for row in first["records"]] == [4, 3]
    assert [row["message_id"] for row in first["records"]] == ["mid-4", "mid-3"]
    assert first["truncated"] is False

    second = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, limit=2, offset=2)
    assert [row["ref"] for row in second["records"]] == [2, 1]
    third = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, limit=2, offset=4)
    assert [row["ref"] for row in third["records"]] == [0]
    assert third["records"][0]["message_id"] == "mid-0"
    seen = [row["ref"] for page in (first, second, third) for row in page["records"]]
    assert seen == [4, 3, 2, 1, 0] and len(set(seen)) == 5

    # 可选 sort=asc 保持旧→新，方便兼容脚本。
    ascending = web.list_messages(
        data_dir, scope=SCOPE_A, day=DAY, limit=2, offset=0, sort="asc"
    )
    assert ascending["sort"] == "asc"
    assert [row["ref"] for row in ascending["records"]] == [0, 1]
    with pytest.raises(web.WebError):
        web.list_messages(data_dir, scope=SCOPE_A, day=DAY, sort="sideways")

    missing = web.list_messages(data_dir, scope=SCOPE_A, day="2026-12-09")
    assert missing["exists"] is False
    assert missing["records"] == []
    assert missing["total"] == 0

    with pytest.raises(web.WebError):
        web.list_messages(data_dir, scope=SCOPE_A, day="../../etc/passwd")
    with pytest.raises(web.WebError):
        web.list_messages(data_dir, scope="bad\x00scope", day=DAY)


def test_list_messages_builds_public_record_only_for_current_page(archive, monkeypatch):
    data_dir, _, store, _ = archive
    for index in range(5):
        store.append(
            SCOPE_A,
            make_record(
                SCOPE_A,
                message_id=f"mid-{index}",
                text=f"第 {index} 条消息",
                ts=1764583200.0 + index,
            ),
        )
    built = []
    real = web._public_record

    def spy(*args, **kwargs):
        built.append(args[2] if len(args) > 2 else kwargs.get("ref"))
        return real(*args, **kwargs)

    monkeypatch.setattr(web, "_public_record", spy)

    day_page = web.list_messages(
        data_dir, scope=SCOPE_A, day=DAY, limit=2, offset=1
    )
    assert [row["ref"] for row in day_page["records"]] == [3, 2]
    assert built == [3, 2]

    built.clear()
    q_page = web.list_messages(
        data_dir, scope=SCOPE_A, day=DAY, q="第", limit=2, offset=1
    )
    assert q_page["total"] == 5
    assert [row["ref"] for row in q_page["records"]] == [3, 2]
    assert built == [3, 2]


def test_messages_keyword_filter_and_truncation(archive, monkeypatch):
    data_dir, _, store, _ = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="m1", text="今天讨论了香薰配方", day=DAY))
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="m2", text="无关内容", day=DAY, sender_name="香薰店主"),
    )
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="m3", text="香薰相关回复", day=DAY2))

    # 过滤后仍最新在前：同一天按文件顺序倒序，分页不重不漏。
    result = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, q="香薰", limit=1, offset=0)
    assert result["total"] == 2
    assert result["scan"]["matched"] == 2
    assert result["truncated"] is False
    assert len(result["records"]) == 1
    assert result["records"][0]["ref"] == 1
    assert result["records"][0]["message_id"] == "m2"
    page2 = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, q="香薰", limit=1, offset=1)
    assert page2["records"][0]["ref"] == 0
    assert page2["records"][0]["message_id"] == "m1"

    ranged = web.list_messages(
        data_dir,
        scope=SCOPE_A,
        day=DAY,
        q="香薰",
        start=DAY,
        end=DAY2,
    )
    assert ranged["total"] == 3
    assert {row["day"] for row in ranged["records"]} == {DAY, DAY2}
    assert [row["message_id"] for row in ranged["records"]] == ["m3", "m2", "m1"]

    with pytest.raises(web.WebError):
        web.list_messages(
            data_dir,
            scope=SCOPE_A,
            day=DAY,
            q="香薰",
            start="2026-11-01",
            end="2026-12-31",
        )

    monkeypatch.setattr(web, "MAX_FILTER_RECORDS", 1)
    truncated = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, q="香薰")
    assert truncated["truncated"] is True
    assert truncated["truncated_reason"] == "records"
    assert truncated["scan"]["records"] == 1


# ---------- 按 message_id 查找 ----------


def test_find_messages_exact_fuzzy_scope_and_budget(archive, monkeypatch):
    data_dir, _, store, _ = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="msg-alpha-111", text="第一条", day=DAY, ts=10.0))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="msg-alpha-222", text="第二条", day=DAY, ts=20.0))
    store.append(SCOPE_B, make_record(SCOPE_B, message_id="msg-beta-333", text="另一会话", day=DAY, ts=30.0))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="msg-alpha-444", text="次日", day=DAY2, ts=40.0))

    exact = web.find_messages(data_dir, q="msg-alpha-222", mode="exact")
    assert exact["hit_count"] == 1
    hit = exact["hits"][0]
    assert hit["match"] == "exact"
    assert hit["scope"] == SCOPE_A
    assert hit["day"] == DAY
    assert hit["ref"] == 1
    assert hit["record"]["message_id"] == "msg-alpha-222"

    fuzzy = web.find_messages(data_dir, q="alpha", mode="fuzzy")
    assert fuzzy["hit_count"] == 3
    assert all(item["match"] == "fuzzy" for item in fuzzy["hits"])

    by_scope = web.find_messages(data_dir, q="msg-", scope=SCOPE_B)
    assert [item["scope"] for item in by_scope["hits"]] == [SCOPE_B]

    no_hit = web.find_messages(data_dir, q="does-not-exist")
    assert no_hit["hit_count"] == 0
    assert no_hit["hits"] == []

    with pytest.raises(web.WebError):
        web.find_messages(data_dir, q="")
    with pytest.raises(web.WebError):
        web.find_messages(data_dir, q="x", mode="invalid")

    monkeypatch.setattr(web, "MAX_FIND_HITS", 1)
    limited = web.find_messages(data_dir, q="msg-", limit=1)
    assert limited["hit_count"] == 1
    assert limited["truncated"] is True
    assert limited["truncated_reason"] in ("hits", "records", "bytes", "time")


# ---------- 附件解析 / 安全 / 预览 ----------


def test_attachment_archive_path_priority_and_legacy_fallback(archive, tmp_path):
    data_dir, _, _, _ = archive
    archive_file = write_media(data_dir, "2026-12-01/archived.txt", b"archived-bytes")
    legacy_file = tmp_path / "legacy-dir" / "old.txt"
    legacy_file.parent.mkdir()
    legacy_file.write_bytes(b"legacy-bytes")
    missing = tmp_path / "legacy-dir" / "missing.txt"

    record = make_record(
        SCOPE_A,
        message_id="m-att",
        attachments=[
            {
                "kind": "file",
                "path": str(legacy_file),
                "name": "old.txt",
                "size": len(b"legacy-bytes"),
                "archive_path": str(archive_file),
                "archive_size": len(b"archived-bytes"),
                "archive_sha256": "abc123",
            },
            {
                "kind": "file",
                "path": str(legacy_file),
                "name": "legacy.txt",
                "size": len(b"legacy-bytes"),
            },
            {
                "kind": "file",
                "path": str(missing),
                "name": "gone.txt",
                "size": 10,
            },
        ],
    )

    first = web.resolve_attachment(data_dir, record, 0)
    assert first["available"] is True
    assert first["source"] == "archive_path"
    assert Path(first["_path"]) == archive_file.resolve()
    assert first["sha256"] == "abc123"
    assert first["display_name"] == "old.txt"

    second = web.resolve_attachment(data_dir, record, 1)
    assert second["available"] is True
    assert second["source"] == "path"
    assert Path(second["_path"]) == legacy_file.resolve()

    third = web.resolve_attachment(data_dir, record, 2)
    assert third["available"] is False
    assert third["reason"] == "not_found"

    with pytest.raises(web.WebError):
        web.resolve_attachment(data_dir, record, 9)


def test_attachment_rejects_traversal_and_outside_archive(archive, tmp_path):
    data_dir, _, _, _ = archive
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    traversal_file = tmp_path / "archive-data" / "media" / "ok.bin"
    traversal_file.parent.mkdir(parents=True)
    traversal_file.write_bytes(b"ok")
    traversal_path = str(traversal_file.parent / ".." / ".." / "secret.txt")

    record = make_record(
        SCOPE_A,
        attachments=[
            # archive_path 指向归档目录之外：必须拒绝
            {"kind": "file", "path": "", "archive_path": str(outside)},
            # path 含 ..：必须拒绝
            {"kind": "file", "path": traversal_path},
            # 相对路径：必须拒绝
            {"kind": "file", "path": "relative/path.txt"},
            # archive_path 为空字符串时回退 path（旧记录）
            {"kind": "file", "path": str(outside)},
        ],
    )
    assert web.resolve_attachment(data_dir, record, 0)["reason"] == "outside_archive"
    assert web.resolve_attachment(data_dir, record, 1)["reason"] == "invalid_path"
    assert web.resolve_attachment(data_dir, record, 2)["reason"] == "invalid_path"
    # 记录里明确列出的旧路径允许读取（不来自请求参数）。
    allowed = web.resolve_attachment(data_dir, record, 3)
    assert allowed["available"] is True
    assert allowed["source"] == "path"



@pytest.mark.skipif(web.json_response is None, reason="需要 AstrBot Web API 模块")
def test_attachment_api_ignores_request_path(archive, tmp_path):
    data_dir, _, _, _ = archive
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    # 请求参数里的 path 即使指向敏感文件也会被忽略，只按记录索引取附件。
    secret = tmp_path / "request-secret.txt"
    secret.write_text("nope", encoding="utf-8")
    record2 = make_record(
        SCOPE_A,
        attachments=[{"kind": "file", "path": str(outside)}],
    )
    fake_request = FakeRequest(
        username="admin",
        query={
            "scope": SCOPE_A,
            "day": DAY,
            "ref": "0",
            "idx": "0",
            "path": str(secret),
            "inline": "1",
        },
    )
    monkeypatch_request(fake_request)
    try:
        plugin = FakePlugin(
            Settings(
                capture_enabled=True,
                data_dir=data_dir,
                messages_dir=data_dir / "messages",
                plugin_data_dir=tmp_path,
            )
        )
        store = MessageArchiveStore(data_dir / "messages")
        store.append(SCOPE_A, record2)
        api = web.ArchiveWebAPI(plugin)
        response = asyncio.run(api.api_attachment())
        payload = json.loads(response.body)
        assert payload["attachment"]["source"] == "path"
        assert payload["attachment"]["available"] is True
    finally:
        restore_request()


def test_inline_thumbnail_and_non_image(archive):
    data_dir, _, _, _ = archive
    image_file = write_media(data_dir, "2026-12-01/tiny.png", TINY_PNG)
    text_file = write_media(data_dir, "2026-12-01/note.txt", b"hello")
    record = make_record(
        SCOPE_A,
        attachments=[
            {"kind": "image", "path": "", "archive_path": str(image_file), "name": "tiny.png"},
            {"kind": "file", "path": "", "archive_path": str(text_file), "name": "note.txt"},
            {
                "kind": "image",
                "path": "",
                "archive_path": str(data_dir / "media" / "missing.png"),
            },
        ],
    )
    data = web.inline_attachment(data_dir, record, 0, thumb=True)
    assert data["attachment"]["available"] is True
    assert data["inline"] is not None
    assert data["inline"]["base64"]
    assert data["inline"]["mime"].startswith("image/")
    assert image_file.read_bytes() == TINY_PNG  # 原文件未被改动

    original = web.inline_attachment(data_dir, record, 0, thumb=False)
    assert original["inline"] is not None
    assert base64.b64decode(original["inline"]["base64"]) == TINY_PNG

    non_image = web.inline_attachment(data_dir, record, 1)
    assert non_image["inline"] is None
    assert non_image["inline_error"]

    missing = web.inline_attachment(data_dir, record, 2)
    assert missing["attachment"]["available"] is False
    assert missing["inline"] is None
    assert missing["inline_error"] == "文件不可用"


# ---------- 导出 ----------


def test_export_day_formats_and_limits(archive, monkeypatch):
    data_dir, _, store, _ = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="m1", text="合成导出一", day=DAY))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="m2", text="合成导出二", day=DAY))

    jsonl = web.export_day(data_dir, scope=SCOPE_A, day=DAY, fmt="jsonl")
    assert jsonl["count"] == 2
    lines = [line for line in jsonl["content"].splitlines() if line.strip()]
    assert len(lines) == 2
    assert json.loads(lines[0])["message_id"] == "m1"
    assert jsonl["filename"].endswith(".jsonl")

    exported = web.export_day(data_dir, scope=SCOPE_A, day=DAY, fmt="json")
    parsed = json.loads(exported["content"])
    assert isinstance(parsed, list) and len(parsed) == 2
    assert exported["count"] == 2

    with pytest.raises(web.WebError) as missing:
        web.export_day(data_dir, scope=SCOPE_A, day=DAY2, fmt="jsonl")
    assert missing.value.status_code == 404
    with pytest.raises(web.WebError):
        web.export_day(data_dir, scope=SCOPE_A, day=DAY, fmt="yaml")
    with pytest.raises(web.WebError):
        web.export_day(data_dir, scope=SCOPE_A, day="../../etc/passwd", fmt="jsonl")

    monkeypatch.setattr(web, "MAX_EXPORT_RECORDS", 1)
    with pytest.raises(web.WebError):
        web.export_day(data_dir, scope=SCOPE_A, day=DAY, fmt="jsonl")
    monkeypatch.setattr(web, "MAX_EXPORT_RECORDS", 100)
    monkeypatch.setattr(web, "MAX_EXPORT_BYTES", 5)
    with pytest.raises(web.WebError):
        web.export_day(data_dir, scope=SCOPE_A, day=DAY, fmt="jsonl")


# ---------- Web 路由鉴权与注册 ----------


class FakeRequest:
    def __init__(self, *, username=None, query=None):
        self.username = username
        self.query = query or {}


_previous_request = None


def monkeypatch_request(fake):
    global _previous_request
    _previous_request = web.request
    web.request = fake


def restore_request():
    global _previous_request
    if _previous_request is not None:
        web.request = _previous_request
        _previous_request = None


class FakeContext:
    def __init__(self, admin="admin"):
        self._admin = admin

    def get_config(self):
        return {"dashboard": {"username": self._admin}}


class FakePlugin:
    def __init__(self, settings: Settings, admin="admin"):
        self.settings = settings
        self.context = FakeContext(admin)
        self.setup_error = ""


def parse_body(response):
    return json.loads(response.body.decode("utf-8"))


@pytest.mark.skipif(web.json_response is None, reason="需要 AstrBot Web API 模块")
def test_web_api_auth_and_handlers(archive):
    data_dir, _, store, settings = archive
    image_file = write_media(data_dir, "2026-12-01/pic.png", TINY_PNG)
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="mid-auth-1",
            text="鉴权测试消息",
            day=DAY,
            attachments=[
                {
                    "kind": "image",
                    "path": "",
                    "archive_path": str(image_file),
                    "name": "pic.png",
                }
            ],
        ),
    )
    plugin = FakePlugin(settings, admin="admin")
    api = web.ArchiveWebAPI(plugin)

    # 未登录：所有接口 401（包括导出）
    monkeypatch_request(FakeRequest(username=None, query={"scope": SCOPE_A, "day": DAY}))
    try:
        for handler in (
            api.api_stats,
            api.api_sessions,
            api.api_days,
            api.api_messages,
            api.api_find,
            api.api_attachment,
            api.api_download,
            api.api_export,
            api.api_refresh_names,
        ):
            response = asyncio.run(handler())
            assert response.status_code == 401
            assert parse_body(response)["status"] == "error"
    finally:
        restore_request()

    # 普通登录用户：读接口 200，导出 403
    monkeypatch_request(
        FakeRequest(
            username="viewer",
            query={"scope": SCOPE_A, "day": DAY, "q": "mid-auth"},
        )
    )
    try:
        stats = asyncio.run(api.api_stats())
        assert stats.status_code == 200
        stats_body = parse_body(stats)
        assert stats_body["isAdmin"] is False
        assert stats_body["stats"]["scopes"] == 1

        sessions = asyncio.run(api.api_sessions())
        assert sessions.status_code == 200
        assert parse_body(sessions)["sessions"][0]["id"] == SCOPE_A

        days = asyncio.run(api.api_days())
        assert days.status_code == 200
        assert parse_body(days)["days"][0]["day"] == DAY

        messages = asyncio.run(api.api_messages())
        assert messages.status_code == 200
        message_body = parse_body(messages)
        assert message_body["total"] == 1
        assert message_body["records"][0]["message_id"] == "mid-auth-1"

        find = asyncio.run(api.api_find())
        assert find.status_code == 200
        assert parse_body(find)["hit_count"] == 1

        export = asyncio.run(api.api_export())
        assert export.status_code == 403
    finally:
        restore_request()

    # 管理员：导出 200；附件元数据/预览/下载 200
    monkeypatch_request(
        FakeRequest(
            username="admin",
            query={
                "scope": SCOPE_A,
                "day": DAY,
                "ref": "0",
                "idx": "0",
                "inline": "1",
                "format": "json",
            },
        )
    )
    try:
        export = asyncio.run(api.api_export())
        assert export.status_code == 200
        export_body = parse_body(export)
        assert export_body["count"] == 1
        assert export_body["format"] == "json"

        attachment = asyncio.run(api.api_attachment())
        assert attachment.status_code == 200
        attachment_body = parse_body(attachment)
        assert attachment_body["attachment"]["available"] is True
        assert attachment_body["inline"]["base64"]

        download = asyncio.run(api.api_download())
        assert download.status_code == 200
        assert Path(download.path) == image_file.resolve()

        # 附件不存在返回 404，不泄露内部异常
        web.request = FakeRequest(username="admin", query={"scope": SCOPE_A, "day": DAY, "ref": "9", "idx": "0"})
        missing = asyncio.run(api.api_attachment())
        assert missing.status_code == 404

        # 非法日期返回 400
        web.request = FakeRequest(username="admin", query={"scope": SCOPE_A, "day": "../../secret"})
        bad = asyncio.run(api.api_messages())
        assert bad.status_code == 400
    finally:
        restore_request()


@pytest.mark.skipif(web.json_response is None, reason="需要 AstrBot Web API 模块")
def test_web_api_refresh_names(archive):
    data_dir, _, _, settings = archive
    plugin = FakePlugin(settings, admin="admin")
    calls = []

    async def fake_refresh(scopes=None, *, only_missing=True):
        calls.append((scopes, only_missing))
        return {
            "ok": True,
            "scanned": 2,
            "updated": 1,
            "skipped": 1,
            "failed": 0,
            "scopes": [],
        }

    plugin.refresh_group_names = fake_refresh
    api = web.ArchiveWebAPI(plugin)

    # 普通登录用户：403，不调用刷新
    monkeypatch_request(FakeRequest(username="viewer", query={}))
    try:
        denied = asyncio.run(api.api_refresh_names())
        assert denied.status_code == 403
    finally:
        restore_request()
    assert calls == []

    # 管理员：默认只补缺失（only_missing=True）
    monkeypatch_request(FakeRequest(username="admin", query={}))
    try:
        ok = asyncio.run(api.api_refresh_names())
        assert ok.status_code == 200
        body = parse_body(ok)
        assert body["updated"] == 1
        assert body["isAdmin"] is True
    finally:
        restore_request()
    assert calls[-1] == (None, True)

    # 指定 scope + all=1：只处理该会话且刷新全部（only_missing=False）
    monkeypatch_request(
        FakeRequest(username="admin", query={"scope": SCOPE_A, "all": "1"})
    )
    try:
        scoped = asyncio.run(api.api_refresh_names())
        assert scoped.status_code == 200
    finally:
        restore_request()
    assert calls[-1] == ([SCOPE_A], False)

    # 插件没有 refresh_group_names → 501，不泄露内部异常
    plain = FakePlugin(settings, admin="admin")
    api2 = web.ArchiveWebAPI(plain)
    monkeypatch_request(FakeRequest(username="admin", query={}))
    try:
        missing = asyncio.run(api2.api_refresh_names())
        assert missing.status_code == 501
    finally:
        restore_request()


def test_register_web_apis_routes():
    routes = []

    class FakeRegistrationContext:
        def register_web_api(self, route, handler, methods, desc):
            routes.append((route, handler, methods, desc))

    plugin = FakePlugin(
        Settings(data_dir=Path("."), messages_dir=Path("."), plugin_data_dir=Path("."))
    )
    web.register_web_apis(plugin, FakeRegistrationContext())
    names = {route for route, _, _, _ in routes}
    assert names == {
        "/message_archive/stats",
        "/message_archive/sessions",
        "/message_archive/days",
        "/message_archive/messages",
        "/message_archive/find",
        "/message_archive/attachment",
        "/message_archive/download",
        "/message_archive/export",
        "/message_archive/refresh_names",
        "/message_archive/backfill_remote",
    }
    methods_by_route = {route: methods for route, _, methods, _ in routes}
    assert methods_by_route["/message_archive/refresh_names"] == ["POST"]
    assert methods_by_route["/message_archive/backfill_remote"] == ["POST"]
    assert all(
        methods == ["GET"]
        for route, methods in methods_by_route.items()
        if route not in ("/message_archive/refresh_names", "/message_archive/backfill_remote")
    )

    # 没有 register_web_api 的宿主不会导致初始化失败
    class NoWebContext:
        pass

    web.register_web_apis(plugin, NoWebContext())


@requires_astrbot
def test_plugin_initializes_with_web_registration(archive, monkeypatch):
    data_dir, messages, _, _ = archive
    main = load_plugin_main()

    routes = []

    class FakePluginContext:
        def register_web_api(self, route, handler, methods, desc):
            routes.append(route)

    monkeypatch.setattr(
        main.StarTools,
        "get_data_dir",
        staticmethod(lambda name: data_dir.parent / "plugin-data" / name),
    )
    plugin = main.MessageArchivePlugin(FakePluginContext(), {"data_dir": str(data_dir)})
    plugin._setup()
    assert plugin.settings is not None
    assert plugin.settings.messages_dir == messages
    assert "/message_archive/stats" in routes
    assert "/message_archive/export" in routes


def test_legacy_extra_and_neutral_event_fields_are_generic(archive):
    data_dir, _, store, _ = archive
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="legacy-1",
            text="旧记录",
            extra={
                "golem_event": {
                    "kind": "recall",
                    "target_message_id": "legacy-target",
                    "text": "旧事件附加信息",
                }
            },
        ),
    )
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="neutral-1",
            text="[撤回] 撤回了一条消息",
            types=["recall"],
            archive_event={
                "kind": "recall",
                "target_message_id": "neutral-target",
                "operator_name": "操作者",
            },
            raw_event={"notice": "recall", "token": "synthetic-raw-value"},
        ),
    )

    listing = web.list_messages(data_dir, scope=SCOPE_A, day=DAY, limit=10)
    records = {item["message_id"]: item for item in listing["records"]}
    legacy = records["legacy-1"]
    assert legacy["extra"]["golem_event"]["target_message_id"] == "legacy-target"
    assert legacy["archive_event"] is None
    assert legacy["raw_event"] is None
    neutral = records["neutral-1"]
    assert neutral["archive_event"]["kind"] == "recall"
    assert neutral["archive_event"]["operator_name"] == "操作者"
    assert neutral["raw_event"]["token"] == "synthetic-raw-value"

    # 旧 extra 字段与 archive_event 文本均可被通用关键词搜索命中。
    for needle, expected_id in (
        ("legacy-target", "legacy-1"),
        ("neutral-target", "neutral-1"),
        ("操作者", "neutral-1"),
    ):
        found = web.list_messages(
            data_dir, scope=SCOPE_A, day=DAY, q=needle, limit=10
        )
        assert [item["message_id"] for item in found["records"]] == [expected_id]

    found_global = web.find_messages(data_dir, q="legacy-1")
    assert found_global["hits"]
    assert found_global["hits"][0]["record"]["message_id"] == "legacy-1"


@pytest.mark.skipif(web.json_response is None, reason="需要 AstrBot Web API 模块")
def test_web_api_scans_run_off_event_loop(archive, monkeypatch):
    data_dir, _, store, settings = archive
    store.append(
        SCOPE_A,
        make_record(SCOPE_A, message_id="mid-thread", text="线程测试", day=DAY),
    )
    plugin = FakePlugin(settings, admin="admin")
    api = web.ArchiveWebAPI(plugin)
    main_ident = threading.get_ident()
    seen = {}
    real_overview = web.archive_overview

    def spy_overview(*args, **kwargs):
        seen["overview"] = threading.get_ident()
        return real_overview(*args, **kwargs)

    real_list = web.list_messages

    def spy_list(*args, **kwargs):
        seen["list"] = threading.get_ident()
        return real_list(*args, **kwargs)

    monkeypatch.setattr(web, "archive_overview", spy_overview)
    monkeypatch.setattr(web, "list_messages", spy_list)
    monkeypatch_request(
        FakeRequest(username="admin", query={"scope": SCOPE_A, "day": DAY})
    )
    try:
        stats = asyncio.run(api.api_stats())
        assert stats.status_code == 200
        messages = asyncio.run(api.api_messages())
        assert messages.status_code == 200
    finally:
        restore_request()
    assert seen["overview"] != main_ident
    assert seen["list"] != main_ident
