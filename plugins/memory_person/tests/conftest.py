"""pytest 公共夹具：造旧快照、建 store、定位 AstrBot。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from memory_test_helpers import (  # noqa: E402,F401 - 供 pytest 与测试模块使用
    ASTRBOT_SOURCE_ROOT,
    SCOPE_A,
    SCOPE_B,
    SCOPE_C,
    UTC,
    UMO_A,
    hex_scope,
    md,
    requires_astrbot,
    write,
)


@pytest.fixture
def legacy_root(tmp_path: Path) -> Path:
    """一个含 3 个会话（2 个有数据、1 个空）的旧快照根目录。"""
    root = tmp_path / "snapshot" / "memory"

    write(
        root / hex_scope(SCOPE_A) / "entities" / "ent-a1.md",
        md(
            "ent-a1",
            "entity",
            type="person",
            name="张三",
            aliases=["小张", "阿三"],
            keys=["wxid_member"],
            summary="喜欢香薰，常聊家电",
            body="张三买了个香薰。",
            tags=["群友"],
            participants=["张三"],
            relations=[{"to": "ent-a2", "kind": "朋友", "note": "经常一起聊天"}],
            review="consistent",
            review_note="有原话支持",
            confidence=0.9,
            source="digest",
            scope=SCOPE_A,
        ),
    )
    write(
        root / hex_scope(SCOPE_A) / "entities" / "ent-a2.md",
        md(
            "ent-a2",
            "entity",
            type="person",
            name="李四",
            aliases=[],
            summary="群里的另一位成员",
            body="李四也喜欢香薰。",
            scope=SCOPE_A,
        ),
    )
    write(
        root / hex_scope(SCOPE_A) / "points" / "20261122" / "pt-20261122-0727946cd5cf.md",
        md(
            "pt-20261122-0727946cd5cf",
            "point",
            type="event",
            name="香薰讨论",
            summary="",
            body="[20:46] 张三说“我也买了个香薰”。",
            entity_ids=["ent-a1"],
            participants=["张三"],
            scope=SCOPE_A,
        ),
    )
    write(
        root / hex_scope(SCOPE_A) / "revisions" / "ent-a1.20261201T030405.000000000.md",
        md(
            "ent-a1",
            "entity",
            type="person",
            name="张三",
            summary="旧摘要",
            body="旧正文",
            scope=SCOPE_A,
            updated_at="2026-12-01T03:04:05Z",
        ),
    )
    write(
        root / hex_scope(SCOPE_A) / ".index.json",
        json.dumps({"version": 1, "built_at": "2026-12-06T00:00:00Z", "scopes": {}}),
    )
    write(root / hex_scope(SCOPE_A) / "extract" / "2026-11-22", "2026-11-23T00:00:00Z\n")
    write(
        root / hex_scope(SCOPE_A) / "log.jsonl",
        json.dumps({"at": "2026-11-22T07:27:46Z", "id": "ent-a1", "action": "write"}) + "\n",
    )

    write(
        root / hex_scope(SCOPE_B) / "entities" / "ent-b1.md",
        md(
            "ent-b1",
            "entity",
            type="item",
            name="华为电视",
            summary="群里讨论的电视",
            body="华为电视画质不错，价格也合适。",
            tags=["家电"],
            scope=SCOPE_B,
        ),
    )

    (root / hex_scope(SCOPE_C)).mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture
def store_root(tmp_path: Path) -> Path:
    return tmp_path / "plugin_data" / "memory"
