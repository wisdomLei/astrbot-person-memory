"""记忆星系详情抽屉的布局约束（静态 CSS 回归检查）。"""

from __future__ import annotations

import re
from pathlib import Path

CSS_PATH = (
    Path(__file__).resolve().parents[1]
    / "views"
    / "memory"
    / "assets"
    / "memory-galaxy.css"
)


def _rule(css: str, selector: str) -> str:
    match = re.search(rf"{re.escape(selector)}\s*\{{([^}}]*)\}}", css)
    assert match, f"缺少样式规则：{selector}"
    return match.group(1)


def test_drawer_height_fits_content_instead_of_stretching() -> None:
    css = CSS_PATH.read_text(encoding="utf-8")

    drawer = _rule(css, ".drawer")
    # 不能用 top+bottom 同时钉死把面板拉满整个视口。
    assert "bottom:" not in drawer
    assert "max-height:" in drawer

    # 内容超出时由 drawer-scroll 收缩并滚动，头部保持固定高度。
    scroll = _rule(css, ".drawer-scroll")
    assert "min-height: 0" in scroll
    assert "overflow-y: auto" in scroll
    assert "flex: none" in _rule(css, ".drawer-head")
