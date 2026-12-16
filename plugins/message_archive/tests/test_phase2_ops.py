"""forward_records 迁移、一致性校验与保留策略。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive.check import check_consistency
from archive.forward_records import migrate_forward_records
from archive.retention import prune_archive
from archive.store import MessageArchiveStore

SCOPE = "test_adapter:GroupMessage:123@chatroom"
OTHER_SCOPE = "test_adapter:FriendMessage:wxid_other"


def day_record(message_id: str, day: str, *, attachments=None) -> dict:
    return {
        "at": f"{day}T10:00:00+00:00",
        "ts": 1764583200.0,
        "day": day,
        "scope": SCOPE,
        "sender_id": "wxid_sender",
        "sender_name": "合成昵称",
        "message_id": message_id,
        "text": "/图片",
        "direction": "in",
        "at_bot": False,
        "types": ["image"] if attachments else ["text"],
        "attachments": attachments or [],
    }


def archive_media(root: Path, name: str, payload: bytes) -> dict:
    sha = hashlib.sha256(payload).hexdigest()
    target = root / "media" / sha[:2] / f"{sha}.png"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return {
        "kind": "image",
        "path": f"/legacy/{name}",
        "archive_path": str(target),
        "archive_sha256": sha,
        "archive_size": len(payload),
    }


def make_plugin(tmp_path, monkeypatch, config=None):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), config or {})
    plugin._setup()
    return plugin


def command_event(text: str = ""):
    class CommandEvent:
        def __init__(self) -> None:
            self.message_str = text
            self.replies: list[str] = []

        def plain_result(self, value: str):
            self.replies.append(value)
            return value

    return CommandEvent()


def collect_command(plugin, name: str, event):
    async def run():
        return [item async for item in getattr(plugin, name)(event)]

    return asyncio.run(run())


# ------------------------------------------------------------ forward_records


def test_migrate_forward_records_idempotent_and_non_destructive(tmp_path):
    legacy = tmp_path / "wechat_golem" / "forward_records"
    legacy.mkdir(parents=True)
    scope_hex = SCOPE.encode("utf-8").hex()
    good = {"version": 1, "scope": SCOPE, "entries": {"a": {"text": "合成转发"}}}
    (legacy / f"{scope_hex}.json").write_text(json.dumps(good), encoding="utf-8")
    existing_name = OTHER_SCOPE.encode("utf-8").hex() + ".json"
    (legacy / existing_name).write_text(
        json.dumps({"version": 1, "entries": {"old": {}}}), encoding="utf-8"
    )
    (legacy / "not-a-scope.json").write_text("{}", encoding="utf-8")
    (legacy / "zz.json").write_text("{}", encoding="utf-8")
    bad_hex = "test_adapter:FriendMessage:user_bad".encode("utf-8").hex()
    (legacy / f"{bad_hex}.json").write_text("{broken", encoding="utf-8")
    (legacy / ("ab" * 4 + ".json")).write_text("[]", encoding="utf-8")
    (legacy / "readme.txt").write_text("ignore", encoding="utf-8")

    target = tmp_path / "message_archive" / "forward_records"
    target.mkdir(parents=True)
    (target / existing_name).write_text(
        json.dumps({"version": 1, "entries": {"new": {}}}), encoding="utf-8"
    )

    report = migrate_forward_records(
        target, wechat_plugin_data=tmp_path / "wechat_golem"
    )
    assert report.copied == 1
    assert report.skipped_existing == 1
    assert report.skipped_bad == 4
    assert report.failed == 0
    assert json.loads((target / f"{scope_hex}.json").read_text(encoding="utf-8")) == good
    # 已存在目标不被覆盖。
    assert json.loads((target / existing_name).read_text(encoding="utf-8"))["entries"] == {
        "new": {}
    }
    # 非法文件名（非 hex 或坏 JSON）不进入目标。
    assert not (target / "not-a-scope.json").exists()
    assert not (target / f"{bad_hex}.json").exists()
    # 源文件保留。
    assert (legacy / f"{scope_hex}.json").is_file()

    again = migrate_forward_records(
        target, source_roots=[legacy], logger=None
    )
    assert again.copied == 0
    assert again.skipped_existing >= 2


def test_migrate_forward_records_supports_wechat_nested_layout_and_empty(tmp_path):
    target = tmp_path / "target"
    report = migrate_forward_records(target, wechat_plugin_data=tmp_path / "missing")
    assert report.copied == 0 and report.skipped_bad == 0

    nested = tmp_path / "wechat_golem" / "wechat_golem" / "forward_records"
    nested.mkdir(parents=True)
    name = SCOPE.encode("utf-8").hex() + ".json"
    (nested / name).write_text(json.dumps({"entries": {}}), encoding="utf-8")
    report = migrate_forward_records(target, wechat_plugin_data=tmp_path / "wechat_golem")
    assert report.copied == 1
    assert (target / name).is_file()


@requires_astrbot
def test_initialize_migrates_forward_records_from_wechat_plugin_data(tmp_path, monkeypatch):
    main = load_plugin_main()

    legacy = tmp_path / "wechat_golem" / "forward_records"
    legacy.mkdir(parents=True)
    name = SCOPE.encode("utf-8").hex() + ".json"
    (legacy / name).write_text(json.dumps({"entries": {}}), encoding="utf-8")
    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda plugin: tmp_path / plugin)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), {})
    asyncio.run(plugin.initialize())
    target = tmp_path / "message_archive" / "forward_records" / name
    assert target.is_file()
    assert (legacy / name).is_file()
    stats = collect_command(plugin, "archive_status", command_event())
    assert any("转发索引：文件 1 个" in line for line in stats)
    asyncio.run(plugin.terminate())


# ------------------------------------------------------------ check_consistency


def test_check_consistency_clean_and_detects_problems(tmp_path):
    root = tmp_path / "data"
    store = MessageArchiveStore(root / "messages")
    good = archive_media(root, "good.png", b"good-media")
    legacy = {"kind": "image", "path": str(tmp_path / "old.png")}
    store.append(SCOPE, day_record("m-1", "2026-12-01", attachments=[good]))
    store.append(
        SCOPE,
        day_record(
            "m-2",
            "2026-12-01",
            attachments=[
                legacy,
                {"kind": "image", "path": "x.png", "archive_path": "", "archive_sha256": "", "archive_size": 0},
            ],
        ),
    )
    archive_media(root, "orphan.png", b"orphan")
    temp = root / "media" / ".media-stale.tmp"
    temp.write_bytes(b"tmp")
    clean = check_consistency(root)
    assert clean["ok"] is True
    assert clean["messages"]["records"] == 2
    assert clean["attachments"]["archived"] == 1
    assert clean["attachments"]["legacy"] == 1
    assert clean["attachments"]["unarchived"] == 1
    assert clean["media"]["files"] == 2
    assert clean["media"]["referenced_files"] == 1
    assert clean["media"]["orphan_files"] == 1
    assert clean["media"]["temp_files"] == 1

    # 坏行
    bad_file = root / "messages" / SCOPE.encode("utf-8").hex() / "2026-12-02.jsonl"
    bad_file.write_text("{oops\n" + json.dumps(day_record("m-3", "2026-12-02")) + "\n", encoding="utf-8")
    # 缺文件 / 大小不符 / sha 不符 / 越界
    missing = archive_media(root, "missing.png", b"will-delete")
    Path(missing["archive_path"]).unlink()
    wrong_size = archive_media(root, "wrong-size.png", b"123456")
    wrong_size["archive_size"] = 999
    wrong_sha = archive_media(root, "wrong-sha.png", b"abc")
    wrong_sha["archive_sha256"] = "0" * 64
    outside_file = tmp_path / "outside.png"
    outside_file.write_bytes(b"outside")
    outside = {
        "kind": "image",
        "path": "x",
        "archive_path": str(outside_file),
        "archive_sha256": hashlib.sha256(b"outside").hexdigest(),
        "archive_size": 7,
    }
    store.append(
        SCOPE,
        day_record(
            "m-4",
            "2026-12-03",
            attachments=[missing, wrong_size, wrong_sha, outside],
        ),
    )
    dirty = check_consistency(root)
    assert dirty["ok"] is False
    assert dirty["messages"]["invalid_lines"] == 1
    assert dirty["attachments"]["missing"] == 1
    assert dirty["attachments"]["size_mismatch"] == 1
    assert dirty["attachments"]["sha_mismatch"] == 1
    assert dirty["attachments"]["outside_media"] == 1
    assert dirty["issues"]["invalid_lines"]
    assert dirty["issues"]["missing_media"]
    assert dirty["issues"]["mismatch"]
    assert dirty["issues"]["outside_media"]


@requires_astrbot
def test_plugin_check_and_command(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    root = tmp_path / "message_archive"
    plugin.store.append(
        SCOPE,
        day_record("m-1", "2026-12-01", attachments=[archive_media(root, "a.png", b"abc")]),
    )
    report = plugin.check_consistency()
    assert report["ok"] is True
    event = command_event()
    lines = collect_command(plugin, "archive_check", event)
    assert "归档一致性校验：通过" in lines[0]


# ------------------------------------------------------------ retention


def set_mtime(path: Path, moment: datetime) -> None:
    stamp = moment.timestamp()
    os.utime(path, (stamp, stamp))


def test_prune_default_permanent_and_dry_run_keeps_files(tmp_path):
    root = tmp_path / "data"
    store = MessageArchiveStore(root / "messages")
    store.append(SCOPE, day_record("m-old", "2020-01-01"))
    old_file = root / "messages" / SCOPE.encode("utf-8").hex() / "2020-01-01.jsonl"
    disabled = prune_archive(root, retention_days=0)
    assert disabled["enabled"] is False
    assert disabled["deleted_files"] == 0
    assert old_file.is_file()

    now = datetime.now().astimezone()
    preview = prune_archive(root, retention_days=30, dry_run=True, now=now)
    assert preview["dry_run"] is True
    assert preview["messages"]["deleted_files"] == 1
    assert old_file.is_file()
    assert "cutoff" in preview


def test_prune_apply_deletes_old_messages_and_only_unreferenced_old_media(tmp_path):
    root = tmp_path / "data"
    messages = root / "messages"
    store = MessageArchiveStore(messages)
    old_moment = datetime(2020, 1, 1, tzinfo=timezone.utc)
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)

    old_media = archive_media(root, "old.png", b"old-media")
    shared_media = archive_media(root, "shared.png", b"shared-media")
    orphan_old = archive_media(root, "orphan-old.png", b"orphan-old")
    orphan_new = archive_media(root, "orphan-new.png", b"orphan-new")
    store.append(SCOPE, day_record("m-old", "2020-01-01", attachments=[old_media, shared_media]))
    old_file = messages / SCOPE.encode("utf-8").hex() / "2020-01-01.jsonl"
    store.append(SCOPE, day_record("m-new", "2026-12-14", attachments=[shared_media]))
    new_file = messages / SCOPE.encode("utf-8").hex() / "2026-12-14.jsonl"
    for path in (old_media, shared_media, orphan_old):
        set_mtime(Path(path["archive_path"]), old_moment)
    set_mtime(Path(orphan_new["archive_path"]), now)
    set_mtime(Path(new_file), now)
    set_mtime(old_file, old_moment)
    forward_dir = root / "forward_records"
    forward_dir.mkdir(parents=True)
    forward_file = forward_dir / "keep.json"
    forward_file.write_text("{}", encoding="utf-8")
    set_mtime(forward_file, old_moment)
    temp_file = root / "media" / ".media-old.tmp"
    temp_file.write_bytes(b"tmp")
    set_mtime(temp_file, old_moment)

    preview = prune_archive(root, retention_days=7, dry_run=True, now=now)
    assert preview["messages"]["deleted_files"] == 1
    assert preview["media"]["referenced_files"] == 1
    # 旧消息独占的 old_media + orphan-old + temp 可删；orphan-new mtime 新保留。
    assert preview["media"]["deleted_files"] == 3
    assert old_file.is_file()

    report = prune_archive(root, retention_days=7, dry_run=False, now=now)
    assert report["applied"] is True
    assert report["deleted_files"] == preview["deleted_files"]
    assert report["deleted_bytes"] == preview["deleted_bytes"]
    assert not old_file.exists()
    assert new_file.is_file()
    # 旧消息删除后，old_media 无引用且 mtime 旧 → 删除；shared_media 仍被新消息引用 → 保留。
    assert not Path(old_media["archive_path"]).exists()
    assert Path(shared_media["archive_path"]).is_file()
    assert not Path(orphan_old["archive_path"]).exists()
    assert Path(orphan_new["archive_path"]).is_file()
    assert not temp_file.exists()
    # forward_records 不在清理范围。
    assert forward_file.is_file()

    # 再执行一次：无旧目标，幂等。
    again = prune_archive(root, retention_days=7, dry_run=False, now=now)
    assert again["messages"]["deleted_files"] == 0
    assert again["messages"]["deleted_bytes"] == 0


def test_prune_deletes_emptied_scope_and_media_subdirs(tmp_path):
    root = tmp_path / "data"
    store = MessageArchiveStore(root / "messages")
    media = archive_media(root, "lonely.png", b"lonely")
    store.append(SCOPE, day_record("m-old", "2020-01-01", attachments=[media]))
    old_moment = datetime(2020, 1, 1, tzinfo=timezone.utc)
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    set_mtime(Path(media["archive_path"]), old_moment)
    prune_archive(root, retention_days=1, dry_run=False, now=now)
    scope_dir = root / "messages" / SCOPE.encode("utf-8").hex()
    assert not scope_dir.exists()
    assert not Path(media["archive_path"]).parent.exists()


@requires_astrbot
def test_plugin_prune_and_command_dry_run_then_apply(tmp_path, monkeypatch):
    plugin = make_plugin(tmp_path, monkeypatch)
    root = tmp_path / "message_archive"
    plugin.store.append(SCOPE, day_record("m-old", "2020-01-01"))
    old_file = root / "messages" / SCOPE.encode("utf-8").hex() / "2020-01-01.jsonl"

    # 未配置 retention_days 时命令提示未启用。
    event = command_event("/archive_prune")
    lines = collect_command(plugin, "archive_prune", event)
    assert "未启用保留策略" in lines[0]

    event = command_event("/archive_prune 7")
    lines = collect_command(plugin, "archive_prune", event)
    assert "演练（未删除）" in lines[0]
    assert old_file.is_file()

    event = command_event("/archive_prune --days=7 --apply")
    lines = collect_command(plugin, "archive_prune", event)
    assert "已执行" in lines[0]
    assert not old_file.exists()

    report = plugin.prune(7, dry_run=True)
    assert report["messages"]["deleted_files"] == 0
