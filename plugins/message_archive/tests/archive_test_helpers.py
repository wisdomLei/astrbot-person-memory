"""message_archive 测试公共工具：定位 AstrBot 源码、隔离 AstrBot 运行数据根。"""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
while str(PLUGIN_ROOT) in sys.path:
    sys.path.remove(str(PLUGIN_ROOT))
sys.path.insert(0, str(PLUGIN_ROOT))

_test_data_root = tempfile.mkdtemp(prefix="astrbot-archive-test-root-")
os.environ.setdefault("ASTRBOT_ROOT", _test_data_root)
atexit.register(shutil.rmtree, _test_data_root, ignore_errors=True)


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


_MAIN_MODULE = None


def load_plugin_main():
    """按文件路径加载插件入口 ``main.py``，避免两套测试共用顶层模块名 ``main``。"""
    global _MAIN_MODULE
    if _MAIN_MODULE is not None:
        return _MAIN_MODULE
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "message_archive_plugin_main", PLUGIN_ROOT / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["message_archive_plugin_main"] = module
    spec.loader.exec_module(module)
    _MAIN_MODULE = module
    return module
