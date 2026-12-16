"""memory_person 测试公共工具：定位 AstrBot、隔离运行数据根、构造旧快照样本。"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from datetime import timezone
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
while str(PLUGIN_ROOT) in sys.path:
    sys.path.remove(str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT))

# AstrBot 的 ``ASTRBOT_ROOT`` 是运行时数据根目录（默认 cwd），不是源码位置。
# 测试里把它指到临时目录，避免 import astrbot 时在仓库里生成 data/。
_test_data_root = tempfile.mkdtemp(prefix="astrbot-test-root-")
os.environ.setdefault("ASTRBOT_ROOT", _test_data_root)
atexit.register(shutil.rmtree, _test_data_root, ignore_errors=True)

UTC = timezone.utc


def _find_astrbot() -> Path | None:
    candidates = [
        os.environ.get("ASTRBOT_SOURCE_ROOT"),
        str(Path.cwd() / "AstrBot"),
        str(Path.cwd().parent / "AstrBot"),
    ]
    for candidate in candidates:
        if not candidate:
            continue
        root = Path(candidate)
        if (root / "astrbot" / "__init__.py").is_file():
            return root
    return None


ASTRBOT_SOURCE_ROOT = _find_astrbot()
if ASTRBOT_SOURCE_ROOT is not None and str(ASTRBOT_SOURCE_ROOT) not in sys.path:
    sys.path.append(str(ASTRBOT_SOURCE_ROOT))

requires_astrbot = pytest.mark.skipif(
    ASTRBOT_SOURCE_ROOT is None,
    reason="未找到 AstrBot 源码（可用 ASTRBOT_SOURCE_ROOT 指定）",
)


def hex_scope(scope: str) -> str:
    return scope.encode("utf-8").hex()


def md(
    entry_id: str,
    kind: str,
    *,
    type: str = "",
    name: str = "",
    aliases: list[str] | None = None,
    keys: list[str] | None = None,
    summary: str = "",
    body: str = "",
    tags: list[str] | None = None,
    participants: list[str] | None = None,
    entity_ids: list[str] | None = None,
    relations: list[dict] | None = None,
    merged_into: str = "",
    review: str = "",
    review_note: str = "",
    confidence: float = 0.0,
    source: str = "",
    author: str = "每日记忆提取",
    scope: str = "",
    evidence: int = 0,
    created_at: str = "2026-11-22T07:27:46Z",
    updated_at: str = "2026-11-22T07:27:46Z",
    archived: bool = False,
) -> str:
    """按旧格式拼一个 markdown 记忆文件。"""

    def scalar(value: str) -> str:
        return json.dumps(value, ensure_ascii=False)

    lines = [
        "---",
        f"id: {scalar(entry_id)}",
        f"kind: {scalar(kind)}",
        f"type: {scalar(type)}",
        f"name: {scalar(name)}",
        f"aliases: {json.dumps(aliases or [], ensure_ascii=False)}",
    ]
    if keys:
        lines.append(f"keys: {json.dumps(keys, ensure_ascii=False)}")
    lines.extend(
        [
            f"summary: {scalar(summary)}",
            f"tags: {json.dumps(tags or [], ensure_ascii=False)}",
            f"participants: {json.dumps(participants or [], ensure_ascii=False)}",
        ]
    )
    if entity_ids:
        lines.append(f"entity_ids: {json.dumps(entity_ids, ensure_ascii=False)}")
    if relations:
        lines.append(f"relations: {json.dumps(relations, ensure_ascii=False)}")
    if merged_into:
        lines.append(f"merged_into: {scalar(merged_into)}")
    if review:
        lines.append(f"review: {scalar(review)}")
    if review_note:
        lines.append(f"review_note: {scalar(review_note)}")
    if confidence:
        lines.append(f"confidence: {confidence:.3f}")
    if source:
        lines.append(f"source: {scalar(source)}")
    lines.extend(
        [
            f"author: {scalar(author)}",
            f"scope: {scalar(scope)}",
            f"evidence: {evidence}",
            f"created_at: {scalar(created_at)}",
            f"updated_at: {scalar(updated_at)}",
            f"archived: {'true' if archived else 'false'}",
            "---",
            "",
            body,
            "",
        ]
    )
    return "\n".join(lines)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


SCOPE_A = "123@chatroom"
SCOPE_B = "789@chatroom"
SCOPE_C = "234@chatroom"
UMO_A = "demo_platform:GroupMessage:demo-group-a"


_MAIN_MODULE = None


def load_plugin_main():
    """按文件路径加载插件入口 ``main.py``，避免两套测试共用顶层模块名 ``main``。"""
    global _MAIN_MODULE
    if _MAIN_MODULE is not None:
        return _MAIN_MODULE
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "memory_person_plugin_main", PLUGIN_ROOT / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["memory_person_plugin_main"] = module
    spec.loader.exec_module(module)
    _MAIN_MODULE = module
    return module
