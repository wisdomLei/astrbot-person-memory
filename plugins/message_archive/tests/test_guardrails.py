"""体积/磁盘护栏、保留清理干跑、跨插件读取契约、AI 工具扫描截断标记。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from archive_test_helpers import requires_astrbot, load_plugin_main

from archive import assistant, contract
from archive.config import load_settings
from archive.retention import prune_archive
from archive.size_guard import check_size_guard
from archive.store import MessageArchiveStore

SCOPE = "test_adapter:GroupMessage:9001@chatroom"


def _record(day: str, *, message_id: str, ts: float, text: str = "合成消息") -> dict:
    return {
        "at": f"{day}T10:00:00+00:00",
        "ts": ts,
        "day": day,
        "scope": SCOPE,
        "sender_id": "sender-1",
        "sender_name": "合成发送者",
        "message_id": message_id,
        "text": text,
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
        "attachments": [],
    }


# ------------------------------------------------------------ 体积 / 磁盘护栏


def test_size_guard_warns_on_size_and_keeps_files(tmp_path):
    root = tmp_path / "archive"
    messages = root / "messages"
    media = root / "media"
    messages.mkdir(parents=True)
    media.mkdir(parents=True)
    (messages / "big.jsonl").write_bytes(b"x" * 4096)
    (media / "pic.bin").write_bytes(b"y" * 2048)

    report = check_size_guard(
        root,
        size_warn_bytes=1024,
        disk_warn_percent=0,  # 关闭磁盘阈值
    )
    assert report["ok"] is False
    assert report["exceeded"] is True
    assert report["size"]["exceeded"] is True
    assert report["total"]["bytes"] == 4096 + 2048
    assert report["warnings"]
    assert any("超过阈值" in item for item in report["warnings"])
    # 只告警，绝不删除文件
    assert (messages / "big.jsonl").is_file()
    assert (media / "pic.bin").is_file()


def test_size_guard_disk_percent_warn(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    (root / "messages").mkdir(parents=True)
    (root / "messages" / "a.jsonl").write_bytes(b"1")

    import archive.size_guard as size_guard

    class Usage:
        total = 1000
        used = 900
        free = 100

    monkeypatch.setattr(size_guard.shutil, "disk_usage", lambda _path: Usage())
    report = check_size_guard(
        root,
        size_warn_bytes=0,  # 关闭体积阈值
        disk_warn_percent=80,
    )
    assert report["size"]["enabled"] is False
    assert report["disk"]["enabled"] is True
    assert report["disk"]["used_percent"] == 90.0
    assert report["disk"]["exceeded"] is True
    assert report["ok"] is False
    assert any("磁盘已用" in item for item in report["warnings"])


def test_size_guard_disabled_and_below_threshold(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    (root / "messages").mkdir(parents=True)
    (root / "messages" / "a.jsonl").write_bytes(b"1")

    import archive.size_guard as size_guard

    class Usage:
        total = 1000
        used = 100
        free = 900

    monkeypatch.setattr(size_guard.shutil, "disk_usage", lambda _path: Usage())

    disabled = check_size_guard(root, size_warn_bytes=0, disk_warn_percent=0)
    assert disabled["ok"] is True
    assert disabled["warnings"] == []
    assert disabled["size"]["enabled"] is False
    assert disabled["disk"]["enabled"] is False

    below = check_size_guard(root, size_warn_bytes=1024 * 1024, disk_warn_percent=80)
    assert below["ok"] is True
    assert below["disk"]["exceeded"] is False

    # 磁盘用量读取失败不误报，仅在报告里记录 error
    def boom(_path):
        raise OSError("no disk")

    monkeypatch.setattr(size_guard.shutil, "disk_usage", boom)
    failed = check_size_guard(root, size_warn_bytes=1024 * 1024, disk_warn_percent=80)
    assert failed["ok"] is True
    assert failed["disk"]["error"]


def test_size_guard_config_defaults_and_overrides(tmp_path):
    defaults = load_settings({}, tmp_path)
    assert defaults.size_warn_mb == 2048
    assert defaults.size_warn_disk_percent == 80
    assert defaults.size_check_interval_hours == 6
    assert defaults.retention_auto_dry_run is False

    custom = load_settings(
        {
            "size_warn_mb": 128,
            "size_warn_disk_percent": 150,  # 收敛到 100
            "size_check_interval_hours": 0,  # 收敛到 1
            "retention_auto_dry_run": True,
        },
        tmp_path,
    )
    assert custom.size_warn_mb == 128
    assert custom.size_warn_disk_percent == 100
    assert custom.size_check_interval_hours == 1
    assert custom.retention_auto_dry_run is True


# ------------------------------------------------------------ 保留清理干跑


def test_retention_dry_run_counts_without_deleting(tmp_path):
    root = tmp_path / "archive"
    store = MessageArchiveStore(root / "messages")
    store.append(SCOPE, _record("2020-01-01", message_id="old", ts=1.0))
    old_file = root / "messages" / SCOPE.encode("utf-8").hex() / "2020-01-01.jsonl"
    assert old_file.is_file()

    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    preview = prune_archive(root, retention_days=7, dry_run=True, now=now)
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["messages"]["deleted_files"] == 1
    assert preview["messages"]["deleted_bytes"] > 0
    # 干跑绝不删除文件
    assert old_file.is_file()

    applied = prune_archive(root, retention_days=7, dry_run=False, now=now)
    assert applied["applied"] is True
    assert applied["messages"]["deleted_files"] == 1
    assert not old_file.exists()


# ------------------------------------------------------------ 读取契约自检


def _good_store(tmp_path):
    root = tmp_path / "archive"
    store = MessageArchiveStore(root / "messages")
    store.append(SCOPE, _record("2026-12-01", message_id="m-1", ts=1764583200.0))
    store.append(SCOPE, _record("2026-12-02", message_id="m-2", ts=1764669600.0))
    return root


def test_contract_manifest_written_and_stable(tmp_path):
    root = tmp_path / "archive"
    first = contract.ensure_schema_manifest(root)
    assert first["written"] is True
    assert first["schema_version"] == contract.SCHEMA_VERSION
    path = root / contract.SCHEMA_FILE
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["schema_version"] == contract.SCHEMA_VERSION
    assert "text" in data["required_fields"]

    again = contract.ensure_schema_manifest(root)
    assert again["written"] is False
    assert again["mismatch"] is False


def test_contract_verify_good_and_empty(tmp_path):
    empty = contract.verify_read_contract(tmp_path / "empty")
    assert empty["ok"] is True
    assert empty["checked"] is False
    assert empty["records_checked"] == 0
    assert empty["note"]

    root = _good_store(tmp_path)
    report = contract.verify_read_contract(root)
    assert report["ok"] is True
    assert report["compatible"] is True
    assert report["checked"] is True
    assert report["records_checked"] == 2
    assert report["invalid_records"] == 0
    assert report["errors"] == []


def test_contract_detects_missing_essential_field(tmp_path):
    root = tmp_path / "archive"
    messages = root / "messages"
    scope_dir = messages / SCOPE.encode("utf-8").hex()
    scope_dir.mkdir(parents=True)
    # 缺 text 字段（读取方会静默读空），ts 类型也不对
    broken = {
        "at": "2026-12-01T10:00:00+00:00",
        "ts": "not-a-number",
        "day": "2026-12-01",
        "scope": SCOPE,
    }
    (scope_dir / "2026-12-01.jsonl").write_text(
        json.dumps(broken, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    report = contract.verify_read_contract(root)
    assert report["ok"] is False
    assert report["checked"] is True
    assert report["invalid_records"] == 1
    assert set(report["missing_fields"]) >= {"text", "ts"}
    assert any("text" in item for item in report["errors"])
    assert report["samples"]


def test_contract_detects_version_mismatch_and_bad_scope_dirs(tmp_path):
    root = tmp_path / "archive"
    (root / "messages").mkdir(parents=True)
    (root / contract.SCHEMA_FILE).write_text(
        json.dumps({"schema_version": 999, "required_fields": ["text"]}),
        encoding="utf-8",
    )
    report = contract.verify_read_contract(root)
    assert report["ok"] is False
    assert report["manifest_version"] == 999
    assert any("版本不匹配" in item for item in report["errors"])

    # 全是无法解码的 scope 目录：读取方会读到空，必须报错
    root2 = tmp_path / "archive2"
    bad_dir = root2 / "messages" / "zznothex"
    bad_dir.mkdir(parents=True)
    (bad_dir / "2026-12-01.jsonl").write_text("{}\n", encoding="utf-8")
    report2 = contract.verify_read_contract(root2)
    assert report2["ok"] is False
    assert report2["invalid_scope_dirs"] == 1
    assert report2["scopes_scanned"] == 0


# ------------------------------------------------------------ 扫描预算截断标记


def _multi_day_store(tmp_path, days: int) -> Path:
    root = tmp_path / "archive"
    store = MessageArchiveStore(root / "messages")
    for index in range(days):
        day = f"2026-01-{index + 1:02d}"
        store.append(
            SCOPE,
            _record(day, message_id=f"m-{index}", ts=1764583200.0 + index),
        )
    return root / "messages"


def test_search_marks_truncated_when_days_budget_hit(tmp_path, monkeypatch):
    root = _multi_day_store(tmp_path, 5)
    monkeypatch.setattr(assistant, "MAX_SEARCH_DAYS", 2)
    result = assistant.search_messages(root, current_scope=SCOPE)
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["scan_truncated"] is True
    assert result["truncated_reason"] == "days"
    coverage = result["coverage"]
    assert coverage["complete"] is False
    assert coverage["days_scanned"] <= 2
    assert coverage["day_range"]
    assert "不完整" in result["hint"]
    assert "扫描预算触顶" in result["hint"]
    assert result["scan"]["truncated"] is True


def test_search_marks_truncated_when_records_budget_hit(tmp_path, monkeypatch):
    root = tmp_path / "archive"
    store = MessageArchiveStore(root / "messages")
    for index in range(3):
        store.append(
            SCOPE, _record("2026-01-01", message_id=f"m-{index}", ts=1.0 + index)
        )
    monkeypatch.setattr(assistant, "MAX_SEARCH_RECORDS", 1)
    result = assistant.search_messages(root / "messages", current_scope=SCOPE)
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["scan_truncated"] is True
    assert result["truncated_reason"] == "records"
    assert result["coverage"]["complete"] is False
    assert "扫描记录数已达上限" in result["hint"]


def test_recent_messages_coverage_present_and_truncated(tmp_path, monkeypatch):
    root = _multi_day_store(tmp_path, 4)
    monkeypatch.setattr(assistant, "MAX_SEARCH_DAYS", 2)
    result = assistant.recent_messages(root, current_scope=SCOPE)
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["scan_truncated"] is True
    assert result["truncated_reason"] == "days"
    assert result["coverage"]["complete"] is False
    assert result["coverage"]["days_scanned"] <= 2
    assert "不完整" in result["hint"]

    # 未触顶时 coverage.complete 为 True 且无截断。
    monkeypatch.setattr(assistant, "MAX_SEARCH_DAYS", 366)
    fine = assistant.recent_messages(root, current_scope=SCOPE)
    assert fine["truncated"] is False
    assert fine["coverage"]["complete"] is True


# ------------------------------------------------------------ 插件入口（可选）


@requires_astrbot
def test_plugin_size_guard_and_contract_methods(tmp_path, monkeypatch):
    main = load_plugin_main()

    monkeypatch.setattr(
        main.StarTools, "get_data_dir", staticmethod(lambda name: tmp_path / name)
    )
    plugin = main.MessageArchivePlugin(SimpleNamespace(), {"size_warn_mb": 0})
    plugin._setup()
    plugin.store.append(SCOPE, _record("2026-12-01", message_id="m-1", ts=1.0))

    size_report = plugin.size_guard_report()
    assert "warnings" in size_report
    assert size_report["size"]["enabled"] is False

    contract_report = plugin.verify_read_contract()
    assert contract_report["ok"] is True
    assert contract_report["records_checked"] == 1
