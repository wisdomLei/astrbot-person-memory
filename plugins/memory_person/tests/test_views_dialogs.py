"""页内模态对话框回归检查（sandbox iframe 内没有 allow-modals）。

浏览器在 ``sandbox`` iframe（如 Dashboard 插件页）里会禁用原生
``window.confirm`` / ``window.prompt`` / ``window.alert``，直接调用会被静默
吞掉，导致删除/归档/合并/重命名等确认操作失效。管理页与星系页都应改用页内
自绘模态，本测试用静态方式锁住这套接线，避免以后被改回原生弹窗或误删模态。
"""

from __future__ import annotations

import re
from pathlib import Path

VIEW_ROOT = Path(__file__).resolve().parents[1] / "views" / "memory"

# 只匹配真正的调用（后面紧跟左括号），不会误伤注释里的 "window.confirm/prompt"。
_NATIVE_CALL = re.compile(r"(?:window\.)?\b(?:confirm|prompt|alert)\s*\(")


def _read(rel: str) -> str:
    return (VIEW_ROOT / rel).read_text(encoding="utf-8")


def test_no_native_dialog_calls_in_views() -> None:
    """所有前端脚本/页面都不得调用原生 confirm/prompt/alert。"""
    for rel in ("app.js", "assets/memory-galaxy.js"):
        source = _read(rel)
        for match in _NATIVE_CALL.finditer(source):
            # 排除本插件自绘的 confirmDialog/promptDialog/confirmAction 等命名。
            token = match.group(0)
            assert "Dialog(" not in token and "Action(" not in token, (
                f"{rel} 仍在调用原生弹窗：{token!r}"
            )
        # grep 已覆盖，显式断言一次更直观。
        assert "window.confirm(" not in source
        assert "window.prompt(" not in source
        assert "window.alert(" not in source


def test_galaxy_modal_is_wired_for_sandbox() -> None:
    """星系页：模态 DOM + Promise 化的确认/输入函数 + 点击/键盘取消都在位。"""
    html = _read("galaxy.html")
    js = _read("assets/memory-galaxy.js")

    for element in ("gModal", "gModalTitle", "gModalText", "gModalInput",
                    "gModalOk", "gModalCancel"):
        assert f'id="{element}"' in html, element
    assert 'role="dialog"' in html and 'aria-modal="true"' in html

    for fn in ("openDialog", "closeDialog", "confirmDialog", "promptDialog", "bindDialog"):
        assert f"function {fn}" in js, fn
    # 返回 Promise，确认解析为布尔、输入解析为字符串。
    assert "new Promise" in js and "modalResolve" in js
    assert "value === true" in js
    assert 'typeof result === "string"' in js
    # 点击遮罩取消。
    assert "ev.target === modal" in js
    # 键盘：Esc 取消、Enter 提交。
    assert 'ev.key === "Escape"' in js and "closeDialog(null)" in js
    assert 'ev.key === "Enter"' in js
    # 对话框必须在初始化时绑定一次事件，否则按钮点了没反应。
    assert "bindDialog();" in js


def test_admin_modal_is_wired_for_sandbox() -> None:
    """管理页：模态 DOM + Promise 化的确认/输入函数 + 点击/键盘取消都在位。"""
    html = _read("index.html")
    js = _read("app.js")

    for element in ("modal", "modalTitle", "modalText", "modalInput",
                    "modalOk", "modalCancel"):
        assert f'id="{element}"' in html, element
    assert 'role="dialog"' in html and 'aria-modal="true"' in html

    for fn in ("openModal", "closeModal", "confirmAction", "promptText"):
        assert f"function {fn}" in js, fn
    assert "new Promise" in js and "modalResolve" in js
    assert "=== true" in js
    assert 'typeof result === "string"' in js
    assert "event.target === els.modal" in js
    assert 'event.key === "Escape"' in js and "closeModal(null)" in js
