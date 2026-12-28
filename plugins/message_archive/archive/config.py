"""message_archive 插件配置解析（不依赖 astrbot，方便单测）。

数据布局::

    <data_dir>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl
    <data_dir>/media/<sha 前两位>/<sha256><ext>

``data_dir`` 留空时使用插件数据目录（``StarTools.get_data_dir("message_archive")``）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from pathlib import Path

from .media import DEFAULT_FETCH_TIMEOUT_SEC, DEFAULT_MAX_MEDIA_BYTES


@dataclass
class Settings:
    capture_enabled: bool = True
    data_dir: Path = field(default_factory=Path)
    messages_dir: Path = field(default_factory=Path)
    media_dir: Path = field(default_factory=Path)
    plugin_data_dir: Path = field(default_factory=Path)
    media_archive_enabled: bool = True
    media_max_bytes: int = DEFAULT_MAX_MEDIA_BYTES
    media_fetch_remote_enabled: bool = True
    media_fetch_timeout_sec: int = DEFAULT_FETCH_TIMEOUT_SEC
    retention_days: int = 0
    retention_auto: bool = False
    retention_auto_dry_run: bool = False
    size_warn_mb: int = 2048
    size_warn_disk_percent: int = 80
    size_check_interval_hours: int = 6
    ai_tools_enabled: bool = True
    ai_tool_cross_scope: bool = False

    @property
    def messages_root(self) -> Path:
        return self.messages_dir

    @property
    def media_root(self) -> Path:
        return self.media_dir


def _get(config: object, key: str, default: object) -> object:
    if config is None:
        return default
    getter = getattr(config, "get", None)
    if callable(getter):
        value = getter(key, default)
        return default if value is None else value
    return default


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_int(value: object, default: int, *, minimum: int = 0, maximum: int | None = None) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    if number < minimum:
        number = minimum
    if maximum is not None and number > maximum:
        number = maximum
    return number


def local_timezone() -> tzinfo:
    """宿主本地时区；拿不到时退回 UTC。"""
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_data_root(plugin_data_dir: str | Path, raw_dir: str = "") -> Path:
    """按插件数据目录与配置里的 ``data_dir`` 推导归档数据根目录。"""
    base = Path(plugin_data_dir)
    raw = str(raw_dir or "").strip()
    if raw:
        data_dir = Path(raw)
        if not data_dir.is_absolute():
            data_dir = base / data_dir
        return data_dir
    return base


def load_settings(config: object, plugin_data_dir: str | Path) -> Settings:
    """从 AstrBotConfig（或普通 dict）读取配置。"""
    base = Path(plugin_data_dir)
    raw_dir = str(_get(config, "data_dir", "") or "").strip()
    data_dir = resolve_data_root(base, raw_dir)
    media_max_mb = _as_int(
        _get(config, "media_max_mb", DEFAULT_MAX_MEDIA_BYTES // (1024 * 1024)),
        DEFAULT_MAX_MEDIA_BYTES // (1024 * 1024),
        minimum=1,
        maximum=4096,
    )

    return Settings(
        capture_enabled=_as_bool(_get(config, "capture_enabled", True), True),
        data_dir=data_dir,
        messages_dir=data_dir / "messages",
        media_dir=data_dir / "media",
        plugin_data_dir=base,
        media_archive_enabled=_as_bool(
            _get(config, "media_archive_enabled", True), True
        ),
        media_max_bytes=media_max_mb * 1024 * 1024,
        media_fetch_remote_enabled=_as_bool(
            _get(config, "media_fetch_remote_enabled", True), True
        ),
        media_fetch_timeout_sec=_as_int(
            _get(config, "media_fetch_timeout_sec", DEFAULT_FETCH_TIMEOUT_SEC),
            DEFAULT_FETCH_TIMEOUT_SEC,
            minimum=1,
            maximum=600,
        ),
        retention_days=_as_int(
            _get(config, "retention_days", 0), 0, minimum=0, maximum=36500
        ),
        retention_auto=_as_bool(_get(config, "retention_auto", False), False),
        retention_auto_dry_run=_as_bool(
            _get(config, "retention_auto_dry_run", False), False
        ),
        size_warn_mb=_as_int(
            _get(config, "size_warn_mb", 2048), 2048, minimum=0, maximum=10485760
        ),
        size_warn_disk_percent=_as_int(
            _get(config, "size_warn_disk_percent", 80), 80, minimum=0, maximum=100
        ),
        size_check_interval_hours=_as_int(
            _get(config, "size_check_interval_hours", 6),
            6,
            minimum=1,
            maximum=168,
        ),
        ai_tools_enabled=_as_bool(_get(config, "ai_tools_enabled", True), True),
        ai_tool_cross_scope=_as_bool(
            _get(config, "ai_tool_cross_scope", False), False
        ),
    )
