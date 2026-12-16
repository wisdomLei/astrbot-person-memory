"""配置解析、scope 开关状态与调度时间计算。"""

from __future__ import annotations

import asyncio
import json
from datetime import date, datetime

import pytest

from memory.config import SettingsError, load_settings, resolve_timezone
from memory.scheduler import DigestScheduler
from memory.state import StateStore


def test_settings_new_defaults(tmp_path):
    base = tmp_path / "plugin_data" / "memory_person"
    settings = load_settings({}, base)
    assert settings.capture_enabled is False
    assert settings.digest_enabled is True
    assert settings.digest_hour == 4
    assert settings.digest_minute == 0
    assert settings.digest_lookback == 7
    assert settings.digest_workers == 3
    assert settings.remember_enabled is False
    assert settings.auto_merge_score == pytest.approx(0.9)
    assert settings.messages_dir == (
        tmp_path / "plugin_data" / "message_archive" / "messages"
    )
    assert settings.messages_fallback_dirs == [
        base / "memory" / "messages",
        base / "messages",
    ]
    assert settings.state_file == base / "state.json"


def test_settings_clamps_and_overrides(tmp_path):
    base = tmp_path / "plugin_data" / "memory_person"
    settings = load_settings(
        {
            "digest_hour": 99,
            "digest_minute": -5,
            "digest_lookback": 0,
            "digest_workers": 99,
            "auto_merge_score": "0.72",
            "backup_keep": -1,
            "capture_enabled": True,
            "messages_dir": "chat",
            "scope_enabled": {"123@chatroom": True},
        },
        base,
    )
    assert settings.digest_hour == 23
    assert settings.digest_minute == 0
    assert settings.digest_lookback == 1
    assert settings.digest_workers == 8
    assert settings.auto_merge_score == pytest.approx(0.72)
    assert settings.backup_keep == 0
    # 旧 capture_enabled 仍能解析（兼容），但运行时不再采集消息。
    assert settings.capture_enabled is True
    assert settings.messages_dir == base / "chat"
    assert settings.messages_fallback_dirs == []
    assert settings.scope_enabled == {"123@chatroom": True}


def test_settings_follows_message_archive_data_dir_override(tmp_path):
    data = tmp_path / "data"
    base = data / "plugin_data" / "memory_person"
    config_dir = data / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "message_archive_config.json").write_text(
        json.dumps({"data_dir": "store"}, ensure_ascii=False),
        encoding="utf-8",
    )
    settings = load_settings({}, base)
    assert settings.messages_dir == (
        data / "plugin_data" / "message_archive" / "store" / "messages"
    )
    explicit = tmp_path / "explicit_archive"
    overridden = load_settings({}, base, archive_data_dir=explicit)
    assert overridden.messages_dir == explicit / "store" / "messages"


def test_settings_rejects_legacy_scope_override(tmp_path):
    with pytest.raises(SettingsError):
        load_settings({"scope_enabled": {"legacy:old": True}}, tmp_path)


def test_resolve_timezone():
    assert resolve_timezone("") is not None
    shanghai = resolve_timezone("Asia/Shanghai")
    assert shanghai.utcoffset(datetime(2026, 12, 13, tzinfo=shanghai)) is not None
    with pytest.raises(SettingsError):
        resolve_timezone("Not/AZone")


def test_state_store_bootstrap_and_persistence(tmp_path):
    path = tmp_path / "state.json"
    state = StateStore(path, {"b@chatroom": False})
    added = state.bootstrap(["a@chatroom", "legacy:old"])
    assert added == 1
    assert state.is_enabled("a@chatroom") is True
    assert state.is_enabled("legacy:old") is False
    assert state.is_enabled("b@chatroom") is False
    assert state.enabled_scopes() == ["a@chatroom"]

    state.set_enabled("c@chatroom", True)
    reloaded = StateStore(path, {"b@chatroom": False})
    assert reloaded.enabled_scopes() == ["a@chatroom", "c@chatroom"]
    with pytest.raises(ValueError):
        state.set_enabled("legacy:old", True)


class FakeRunner:
    def __init__(self):
        self.days: list[date] = []
        self.dedupe = 0
        self.review = 0

    async def run_day(self, day, force=False):
        self.days.append(day)
        return [{"day": day.isoformat(), "status": "done"}]

    async def dedupe_pass(self):
        self.dedupe += 1
        return []

    async def review_pass(self):
        self.review += 1
        return []


def test_scheduler_next_run_and_catchup(tmp_path):
    tz = resolve_timezone("Asia/Shanghai")
    settings = load_settings(
        {"digest_hour": 4, "digest_minute": 0, "digest_lookback": 3}, tmp_path
    )
    runner = FakeRunner()
    now = datetime(2026, 12, 13, 12, 0, tzinfo=tz)
    scheduler = DigestScheduler(runner, settings, tz, now=lambda: now)

    assert scheduler.next_run(now) == datetime(2026, 12, 14, 4, 0, tzinfo=tz)
    assert scheduler.catch_up_days(now) == [
        date(2026, 12, 10),
        date(2026, 12, 11),
        date(2026, 12, 12),
    ]

    results = asyncio.run(scheduler.run_once())
    assert len(results) == 3
    assert runner.days == scheduler.catch_up_days(now)
    assert runner.dedupe == 1
    assert runner.review == 1


def test_scheduler_at_exact_time_waits_until_tomorrow(tmp_path):
    tz = resolve_timezone("Asia/Shanghai")
    settings = load_settings({"digest_hour": 4, "digest_minute": 0}, tmp_path)
    runner = FakeRunner()
    now = datetime(2026, 12, 13, 4, 0, tzinfo=tz)
    scheduler = DigestScheduler(runner, settings, tz, now=lambda: now)
    assert scheduler.next_run(now) == datetime(2026, 12, 14, 4, 0, tzinfo=tz)


class FakeLLM:
    def __init__(self):
        self.timeouts: list[float] = []

    async def wait_ready(self, *, timeout):
        self.timeouts.append(timeout)
        return True


class WaitRunner(FakeRunner):
    def __init__(self):
        super().__init__()
        self.llm = FakeLLM()


def test_scheduler_waits_for_provider_before_first_run(tmp_path):
    settings = load_settings({}, tmp_path)
    runner = WaitRunner()
    scheduler = DigestScheduler(runner, settings, resolve_timezone("Asia/Shanghai"))

    asyncio.run(scheduler._wait_for_provider())

    assert runner.llm.timeouts == [60]


def test_scheduler_skips_wait_when_disabled(tmp_path):
    settings = load_settings({"provider_wait_seconds": 0}, tmp_path)
    runner = WaitRunner()
    scheduler = DigestScheduler(runner, settings, resolve_timezone("Asia/Shanghai"))

    asyncio.run(scheduler._wait_for_provider())

    assert runner.llm.timeouts == []
