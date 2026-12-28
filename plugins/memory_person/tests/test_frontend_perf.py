"""前端加载与渲染性能回归检查（星系页 + 管理页）。

这些断言锁定几项关键优化，防止后续改动把大体积 vendor 脚本重新放回首屏、
把 2D 渲染循环改回永不停止的 rAF，或去掉管理页的请求竞态保护与缓存。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

VIEW_ROOT = Path(__file__).resolve().parents[1] / "views" / "memory"


def _read(rel: str) -> str:
    return (VIEW_ROOT / rel).read_text(encoding="utf-8")


def test_galaxy_html_does_not_statically_load_vendor() -> None:
    html = _read("galaxy.html")
    assert "assets/vendor/three.min.js" not in html
    assert "assets/vendor/3d-force-graph.min.js" not in html
    assert '<script src="./assets/memory-galaxy.js" defer></script>' in html
    assert "<noscript>" in html
    # 2D 首屏只需要页面、样式与单个脚本。
    assert html.count("<script") == 1


def test_galaxy_vendor_loaded_on_demand() -> None:
    js = _read("assets/memory-galaxy.js")
    assert "VENDOR_SCRIPTS" in js
    assert "function loadVendorScripts" in js
    assert "function vendorReady" in js
    assert "const scopePending = new Map()" in js
    assert "function fetchScopePayload" in js
    assert "function prefetchScope" in js
    # 顶层不得实例化 THREE，否则 2D 模式加载脚本时就会 ReferenceError。
    assert "const pickVec = new THREE.Vector3()" not in js
    assert "function pickVector" in js
    assert "pickVector()" in js
    # 3D 启动前等待 vendor 加载，2D 分支不触碰 3D 引擎。
    assert "vendorTask = loadVendorScripts()" in js
    assert "await vendorTask" in js
    assert "function showBootError" in js
    assert 'boot-retry' in js


def test_galaxy_2d_idle_loop_and_visibility_pause() -> None:
    js = _read("assets/memory-galaxy.js")
    assert "function wakeLoop" in js
    assert "function schedule2DRender" in js
    schedule = js[js.index("function schedule2DRender"):]
    schedule = schedule[:schedule.index("}") + 1]
    assert "wakeLoop()" in schedule
    assert "function update2DFrame" in js
    assert "return active;" in js
    assert "visibilitychange" in js
    assert "document.hidden" in js
    assert "cancelAnimationFrame(loopHandle)" in js
    assert "prefersReducedMotion" in js


def test_galaxy_2d_render_caches_and_lod() -> None:
    js = _read("assets/memory-galaxy.js")
    assert "const colorCache = new Map()" in js
    assert "const mixCache = new Map()" in js
    assert "scope.__prunedLinks" in js
    assert "function linksFor2D" in js
    assert "n.__sx" in js and "n.__sy" in js
    assert "haloLod" in js and "edgeLod" in js
    assert "el._txt" in js and "el._tf" in js


def test_admin_requests_cache_and_race_guard() -> None:
    js = _read("app.js")
    for token in (
        "entriesCache",
        "entriesPending",
        "ENTRIES_TTL",
        "entriesToken",
        "scopesToken",
        "invalidateEntriesCache",
        "function setEntriesBusy",
        "compositionstart",
        "entry-locate",
        "data-retry-entries",
        "data-retry-detail",
        "modalLastFocus",
    ):
        assert token in js, token
    # 列表改为一次性 innerHTML 渲染 + 捕获阶段事件委托。
    assert "addEventListener(\"toggle\"" in js
    assert ", true);" in js


def test_admin_html_and_css_states() -> None:
    html = _read("index.html")
    css = _read("assets/memory-admin.css")
    assert "正在加载会话…" in html
    assert 'aria-live="polite"' in html
    assert 'aria-labelledby="modalTitle"' in html
    assert 'role="status"' in html
    for token in ("focus-visible", "prefers-reduced-motion", "skeleton-list", "list-error", "is-loading"):
        assert token in css, token
    galaxy_css = _read("assets/memory-galaxy.css")
    for token in ("focus-visible", "prefers-reduced-motion", ".boot-error", ".boot-retry", 'aria-busy="true"'):
        assert token in galaxy_css, token


def test_changed_js_syntax_when_node_available() -> None:
    node = shutil.which("node")
    if not node:
        return
    for rel in ("assets/memory-galaxy.js", "app.js"):
        result = subprocess.run(
            [node, "--check", str(VIEW_ROOT / rel)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, f"{rel}: {result.stderr}"
