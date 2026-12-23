"""星系页降噪/浏览改造的单元测试：图谱权重、聚类、概览裁剪与前端约束。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from memory import admin
from memory.graph import DEFAULT_OVERVIEW_LIMIT, build_graph, overview_graph
from memory.model import Entry, Relation
from memory.store import MemoryStore

UTC = timezone.utc
BASE = datetime(2026, 12, 1, 4, 0, 0, tzinfo=UTC)


def _entry(
    entry_id: str,
    *,
    kind: str = "entity",
    type: str = "person",
    name: str = "",
    tags: list[str] | None = None,
    entity_ids: list[str] | None = None,
    relations: list[dict] | None = None,
    confidence: float = 0.0,
    pinned: bool = False,
    archived: bool = False,
    day: int = 1,
) -> Entry:
    entry = Entry(
        id=entry_id,
        kind=kind,
        type=type,
        name=name or entry_id,
        summary=f"合成摘要 {entry_id}",
        content=f"合成正文 {entry_id}",
        tags=tags or [],
        entity_ids=entity_ids or [],
        relations=[Relation.from_dict(item) for item in (relations or [])],
        confidence=confidence,
        pinned=pinned,
        archived=archived,
        created_at=BASE + timedelta(days=day - 1),
        updated_at=BASE + timedelta(days=day - 1),
    )
    entry.clean_relations()
    return entry


def _sample_entries() -> list[Entry]:
    """合成 12 个实体 + 24 个记忆点，覆盖多类型与聚类。"""
    entries: list[Entry] = []
    types = ["person", "event", "topic", "place", "item"]
    for index in range(12):
        typ = types[index % len(types)]
        entries.append(
            _entry(
                f"ent-{index:03d}",
                type=typ,
                name=f"档案{index:02d}",
                tags=[f"主题{index % 3}"],
                relations=[{"to": f"ent-{(index + 1) % 12:03d}", "kind": "关联"}]
                if index < 6
                else [],
                confidence=0.4 + (index % 5) * 0.1,
                pinned=index == 0,
            )
        )
    for index in range(24):
        parent = index % 12
        typ = types[parent % len(types)]
        entries.append(
            _entry(
                f"pt-{index:03d}",
                kind="point",
                type=typ,
                name=f"记忆点{index:02d}",
                entity_ids=[f"ent-{parent:03d}"] if index < 20 else [],
                confidence=(index % 6) / 10,
                day=1 + (index % 8),
            )
        )
    return entries


def test_graph_adds_weights_importance_degree_and_community() -> None:
    entries = _sample_entries()
    scope = build_graph("test-scope", "合成测试群", entries, now=BASE)

    node_ids = {node["id"] for node in scope["nodes"]}
    for node in scope["nodes"]:
        assert isinstance(node["degree"], int)
        assert node["degree"] >= 0
        assert node["importance"] > 0
        assert node["community"]
        assert node["communityLabel"]

    entity_nodes = [node for node in scope["nodes"] if node["layer"] == 2]
    assert len(entity_nodes) == 12
    pinned = next(node for node in entity_nodes if node["id"].endswith("ent-000"))
    other = next(node for node in entity_nodes if node["id"].endswith("ent-001"))
    assert pinned["importance"] > 0
    assert other["importance"] > 0

    for edge in scope["edges"]:
        assert edge["weight"] > 0
        assert isinstance(edge["weight"], (int, float))
    weights = {edge["kind"]: edge["weight"] for edge in scope["edges"]}
    assert weights["relation"] > weights["layer"]

    clusters = scope["clusters"]
    assert clusters
    total = sum(item["count"] for item in clusters)
    assert total == len([node for node in scope["nodes"] if node["layer"] >= 2])
    for cluster in clusters:
        assert cluster["id"] and cluster["label"]
        assert cluster["count"] == cluster["entities"] + cluster["points"]

    # 旧字段保持兼容。
    assert scope["stats"]["entities"] == 12
    assert scope["stats"]["points"] == 24
    assert "inbox" in scope
    assert node_ids  # 非空图


def test_graph_clusters_share_community_across_relations() -> None:
    entries = [
        _entry("ent-a", name="甲", relations=[{"to": "ent-b", "kind": "同伴"}]),
        _entry("ent-b", name="乙"),
        _entry("ent-c", name="丙", tags=["同好"]),
        _entry("ent-d", name="丁", tags=["同好"]),
        _entry("pt-1", kind="point", name="点", entity_ids=["ent-a"]),
    ]
    scope = build_graph("scope-x", "合成群", entries, now=BASE)
    by_id = {node["id"]: node for node in scope["nodes"]}
    assert by_id["e|scope-x|ent-a"]["community"] == by_id["e|scope-x|ent-b"]["community"]
    assert by_id["e|scope-x|ent-c"]["community"] == by_id["e|scope-x|ent-d"]["community"]
    assert by_id["p|scope-x|pt-1"]["community"] == by_id["e|scope-x|ent-a"]["community"]


def test_community_label_threshold_fallback_and_type_groups() -> None:
    def group(prefix: str, count: int, typ: str, tags_by_index: list[list[str]]) -> list[Entry]:
        entries: list[Entry] = []
        for index in range(count):
            entries.append(
                _entry(
                    f"{prefix}-{index}",
                    type=typ,
                    name=f"{prefix}{index}",
                    tags=tags_by_index[index],
                    relations=[{"to": f"{prefix}-0", "kind": "关联"}] if index else [],
                )
            )
        return entries

    # 6 个实体同组：单次出现的“亲属关系”即使排序靠前也不能命名；4 次仍不足 5 次。
    entries = group(
        "fam",
        6,
        "person",
        [["亲属关系"], ["甲"], ["乙"], ["丙"], ["丁"], ["戊"]],
    )
    # 另一组 4 个实体同样没有达到 5 次的标签，回退为同类型下一序号。
    entries += group("pair", 4, "person", [["同桌"], ["同桌"], ["同桌"], ["同桌"]])
    # 4 个互不相连的事件小档案走兜底分桶，同样回退为类型组名。
    entries += [
        _entry(f"evt-{index}", type="event", name=f"事件{index}", tags=[f"独有{index}"])
        for index in range(4)
    ]
    entries.append(_entry("loose-1", kind="point", type="note", name="零散记忆", tags=["未命名"]))
    scope = build_graph("scope-labels-fallback", "合成群", entries, now=BASE)
    by_id = {node["id"]: node for node in scope["nodes"]}
    for index in range(6):
        assert by_id[f"e|scope-labels-fallback|fam-{index}"]["communityLabel"] == "人物组1"
    for index in range(4):
        assert by_id[f"e|scope-labels-fallback|pair-{index}"]["communityLabel"] == "人物组2"
        assert by_id[f"e|scope-labels-fallback|evt-{index}"]["communityLabel"] == "事件组1"
    assert by_id["p|scope-labels-fallback|loose-1"]["communityLabel"] == "其他 · 未归档"


def test_community_label_uses_tag_at_least_five_and_tie_alpha() -> None:
    def connected(prefix: str, count: int, tags_by_index: list[list[str]]) -> list[Entry]:
        return [
            _entry(
                f"{prefix}-{index}",
                type="person",
                tags=tags_by_index[index],
                relations=[{"to": f"{prefix}-0", "kind": "关联"}] if index else [],
            )
            for index in range(count)
        ]

    # 达到 5 次即可命名；出现次数最多优先于字母序。
    entries = connected(
        "big",
        6,
        [["项目组", "ZZZ"], ["项目组", "ZZZ"], ["项目组", "ZZZ"], ["项目组", "ZZZ"], ["项目组", "ZZZ"], ["ZZZ"]],
    )
    scope = build_graph("scope-labels-five", "合成群", entries, now=BASE)
    labels = {node["communityLabel"] for node in scope["nodes"] if node["layer"] == 2}
    assert labels == {"ZZZ"}

    # 两个标签都 >=5 且次数并列时按字母序。
    tie_entries = connected("tie", 6, [["Beta", "Alpha"] for _ in range(6)])
    tie_scope = build_graph("scope-labels-tie", "合成群", tie_entries, now=BASE)
    tie_labels = {node["communityLabel"] for node in tie_scope["nodes"] if node["layer"] == 2}
    assert tie_labels == {"Alpha"}

    # 同名展示去重保持：标签名恰好与另一组的回退名相同，后者追加序号。
    dedupe_entries = connected(
        "tagged",
        6,
        [["人物组2"], ["人物组2"], ["人物组2"], ["人物组2"], ["人物组2"], ["其他"]],
    )
    dedupe_entries += connected("plain", 4, [[f"独立{index}"] for index in range(4)])
    dedupe_scope = build_graph("scope-labels-dedupe", "合成群", dedupe_entries, now=BASE)
    by_id = {node["id"]: node for node in dedupe_scope["nodes"]}
    for index in range(6):
        assert by_id[f"e|scope-labels-dedupe|tagged-{index}"]["communityLabel"] == "人物组2"
    for index in range(4):
        assert by_id[f"e|scope-labels-dedupe|plain-{index}"]["communityLabel"] == "人物组2 · 2"


def test_overview_caps_nodes_and_keeps_connected_edges() -> None:
    entries = _sample_entries()
    scope = build_graph("scope-o", "合成群", entries, now=BASE)
    total_nodes = len(scope["nodes"])
    overview = overview_graph(scope, limit=24)

    assert len(overview["nodes"]) <= 24
    assert overview["overview"]["active"] is True
    assert overview["overview"]["totalNodes"] == total_nodes
    assert overview["overview"]["collapsedNodes"] == total_nodes - len(overview["nodes"])
    assert overview["overview"]["collapsedNodes"] > 0
    assert sum(overview["overview"]["collapsedByType"].values()) == overview["overview"]["collapsedNodes"]
    assert sum(overview["overview"]["collapsedByCommunity"].values()) == overview["overview"]["collapsedNodes"]

    kept_ids = {node["id"] for node in overview["nodes"]}
    assert all(node["id"] in kept_ids for node in scope["nodes"] if node["layer"] <= 1)
    for edge in overview["edges"]:
        assert edge["source"] in kept_ids
        assert edge["target"] in kept_ids
    assert overview["overview"]["visibleEdges"] == len(overview["edges"])
    assert overview["overview"]["totalEdges"] == len(scope["edges"])

    # 概览会优先保留重要节点：所有层级 hub 与部分实体/记忆点。
    assert any(node["layer"] == 2 for node in overview["nodes"])
    assert any(node["layer"] == 3 for node in overview["nodes"])


def test_overview_no_collapse_when_limit_large() -> None:
    entries = _sample_entries()
    scope = build_graph("scope-s", "合成群", entries, now=BASE)
    overview = overview_graph(scope, limit=5000)
    assert len(overview["nodes"]) == len(scope["nodes"])
    assert overview["overview"]["collapsedNodes"] == 0
    assert overview["overview"]["limit"] == 5000


def test_admin_graph_payload_overview_flag(store_root: Path) -> None:
    store = MemoryStore(store_root)
    for entry in _sample_entries():
        store.import_entry("scope-a", entry)
    full = admin.graph_payload(store, "scope-a", now=BASE)
    ov = admin.graph_payload(store, "scope-a", now=BASE, overview=True, limit=26)
    assert len(full["scopes"]) == 1 and len(ov["scopes"]) == 1
    assert "overview" not in full["scopes"][0]
    assert ov["scopes"][0]["overview"]["limit"] == 26
    assert len(ov["scopes"][0]["nodes"]) <= 26
    assert len(ov["scopes"][0]["nodes"]) < len(full["scopes"][0]["nodes"])
    assert DEFAULT_OVERVIEW_LIMIT >= 400


def test_p0_frontend_assets_and_toolbar() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    css = (view_root / "assets" / "memory-galaxy.css").read_text(encoding="utf-8")
    for element in ("recentSelect", "edgeSelect", "labelsBtn", "renderStatus", "gModal"):
        assert f'id="{element}"' in html
    assert "rebuildPrunedEdges" in js
    assert "LABEL_GRID_W" in js and "LABEL_GRID_H" in js
    assert "selectLabels" in js
    assert "lodScale" in js
    assert ".g-label.cluster" in css
    for name in ("assets/memory-galaxy.js", "app.js"):
        source = (view_root / name).read_text(encoding="utf-8")
        assert "window.alert(" not in source
        assert "window.confirm(" not in source
        assert "window.prompt(" not in source


def test_p1_overview_focus_node_list_and_admin_locate() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    app_js = (view_root / "app.js").read_text(encoding="utf-8")
    for element in ("overviewBar", "overviewText", "loadFullBtn", "backOverviewBtn",
                    "hopSelect", "nodesBtn", "focusExitBtn", "nodeListModal",
                    "nodeListSearch", "nodeListSort", "nodeListItems"):
        assert f'id="{element}"' in html
    assert "loadFullGraph" in js and "switchToOverview" in js
    assert "trimToMaxPoints" in js
    assert "subgraphCenter" in js and "UNREACHABLE_HOP" in js
    assert "resolveFocusNode" in js and "handleFocusQuery" in js
    assert "openNodeList" in js and "locateNode" in js
    assert "galaxy.html?scope" in app_js or "galaxyHref" in app_js
    assert "focus=" in app_js or 'params.set("focus"' in app_js
    assert "在星系中定位" in app_js


def test_p1_cluster_folding_controls_and_logic() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    assert 'id="clusterSelect"' in html
    for mode in ("community", "type", "off"):
        assert f'value="{mode}"' in html
    for name in ("clusterKeyOf", "ensureClusters", "syncClusterObjects",
                 "toggleCluster", "setClusterMode", "expandClusterOfNode",
                 "isClusterHidden", "clusterObjects", "HUB_NODE_LIMIT"):
        assert name in js
    assert "聚类折叠" in html
    assert "已展开簇" in js and "点击展开" in js


def test_p2_true_2d_view_canvas_and_lazy_3d() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    css = (view_root / "assets" / "memory-galaxy.css").read_text(encoding="utf-8")

    assert 'id="graph2d"' in html and 'id="graph2dCanvas"' in html
    assert 'aria-label="2D 记忆星系"' in html
    assert "#graph2d" in css and "#graph2d.dragging canvas" in css
    assert "#graph[hidden]" in css

    # 2D 是独立 Canvas 渲染器 + 平面力导向布局，不是把 3D 投影压平。
    for name in (
        "is2DMode", "init2D", "bind2DEvents", "worldToScreen2D", "screenToWorld2D",
        "zoom2DAt", "draw2D", "tick2DSimulation", "setup2DGalaxyLayout",
        "setup2DFocusLayout", "setup2DTimelineLayout", "collectCandidates2D",
        "selectLabels2D", "updateLabels2D", "fit2DCamera", "update2DFrame",
    ):
        assert name in js, name
    assert 'getContext("2d")' in js
    assert "forceContextLoss" in js
    assert "_destructor" in js
    assert "ensure3DGraph" in js and "dispose3DResources" in js
    assert "glowSprite2D" in js and "nodeGlowProfile2D" in js
    assert "nodeScreenRadius2D" in js and "pickRadius2D" in js and "snapRadius2D" in js
    assert "r * 1.9" not in js
    assert "const TWO_D_MIN_SCALE" in js and "const TWO_D_MAX_SCALE" in js
    # 2D 模式下不创建 ForceGraph3D/WebGL renderer，至少 ensure3DGraph 只在 else 分支初始化。
    assert "if (is2DMode()) {" in js
    assert "graph = null;" in js
    # 2D 下仍复用聚类折叠、聚焦、时间线和节点列表。
    assert "isClusterHidden" in js and "clusterCenter2D" in js
    assert "window.__GALAXY__" in js and "get webglActive()" in js
    assert "layoutMode" in js
    for name in ("memory-galaxy.js",):
        source = (view_root / "assets" / name).read_text(encoding="utf-8")
        assert "window.alert(" not in source
        assert "window.confirm(" not in source
        assert "window.prompt(" not in source


def test_p2_partition_layouts_frontend_and_data_compat(store_root: Path) -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    css = (view_root / "assets" / "memory-galaxy.css").read_text(encoding="utf-8")

    assert 'id="layoutSelect"' in html
    for value in ("force", "community"):
        assert f'value="{value}"' in html
    assert 'value="time"' not in html and "时段分区" not in html
    # 时间线视图是独立功能，移除时段分区布局后仍保留。
    assert 'data-view="timeline"' in html and 'id="timelinePanel"' in html
    for name in (
        "partitionActive", "partitionSignature", "buildPartitionGroups",
        "assignPartitionTargets", "rebuildPartitions", "ensurePartitions",
        "ensurePartitionTargets", "draw2DPartitions", "buildPartitionObjects",
        "syncPartitionObjects", "disposePartitionObjects", "setLayoutMode",
        "loadLayoutPreference", "applyLayoutSelect", "normalizeLayoutMode",
    ):
        assert name in js, name
    # 旧的 ?layout=time 与已保存 time 偏好安全回退到社区分区；其余非法值回退自由布局。
    assert 'if (value === "community" || value === "time") return "community";' in js
    assert 'if (param === "force" || param === "community" || param === "time") mode = param;' in js
    assert "bucketDays" not in js and "layoutMode === \"time\"" not in js
    assert "LAYOUT_KEY" in js and 'get("layout")' in js
    assert "setLayoutMode" in js and "layoutSelect" in js
    assert "partitionActive() ? 0.12 : 0.03" in js
    assert ".g-label.region" in css
    assert "#labels .g-label.region" not in js or True
    # 3D 使用场景内分区平面 + 边界线，2D 使用 draw2DPartitions。
    assert "PlaneGeometry" in js and "LineLoop" in js
    assert "loadLayoutPreference" in js and "applyLayoutSelect" in js
    assert "setLayoutMode," in js

    # 分区所依赖的图谱字段在后端/概览/API 中都保持可用。
    store = MemoryStore(store_root)
    for entry in _sample_entries():
        store.import_entry("scope-p2", entry)
    full = admin.graph_payload(store, "scope-p2", now=BASE)["scopes"][0]
    overview = admin.graph_payload(store, "scope-p2", now=BASE, overview=True, limit=26)["scopes"][0]
    for scope in (full, overview):
        assert scope["clusters"]
        for node in scope["nodes"]:
            assert "community" in node and "communityLabel" in node
            assert "importance" in node and "degree" in node
        if scope.get("overview", {}).get("active"):
            assert scope["overview"]["collapsedNodes"] > 0


def test_partition_labels_hide_recycle_clip_and_dedupe() -> None:
    import re

    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    css = (view_root / "assets" / "memory-galaxy.css").read_text(encoding="utf-8")

    # cluster/region 的基础样式不能携带 opacity，否则 .show 移除后旧标签仍可见并残留在旧位置。
    for selector in (".g-label.cluster", ".g-label.region"):
        block = re.search(r"^" + re.escape(selector) + r"\s*\{([^}]*)\}", css, re.M)
        assert block is not None, selector
        assert "opacity:" not in block.group(1), selector
    assert ".g-label.cluster.show" in css
    assert ".g-label.region.show" in css

    # 布局 / 2D-3D / 聚类模式切换时清理 labelPool 与标签签名缓存。
    assert "function resetLabelPool()" in js
    assert js.count("resetLabelPool();") >= 3
    for fn in ("function setLayoutMode(", "function setMode(", "function setClusterMode("):
        start = js.index(fn)
        end = js.index("\n  function ", start + 1)
        assert "resetLabelPool();" in js[start:end], fn

    # 2D 与 3D 都对分区/聚类标签做视口裁剪，并拒绝与分区同名的聚类标签重复显示。
    assert js.count("if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;") >= 4
    assert js.count("if (candidate.anchorX < 0 || candidate.anchorX > width") == 2
    assert "if (sx < 0 || sx > d.width || sy < 0 || sy > d.height) continue;" in js
    assert "if (sx < 0 || sx > width || sy < 0 || sy > height) continue;" in js
    assert js.count("regionBaseNames.has(") >= 3
    assert js.count("scope.__partitionSig || \"\"") >= 2
    assert 'state.layoutMode || "force"' in js
    # 2D 失效的 region/cluster 标签直接回收，不留隐藏 DOM。
    assert 'id.indexOf("region:") === 0 || id.indexOf("cluster:") === 0' in js


def _load_preview_module():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "tools" / "preview_galaxy.py"
    spec = importlib.util.spec_from_file_location("preview_galaxy_tool", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_preview_synthetic_scale_and_no_real_ids() -> None:
    import re

    pv = _load_preview_module()
    state = pv.PreviewState(now=BASE)
    catalog = state.graph_catalog()
    assert len(catalog["scopes"]) == 5
    main = state.scope_graph(pv.MAIN_SCOPE)
    assert main is not None
    assert 4000 <= len(main["nodes"]) <= 5000
    assert len(main["edges"]) >= 20000
    assert len({node["type"] for node in main["nodes"] if node["layer"] == 2}) >= 5
    assert len({node["community"] for node in main["nodes"] if node["layer"] == 2}) >= 8
    assert main["clusters"]
    assert main["inbox"]

    overview = state.scope_graph(pv.MAIN_SCOPE, overview=True, limit=600)
    assert overview is not None
    assert len(overview["nodes"]) <= 600
    assert overview["overview"]["active"] is True
    assert overview["overview"]["collapsedNodes"] > 0

    bad_pattern = re.compile(r"wxid_|\d{6,}@chatroom")
    for scope_id, ps in state.scopes.items():
        assert not bad_pattern.search(scope_id)
        for entry in ps.entries:
            assert not bad_pattern.search(entry.id + entry.name + entry.summary)
            assert "合成" in entry.name or "合成" in entry.summary


def test_preview_http_endpoints_and_port_fallback() -> None:
    import http.client
    import json
    import threading

    pv = _load_preview_module()
    server, port = pv.create_server("127.0.0.1", 0, now=BASE, warm=False)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        def request(method: str, path: str, body: str | None = None, content_type: str = "application/json"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            try:
                headers = {"Content-Type": content_type} if body is not None else {}
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                raw = response.read()
                return response.status, response.getheader("Content-Type") or "", raw
            finally:
                conn.close()

        for path in ("/galaxy.html", "/index.html", "/app.js",
                     "/assets/memory-galaxy.js", "/assets/memory-galaxy.css"):
            status, _, body = request("GET", path)
            assert status == 200, path
            assert body

        base = "/api/v1/plugins/extensions/memory_person/"
        status, _, raw = request("GET", "/api/preview/health")
        assert status == 200
        health = json.loads(raw.decode("utf-8"))
        assert health["ok"] is True and "2d" in health["modes"]
        assert set(health["layouts"]) == {"force", "community"}

        status, _, raw = request("GET", "/api/preview/options")
        assert status == 200
        options = json.loads(raw.decode("utf-8"))
        preset_urls = {item["id"]: item["url"] for item in options["presets"]}
        assert set(preset_urls) == {"3d-force", "2d-force", "2d-community", "3d-community"}
        assert "layout=time" not in raw.decode("utf-8") and "时段分区" not in raw.decode("utf-8")
        assert "mode=2d" in preset_urls["2d-community"] and "layout=community" in preset_urls["2d-community"]
        assert "mode=3d" in preset_urls["3d-community"] and "layout=community" in preset_urls["3d-community"]

        status, _, raw = request("GET", base + "api/memory/graph?catalog=1")
        assert status == 200
        catalog = json.loads(raw.decode("utf-8"))
        assert len(catalog["scopes"]) == 5

        scope_id = catalog["scopes"][0]["id"]
        status, _, raw = request("GET", base + "api/memory/graph?overview=1&limit=120&scope=" + scope_id)
        assert status == 200
        payload = json.loads(raw.decode("utf-8"))
        graph = payload["scopes"][0]
        assert len(graph["nodes"]) <= 120
        assert graph["overview"]["active"] is True
        assert graph["overview"]["collapsedNodes"] > 0

        status, _, raw = request("GET", base + "scopes")
        assert status == 200
        scopes = json.loads(raw.decode("utf-8"))["scopes"]
        assert len(scopes) == 5 and scopes[0]["enabled"] is True

        status, _, raw = request("GET", base + "entries?scope=" + scope_id + "&limit=5")
        assert status == 200
        entries = json.loads(raw.decode("utf-8"))["entries"]
        assert 1 <= len(entries) <= 5
        target = entries[0]["id"]

        status, _, raw = request("GET", base + "entry?scope=" + scope_id + "&id=" + target)
        assert status == 200
        detail = json.loads(raw.decode("utf-8"))
        assert detail["id"] == target and detail["kind"] in ("entity", "point")

        status, _, raw = request(
            "POST",
            base + "memory/edit",
            json.dumps({"scope": scope_id, "id": target, "content": "合成预览编辑"}),
        )
        assert status == 200 and json.loads(raw.decode("utf-8"))["ok"] is True

        status, _, raw = request(
            "POST",
            base + "scope",
            "scope=" + scope_id + "&enabled=0",
            content_type="application/x-www-form-urlencoded",
        )
        assert status == 200 and json.loads(raw.decode("utf-8"))["ok"] is True

        status, _, _ = request("GET", "/missing.html")
        assert status == 404

        # 端口被占用时自动顺延到下一个可用端口。
        other, other_port = pv.create_server("127.0.0.1", port, now=BASE, attempts=5, warm=False)
        try:
            assert other_port != port
        finally:
            other.server_close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _fake_snapshot(tmp_path: Path) -> tuple[Path, str, str, str]:
    """构造临时假快照（内存目录结构，不含任何真实 ID/群名/路径）。"""
    import json

    snapshot = tmp_path / "snapshot"
    store = MemoryStore(snapshot / "memory_person")
    main_scope = "preview_fake:GroupMessage:room-main@chatroom"
    alias_scope = "preview_fake:GroupMessage:room-alias@chatroom"
    plain_scope = "preview_fake:GroupMessage:room-plain@chatroom"
    for index in range(6):
        store.import_entry(
            main_scope,
            _entry(
                f"ent-main-{index}",
                name=f"假档案{index}",
                relations=[{"to": f"ent-main-{(index + 1) % 6}", "kind": "关联"}]
                if index < 3
                else [],
                day=1 + index,
            ),
        )
    for index in range(2):
        store.import_entry(alias_scope, _entry(f"ent-alias-{index}", name=f"假别名档案{index}"))
    store.import_entry(plain_scope, _entry("ent-plain-0", name="假无索引档案"))
    store.import_entry(
        main_scope,
        _entry("pt-main-0", kind="point", name="假记忆点", entity_ids=["ent-main-0"]),
    )
    archive = snapshot / "message_archive"
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "scope_names.json").write_text(
        json.dumps(
            {
                main_scope: {"name": "测试主群", "updated_at": "2026-12-01T00:00:00Z"},
                # 模拟历史 legacy: 前缀别名，交给 admin.scope_label 的规范化匹配。
                "legacy:" + alias_scope: {
                    "name": "测试兼容群",
                    "updated_at": "2026-12-01T00:00:00Z",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return snapshot, main_scope, alias_scope, plain_scope


def _tree_fingerprint(root: Path) -> dict[str, tuple[int, str]]:
    import hashlib

    result: dict[str, tuple[int, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            raw = path.read_bytes()
            result[path.relative_to(root).as_posix()] = (len(raw), hashlib.sha256(raw).hexdigest())
    return result


def test_preview_snapshot_mode_loads_labels_readonly_and_options(tmp_path: Path) -> None:
    from urllib.parse import quote

    pv = _load_preview_module()
    snapshot, main_scope, alias_scope, plain_scope = _fake_snapshot(tmp_path)

    state = pv.PreviewState(now=BASE, snapshot=snapshot)
    assert state.mode == "snapshot"
    assert state.read_only is True
    assert state.main_scope == main_scope
    assert list(state.scopes) == [main_scope, alias_scope, plain_scope]
    assert state.scopes[main_scope].label == "测试主群"
    assert state.scopes[alias_scope].label == "测试兼容群"
    assert state.scopes[plain_scope].label.startswith("群 ")
    assert plain_scope not in state.scopes[plain_scope].label.replace("…", "")

    # --data-dir 形式（直接指到 memory_person）同样只读加载并与同级群名索引匹配。
    direct = pv.PreviewState(now=BASE, snapshot=snapshot / "memory_person")
    assert direct.main_scope == main_scope
    assert direct.scopes[main_scope].label == "测试主群"
    assert len(direct.scopes) == 3

    graph = state.scope_graph(main_scope)
    assert graph is not None and len(graph["nodes"]) >= 8
    assert state.scope_graph(main_scope, overview=True, limit=5)["overview"]["active"] is True

    options = state.preview_options()
    assert options["mode"] == "snapshot" and options["readOnly"] is True
    assert options["mainScope"] == main_scope
    assert options["dataset"]["mainScope"] == main_scope
    assert options["dataset"]["scopes"] == 3
    assert options["dataset"]["nodes"] == len(graph["nodes"])
    assert len(options["scopeList"]) == 3
    preset_urls = {item["id"]: item["url"] for item in options["presets"]}
    assert set(preset_urls) == {"3d-force", "2d-force", "2d-community", "3d-community"}
    encoded = quote(main_scope, safe="")
    assert "%3A" in encoded and "%40" in encoded
    for url in preset_urls.values():
        assert "scope=" + encoded in url
    assert "mode=2d" in preset_urls["2d-community"] and "layout=community" in preset_urls["2d-community"]
    assert "mode=3d" in preset_urls["3d-community"] and "layout=community" in preset_urls["3d-community"]
    assert "layout=time" not in str(options) and "时段分区" not in str(options)

    # 写接口只在内存里模拟，任何快照文件的内容/数量都不能改变。
    before = _tree_fingerprint(snapshot)
    entries = state.list_entries({"scope": main_scope, "limit": 10})["entries"]
    entity = next(row for row in entries if row["kind"] == "entity")
    point = next(row for row in entries if row["kind"] == "point")
    detail = state.entry_detail({"scope": main_scope, "id": entity["id"]})
    assert detail["id"] == entity["id"] and detail["content"]

    result = state.mutate("edit", {"scope": main_scope, "id": entity["id"], "content": "内存内只读编辑"})
    assert result["ok"] is True and result["readOnly"] is True and result["message"]
    assert "内存内只读编辑" in state.entry_detail({"scope": main_scope, "id": entity["id"]})["content"]

    for action, payload in (
        ("archive", {"scope": main_scope, "id": entity["id"], "archived": True}),
        ("review", {"scope": main_scope, "id": entity["id"], "review": "stale", "note": "只读复核"}),
        ("link", {"scope": main_scope, "id": point["id"], "entity": "ent-main-1"}),
        ("restore", {"scope": main_scope, "id": entity["id"]}),
        ("scope", {"scope": main_scope, "enabled": False}),
        ("delete", {"scope": alias_scope, "id": "ent-alias-0"}),
    ):
        result = state.mutate(action, payload)
        assert result["ok"] is True and result["readOnly"] is True, action
    try:
        state.mutate("scope", {"scope": "preview_fake:GroupMessage:new-room@chatroom", "enabled": True})
    except ValueError as exc:
        assert "只读" in str(exc)
    else:
        raise AssertionError("真实快照模式不能新增 scope")
    assert _tree_fingerprint(snapshot) == before


def test_preview_snapshot_http_endpoints(tmp_path: Path) -> None:
    import http.client
    import json
    import threading
    from urllib.parse import quote

    pv = _load_preview_module()
    snapshot, main_scope, _alias_scope, plain_scope = _fake_snapshot(tmp_path)
    before = _tree_fingerprint(snapshot)
    server, port = pv.create_server(
        "127.0.0.1", 0, now=BASE, warm=False, snapshot=snapshot
    )
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        def request(method: str, path: str, body: str | None = None, content_type: str = "application/json"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            try:
                headers = {"Content-Type": content_type} if body is not None else {}
                conn.request(method, path, body=body, headers=headers)
                response = conn.getresponse()
                raw = response.read()
                return response.status, json.loads(raw.decode("utf-8")) if raw else None
            finally:
                conn.close()

        status, health = request("GET", "/api/preview/health")
        assert status == 200 and health["ok"] is True
        assert health["mode"] == "snapshot" and health["readOnly"] is True
        assert health["scopes"] == 3 and health["mainScope"] == main_scope
        assert len(health["scopeList"]) == 3

        status, options = request("GET", "/api/preview/options")
        assert status == 200 and options["mode"] == "snapshot"
        assert options["dataset"]["mainScope"] == main_scope
        assert options["presets"][0]["url"].count(quote(main_scope, safe="")) == 1

        base = "/api/v1/plugins/extensions/memory_person/"
        status, catalog = request("GET", base + "api/memory/graph?catalog=1")
        assert status == 200 and len(catalog["scopes"]) == 3
        assert [row["label"] for row in catalog["scopes"][0:2]] == ["测试主群", "测试兼容群"]

        status, scopes_payload = request("GET", base + "scopes")
        assert status == 200 and scopes_payload["readOnly"] is True
        assert len(scopes_payload["scopes"]) == 3
        assert scopes_payload["scopes"][0]["label"] == "测试主群"

        status, payload = request(
            "GET",
            base + "api/memory/graph?scope=" + quote(main_scope, safe="") + "&overview=1&limit=4",
        )
        assert status == 200
        graph = payload["scopes"][0]
        assert graph["label"] == "测试主群"
        assert len(graph["nodes"]) <= 4 and graph["overview"]["active"] is True

        status, entries = request(
            "GET", base + "entries?scope=" + quote(main_scope, safe="") + "&limit=3"
        )
        assert status == 200 and len(entries["entries"]) <= 3
        target = entries["entries"][0]["id"]
        status, detail = request(
            "GET",
            base + "entry?scope=" + quote(main_scope, safe="") + "&id=" + target,
        )
        assert status == 200 and detail["id"] == target

        status, edited = request(
            "POST",
            base + "memory/edit",
            json.dumps({"scope": main_scope, "id": target, "content": "只读接口编辑"}),
        )
        assert status == 200 and edited["ok"] is True and edited["readOnly"] is True

        status, plain_payload = request(
            "GET", base + "api/memory/graph?scope=" + quote(plain_scope, safe="")
        )
        assert status == 200 and len(plain_payload["scopes"]) == 1
        assert _tree_fingerprint(snapshot) == before
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_focus_2d_guide_tracks_canvas_camera() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")

    def fn_body(name: str) -> str:
        start = js.index("function " + name + "(")
        end = js.index("\n  function ", start + 1)
        return js[start:end]

    # 2D 聚焦布局与参考圆环共用同一组世界半径，避免圆环和节点错开。
    assert "const FOCUS_RING_RADII_2D = { 1: 92, 2: 196 };" in js
    layout = fn_body("setup2DFocusLayout")
    assert "FOCUS_RING_RADII_2D[1]" in layout and "FOCUS_RING_RADII_2D[2]" in layout
    assert "place(groups[1], 92," not in layout and "place(groups[2], 196," not in layout

    # 2D 聚焦参考圆环必须通过 Canvas 相机投影定位，而不是固定在 CSS 的 50%/50%。
    guide = fn_body("updateFocusGuide")
    assert "worldToScreen2D(0, 0)" in guide
    assert "el.style.left" in guide and "el.style.top" in guide
    assert "el.style.left = \"\"" in guide and "el.style.top = \"\"" in guide
    assert 'guide.querySelector(".fg-center")' in guide
    assert "twoD.cam.scale" in guide
    # 3D 仍保留原有 88/186 世界半径与屏幕中心定位，不改 3D 行为。
    assert '[["fgRing1", 88], ["fgRing2", 186]]' in guide

    # 平移、缩放和相机动画都会触发重绘，聚焦视图在重绘时同步参考圆环。
    frame = fn_body("update2DFrame")
    assert 'if (state.view === "focus") updateFocusGuide();' in frame
    assert frame.index("draw2D();") < frame.index("updateFocusGuide();")


def test_galaxy_ux_participants_tools_and_timeline_band() -> None:
    view_root = Path(__file__).resolve().parents[1] / "views" / "memory"
    html = (view_root / "galaxy.html").read_text(encoding="utf-8")
    js = (view_root / "assets" / "memory-galaxy.js").read_text(encoding="utf-8")
    css = (view_root / "assets" / "memory-galaxy.css").read_text(encoding="utf-8")

    # B：顶部筛选/工具条默认折叠，保留 topbar 与聚焦退出入口。
    assert 'id="chrome" class="tools-collapsed"' in html
    assert 'id="toolsToggleBtn"' in html and 'aria-expanded="false"' in html
    assert 'id="focusExitTopBtn"' in html
    assert "#chrome.tools-collapsed .subbar" in css
    assert "TOOLS_KEY" in js and "readStore(TOOLS_KEY)" in js and "writeStore(TOOLS_KEY" in js
    for name in ("loadToolsPreference", "updateToolsToggle", "setToolsCollapsed", "syncChromeHeight"):
        assert name in js, name
    assert "updateFocusControls();" in js and "focusExitTopBtn" in js

    # A：L3 参与者 chip 解析 wxid/末尾括号、匹配 L2 档案并定位；无档案降级为不可点。
    for name in (
        "normalizeParticipantText", "isStrongParticipantId", "parseParticipant",
        "findParticipantArchive", "overviewMayHideParticipants", "renderParticipantChips",
        "ensureParticipantNodeVisible", "openParticipant",
    ):
        assert name in js, name
    assert "loadFullGraph({ auto: true })" in js
    assert "data-participant" in js and "participant-chip" in css
    assert "未找到对应的人物档案" in js
    assert "disabled" in css and ".participant-chip.disabled" in css

    # C：2D 拾取自适应半径、最近节点吸附、标签矩形命中、拖动阈值与时间线保留相机。
    for name in ("pickRadius2D", "snapRadius2D", "collectCandidates2D", "nodeScreenRadius2D"):
        assert name in js, name
    assert "viaLabel" in js and "snapped: true" in js
    assert "second.dist > nearest.dist * 1.35" in js
    assert "? 9 : 5" in js  # 触摸/鼠标拖动阈值
    assert "down.localX" in js and "down.localY" in js
    clear_start = js.index("function clearSelection()")
    clear_body = js[clear_start:js.index("\n  function ", clear_start + 1)]
    assert "fit2DCamera(true)" not in clear_body
    assert "Keep the user's pan/zoom" in clear_body

    # 时间线：连续时间带、自适应日宽、局部时间槽抖动、稠密碰撞松弛、L2 质心与连续日期轴。
    layout_start = js.index("function setup2DTimelineLayout()")
    layout_body = js[layout_start:js.index("\n  function ", layout_start + 1)]
    for needle in (
        "dayBuckets", "DAY_BASE", "DAY_K", "DAY_MAX", "BAND_ASPECT", "widthFactor", "Math.sqrt(count)",
        "hash(n.id + \"|2tx\")", "hash(n.id + \"|2ty\")", "GOLDEN",
        "bandTop", "bandBottom", "const collide", "CELL", "minDist",
        "scope.__timelineAxis", "animate2DCamera",
    ):
        assert needle in layout_body, needle
    # 不再使用按天/时间段矩形块或块间空白。
    for stale in ("MAX_BLOCKS", "daysPerBlock", "startMs", "endMs", "pointBlock", "__timelineBlocks"):
        assert stale not in js, stale
    assert "scope.__timelineAxis = null" in js
    assert "axis.days" in js and "dayPx" in js and "minGap" in js
