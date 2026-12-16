from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from memory.scope import (
    ScopeMapError,
    is_scope_allowed,
    load_scope_map_file,
    merge_scope_maps,
    parse_scope_map,
    resolve_scope,
    scope_from_event,
    validate_scope_value,
)

UMO = "demo_platform:GroupMessage:demo-group-a"


def test_parse_dict_json_and_lines() -> None:
    assert parse_scope_map({"a@chatroom": UMO}) == {"a@chatroom": UMO}
    assert parse_scope_map(json.dumps({"a@chatroom": UMO})) == {"a@chatroom": UMO}
    assert parse_scope_map(
        json.dumps([{"oldConversationId": "a@chatroom", "newConversationId": UMO}])
    ) == {"a@chatroom": UMO}
    assert parse_scope_map("a@chatroom = " + UMO) == {"a@chatroom": UMO}
    assert parse_scope_map("a@chatroom -> " + UMO) == {"a@chatroom": UMO}
    assert parse_scope_map("# 注释\na@chatroom=" + UMO) == {"a@chatroom": UMO}
    assert parse_scope_map("") == {}
    assert parse_scope_map(None) == {}


def test_parse_rejects_bad_values() -> None:
    with pytest.raises(ScopeMapError):
        parse_scope_map({"a@chatroom": ""})
    with pytest.raises(ScopeMapError):
        parse_scope_map({"a@chatroom": "bad\nvalue"})
    with pytest.raises(ScopeMapError):
        parse_scope_map(
            [
                {"oldConversationId": "a", "newConversationId": "x"},
                {"oldConversationId": "a", "newConversationId": "y"},
            ]
        )
    with pytest.raises(ScopeMapError):
        parse_scope_map("no separator here")
    with pytest.raises(ScopeMapError):
        parse_scope_map("{not json")


def test_load_scope_map_file(tmp_path: Path) -> None:
    path = tmp_path / "conversation-map.json"
    path.write_text(
        json.dumps([{"oldConversationId": "a@chatroom", "newConversationId": UMO}]),
        encoding="utf-8",
    )
    assert load_scope_map_file(path) == {"a@chatroom": UMO}
    assert load_scope_map_file("") == {}
    with pytest.raises(ScopeMapError):
        load_scope_map_file(tmp_path / "missing.json")


def test_merge_precedence() -> None:
    merged = merge_scope_maps({"a": "1", "b": "2"}, {"b": "3"})
    assert merged == {"a": "1", "b": "3"}


def test_resolve_scope_policies() -> None:
    mapping = {"a@chatroom": UMO}
    assert resolve_scope("a@chatroom", mapping) == UMO
    assert resolve_scope("b@chatroom", mapping, "legacy") == "legacy:b@chatroom"
    assert resolve_scope("b@chatroom", mapping, "keep") == "b@chatroom"
    assert resolve_scope("b@chatroom", mapping, "skip") is None
    # 未显式给策略时按 legacy 处理
    assert resolve_scope("b@chatroom", mapping, "") == "legacy:b@chatroom"


def test_scope_from_event() -> None:
    event = SimpleNamespace(unified_msg_origin=UMO)
    assert scope_from_event(event) == UMO
    assert scope_from_event(SimpleNamespace()) == ""


def test_is_scope_allowed() -> None:
    assert is_scope_allowed(UMO, [])
    assert is_scope_allowed(UMO, None)
    assert is_scope_allowed(UMO, [UMO])
    assert not is_scope_allowed(UMO, ["other"])


def test_validate_scope_value() -> None:
    assert validate_scope_value("  a@chatroom ") == "a@chatroom"
    with pytest.raises(ScopeMapError):
        validate_scope_value("")
    with pytest.raises(ScopeMapError):
        validate_scope_value("a\x00b")
    with pytest.raises(ScopeMapError):
        validate_scope_value("长" * 200)
