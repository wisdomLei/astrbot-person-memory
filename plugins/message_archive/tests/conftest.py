"""pytest 公共夹具：定位 AstrBot 源码、隔离 AstrBot 运行数据根。"""

from __future__ import annotations

import sys
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from archive_test_helpers import (  # noqa: E402,F401 - 供 pytest 与测试模块使用
    ASTRBOT_SOURCE_ROOT,
    hex_scope,
    requires_astrbot,
)
