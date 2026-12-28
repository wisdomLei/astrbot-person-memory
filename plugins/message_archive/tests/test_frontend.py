"""前端静态检查：node --check、元素 id 对齐、无 alert/confirm/prompt、无公网 CDN。"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
VIEW_DIR = PLUGIN_ROOT / "views" / "archive"
APP_JS = VIEW_DIR / "app.js"
INDEX_HTML = VIEW_DIR / "index.html"
STYLE_CSS = VIEW_DIR / "assets" / "archive-admin.css"
ICON_SVG = VIEW_DIR / "icon.svg"

# 分页控件由 renderPager 动态创建，不在 index.html 初始结构里。
DYNAMIC_IDS = {"prevPage", "nextPage", "pageSizeSelect"}


def test_index_html_structure():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert '<script type="module" src="./app.js"></script>' in html
    assert 'href="./assets/archive-admin.css"' in html
    assert 'href="./icon.svg"' in html
    assert "http://" not in html and "https://" not in html
    for marker in (
        'id="overview"',
        'id="sessionList"',
        'id="daySelect"',
        'id="filterInput"',
        'id="findInput"',
        'id="findResults"',
        'id="messageList"',
        'id="pager"',
        'id="modal"',
        'id="toast"',
    ):
        assert marker in html, marker


def test_app_js_references_existing_ids():
    js = APP_JS.read_text(encoding="utf-8")
    html = INDEX_HTML.read_text(encoding="utf-8")
    ids = set(re.findall(r'getElementById\("([^"]+)"\)', js))
    assert ids, "app.js 应通过 getElementById 获取页面元素"
    html_ids = set(re.findall(r'id="([^"]+)"', html))
    missing = ids - html_ids - DYNAMIC_IDS
    assert not missing, f"app.js 引用了 index.html 中不存在的 id: {sorted(missing)}"
    for dynamic_id in DYNAMIC_IDS:
        assert f'id="{dynamic_id}"' in js, dynamic_id
    for required in (
        "roleBadge",
        "refreshBtn",
        "sessionList",
        "messageList",
        "filterInput",
        "findInput",
        "modal",
        "toast",
    ):
        assert required in ids, required


def test_app_js_bridge_and_no_blocking_dialogs():
    js = APP_JS.read_text(encoding="utf-8")
    assert "window.AstrBotPluginView" in js
    assert '"/api/v1/plugins/extensions/message_archive/"' in js
    assert "apiGet" in js and "apiPost" in js
    assert 'apiGetCached("stats"' in js
    assert 'apiGetCached("sessions"' in js
    assert 'apiGetCached("days"' in js
    assert 'apiGetCached("messages"' in js
    assert 'apiGet("find"' in js
    assert 'apiGet("attachment"' in js
    assert 'apiGet("export"' in js
    # iframe sandbox 没有 allow-modals，不能用阻塞式弹窗
    for forbidden in (r"\balert\s*\(", r"\bconfirm\s*\(", r"\bprompt\s*\("):
        assert re.search(forbidden, js) is None, forbidden
    assert "function toast" in js
    assert "function esc" in js
    assert "openModal" in js and "closeModal" in js
    # 不引入公网 CDN
    assert "http://" not in js and "https://" not in js


def test_perf_guards_present():
    js = APP_JS.read_text(encoding="utf-8")
    assert "AbortController" in js
    assert "IntersectionObserver" in js
    assert "invalidateMessageRequest" in js
    assert "syncPagerDisabled" in js


def test_style_css_covers_key_components():
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert "http://" not in css and "https://" not in css
    for selector in (
        ".page-head",
        ".overview-grid",
        ".layout",
        ".session-row",
        ".tool-panel",
        ".message-list",
        ".msg",
        ".att-thumb",
        ".pager",
        ".modal-backdrop",
        ".toast",
        ":root[data-theme=\"dark\"]",
        "@media (max-width: 960px)",
    ):
        assert selector in css, selector
    assert ":focus-visible" in css


def test_icon_svg():
    svg = ICON_SVG.read_text(encoding="utf-8")
    assert svg.lstrip().startswith("<svg")
    assert "</svg>" in svg


@pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node，跳过 node --check")
def test_app_js_node_syntax_check():
    result = subprocess.run(
        ["node", "--check", str(APP_JS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
