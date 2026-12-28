"""增量统计缓存（stats_cache）行为测试。

覆盖：缓存命中复用、size/mtime 变更触发单文件重扫、采集写入增量、
保留策略删除清理、缓存损坏/旧版本重建、外部新增文件、以及概览/会话计数
与「直接全量扫描」的旧实现保持一致。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from archive import stats_cache, web
from archive.config import Settings
from archive.retention import prune_archive
from archive.store import MessageArchiveStore

SCOPE_A = "test_adapter:GroupMessage:1001@chatroom"
SCOPE_B = "test_adapter:FriendMessage:peer-one"
DAY = "2026-12-01"
DAY2 = "2026-12-02"


def make_record(
    scope: str,
    *,
    message_id: str = "",
    text: str = "合成消息",
    day: str = DAY,
    direction: str = "in",
    sender_name: str = "合成发送者",
    attachments: list[dict] | None = None,
    **fields,
):
    record = {
        "at": f"{day}T10:00:00+00:00",
        "ts": 1764583200.0,
        "day": day,
        "scope": scope,
        "sender_id": "sender-1",
        "sender_name": sender_name,
        "message_id": message_id,
        "text": text,
        "direction": direction,
        "at_bot": False,
        "types": ["text"],
        "attachments": attachments if attachments is not None else [],
    }
    record.update(fields)
    return record


@pytest.fixture()
def archive(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    stats_cache.reset_stats_cache(messages)  # 先清空，确保 store 与测试共享同一实例
    store = MessageArchiveStore(messages)
    settings = Settings(
        capture_enabled=True,
        data_dir=data_dir,
        messages_dir=messages,
        plugin_data_dir=tmp_path / "plugin-data",
    )
    return data_dir, messages, store, settings


def full_scan_counts(data_dir: Path) -> dict:
    """旧实现（全量扫描）的口径：概览与会话计数参考值。"""
    messages_root = data_dir / "messages"
    overview_records = 0
    overview_attachments = 0
    overview_with_attachments = 0
    per_scope: dict[str, dict] = {}
    for scope in web.list_scopes(messages_root):
        scope_records = 0
        scope_attachments = 0
        for day in web.list_days(messages_root, scope):
            for record in web.iter_records(messages_root, scope, day):
                attachments = record.get("attachments")
                count = len(attachments) if isinstance(attachments, list) else 0
                overview_records += 1
                scope_records += 1
                overview_attachments += count
                scope_attachments += count
                if count:
                    overview_with_attachments += 1
        per_scope[scope] = {
            "records": scope_records,
            "attachments": scope_attachments,
        }
    return {
        "records": overview_records,
        "attachments": overview_attachments,
        "with_attachments": overview_with_attachments,
        "per_scope": per_scope,
    }


def spy_scan(monkeypatch):
    real = stats_cache.scan_day_file
    calls: list[str] = []

    def wrapper(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(stats_cache, "scan_day_file", wrapper)
    return calls


# ------------------------------------------------------------ 缓存命中复用


def test_cache_hit_reuses_without_rescan(archive, monkeypatch):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a2", day=DAY2))
    store.append(SCOPE_B, make_record(SCOPE_B, message_id="b1", day=DAY))

    # 缓存文件已随采集写入落到归档根目录。
    assert (data_dir / stats_cache.STATS_CACHE_FILENAME).is_file()

    calls = spy_scan(monkeypatch)
    overview = web.archive_overview(data_dir, settings=settings)
    # size + mtime_ns 全部命中，不应再重扫任何 day 文件。
    assert calls == []
    assert overview["counts"]["records"] == 3
    assert overview["scan"]["truncated"] is False

    calls.clear()
    sessions = web.list_sessions(data_dir)
    assert calls == []
    rows = {row["id"]: row for row in sessions["sessions"]}
    assert rows[SCOPE_A]["message_count"] == 2


# ------------------------------------------------------------ size/mtime 变更单文件重扫


def test_size_change_triggers_single_file_rescan(archive, monkeypatch):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    store.append(SCOPE_B, make_record(SCOPE_B, message_id="b1", day=DAY))
    web.archive_overview(data_dir, settings=settings)  # 预热缓存

    # 外部直接给 SCOPE_A 的 day 文件追加一条记录（模拟外部写入 / 其他进程）。
    target = messages / SCOPE_A.encode("utf-8").hex() / f"{DAY}.jsonl"
    extra = make_record(SCOPE_A, message_id="a2", day=DAY)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(extra, ensure_ascii=False) + "\n")

    calls = spy_scan(monkeypatch)
    overview = web.archive_overview(data_dir, settings=settings)
    # 只有一个文件的 size/mtime 变了 → 只重扫这一个文件。
    assert calls == [str(target)]
    assert overview["counts"]["records"] == 3
    by_scope = {row["scope"]: row for row in overview["by_scope"]}
    assert by_scope[SCOPE_A]["records"] == 2
    assert by_scope[SCOPE_B]["records"] == 1


def test_mtime_only_change_triggers_rescan(archive, monkeypatch):
    data_dir, messages, store, settings = archive
    path_out = store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    assert path_out is not None
    web.archive_overview(data_dir, settings=settings)
    # 仅改动 mtime（内容不变）。
    import os

    stat = path_out.stat()
    os.utime(path_out, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

    calls = spy_scan(monkeypatch)
    web.archive_overview(data_dir, settings=settings)
    assert calls == [str(path_out)]


# ------------------------------------------------------------ 采集写入增量


def test_append_increments_cache_without_rescan(archive, monkeypatch):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    cache = stats_cache.get_stats_cache(messages)
    stat = (messages / SCOPE_A.encode("utf-8").hex() / f"{DAY}.jsonl").stat()
    assert cache.get_cached(SCOPE_A, DAY, size=stat.st_size, mtime_ns=stat.st_mtime_ns)

    calls = spy_scan(monkeypatch)
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="a2",
            day=DAY,
            attachments=[{"kind": "image", "path": "", "archive_path": ""}],
        ),
    )
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a3", day=DAY))
    # 追加走增量累加，不重扫。
    assert calls == []

    entry = cache.get_stale(SCOPE_A, DAY)
    assert entry["records"] == 3
    assert entry["attachments"] == 1
    assert entry["with_attachments"] == 1

    overview = web.archive_overview(data_dir, settings=settings)
    assert calls == []
    assert overview["counts"]["records"] == 3
    assert overview["counts"]["attachments"] == 1


# ------------------------------------------------------------ 删除清理


def test_prune_deletes_cache_entries(tmp_path):
    data_dir = tmp_path / "archive-data"
    messages = data_dir / "messages"
    stats_cache.reset_stats_cache(messages)  # 先清空，确保 store 与测试共享同一实例
    store = MessageArchiveStore(messages)
    from datetime import datetime, timezone

    old_day = "2020-01-01"
    new_day = "2026-12-14"
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="old", day=old_day))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="new", day=new_day))
    cache = stats_cache.get_stats_cache(messages)
    assert cache.get_stale(SCOPE_A, old_day) is not None

    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    report = prune_archive(data_dir, retention_days=7, dry_run=False, now=now)
    assert report["messages"]["deleted_files"] == 1
    # 过期 day 文件的缓存项被清除，新文件保留。
    assert cache.get_stale(SCOPE_A, old_day) is None
    assert cache.get_stale(SCOPE_A, new_day) is not None


# ------------------------------------------------------------ 缓存损坏 / 旧版本重建


@pytest.mark.parametrize(
    "corrupt",
    [
        "{not-json",
        "[1,2,3]",
        json.dumps({"version": 999, "entries": {}}),
        json.dumps({"version": stats_cache.STATS_CACHE_VERSION, "entries": "oops"}),
    ],
)
def test_corrupt_or_old_cache_rebuilds(archive, corrupt):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    store.append(SCOPE_B, make_record(SCOPE_B, message_id="b1", day=DAY))
    web.archive_overview(data_dir, settings=settings)

    (data_dir / stats_cache.STATS_CACHE_FILENAME).write_text(corrupt, encoding="utf-8")
    stats_cache.reset_stats_cache(messages)  # 强制从磁盘重载，模拟重启/外部改坏

    overview = web.archive_overview(data_dir, settings=settings)
    assert overview["counts"]["records"] == 2
    # 重建后缓存文件恢复为合法 JSON。
    healed = json.loads((data_dir / stats_cache.STATS_CACHE_FILENAME).read_text(encoding="utf-8"))
    assert healed["version"] == stats_cache.STATS_CACHE_VERSION


def test_missing_cache_file_is_fine(archive):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    cache_file = data_dir / stats_cache.STATS_CACHE_FILENAME
    if cache_file.exists():
        cache_file.unlink()
    stats_cache.reset_stats_cache(messages)
    overview = web.archive_overview(data_dir, settings=settings)
    assert overview["counts"]["records"] == 1


# ------------------------------------------------------------ 外部新增文件


def test_external_new_file_detected(archive):
    data_dir, messages, store, settings = archive
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a1", day=DAY))
    web.archive_overview(data_dir, settings=settings)

    # 外部新增一个全新会话/天文件（不经 store 写入）。
    new_scope = "test_adapter:GroupMessage:7777@chatroom"
    scope_dir = messages / new_scope.encode("utf-8").hex()
    scope_dir.mkdir(parents=True, exist_ok=True)
    (scope_dir / f"{DAY2}.jsonl").write_text(
        json.dumps(make_record(new_scope, message_id="n1", day=DAY2), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    overview = web.archive_overview(data_dir, settings=settings)
    assert overview["counts"]["records"] == 2
    by_scope = {row["scope"]: row for row in overview["by_scope"]}
    assert by_scope[new_scope]["records"] == 1
    assert by_scope[new_scope]["days"] == 1


# ------------------------------------------------------------ 与旧实现一致


def test_counts_match_full_scan(archive):
    data_dir, messages, store, settings = archive
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="a1",
            day=DAY,
            group_name="合成测试群",
            attachments=[{"kind": "image", "path": "", "archive_path": ""}],
        ),
    )
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a2", day=DAY))
    store.append(SCOPE_A, make_record(SCOPE_A, message_id="a3", day=DAY2))
    store.append(SCOPE_B, make_record(SCOPE_B, message_id="b1", day=DAY, sender_name="私聊对象"))
    store.append(
        SCOPE_B,
        make_record(
            SCOPE_B,
            message_id="b2",
            day=DAY,
            direction="out",
            sender_name="机器人",
            attachments=[
                {"kind": "image", "path": ""},
                {"kind": "file", "path": ""},
            ],
        ),
    )

    reference = full_scan_counts(data_dir)
    overview = web.archive_overview(data_dir, settings=settings)
    assert overview["counts"]["records"] == reference["records"]
    assert overview["counts"]["attachments"] == reference["attachments"]
    assert overview["counts"]["with_attachments"] == reference["with_attachments"]
    assert overview["scan"]["truncated"] is False

    sessions = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    for scope, expect in reference["per_scope"].items():
        assert sessions[scope]["message_count"] == expect["records"]
        assert sessions[scope]["attachment_count"] == expect["attachments"]
        assert sessions[scope]["counts_truncated"] is False


# ------------------------------------------------------------ 旧记录 emoji 伪附件计数


def test_scan_day_file_ignores_emoji_attachments(tmp_path):
    """scan_day_file 统计附件时忽略旧记录的 kind=emoji 伪附件。"""
    root = tmp_path / "messages"
    store = MessageArchiveStore(root)
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="m-emoji",
            day=DAY,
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
            message_id="m-img-emoji",
            day=DAY,
            types=["text", "image", "emoji"],
            attachments=[
                {"kind": "image", "path": "", "file": "", "name": "", "size": 0},
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 7},
            ],
        ),
    )
    path = web.day_path(root, SCOPE_A, DAY)
    entry = stats_cache.scan_day_file(path)
    assert entry["records"] == 2
    assert entry["attachments"] == 1
    assert entry["with_attachments"] == 1


def test_old_cache_version_recomputed_to_drop_emoji(archive):
    """磁盘上的旧版本缓存（把 emoji 计入附件）应被整体作废并重扫修正。"""
    data_dir, messages, store, settings = archive
    store.append(
        SCOPE_A,
        make_record(
            SCOPE_A,
            message_id="m-img-emoji",
            day=DAY,
            types=["text", "image", "emoji"],
            attachments=[
                {"kind": "image", "path": "", "file": "", "name": "", "size": 0},
                {"kind": "emoji", "path": "", "file": "", "name": "", "size": 0, "id": 7},
            ],
        ),
    )
    # 伪造一份旧版本（version 1）缓存，错误地把 emoji 也算进附件数。
    cache_path = data_dir / stats_cache.STATS_CACHE_FILENAME
    cache_path.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": {
                    stats_cache.cache_key(SCOPE_A, DAY): {
                        "size": 0,
                        "mtime_ns": 0,
                        "records": 1,
                        "attachments": 2,
                        "with_attachments": 1,
                        "latest_at": "",
                        "label": "",
                        "sender_name": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    stats_cache.reset_stats_cache(messages)

    sessions = {row["id"]: row for row in web.list_sessions(data_dir)["sessions"]}
    assert sessions[SCOPE_A]["attachment_count"] == 1
