"""插件配置解析（不依赖 astrbot，方便单测）。

``_conf_schema.json`` 里的键在这里集中读取并做边界收敛；非法值要么回退默认，
要么抛 ``SettingsError`` 让插件在日志里明确报错，而不是带着半套配置运行。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from pathlib import Path

from .scope import (
    SCOPE_MODE_CANONICAL,
    UNMAPPED_POLICIES,
    VALID_SCOPE_MODES,
    parse_scope_map,
    validate_scope_value,
)


class SettingsError(ValueError):
    """插件配置不合法。"""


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


def _as_int(value: object, default: int, low: int, high: int) -> int:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _as_float(value: object, default: float, low: float, high: float) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def local_timezone() -> tzinfo:
    """宿主本地时区；拿不到时退回 UTC。"""
    return datetime.now().astimezone().tzinfo or timezone.utc


def resolve_timezone(value: object) -> tzinfo:
    """解析 ``Asia/Shanghai`` 这类 IANA 名称；空值用宿主本地时区。"""
    text = str(value or "").strip()
    if not text or text.lower() in ("local", "system"):
        return local_timezone()
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text)
    except Exception:  # noqa: BLE001 - Windows 可能缺 tzdata
        try:
            from dateutil.tz import gettz

            resolved = gettz(text)
            if resolved is not None:
                return resolved
        except Exception:  # noqa: BLE001
            pass
    raise SettingsError(f"digest_timezone 不是可用的时区名称：{text!r}")


def _parse_scope_enabled(value: object) -> dict[str, bool]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SettingsError("scope_enabled 必须是 {scope: true/false} 字典")
    result: dict[str, bool] = {}
    for scope, enabled in value.items():
        if not isinstance(scope, str) or not scope.strip():
            continue
        scope = scope.strip()
        if scope.startswith("legacy:"):
            raise SettingsError("legacy scope 只读，不能在 scope_enabled 里启用")
        result[scope] = _as_bool(enabled, False)
    return result


@dataclass
class Settings:
    enabled: bool = True
    data_dir: Path = field(default_factory=Path)
    scope_mode: str = SCOPE_MODE_CANONICAL
    scope_map: dict[str, str] = field(default_factory=dict)
    scope_map_file: str = ""
    unmapped_policy: str = "legacy"
    max_results: int = 8
    max_result_bytes: int = 4096
    # 默认 0 = 只提供工具 + 提示词引导，不自动注入条目。
    inject_count: int = 0
    inject_budget_chars: int = 800
    guidance_enabled: bool = True
    allowed_scopes: list[str] = field(default_factory=list)
    page_size: int = 50
    graph_enabled: bool = True

    # ---------- 消息来源（已迁到 message_archive） ----------
    # 旧配置键保留兼容；运行时不再采集，只读取归档/旧副本。
    capture_enabled: bool = False
    messages_dir: Path = field(default_factory=Path)
    messages_fallback_dirs: list[Path] = field(default_factory=list)

    # ---------- 每日摘要 ----------
    digest_enabled: bool = True
    digest_hour: int = 4
    digest_minute: int = 0
    digest_timezone: str = ""
    digest_provider_id: str = ""
    provider_wait_seconds: int = 60
    digest_lookback: int = 7
    digest_workers: int = 3
    relations_enabled: bool = True
    review_enabled: bool = True
    dedupe_enabled: bool = True
    auto_merge_score: float = 0.9
    backup_keep: int = 10
    remember_enabled: bool = False
    scope_enabled: dict[str, bool] = field(default_factory=dict)

    plugin_data_dir: Path = field(default_factory=Path)
    archive_data_dir: Path | None = None
    state_file: Path = field(default_factory=Path)

    # 旧键名保留读写兼容，避免已有配置/脚本失效。
    @property
    def inject_top_k(self) -> int:
        return self.inject_count

    @inject_top_k.setter
    def inject_top_k(self, value: int) -> None:
        self.inject_count = int(value)

    @property
    def inject_token_budget(self) -> int:
        return self.inject_budget_chars

    @inject_token_budget.setter
    def inject_token_budget(self, value: int) -> None:
        self.inject_budget_chars = int(value)

    @property
    def store_root(self) -> Path:
        return self.data_dir

    @property
    def messages_root(self) -> Path:
        return self.messages_dir


ARCHIVE_PLUGIN_NAME = "message_archive"


def _read_plugin_config(plugin_data: Path, plugin_name: str) -> dict[str, object]:
    """读取兄弟插件配置（AstrBot 约定：<data>/config/<插件名>_config.json）。"""
    config_path = (
        plugin_data.parent.parent / "config" / f"{plugin_name}_config.json"
    )
    try:
        value = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def default_archive_data_dir(plugin_data_dir: str | Path) -> Path:
    """推导 message_archive 插件数据目录（纯路径，不依赖 astrbot）。"""
    return Path(plugin_data_dir).parent / ARCHIVE_PLUGIN_NAME


def resolve_archive_data_dir(
    plugin_data_dir: str | Path,
    archive_data_dir: str | Path | None = None,
) -> Path:
    """推导 message_archive 数据根目录（考虑归档插件 data_dir 覆盖）。"""
    base = Path(plugin_data_dir)
    archive_plugin_data = (
        Path(archive_data_dir)
        if archive_data_dir is not None
        else default_archive_data_dir(base)
    )
    archive_config = _read_plugin_config(base, ARCHIVE_PLUGIN_NAME)
    raw_archive_dir = str(archive_config.get("data_dir") or "").strip()
    if raw_archive_dir:
        archive_root = Path(raw_archive_dir)
        if not archive_root.is_absolute():
            archive_root = archive_plugin_data / archive_root
    else:
        archive_root = archive_plugin_data
    return archive_root


def resolve_archive_messages_dir(
    plugin_data_dir: str | Path,
    archive_data_dir: str | Path | None = None,
) -> Path:
    """推导 message_archive 的 messages 根目录（考虑归档插件 data_dir 覆盖）。"""
    return resolve_archive_data_dir(
        plugin_data_dir, archive_data_dir=archive_data_dir
    ) / "messages"


def load_settings(
    config: object,
    plugin_data_dir: str | Path,
    *,
    archive_data_dir: str | Path | None = None,
) -> Settings:
    """从 AstrBotConfig（或普通 dict）读取配置。

    消息目录默认指向 message_archive 的 ``messages/``；读不到时由
    ``MessageStore`` 按 ``messages_fallback_dirs`` 回退旧 memory_person 路径。
    """
    base = Path(plugin_data_dir)

    raw_dir = str(_get(config, "data_dir", "") or "").strip()
    if raw_dir:
        data_dir = Path(raw_dir)
        if not data_dir.is_absolute():
            data_dir = base / data_dir
    else:
        data_dir = base / "memory"

    try:
        scope_map = parse_scope_map(_get(config, "scope_map", {}))
    except ValueError as exc:
        raise SettingsError(f"scope_map 配置不合法：{exc}") from exc

    policy = str(_get(config, "unmapped_policy", "legacy") or "legacy").strip()
    if policy not in UNMAPPED_POLICIES:
        raise SettingsError(
            f"unmapped_policy 必须是 {'/'.join(UNMAPPED_POLICIES)}，实际为 {policy!r}"
        )

    scope_mode = str(
        _get(config, "scope_mode", SCOPE_MODE_CANONICAL) or SCOPE_MODE_CANONICAL
    ).strip().lower()
    if scope_mode not in VALID_SCOPE_MODES:
        raise SettingsError(
            f"scope_mode 必须是 {'/'.join(VALID_SCOPE_MODES)}，实际为 {scope_mode!r}"
        )

    raw_allowed = _get(config, "allowed_scopes", [])
    if isinstance(raw_allowed, str):
        raw_allowed = [item for item in raw_allowed.replace(",", "\n").splitlines()]
    if not isinstance(raw_allowed, (list, tuple)):
        raise SettingsError("allowed_scopes 必须是字符串列表")
    allowed_scopes: list[str] = []
    for item in raw_allowed:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            allowed_scopes.append(validate_scope_value(item, what="allowed_scopes 元素"))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc

    raw_messages = str(_get(config, "messages_dir", "") or "").strip()
    fallback_dirs: list[Path] = []
    archive_root = resolve_archive_data_dir(
        base, archive_data_dir=archive_data_dir
    )
    if raw_messages:
        messages_dir = Path(raw_messages)
        if not messages_dir.is_absolute():
            messages_dir = base / messages_dir
    else:
        messages_dir = archive_root / "messages"
        legacy_candidates = [
            data_dir / "messages",
            base / "memory" / "messages",
            base / "messages",
        ]
        seen = {str(messages_dir)}
        for candidate in legacy_candidates:
            key = str(candidate)
            if key in seen:
                continue
            seen.add(key)
            fallback_dirs.append(candidate)

    raw_state = str(_get(config, "state_file", "") or "").strip()
    if raw_state:
        state_file = Path(raw_state)
        if not state_file.is_absolute():
            state_file = base / state_file
    else:
        state_file = base / "state.json"

    return Settings(
        enabled=_as_bool(_get(config, "enabled", True), True),
        data_dir=data_dir,
        scope_mode=scope_mode,
        scope_map=scope_map,
        scope_map_file=str(_get(config, "scope_map_file", "") or "").strip(),
        unmapped_policy=policy,
        max_results=_as_int(_get(config, "max_results", 8), 8, 1, 20),
        max_result_bytes=_as_int(
            _get(config, "max_result_bytes", 4096), 4096, 512, 65536
        ),
        inject_count=_as_int(
            _get(config, "inject_count", _get(config, "inject_top_k", 0)),
            0,
            0,
            5,
        ),
        inject_budget_chars=_as_int(
            _get(
                config,
                "inject_budget_chars",
                _get(config, "inject_token_budget", 800),
            ),
            800,
            0,
            20000,
        ),
        guidance_enabled=_as_bool(
            _get(config, "guidance_enabled", True), True
        ),
        allowed_scopes=allowed_scopes,
        capture_enabled=_as_bool(_get(config, "capture_enabled", False), False),
        messages_dir=messages_dir,
        messages_fallback_dirs=fallback_dirs,
        digest_enabled=_as_bool(_get(config, "digest_enabled", True), True),
        digest_hour=_as_int(_get(config, "digest_hour", 4), 4, 0, 23),
        digest_minute=_as_int(_get(config, "digest_minute", 0), 0, 0, 59),
        digest_timezone=str(_get(config, "digest_timezone", "") or "").strip(),
        digest_provider_id=str(
            _get(config, "digest_provider_id", "") or ""
        ).strip(),
        digest_lookback=_as_int(_get(config, "digest_lookback", 7), 7, 1, 30),
        provider_wait_seconds=_as_int(
            _get(config, "provider_wait_seconds", 60), 60, 0, 600
        ),
        digest_workers=_as_int(_get(config, "digest_workers", 3), 3, 1, 8),
        relations_enabled=_as_bool(_get(config, "relations_enabled", True), True),
        review_enabled=_as_bool(_get(config, "review_enabled", True), True),
        dedupe_enabled=_as_bool(_get(config, "dedupe_enabled", True), True),
        auto_merge_score=_as_float(
            _get(config, "auto_merge_score", 0.9), 0.9, 0.5, 1.0
        ),
        backup_keep=_as_int(_get(config, "backup_keep", 10), 10, 0, 100),
        remember_enabled=_as_bool(
            _get(config, "remember_enabled", False), False
        ),
        scope_enabled=_parse_scope_enabled(_get(config, "scope_enabled", {})),
        plugin_data_dir=base,
        archive_data_dir=archive_root,
        state_file=state_file,
        page_size=_as_int(_get(config, "page_size", 50), 50, 10, 200),
        graph_enabled=_as_bool(_get(config, "graph_enabled", True), True),
    )
