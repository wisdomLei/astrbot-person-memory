from __future__ import annotations

from pathlib import Path

import pytest

from memory.config import SettingsError, load_settings


def test_defaults(tmp_path: Path) -> None:
    settings = load_settings({}, tmp_path)
    assert settings.enabled is True
    assert settings.data_dir == tmp_path / "memory"
    assert settings.max_results == 8
    assert settings.max_result_bytes == 4096
    assert settings.inject_count == 0
    assert settings.inject_budget_chars == 800
    assert settings.guidance_enabled is True
    # 旧键名仍可读。
    assert settings.inject_top_k == 0
    assert settings.inject_token_budget == 800
    assert settings.unmapped_policy == "legacy"
    assert settings.allowed_scopes == []
    assert settings.scope_map == {}
    assert settings.store_root == tmp_path / "memory"


def test_data_dir_relative_and_absolute(tmp_path: Path) -> None:
    relative = load_settings({"data_dir": "custom/store"}, tmp_path)
    assert relative.data_dir == tmp_path / "custom" / "store"
    absolute_path = tmp_path / "elsewhere"
    absolute = load_settings({"data_dir": str(absolute_path)}, tmp_path)
    assert absolute.data_dir == absolute_path


def test_clamps_and_booleans(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "enabled": "false",
            "max_results": 99,
            "max_result_bytes": 1,
            "inject_count": 99,
            "inject_budget_chars": -5,
        },
        tmp_path,
    )
    assert settings.enabled is False
    assert settings.max_results == 20
    assert settings.max_result_bytes == 512
    assert settings.inject_count == 5
    assert settings.inject_budget_chars == 0


def test_legacy_inject_keys_still_work(tmp_path: Path) -> None:
    settings = load_settings(
        {"inject_top_k": 3, "inject_token_budget": 500}, tmp_path
    )
    assert settings.inject_count == 3
    assert settings.inject_budget_chars == 500


def test_new_inject_keys_win_over_legacy(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "inject_count": 2,
            "inject_budget_chars": 600,
            "inject_top_k": 5,
            "inject_token_budget": 100,
        },
        tmp_path,
    )
    assert settings.inject_count == 2
    assert settings.inject_budget_chars == 600


def test_scope_map_and_allowed_scopes(tmp_path: Path) -> None:
    settings = load_settings(
        {
            "scope_map": {"a@chatroom": "umo-a"},
            "allowed_scopes": "umo-a,umo-b\numo-c",
        },
        tmp_path,
    )
    assert settings.scope_map == {"a@chatroom": "umo-a"}
    assert settings.allowed_scopes == ["umo-a", "umo-b", "umo-c"]


def test_invalid_policy_raises(tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        load_settings({"unmapped_policy": "guess"}, tmp_path)


def test_invalid_scope_map_raises(tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        load_settings({"scope_map": {"a": ""}}, tmp_path)


def test_invalid_allowed_scopes_raises(tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        load_settings({"allowed_scopes": 42}, tmp_path)
    with pytest.raises(SettingsError):
        load_settings({"allowed_scopes": ["ok", "bad\nscope"]}, tmp_path)
