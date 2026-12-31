/* Memory Galaxy — console panel.
   One ForceGraph3D instance, four views, one shared state object. The graph is
   fetched from /api/memory/graph, which derives every edge from the stored
   entity_ids; nothing in this file matches names to guess a parent. */
(() => {
  "use strict";

  let DATA = null;
  // 插件页在 AstrBot Dashboard 的沙箱 iframe 里运行，跨域 fetch 拿不到登录态；
  // 有 bridge 时走 bridge，没有时退回带 API base 前缀的同源 fetch。
  const API_BASE = "/api/v1/plugins/extensions/memory_person/";

  // 把旧控制台的路径（/api/memory/graph、/memory/edit）映射到插件接口，
  // 这样 11 个调用点都不用改。
  function endpointFor(url) {
    const parsed = new URL(url, location.href);
    const path = parsed.pathname;
    let endpoint;
    if (path === "/api/memory/graph") endpoint = "api/memory/graph";
    else if (path.indexOf("/memory/") === 0) endpoint = "memory/" + path.slice(8);
    else endpoint = path.replace(/^\/+/, "");
    return { endpoint: endpoint, query: parsed.search };
  }

  async function fetchJSON(url) {
    const bridge = window.parent !== window ? window.AstrBotPluginView : null;
    if (bridge) {
      await bridge.ready();
      const target = endpointFor(url);
      const params = {};
      new URLSearchParams(target.query).forEach((value, key) => { params[key] = value; });
      const payload = await bridge.apiGet(target.endpoint, params);
      return payload || {};
    }
    const target = endpointFor(url);
    const response = await fetch(API_BASE + target.endpoint + target.query, {
      credentials: "same-origin",
      headers: { Accept: "application/json" },
    });
    let payload = null;
    try { payload = await response.json(); } catch (_) { /* plain response */ }
    if (!response.ok) {
      throw new Error((payload && payload.error) || ("HTTP " + response.status));
    }
    return payload || {};
  }

  // The catalog is a cheap index (id + display name) of every scope that has
  // memories. One scope's full graph is fetched only when it is selected, so a
  // console with many groups no longer downloads and keeps every galaxy in
  // memory just to show one.
  function fetchCatalog() { return fetchJSON("/api/memory/graph?catalog=1"); }
  function fetchScopeGraph(id, opts = {}) {
    const params = new URLSearchParams();
    params.set("scope", id);
    if (opts.overview) {
      params.set("overview", "1");
      params.set("limit", String(opts.limit || state.overviewLimit));
    }
    return fetchJSON("/api/memory/graph?" + params.toString());
  }

  // three.js / 3d-force-graph weigh ~1.4 MB together. They are only needed for
  // the WebGL view, so galaxy.html no longer includes them statically: 2D
  // sessions never download or parse them, and 3D loads them on demand.
  const VENDOR_SCRIPTS = [
    "./assets/vendor/three.min.js",
    "./assets/vendor/3d-force-graph.min.js",
  ];
  let vendorPromise = null;
  function vendorReady() {
    return typeof THREE !== "undefined" && typeof ForceGraph3D === "function";
  }
  function loadVendorScripts() {
    if (vendorReady()) return Promise.resolve(true);
    if (vendorPromise) return vendorPromise;
    vendorPromise = new Promise((resolve, reject) => {
      let index = 0;
      const next = () => {
        if (index >= VENDOR_SCRIPTS.length) {
          if (vendorReady()) resolve(true);
          else reject(new Error("3D 引擎脚本未就绪"));
          return;
        }
        const src = VENDOR_SCRIPTS[index++];
        const script = document.createElement("script");
        script.src = src;
        script.async = false;
        script.onload = next;
        script.onerror = () => {
          script.remove();
          reject(new Error("无法加载 " + src));
        };
        document.head.appendChild(script);
      };
      next();
    }).catch((error) => {
      vendorPromise = null;
      throw error;
    });
    return vendorPromise;
  }

  // postForm 对应控制台的表单提交；插件接口接受 JSON（bridge）或表单（回退）。
  async function postForm(action, fields) {
    const target = endpointFor(action);
    const bridge = window.parent !== window ? window.AstrBotPluginView : null;
    if (bridge) {
      await bridge.ready();
      const payload = await bridge.apiPost(target.endpoint, fields);
      return payload || {};
    }
    const body = new URLSearchParams(fields);
    const response = await fetch(API_BASE + target.endpoint, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        Accept: "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
      },
      body,
    });
    let payload = null;
    try { payload = await response.json(); } catch (_) { /* plain response */ }
    if (!response.ok) {
      throw new Error((payload && payload.error) || ("HTTP " + response.status));
    }
    return payload || {};
  }

  // A merge rewrites points on disk, so a full reload is cheaper to reason
  // about than patching the local graph in place.
  function reloadGraph() { location.reload(); }

  function scopeCacheKey(id, mode) { return id + "|" + mode; }

  // De-duplicate concurrent scope requests and allow boot to start the first
  // scope fetch while the catalog request is still in flight.
  function fetchScopePayload(id, mode, opts = {}) {
    const key = scopeCacheKey(id, mode);
    if (scopeCache.has(key)) return Promise.resolve(scopeCache.get(key));
    let pending = scopePending.get(key);
    if (!pending) {
      pending = fetchScopeGraph(id, {
        overview: mode === "overview",
        limit: opts.limit || state.overviewLimit,
      });
      const tracked = pending.then(
        (payload) => {
          if (scopePending.get(key) === tracked) scopePending.delete(key);
          return payload;
        },
        (error) => {
          if (scopePending.get(key) === tracked) scopePending.delete(key);
          throw error;
        }
      );
      scopePending.set(key, tracked);
      return tracked;
    }
    return pending;
  }

  function prefetchScope(id) {
    if (!id) return;
    const key = scopeCacheKey(id, "overview");
    if (scopeCache.has(key) || scopePending.has(key)) return;
    fetchScopePayload(id, "overview").then((payload) => {
      if (!scopeCache.has(key)) {
        scopeCache.set(key, payload);
        trimScopeCache(key);
      }
    }).catch(() => { /* loadScope reports errors */ });
  }

  function archiveId(nodeId) {
    const parts = String(nodeId || "").split("|");
    return parts.length >= 3 ? parts[2] : "";
  }

  function findArchive(query, selfId) {
    const matches = (scope ? scope.nodes : []).filter((n) => n.layer === 2 && n.id !== selfId &&
      (archiveId(n.id) === query || n.name === query || (n.aliases || []).includes(query)));
    return matches.length === 1 ? matches[0] : null;
  }

  function normalizeParticipantText(value) {
    let text = String(value == null ? "" : value).trim();
    try { if (text.normalize) text = text.normalize("NFKC"); } catch (_) { /* ignore */ }
    return text.toLowerCase().replace(/\s+/g, " ");
  }

  function isStrongParticipantId(value) {
    const key = normalizeParticipantText(value);
    return key.startsWith("wxid_") || key.endsWith("@chatroom")
      || key.endsWith("@openim") || key.endsWith("@app");
  }

  function parseParticipant(raw) {
    const text = String(raw == null ? "" : raw).trim();
    if (!text) return { raw: "", name: "", id: "" };
    if (isStrongParticipantId(text)) return { raw: text, name: text, id: text };
    const match = text.match(/^([\s\S]*?)\s*[（(]([^（）()]+)[）)]\s*$/);
    if (match) {
      const id = match[2].trim();
      if (isStrongParticipantId(id)) {
        return { raw: text, name: match[1].trim() || text, id };
      }
    }
    return { raw: text, name: text, id: "" };
  }

  function findParticipantArchive(raw, nodes) {
    const parsed = parseParticipant(raw);
    const pool = (Array.isArray(nodes) ? nodes : (scope ? scope.nodes : []))
      .filter((n) => n && n.layer === 2);
    if (!pool.length) return null;
    const personPool = pool.filter((n) => n.type === "person");
    const key = normalizeParticipantText(parsed.id);
    if (key) {
      const strong = pool.find((n) => (n.keys || []).some((k) => normalizeParticipantText(k) === key)
        || (n.aliases || []).some((a) => isStrongParticipantId(a) && normalizeParticipantText(a) === key));
      if (strong) return strong;
    }
    const nameKey = normalizeParticipantText(parsed.name);
    if (nameKey) {
      const exact = personPool.filter((n) => normalizeParticipantText(n.name) === nameKey);
      if (exact.length) return exact.sort((a, b) => (Number(b.importance) || 0) - (Number(a.importance) || 0))[0];
      const aliased = personPool.filter((n) => (n.aliases || []).some((a) => normalizeParticipantText(a) === nameKey));
      if (aliased.length) return aliased.sort((a, b) => (Number(b.importance) || 0) - (Number(a.importance) || 0))[0];
    }
    return null;
  }

  function overviewMayHideParticipants() {
    if (!scope || state.dataMode !== "overview") return false;
    const ov = scope.overview;
    if (!ov) return false;
    const total = ov.totalNodes != null ? ov.totalNodes : scope.nodes.length;
    const visible = ov.visibleNodes != null ? ov.visibleNodes : scope.nodes.length;
    const collapsed = ov.collapsedNodes != null ? ov.collapsedNodes : Math.max(0, total - visible);
    return collapsed > 0 || total > visible;
  }

  function renderParticipantChips(participants) {
    const list = Array.isArray(participants) ? participants.slice(0, 12) : [];
    const canLoadFull = overviewMayHideParticipants();
    return list.map((raw) => {
      const parsed = parseParticipant(raw);
      const archive = findParticipantArchive(raw);
      const label = esc(raw);
      if (archive) {
        const title = `打开人物档案：${nameOf(archive)}${parsed.id ? "（" + parsed.id + "）" : ""}`;
        return `<button class="tag neutral participant-chip" type="button" data-participant="${esc(raw)}" title="${esc(title)}">${label}</button>`;
      }
      if (canLoadFull) {
        return `<button class="tag neutral participant-chip pending" type="button" data-participant="${esc(raw)}" title="当前为概览，点击加载完整图谱并查找人物档案">${label}</button>`;
      }
      return `<span class="tag neutral participant-chip disabled" aria-disabled="true" title="未找到对应的人物档案">${label}</span>`;
    }).join("");
  }

  function ensureParticipantNodeVisible(n) {
    if (!n || !scope) return;
    let changed = false;
    if (state.typeFilters.size && n.layer > 0 && !state.typeFilters.has(n.type)) {
      state.typeFilters.add(n.type);
      renderTypeChips();
      changed = true;
    }
    if (isBaseBlocked(n) && state.recentDays > 0) {
      state.recentDays = 0;
      const recent = $("recentSelect");
      if (recent) recent.value = "0";
      changed = true;
    }
    if (isBaseBlocked(n) && state.view === "timeline" && n.__timeMs != null && n.__timeMs > timelineNowMs()) {
      state.timeCursor = 1;
      state.playing = false;
      updatePlayIcon();
      updateTimelineUI();
      timelineVisibility();
      changed = true;
    }
    if (changed) {
      clustersDirty = true;
      labelsDirty = true;
      applyVisuals();
      updateRenderStatus();
      showToast("已临时取消隐藏该档案的筛选");
    }
  }

  async function openParticipant(raw) {
    if (!scope) return;
    const parsed = parseParticipant(raw);
    let target = findParticipantArchive(raw);
    if (!target && overviewMayHideParticipants()) {
      showToast("正在加载完整图谱，查找人物档案…");
      const loaded = await loadFullGraph({ auto: true });
      if (!loaded || !scope) return;
      const token = scopeToken;
      await new Promise((resolve) => setTimeout(resolve, 300));
      if (!scope || token !== scopeToken) return;
      target = findParticipantArchive(raw);
    }
    if (!target) {
      showToast("未找到对应的人物档案：" + truncate(parsed.name || raw, 24));
      if (state.selectedId && nodeById.has(state.selectedId)) renderDetail(nodeById.get(state.selectedId));
      return;
    }
    ensureParticipantNodeVisible(target);
    locateNode(target.id);
    if (state.view === "focus" && nodeById.has(target.id)) {
      renderDetail(nodeById.get(target.id));
      drawer.classList.add("open");
    }
  }

  async function runAction(button, action, message) {
    button.disabled = true;
    try {
      await action();
      showToast(message);
      setTimeout(reloadGraph, 450);
    } catch (error) {
      button.disabled = false;
      showToast("操作失败：" + (error && error.message ? error.message : error));
    }
  }

  const TYPES = ["person", "event", "topic", "place", "item"];
  const TYPE_META = {
    person: { label: "人物", glyph: "人" },
    event: { label: "事件", glyph: "事" },
    topic: { label: "话题", glyph: "题" },
    place: { label: "地点", glyph: "地" },
    item: { label: "物品", glyph: "物" },
    note: { label: "其他", glyph: "记" },
  };
  const TYPE_VAR = { person: "--p1", event: "--p2", topic: "--p3", place: "--p4", item: "--p5", note: "--muted" };
  const TYPE_INDEX = { person: 0, event: 1, topic: 2, place: 3, item: 4, note: 5 };
  const LAYER_NAME = ["SCOPE", "L1", "L2", "L3"];
  const REVIEW_LABELS = {
    conflict: "正文冲突",
    unverified: "证据未确认",
    stale: "可能过期",
    dangling: "断链",
    thin: "信息过薄",
    ambiguous: "待人工确认",
    merge: "待合并",
  };
  const LAYER_DELAY = [0, 170, 430, 780];
  const DEFAULT_EDGE_K = 6;
  const DEFAULT_EDGE_THRESHOLD = 0.15;
  const LABEL_GRID_W = 104;
  const LABEL_GRID_H = 16;
  const DEFAULT_LABEL_DIST = 840;
  const DEFAULT_OVERVIEW_LIMIT = 600;
  const DEFAULT_MAX_POINTS = 5000;
  const HUB_NODE_LIMIT = 14;
  const UNREACHABLE_HOP = 999;
  const DAY_MS = 86400000;
  const TWO_D_MIN_SCALE = 0.12;
  const TWO_D_MAX_SCALE = 6;
  // 2D 聚焦布局里 1 跳 / 2 跳节点环的世界半径，同时用于聚焦参考圆环，
  // 保证参考圆环与节点落在同一个世界坐标上。
  const FOCUS_RING_RADII_2D = { 1: 92, 2: 196 };

  const state = {
    scopeId: null,
    query: "",
    typeFilters: new Set(TYPES),
    selectedId: null,
    selectedEdge: null,
    hoverId: null,
    hoverEdge: null,
    view: "galaxy",
    mode: "3d",
    layoutMode: "force",
    timeCursor: 1,
    playing: false,
    includeMerged: false,
    matches: new Set(),
    inboxHidden: new Set(),
    entranceActive: true,
    lod: false,
    edgeMode: "smart",
    edgeK: DEFAULT_EDGE_K,
    edgeThreshold: DEFAULT_EDGE_THRESHOLD,
    showLabels: true,
    recentDays: 0,
    cameraDist: DEFAULT_LABEL_DIST,
    dataMode: "overview",
    overview: null,
    focusHops: "1",
    subgraphCenter: null,
    overviewLimit: DEFAULT_OVERVIEW_LIMIT,
    maxPoints: DEFAULT_MAX_POINTS,
    loadingFull: false,
    fullLoadMs: null,
    clusterMode: "off",
    expandedClusters: new Set(),
    toolsCollapsed: true,
  };

  const errors = [];
  const navStart = performance.now();

  let catalog = [];
  const scopeCache = new Map();
  const scopePending = new Map();
  let scopeToken = 0;
  let scopeLoading = null;

  let graph = null;
  let cameraFlight = null;
  let scope = null;
  let nodeById = new Map();
  let edgeById = new Map();
  let adj = new Map();
  let hopAdj = new Map();
  let objects = new Map();
  let palette = null;
  let MAT = {};
  const GEO = {};
  const TEX = {};
  let labelPool = new Map();
  let entranceEpoch = 0;
  let entranceDone = false;
  let firstFrameMs = null;
  let bootMs = null;
  let frames = 0;
  let fps = 0;
  let fpsAt = 0;
  let lastFrameT = 0;
  let lastDustT = 0;
  let lastLodT = 0;
  let linkQueued = false;
  let toastTimer = 0;
  let healthPulse = 0;
  let spinning = false;
  let axisGroup = null;
  let clusterRoot = null;
  const clusterObjects = new Map();
  let clustersDirty = true;
  let lastClusterT = 0;
  let twoD = null;
  const glowSpriteCache2D = new Map();
  let partitionGroup = null;
  let partitionGroupSig = "";
  // Auto-orbit is opt-in: the page opens with a still galaxy, and the toolbar
  // button turns the idle drift on for anyone who wants it. The choice is
  // remembered per browser, the idle timer still pauses it after a drag.
  const ORBIT_KEY = "wxbot-galaxy-orbit";
  const SCOPE_KEY = "wxbot-galaxy-scope";
  const MODE_KEY = "wxbot-galaxy-mode";
  const LAYOUT_KEY = "wxbot.memoryGalaxy.layout";
  const TOOLS_KEY = "wxbot-galaxy-tools-collapsed";
  const ORBIT_IDLE_MS = 800;
  const ORBIT_RADIANS_PER_MS = 0.00007;
  let orbitEnabled = false;
  let lastInteraction = 0;

  // Screen-space picking state. The renderer's raycast only hits the small
  // solid core of a node, which is useless in the crowded middle of a galaxy;
  // these candidates come from projected positions instead.
  let pickFrame = 0;
  let lastPointer = null;
  let pointerDown = null;
  let suppressClick = false;
  let pickList = [];
  let modalResolve = null;
  let loopHandle = 0;
  let alive = true;
  let loopActive = false;
  let labelsDirty = true;
  let labelsBuiltAt = 0;
  let labelsSig = "";
  let lastLabelSigAt = 0;
  let acceptedLabels = [];
  let fullLoadTimer = 0;
  let reducedMotion = false;

  const dust = { stars: [], px: 0, py: 0, tx: 0, ty: 0 };
  const $ = (id) => document.getElementById(id);
  const stage = $("stage");
  const drawer = $("drawer");
  const drawerHead = $("drawerHead");
  const drawerScroll = $("drawerScroll");
  // Both renderers use the same world positions, projected curves and pick bounds.
  // Only the current page is drawn. The archive list always contains every loaded mention.
  let orbit = null;
  let galaxyReturn = null;
  let orbitOrigin = null;
  let foldedForTools = false;
  const TAU = 2 * Math.PI;

  function linkedNodes(n, layer) {
    return Array.from(hopAdj.get(n.id) || [], id => nodeById.get(id))
      .filter(x => x && x.layer === layer);
  }

  function memoriesOf(n) {
    return linkedNodes(n, 3).sort((a, b) => (b.__timeMs || 0) - (a.__timeMs || 0)
      || a.id.localeCompare(b.id));
  }

  function sceneBounds() {
    const w = window.innerWidth, h = window.innerHeight;
    const narrow = w <= 760;
    const open = drawer.classList.contains("open");
    const top = $("chrome").getBoundingClientRect().bottom + 6;
    const right = w - (open && !narrow ? drawer.offsetWidth + 26 : 0);
    const bottom = h - (open && narrow ? drawer.offsetHeight + 12 : orbit && !narrow ? 54 : 0)
      - (state.view === "timeline" ? timelinePanel.offsetHeight + 24 : 0);
    return { w, h, narrow, compact: narrow || bottom - top < 370, top, right, bottom, x: right / 2, y: (top + bottom) / 2 };
  }

  function collapseSheet(collapsed) {
    if (!collapsed && innerWidth <= 760 && !state.toolsCollapsed) {
      foldedForTools = false;
      setToolsCollapsed(true);
    }
    drawer.classList.toggle("folded", collapsed);
    $("sheetToggle").setAttribute("aria-expanded", String(!collapsed));
    $("sheetToggle").textContent = collapsed ? "展开详情" : "收起详情";
    refreshScene();
  }

  // ForceGraph's internal tweens keep moving the camera even after a second
  // cameraPosition call. Keep one interruptible flight in our render loop.
  function moveCamera3D(position, target, duration, up) {
    const camera = graph.camera(), controls = graph.controls();
    const damping = controls.dynamicDampingFactor;
    if (damping != null) {
      // Consume residual trackball inertia before restoring a saved pose.
      controls.dynamicDampingFactor = 1;
      controls.update();
      controls.dynamicDampingFactor = damping;
    }
    cameraFlight = { from: camera.position.clone(), fromTarget: controls.target.clone(),
      position, target, start: performance.now(), duration };
    if (up) camera.up.copy(up);
    updateCamera3D(cameraFlight.start);
  }

  function updateCamera3D(now) {
    const f = cameraFlight;
    if (!f) return;
    const t = f.duration && !reducedMotion ? clamp((now-f.start)/f.duration, 0, 1) : 1;
    const ease = 1 - (1-t) ** 3;
    const camera = graph.camera(), controls = graph.controls();
    camera.position.lerpVectors(f.from, f.position, ease);
    controls.target.lerpVectors(f.fromTarget, f.target, ease);
    camera.lookAt(controls.target);
    camera.updateMatrixWorld();
    if (t === 1) cameraFlight = null;
  }

  function rememberGalaxy() {
    const cam = is2DMode() ? { ...twoD.cam } : graph.camera().position.clone();
    const target = !is2DMode() && graph.controls().target.clone();
    const positions = new Map(scope.nodes.map(n => [n.id, is2DMode()
      ? [n.__2x, n.__2y] : [n.x, n.y, n.z]]));
    galaxyReturn = { cam, target, up: !is2DMode() && graph.camera().up.clone(), positions, mode: state.mode, layout: state.layoutMode };
  }

  function restoreGalaxy(saved) {
    if (!saved || saved.mode !== state.mode || saved.layout !== state.layoutMode) return;
    for (const n of scope.nodes) {
      const p = saved.positions.get(n.id);
      if (!p) continue;
      if (is2DMode()) [n.__2x, n.__2y] = p;
      else [n.x, n.y, n.z] = p;
    }
    if (is2DMode()) {
      twoD.simActive = false;
      animate2DCamera(saved.cam.x, saved.cam.y, saved.cam.scale);
    } else moveCamera3D(saved.cam, saved.target, 0, saved.up);
  }

  function hideOrbit() {
    orbit = null;
    orbitOrigin = null;
    $("orbitCanvas").hidden = $("sceneTools").hidden = true;
    $("stage").classList.remove("has-orbit");
  }

  function orbitPoint(ring, theta) {
    const u = ring.a * Math.cos(theta), v = ring.b * Math.sin(theta);
    return { x: u * 0.91 + v * 0.415, y: u * 0.415 - v * 0.91,
      z: is2DMode() ? 0 : v * 0.65 };
  }

  function layoutOrbit() {
    const o = orbit;
    const b = o.bounds = sceneBounds();
    const r = Math.max(50, Math.min(b.right * 0.416, (b.bottom - b.top) * 0.61, 550));
    o.items = [{ node: o.star, p: { x: 0, y: 0, z: 0 } }];
    o.rings = [];
    const place = (nodes, a, ratio, baseAngle, perPage) => {
      const ring = { a, b: a * ratio, path: [] };
      for (let j = 0; j <= 180; ++j) ring.path.push(orbitPoint(ring, j * TAU / 180));
      o.rings.push(ring);
      // A ring that fits stays in place while the other one pages.
      const cut = page => Math.floor(page * nodes.length / o.pages);
      const visible = nodes.length <= perPage ? nodes : nodes.slice(cut(o.page), cut(o.page + 1));
      visible.forEach((node, i) => {
        const angle = baseAngle + TAU * i / visible.length;
        o.items.push({ node, ring, angle, p: orbitPoint(ring, angle) });
      });
    };
    const points = o.points.filter(n => !isBaseBlocked(n) || n.id === state.selectedId);
    const planets = o.planets.filter(n => !isBaseBlocked(n));
    const pointLimit = clamp(Math.floor(r / 15), 8, 32);
    const planetLimit = clamp(Math.floor(r / 23), 6, 18);
    const pages = Math.max(1, Math.ceil(points.length / pointLimit), Math.ceil(planets.length / planetLimit));
    const selected = points.findIndex(n => n.id === state.selectedId);
    o.page = selected >= 0 && points.length > pointLimit
      ? Math.ceil((selected + 1) * pages / points.length) - 1 : Math.min(o.page || 0, pages - 1);
    o.pages = pages;
    place(points, r * 0.585, b.narrow ? 0.81 : 0.59, -1.29, pointLimit);
    place(planets, r, b.narrow ? 0.94 : 0.61, -1.98, planetLimit);
    for (const {node, p} of o.items) {
      if (is2DMode()) { node.__2x = p.x; node.__2y = -p.y; }
      else fixNode(node, p.x, p.y, p.z);
    }
    $("sceneCount").textContent = points.length + " 记忆 · " + planets.length + " 关联";
    $("orbitPage").hidden = pages === 1;
    $("orbitPage").textContent = (o.page + 1) + " / " + pages + "　›";
    o.dirty = true;
  }

  function refreshScene() {
    if (orbit) { layoutOrbit(); schedule2DRender(); }
    else if (state.view === "timeline" && scope) frameTimeline();
  }

  function centerOrbit() {
    if (is2DMode()) {
      twoD.simActive = false;
      animate2DCamera(0, 0, 1);
    } else {
      const z = window.innerHeight / (2 * Math.tan(graph.camera().fov * Math.PI / 360));
      moveCamera3D({x: 0, y: 0, z}, {x: 0, y: 0, z: 0}, 0, {x:0, y:1, z:0});
    }
  }

  function showOrbit(star, hop) {
    lastPointer = null;
    hidePickTip();
    const same = orbit && orbit.star.id === star.id;
    const planets = Array.from(hop.keys(), id => nodeById.get(id))
      .filter(n => n && n.layer === 2 && n !== star)
      .sort((a,b) => a.__hop - b.__hop || (b.importance || 0) - (a.importance || 0) || a.id.localeCompare(b.id));
    orbit = { star, planets, points: memoriesOf(star), hits: [], start: performance.now(),
      page: same ? orbit.page : 0, scroll: same ? orbit.scroll : null, origin: orbitOrigin, intro: !same && !reducedMotion };
    orbitOrigin = null;
    state.subgraphCenter = star.id;
    drawer.classList.add("open");
    $("stage").classList.add("has-orbit");
    $("orbitCanvas").hidden = $("sceneTools").hidden = false;
    resetLabelPool();
    layoutOrbit();
    if (!is2DMode()) {
      graph.d3Force("galaxy", null);
      graph.cooldownTicks(0);
      entranceDone = true;
      state.entranceActive = false;
    }
    centerOrbit();
    renderDetail(nodeById.get(state.selectedId));
    applyVisuals();
    updateFocusGuide();
    renderLegend();
    updateBreadcrumb();
    wakeLoop();
  }

  function selectSatellite(n) {
    lastPointer = null;
    hidePickTip();
    if (n.layer === 3 && state.selectedId === orbit.star.id) {
      orbit.scroll = [drawerScroll.scrollTop, drawerScroll.querySelector(".point-list")?.scrollTop || 0];
    }
    state.selectedId = n.id;
    orbit.flash = n.layer === 3 && !reducedMotion ? performance.now() : null;
    collapseSheet(false);
    renderDetail(n);
    if (n === orbit.star && orbit.scroll) {
      drawerScroll.scrollTop = orbit.scroll[0];
      const list = drawerScroll.querySelector(".point-list");
      if (list) list.scrollTop = orbit.scroll[1];
    }
    updateBreadcrumb();
    wakeLoop();
  }

  function orbitBodyRadius(h) {
    // Include the outline of the rotated diamond and the rings of planets.
    if (h.node.layer === 3) return h.r * 2;
    if (h.node !== orbit.star && (h.node.type === "person" || h.node.type === "place")) return h.r * 1.8;
    return h.r;
  }

  function pickOrbit(cx, cy) {
    let nearest = null, text = null;
    for (const h of orbit.hits) {
      const dist = Math.hypot(cx - h.x, cy - h.y);
      const radius = orbitBodyRadius(h);
      if (dist <= Math.max(radius, h.r + 6, orbit.bounds.narrow ? 18 : 11) && (!nearest || dist < nearest.dist)) {
        nearest = { kind: "node", node: h.node, dist, radius };
      }
      const box = h.label;
      if (box && cx >= box.x && cx <= box.right && cy >= box.y && cy <= box.bottom) {
        text = { kind: "node", node: h.node, dist };
      }
    }
    // Bodies win over text. Only the extra touch padding yields to a label.
    if (nearest && nearest.dist <= nearest.radius) return [nearest];
    return text ? [text] : nearest ? [nearest] : [];
  }

  function glow(ctx, x, y, r, color) {
    const gradient = ctx.createRadialGradient(x, y, 0, x, y, r);
    gradient.addColorStop(0, color + "bb");
    gradient.addColorStop(0.35, color + "4a");
    gradient.addColorStop(1, color + "00");
    ctx.fillStyle = gradient;
    ctx.fillRect(x - r, y - r, r * 2, r * 2);
  }

  function drawSun(ctx, r) {
    glow(ctx, 0, 0, r * 4.6, "#ff9b39");
    ctx.strokeStyle = "#ffda8e9e";
    ctx.lineWidth = 0.8;
    for (const k of [1.32, 1.9, 2.04]) {
      ctx.beginPath(); ctx.arc(0, 0, r * k, 0, TAU); ctx.stroke();
    }
    ctx.save();
    ctx.beginPath();
    for (let i = 0; i < 120; ++i) {
      ctx.rotate(TAU / 120);
      ctx.moveTo(1.38 * r, 0); ctx.lineTo((i % 5 ? 1.55 : 1.8) * r, 0);
    }
    ctx.stroke();
    ctx.fillStyle = "#fff4c9";
    ctx.shadowColor = "#ffc46d"; ctx.shadowBlur = r * 0.55;
    for (let i = 0; i < 8; ++i) {
      ctx.beginPath(); ctx.moveTo(0, -0.31 * r);
      ctx.lineTo(r * (i % 2 ? 1.9 : i % 4 ? 2.65 : 4.4), 0);
      ctx.lineTo(0, 0.31 * r); ctx.fill(); ctx.rotate(TAU / 8);
    }
    const g = ctx.createRadialGradient(-0.2*r, -0.24*r, 0, 0, 0, r);
    g.addColorStop(0, "#ffffff"); g.addColorStop(0.8, "#ffe8a4"); g.addColorStop(1, "#ffb95c");
    ctx.fillStyle = g;
    ctx.beginPath(); ctx.arc(0, 0, r, 0, TAU); ctx.fill(); ctx.stroke();
    ctx.shadowBlur = 0;
    const grain = mulberry32(53);
    ctx.fillStyle = "#ffc14b66";
    for (let i = 0; i < 280; i++) {
      const a = grain() * TAU, dist = Math.sqrt(grain()) * r;
      ctx.fillRect(Math.cos(a) * dist, Math.sin(a) * dist, 1, 1);
    }
    ctx.restore();
  }

  function drawSatellite(ctx, h) {
    const {r, node} = h;
    const ice = node.layer === 3, violet = !ice && (node.type === "topic" || node.type === "item");
    const color = ice ? "#46deff" : violet ? "#ad8eff" : "#67b9ff";
    const active = node.id === state.selectedId || node.id === state.hoverId;
    glow(ctx, 0, 0, r * (active ? 6 : 3.8), color);
    ctx.lineWidth = active ? 1.8 : 0.8;
    ctx.strokeStyle = active ? "#ffffff" : "#addfffcc";
    if (ice) {
      ctx.rotate(Math.PI / 4);
      ctx.fillStyle = "#efffff";
      ctx.fillRect(-r/2, -r/2, r, r);
      ctx.strokeRect(-r, -r, r*2, r*2);
      ctx.globalAlpha *= active ? 1 : 0.48;
      ctx.strokeRect(-r*1.4, -r*1.4, r*2.8, r*2.8);
    } else {
      const g = ctx.createRadialGradient(-r*0.5, -r*0.57, 0, 0, 0, r*1.15);
      g.addColorStop(0, "#ffffff"); g.addColorStop(0.46, color); g.addColorStop(1, "#0e1951");
      ctx.fillStyle = g;
      ctx.beginPath(); ctx.arc(0, 0, r, 0, TAU); ctx.fill(); ctx.stroke();
      if (node.type === "person" || node.type === "place") {
        ctx.beginPath(); ctx.ellipse(0, 0, 1.84*r, 0.48*r, -0.36, 0, TAU); ctx.stroke();
      }
    }
  }

  function drawOrbitName(ctx, sun, bounds, reserve, light) {
    const name = Array.from(String(sun.node.name || typeLabel(sun.node.type)).replace(/\s+/g, " ").trim());
    const title = name.length > 18 ? [...name.slice(0, 17), "…"] : name;
    const {compact, right} = bounds;
    const {x, y, r} = sun;
    if (x < 0 || x > right || y < bounds.top || y > bounds.bottom) return;
    const place = (lines, size, offsets) => {
      ctx.font = "bold " + size + "px system-ui, sans-serif";
      const half = Math.max(...lines.map(line => ctx.measureText(line).width)) / 2 + 4;
      if (half * 2 + 12 > right) return false;
      const step = size * 1.22, height = lines.length * step + 2;
      for (const [dx, dy] of offsets) {
        const cx = clamp(x + dx, half + 6, right - half - 6);
        const top = dy > 0 ? y + dy : y + dy - height;
        const box = { x: cx - half, right: cx + half, y: top, bottom: top + height };
        if (!reserve(sun, box)) continue;
        ctx.fillStyle = light ? "#142c54" : "#fff1cb";
        ctx.lineWidth = 4; ctx.strokeStyle = light ? "#ecf6ffca" : "#050e24ce";
        lines.forEach((line, i) => {
          const cy = top + 1 + (i + 0.5) * step;
          ctx.strokeText(line, cx, cy); ctx.fillText(line, cx, cy);
        });
        return true;
      }
      return false;
    };
    const gap = Math.max(1.45 * r, r + 4);
    const centered = [[0, 2.3*r], [0, -2.3*r], [0, gap], [0, -gap]];
    if (place([title.join("")], compact ? 16 : 22, centered)) return;
    // Wrap long names inside the projected ring. When zoomed out there may
    // be no central space left, so also try the nearest free row above/below.
    const offsets = [[0, gap], [0, -gap], [-r, gap], [r, gap], [-r, -gap], [r, -gap]];
    const mid = Math.ceil(title.length / 2), size = compact ? 13 : 18;
    const lines = [title.slice(0, mid).join(""), title.slice(mid).join("")];
    if (title.length > 1 && place(lines, size, offsets)) return;
    for (let dy = gap + 8; dy < (bounds.bottom - bounds.top) / 2; dy += 8) {
      offsets.push([0, dy], [0, -dy]);
    }
    if (place([title.join("")], size, offsets)) return;
    if (title.length > 1 && place(lines, size, offsets)) return;
    if (title.length > 5) place([title.slice(0, 4).join("") + "…"], size, offsets);
  }

  function drawOrbitLabels(ctx, o, light) {
    const {right, top, bottom, compact} = o.bounds;
    const occupied = o.hits.map(h => {
      const pad = Math.max(h.r + 3, orbitBodyRadius(h) + 1);
      return { x: h.x-pad, y: h.y-pad, right: h.x+pad, bottom: h.y+pad };
    });
    const reserve = (h, box) => {
      if (box.y < top + 36 || box.bottom > bottom - 34 || box.x < 6 || box.right > right - 6) return false;
      if (occupied.some(b => box.x < b.right && box.y < b.bottom && box.right > b.x && box.bottom > b.y)) return false;
      occupied.push(box); h.label = box;
      return true;
    };
    const sun = o.hits.find(h => h.node === o.star);
    if (!sun) return;
    const priority = h => h.node.id === state.selectedId || h.node.id === state.hoverId ? 3 : h.node.layer === 3 ? 2 : 1;
    const hits = o.hits.filter(h => h !== sun).sort((a,b) => priority(b) - priority(a));
    ctx.textBaseline = "middle"; ctx.textAlign = "center"; ctx.lineJoin = "round";
    drawOrbitName(ctx, sun, o.bounds, reserve, light);
    for (const h of hits) {
      const memory = h.node.layer === 3;
      if (!state.showLabels && priority(h) < 3) continue;
      const label = memory ? (h.node.day || fmtDay(h.node.ts) || "—").slice(-5).replace("-", ".")
        : truncate(h.node.name || typeLabel(h.node.type), compact ? 9 : 14);
      const size = compact ? 11 : 13;
      ctx.font = (memory ? "bold " : "500 ") + size + "px " + (memory ? "monospace" : "system-ui, sans-serif");
      const w = ctx.measureText(label).width + 8, hh = size * 0.72;
      const sx = h.x < sun.x ? -1 : 1, sy = h.y < sun.y ? -1 : 1;
      const dx = sx * (Math.max(orbitBodyRadius(h) + 2, h.r + (memory ? 6 : compact ? 9 : 19)) + w / 2);
      const dy = sy * (Math.max(orbitBodyRadius(h) + 2, h.r + (compact ? 5 : 16)) + hh);
      const options = [[dx, memory ? 0 : dy], [-dx, dy], [0, dy], [dx, -dy], [-dx, -dy], [0, -dy]];
      for (const [ox,oy] of options) {
        const x = clamp(h.x + ox, w/2+6, right-w/2-6), y = h.y + oy;
        const box = {x:x-w/2, y:y-hh, right:x+w/2, bottom:y+hh};
        if (Math.abs(x-h.x) > w+60 || !reserve(h, box)) continue;
        if (!memory) {
          const end = x + (h.x < x ? -1 : 1)*w/2;
          ctx.strokeStyle = light ? "#335586aa" : "#a7ccff88"; ctx.lineWidth = 0.8;
          ctx.beginPath(); ctx.moveTo(h.x, h.y + Math.sign(oy)*h.r);
          ctx.lineTo(end + (h.x < x ? -6 : 6), y); ctx.lineTo(end, y); ctx.stroke();
        }
        ctx.fillStyle = light ? "#142c54" : memory ? "#bbf6ff" : "#deedff";
        ctx.lineWidth = 4; ctx.strokeStyle = light ? "#ecf6ffca" : "#050e24ce";
        ctx.strokeText(label, x, y); ctx.fillText(label, x, y);
        break;
      }
    }
  }

  function drawOrbit(now) {
    const o = orbit;
    const {w,h,x,y,compact} = o.bounds;
    const canvas = $("orbitCanvas"), ctx = canvas.getContext("2d");
    const dpr = Math.min(2, devicePixelRatio || 1);
    const progress = o.intro && !reducedMotion ? clamp((now - o.start) / 360, 0, 1) : 1;
    const ease = 1 - Math.pow(1 - progress, 3);
    const cx = x + ((o.origin?.x ?? x) - x) * (1 - ease);
    const cy = y + ((o.origin?.y ?? y) - y) * (1 - ease);
    const introScale = 0.36 + ease * 0.64;
    const camera = !is2DMode() && graph.camera();
    const signature = camera && camera.matrixWorld.elements.join(",");
    if (!o.dirty && !o.intro && !o.flash && camera && signature === o.camera) return false;
    o.dirty = false; o.camera = signature;
    if (canvas.width !== Math.round(w*dpr) || canvas.height !== Math.round(h*dpr)) {
      canvas.width = Math.round(w*dpr); canvas.height = Math.round(h*dpr);
    }
    ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
    const project = camera ? p => {
      const q = projectToScreen(p, w, h);
      if (!q) return null;
      return {x: cx + (q.x-w/2)*introScale, y: cy + (q.y-h/2)*introScale};
    } : p => ({x: cx + (p.x-twoD.cam.x)*twoD.cam.scale*introScale,
      y: cy + (-p.y-twoD.cam.y)*twoD.cam.scale*introScale});
    const light = effectiveTheme() === "light";
    const sun = project(o.items[0].p);
    ctx.globalAlpha = ease;
    const dustRandom = mulberry32(197);
    for (const ring of o.rings) {
      ctx.strokeStyle = light ? "#345a91aa" : "#8fdbff9c";
      ctx.lineWidth = 0.85;
      ctx.beginPath();
      let prev = null;
      const projected = ring.path.map(project);
      for (const pt of projected) {
        if (pt) { if (prev) ctx.lineTo(pt.x, pt.y); else ctx.moveTo(pt.x, pt.y); }
        prev = pt;
      }
      ctx.stroke();
      if (!sun) continue;
      ctx.strokeStyle = light ? "#35529160" : "#a7c9ff55";
      ctx.beginPath();
      ctx.fillStyle = light ? "#4c6b96a6" : "#b7dcffad";
      projected.forEach((pt,i) => {
        if (!pt) return;
        const dx = pt.x - sun.x, dy = pt.y - sun.y;
        const f = i % 6 ? 1.045 : 1.07;
        ctx.moveTo(sun.x+dx*1.038, sun.y+dy*1.038);
        ctx.lineTo(sun.x+dx*f, sun.y+dy*f);
        // A deterministic dust belt gives the orbital plane depth as it tilts.
        const size = 0.5 + dustRandom();
        const offset = 1.12 + (dustRandom() + dustRandom() - 1) * 0.16;
        ctx.fillRect(sun.x + dx * offset, sun.y + dy * offset, size, size);
        if (i % 29 === 7 && !light) glow(ctx, pt.x, pt.y, 4, "#70bcff");
      });
      ctx.stroke();
    }
    o.hits = [];
    const flash = o.flash && !reducedMotion ? clamp((now - o.flash) / 680, 0, 1) : 1;
    for (const item of o.items) {
      const pt = project(item.p);
      if (!pt) continue;
      const {node} = item;
      const main = node === o.star;
      const depth = camera ? -pickVector().set(item.p.x,item.p.y,item.p.z).applyMatrix4(camera.matrixWorldInverse).z : 0;
      const zoom = camera ? (h/2) / (Math.tan(camera.fov*Math.PI/360)*depth) : twoD.cam.scale;
      const r = (main ? (compact ? 15 : 29) : node.layer === 3 ? (compact ? 4 : 6) : (compact ? 6 : 11))
        * clamp(Math.sqrt(zoom), 0.55, 1.7) * introScale;
      const hit = { node, ...pt, r };
      o.hits.push(hit);
      node.__sx = pt.x; node.__sy = pt.y; node.__sr = r;
      if (!main && sun) {
        ctx.strokeStyle = light ? "#35529140" : "#a7ccff36"; ctx.lineWidth = 0.75;
        ctx.beginPath(); ctx.moveTo(sun.x, sun.y);
        ctx.quadraticCurveTo((pt.x+sun.x)/2+(pt.y-sun.y)*0.14,(pt.y+sun.y)/2-(pt.x-sun.x)*0.14,pt.x,pt.y); ctx.stroke();
      }
      if (node.id === state.selectedId && !main && flash < 1) {
        let last = null;
        for (let i = 0; i <= 38; i++) {
          const q = project(orbitPoint(item.ring, item.angle - (1-flash)*TAU - (38-i)*0.032));
          if (q && last) {
            ctx.lineWidth = 2.3; ctx.strokeStyle = "rgba(122,236,255," + i/38 + ")";
            ctx.beginPath(); ctx.moveTo(last.x,last.y); ctx.lineTo(q.x,q.y); ctx.stroke();
          }
          last = q;
        }
        if (last) glow(ctx, last.x, last.y, 19, "#95ffff");
      }
    }
    for (const hit of [...o.hits].reverse()) {
      ctx.save(); ctx.translate(hit.x, hit.y);
      if (hit.node === o.star) { ctx.globalAlpha = 1; drawSun(ctx, hit.r); }
      else drawSatellite(ctx, hit);
      ctx.restore();
    }
    drawOrbitLabels(ctx, o, light);
    ctx.globalAlpha = 1;
    if (progress >= 1) o.intro = false;
    if (flash >= 1) o.flash = null;
    return !!(o.intro || o.flash);
  }

  const healthPanel = $("healthPanel");
  const queueList = $("queueList");
  const timelinePanel = $("timelinePanel");
  const labelsLayer = $("labels");
  const searchInput = $("searchInput");
  const searchHits = $("searchHits");
  const toastEl = $("toast");
  const bootEl = $("boot");

  /* ------------------------------------------------------------------ *
   * utilities
   * ------------------------------------------------------------------ */

  const PUNCT = /[，。！？、；：""''（）()【】\[\]…·—\-,.!?;:'"`~@#$%^&*+=|\\/<> \t\r\n]/g;
  function compact(value) {
    return String(value || "")
      .replace(/[（(][^）)]*[）)]/g, "")
      .toLowerCase()
      .replace(PUNCT, "");
  }
  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[ch]));
  }
  function truncate(value, n) {
    const text = String(value || "").replace(/\s+/g, " ").trim();
    return text.length > n ? text.slice(0, n - 1) + "…" : text;
  }
  function hash(value) {
    let h = 2166136261;
    for (let i = 0; i < value.length; i++) {
      h ^= value.charCodeAt(i);
      h = Math.imul(h, 16777619);
    }
    return (h >>> 0) / 4294967296;
  }
  function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }
  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }
  function nameOf(n) { return n.name || n.summary || n.id; }
  function typeLabel(t) { return (TYPE_META[t] || TYPE_META.note).label; }
  function typeAngle(type, extra = 0) {
    return -Math.PI / 2 + (TYPE_INDEX[type] ?? 0) * (Math.PI * 2 / 5) + extra;
  }
  function fmtDay(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso).slice(0, 10);
    const pad = (v) => String(v).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }
  function parseDay(day) {
    if (!day) return null;
    const t = Date.parse(day + "T00:00:00Z");
    return Number.isFinite(t) ? t : null;
  }
  function textOf(n) {
    return compact([
      n.name, n.summary, n.content, n.entityName,
      (n.aliases || []).join(" "), (n.tags || []).join(" "), (n.participants || []).join(" "),
    ].join("\n"));
  }
  function showToast(message) {
    toastEl.textContent = message;
    toastEl.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toastEl.classList.remove("show"), 2400);
  }

  /* ------------------------------------------------------------------ *
   * in-page dialog (iframe sandbox blocks window.confirm/prompt)
   * ------------------------------------------------------------------ */

  function openDialog({ title, text = "", input = null, okLabel = "确定" }) {
    const modal = $("gModal");
    const titleEl = $("gModalTitle");
    const textEl = $("gModalText");
    const inputEl = $("gModalInput");
    const okEl = $("gModalOk");
    if (!modal || !titleEl || !textEl || !inputEl || !okEl) return Promise.resolve(null);
    titleEl.textContent = title;
    textEl.textContent = text;
    textEl.hidden = !text;
    okEl.textContent = okLabel;
    if (input == null) {
      inputEl.hidden = true;
      inputEl.value = "";
    } else {
      inputEl.hidden = false;
      inputEl.value = input;
    }
    modal.hidden = false;
    if (input == null) okEl.focus();
    else setTimeout(() => inputEl.focus(), 0);
    return new Promise((resolve) => { modalResolve = resolve; });
  }

  function closeDialog(value) {
    const modal = $("gModal");
    if (modal) modal.hidden = true;
    const resolve = modalResolve;
    modalResolve = null;
    if (resolve) resolve(value);
  }

  function confirmDialog(title, text, okLabel = "继续") {
    return openDialog({ title, text, okLabel }).then((value) => value === true);
  }

  function promptDialog(title, text, value = "", okLabel = "保存") {
    return openDialog({ title, text, input: value || "", okLabel }).then((result) =>
      typeof result === "string" ? result : null);
  }

  function bindDialog() {
    const modal = $("gModal");
    const okEl = $("gModalOk");
    const cancelEl = $("gModalCancel");
    const inputEl = $("gModalInput");
    if (!modal || !okEl || !cancelEl || !inputEl) return;
    okEl.addEventListener("click", () => {
      const value = inputEl.hidden ? true : inputEl.value;
      closeDialog(value);
    });
    cancelEl.addEventListener("click", () => closeDialog(null));
    modal.addEventListener("click", (ev) => {
      if (ev.target === modal) closeDialog(null);
    });
  }

  /* ------------------------------------------------------------------ *
   * colors / materials
   * ------------------------------------------------------------------ */

  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function readPalette() {
    return {
      bg0: cssVar("--bg0"),
      bg1: cssVar("--bg1"),
      bg2: cssVar("--bg2"),
      text: cssVar("--text"),
      muted: cssVar("--muted"),
      faint: cssVar("--faint"),
      line: cssVar("--line"),
      lineStrong: cssVar("--line-strong"),
      accent: cssVar("--accent"),
      accent2: cssVar("--accent-2"),
      ok: cssVar("--ok"),
      warn: cssVar("--warn"),
      danger: cssVar("--danger"),
      p1: cssVar("--p1"), p2: cssVar("--p2"), p3: cssVar("--p3"),
      p4: cssVar("--p4"), p5: cssVar("--p5"),
    };
  }
  const colorCache = new Map();
  const mixCache = new Map();
  function parseColor(value) {
    const s = String(value || "").trim();
    const hit = colorCache.get(s);
    if (hit) return hit;
    let out;
    if (s.startsWith("#")) {
      let hex = s.slice(1);
      if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
      const num = parseInt(hex.slice(0, 6), 16);
      out = Number.isFinite(num)
        ? [(num >> 16) & 255, (num >> 8) & 255, num & 255]
        : [128, 128, 128];
    } else {
      const m = s.match(/rgba?\(([^)]+)\)/);
      if (m) {
        const parts = m[1].split(/[,\s/]+/).map(Number);
        out = [parts[0] || 0, parts[1] || 0, parts[2] || 0];
      } else {
        out = [128, 128, 128];
      }
    }
    if (colorCache.size > 256) colorCache.clear();
    colorCache.set(s, out);
    return out;
  }
  function mix(a, b, t) {
    const f = clamp(t, 0, 1);
    const key = a + "|" + b + "|" + f;
    const hit = mixCache.get(key);
    if (hit) return hit;
    const ca = parseColor(a), cb = parseColor(b);
    const out = `rgb(${Math.round(ca[0] + (cb[0] - ca[0]) * f)},${Math.round(ca[1] + (cb[1] - ca[1]) * f)},${Math.round(ca[2] + (cb[2] - ca[2]) * f)})`;
    if (mixCache.size > 512) mixCache.clear();
    mixCache.set(key, out);
    return out;
  }
  function lighten(a, t) { return mix(a, "#ffffff", t); }
  function typeColor(type) {
    const key = (TYPE_VAR[type] || "--muted").slice(2);
    return palette[key] || palette.muted;
  }

  function makeGlowTexture() {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 128;
    const ctx = canvas.getContext("2d");
    const g = ctx.createRadialGradient(64, 64, 0, 64, 64, 64);
    g.addColorStop(0, "rgba(255,255,255,1)");
    g.addColorStop(0.10, "rgba(255,255,255,0.98)");
    g.addColorStop(0.28, "rgba(255,255,255,0.46)");
    g.addColorStop(0.55, "rgba(255,255,255,0.12)");
    g.addColorStop(1, "rgba(255,255,255,0)");
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 128, 128);
    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    return tex;
  }
  function blendMode() {
    return effectiveTheme() === "light" ? THREE.NormalBlending : THREE.AdditiveBlending;
  }
  function spriteMat(color, opacity) {
    return new THREE.SpriteMaterial({
      map: TEX.glow, color, transparent: true, opacity,
      blending: blendMode(), depthWrite: false, depthTest: true, sizeAttenuation: true,
    });
  }
  function meshMat(color, extra = {}) {
    return new THREE.MeshStandardMaterial(Object.assign({
      color, emissive: color, emissiveIntensity: 0.5, roughness: 0.35, metalness: 0.15,
    }, extra));
  }

  function disposeMaterials() {
    disposeStarBatches();
    const seen = new Set();
    const walk = (value) => {
      if (!value || typeof value !== "object") return;
      if (value.isMaterial) {
        if (!seen.has(value)) { seen.add(value); value.dispose(); }
        return;
      }
      for (const key of Object.keys(value)) walk(value[key]);
    };
    walk(MAT);
  }

  function buildMaterials() {
    TEX.glow = makeGlowTexture();
    MAT = {
      l2: {}, l2dim: {}, l2hi: {}, l2ghost: {},
      sp: {}, spdim: {}, sphi: {}, spghost: {},
      timeline: spriteMat(0x66cfff, 0.88), sweep: spriteMat(0xb6ffff, 1),
      l1: {}, l1Glow: {}, ring: {},
      healthL2: {}, healthSp: {},
    };
    for (const type of TYPES) {
      const c = typeColor(type);
      MAT.l2[type] = meshMat(c, { emissiveIntensity: 0.55, roughness: 0.32, metalness: 0.18 });
      MAT.l2dim[type] = new THREE.MeshStandardMaterial({
        color: mix(c, palette.bg0, 0.74), emissive: c, emissiveIntensity: 0.06,
        roughness: 0.62, metalness: 0.05, transparent: true, opacity: 0.42, depthWrite: false,
      });
      MAT.l2hi[type] = meshMat(lighten(c, 0.5), { emissive: c, emissiveIntensity: 1.25, roughness: 0.24, metalness: 0.2 });
      MAT.l2ghost[type] = new THREE.MeshBasicMaterial({
        color: mix(c, palette.bg0, 0.84), transparent: true, opacity: 0.16, depthWrite: false,
      });
      MAT.sp[type] = spriteMat(c, 0.92);
      MAT.spdim[type] = spriteMat(mix(c, palette.bg0, 0.48), 0.17);
      MAT.sphi[type] = spriteMat(lighten(c, 0.62), 1);
      MAT.spghost[type] = spriteMat(mix(c, palette.bg0, 0.7), 0.055);
      MAT.l1[type] = new THREE.MeshPhysicalMaterial({
        color: c, emissive: c, emissiveIntensity: 0.32, transparent: true, opacity: 0.17,
        roughness: 0.18, metalness: 0.0, side: THREE.DoubleSide, depthWrite: false,
      });
      MAT.l1Glow[type] = spriteMat(c, 0.46);
      MAT.ring[type] = new THREE.MeshBasicMaterial({ color: c, transparent: true, opacity: 0.4, depthWrite: false });
    }
    MAT.healthL2.warn = meshMat(palette.warn, { emissiveIntensity: 0.8 });
    MAT.healthL2.danger = meshMat(palette.danger, { emissiveIntensity: 0.9 });
    MAT.healthL2.muted = new THREE.MeshStandardMaterial({
      color: mix(palette.muted, palette.bg0, 0.42), emissive: palette.muted, emissiveIntensity: 0.08,
      roughness: 0.7, metalness: 0.0, transparent: true, opacity: 0.5,
    });
    MAT.healthSp.danger = spriteMat(palette.danger, 0.95);
    MAT.healthSp.warn = spriteMat(palette.warn, 0.9);
    MAT.healthSp.muted = spriteMat(mix(palette.muted, palette.bg0, 0.3), 0.35);
    MAT.rootCore = meshMat(lighten(palette.accent, 0.7), { emissive: palette.accent, emissiveIntensity: 1.7, roughness: 0.2 });
    MAT.rootGlow = spriteMat(palette.accent, 0.9);
    MAT.rootHalo = spriteMat(palette.accent2, 0.24);
    MAT.rootRing = new THREE.MeshBasicMaterial({ color: palette.accent2, transparent: true, opacity: 0.42, depthWrite: false });
    MAT.rootOrbit = new THREE.MeshBasicMaterial({
      color: palette.accent, transparent: true, opacity: 0.16,
      blending: blendMode(), depthWrite: false,
    });
    MAT.rootDisk = new THREE.MeshBasicMaterial({
      color: palette.accent2, transparent: true, opacity: 0.02,
      blending: blendMode(), depthWrite: false, side: THREE.DoubleSide,
    });
  }

  function buildGeometry() {
    GEO.sphere = new THREE.SphereGeometry(1, 20, 14);
    GEO.ring = new THREE.TorusGeometry(1, 0.016, 6, 80);
    GEO.rootRing = new THREE.TorusGeometry(1, 0.03, 8, 120);
    GEO.orbitRing = new THREE.TorusGeometry(1, 0.0022, 5, 180);
    GEO.disk = new THREE.CircleGeometry(1, 96);
  }

  /* ------------------------------------------------------------------ *
   * node objects
   * ------------------------------------------------------------------ */

  // Decorative glows and guides must not swallow pointer hits for nearby
  // nodes — only the solid core / sprite of a node is pickable.
  function noPick(object) {
    object.raycast = () => {};
    return object;
  }

  // Keep ForceGraph's node objects for simulation, selection and labels. In
  // large graphs draw the visible bodies in batches sharing the same material.
  let starBatches = null;
  function disposeStarBatches() {
    if (!starBatches) return;
    for (const obj of objects.values()) obj.layers.enable(0);
    for (const b of starBatches.groups.values()) {
      b.mesh?.dispose();
      if (b.sprite) b.material.dispose();
    }
    starBatches.root.removeFromParent();
    starBatches.plane.dispose();
    starBatches.sphere.dispose();
    starBatches = null;
  }

  function syncStarBatches() {
    if (!starBatches) {
      if (orbit || scope.nodes.length < 1200 || !THREE.InstancedMesh) return;
      starBatches = { root: new THREE.Group(), groups: new Map(), matrix: new THREE.Matrix4(),
        plane: new THREE.PlaneGeometry(1, 1), sphere: new THREE.SphereGeometry(1, 10, 8) };
      graph.scene().add(starBatches.root);
    }
    const { root, groups, matrix, plane, sphere } = starBatches;
    root.visible = !orbit;
    if (orbit) return;
    for (const b of groups.values()) b.items.length = 0;
    for (const n of scope.nodes) {
      if (n.layer < 2) continue;
      const obj = objects.get(n.id);
      if (!obj || !obj.visible) continue;
      obj.layers.disable(0);
      const m = obj.material;
      let b = groups.get(m);
      if (!b) {
        const sprite = n.layer === 3;
        const material = sprite ? new THREE.MeshBasicMaterial({ map: m.map, color: m.color,
          transparent: true, opacity: m.opacity, blending: m.blending, depthWrite: false }) : m;
        groups.set(m, b = { sprite, material, items: [] });
      }
      b.items.push(obj);
    }
    const rotation = graph.camera().quaternion;
    for (const b of groups.values()) {
      const count = b.items.length;
      if (!count) { b.mesh.visible = false; continue; }
      if (!b.mesh || b.mesh.instanceMatrix.count < count) {
        if (b.mesh) { root.remove(b.mesh); b.mesh.dispose(); }
        const capacity = 2 ** Math.ceil(Math.log2(count));
        b.mesh = noPick(new THREE.InstancedMesh(b.sprite ? plane : sphere, b.material, capacity));
        b.mesh.frustumCulled = false;
        b.mesh.instanceMatrix.setUsage(THREE.DynamicDrawUsage);
        root.add(b.mesh);
      }
      b.mesh.visible = true;
      b.mesh.count = count;
      for (let i = 0; i < count; ++i) {
        const obj = b.items[i];
        matrix.compose(obj.position, b.sprite ? rotation : obj.quaternion, obj.scale);
        b.mesh.setMatrixAt(i, matrix);
      }
      b.mesh.instanceMatrix.needsUpdate = true;
    }
  }

  function nodeThreeObject(n) {
    let obj;
    if (n.layer === 0) {
      obj = new THREE.Group();
      const core = new THREE.Mesh(GEO.sphere, MAT.rootCore);
      core.scale.setScalar(9);
      const glow = new THREE.Sprite(MAT.rootGlow);
      glow.scale.set(92, 92, 1);
      const halo = new THREE.Sprite(MAT.rootHalo);
      halo.scale.set(178, 178, 1);
      const ring = new THREE.Mesh(GEO.rootRing, MAT.rootRing);
      ring.rotation.set(Math.PI / 2.2, 0, 0);
      ring.scale.setScalar(20);
      const disk = new THREE.Mesh(GEO.disk, MAT.rootDisk);
      disk.rotation.x = -Math.PI / 2;
      disk.scale.setScalar(218);
      const orbit1 = new THREE.Mesh(GEO.orbitRing, MAT.rootOrbit);
      orbit1.rotation.set(Math.PI / 2.08, 0.1, 0);
      orbit1.scale.setScalar(92);
      const orbit2 = new THREE.Mesh(GEO.orbitRing, MAT.rootOrbit);
      orbit2.rotation.set(Math.PI / 1.92, -0.12, 0);
      orbit2.scale.setScalar(152);
      [glow, halo, ring, disk, orbit1, orbit2].forEach(noPick);
      obj.add(core, glow, halo, ring, disk, orbit1, orbit2);
      obj.userData.parts = { core, glow, halo, ring, disk, orbit1, orbit2 };
    } else if (n.layer === 1) {
      obj = new THREE.Group();
      const core = new THREE.Mesh(GEO.sphere, MAT.l1[n.type] || MAT.l1.person);
      core.scale.setScalar(11);
      const glow = new THREE.Sprite(MAT.l1Glow[n.type] || MAT.l1Glow.person);
      glow.scale.set(70, 70, 1);
      const ring = new THREE.Mesh(GEO.ring, MAT.ring[n.type] || MAT.ring.person);
      ring.rotation.set(Math.PI / 2.35, 0, 0);
      ring.scale.setScalar(16);
      [glow, ring].forEach(noPick);
      obj.add(core, glow, ring);
      obj.userData.parts = { core, glow, ring };
    } else if (n.layer === 2) {
      obj = new THREE.Mesh(GEO.sphere, MAT.l2[n.type] || MAT.l2.person);
      obj.scale.setScalar(3.4);
    } else {
      obj = new THREE.Sprite(MAT.sp[n.type] || MAT.sp.person);
      obj.scale.set(7.4, 7.4, 1);
    }
    obj.userData.nodeId = n.id;
    obj.userData.enterAt = entranceEpoch + LAYER_DELAY[n.layer] + hash(n.id) * (n.layer === 3 ? 260 : 80);
    obj.visible = false;
    objects.set(n.id, obj);
    return obj;
  }

  function baseScale(n) {
    if (n.layer === 2) return n.__size || 3.4;
    if (n.layer === 3) return n.__size || 7.4;
    return 1;
  }
  function stateScale(n, vis) {
    let s = 1;
    if (vis === "hi") s = n.layer === 3 ? 1.55 : n.layer === 2 ? 1.45 : 1.12;
    else if (vis === "dim") s = n.layer === 3 ? 0.7 : n.layer === 2 ? 0.74 : 0.85;
    else if (vis === "ghost") s = n.layer === 3 ? 0.55 : n.layer === 2 ? 0.5 : 0.65;
    return s;
  }
  function lodScale(n) {
    if (n.__lod === "far") return 0.74;
    if (n.__lod === "near") return 1.1;
    return 1;
  }
  function nodeScale(n, vis) {
    const stateVis = vis || n.__vis || "normal";
    if (state.view === "timeline") {
      const scale = n.layer === 3 ? n.__lit ? 2.5 : 1.45 : stateVis === "hi" ? 1 : 0.52;
      return baseScale(n) * stateScale(n, stateVis) * scale;
    }
    let s = baseScale(n) * stateScale(n, stateVis) * lodScale(n);
    if (state.lod && n.layer === 3 && stateVis === "normal") s *= 0.8;
    return s;
  }
  function setObjectScale(obj, n, s) {
    if (n.layer === 3) obj.scale.set(s, s, 1);
    else obj.scale.setScalar(s);
  }

  function l2MaterialFor(n, vis) {
    if (state.view === "health") {
      const flags = n.flags || [];
      if (flags.includes("review:merge")) return MAT.healthL2.warn;
      if (n.archived || flags.includes("no-evidence")) return MAT.healthL2.muted;
    }
    const t = MAT.l2[n.type] ? n.type : "person";
    if (vis === "ghost") return MAT.l2ghost[t];
    if (vis === "hi") return MAT.l2hi[t];
    if (state.view === "timeline" || vis === "dim" || n.__lod === "far") return MAT.l2dim[t];
    return MAT.l2[t];
  }
  function spMaterialFor(n, vis) {
    if (state.view === "health") {
      return n.loose ? MAT.healthSp.danger : MAT.healthSp.muted;
    }
    const t = MAT.sp[n.type] ? n.type : "person";
    if (vis === "ghost") return MAT.spghost[t];
    if (vis === "hi") return MAT.sphi[t];
    if (state.view === "timeline" && vis === "normal") return n.__lit ? MAT.sweep : MAT.timeline;
    if (vis === "dim" || n.__lod === "far") return MAT.spdim[t];
    return MAT.sp[t];
  }

  function applyNodeMaterial(n, obj, vis) {
    if (n.layer === 2) {
      obj.material = l2MaterialFor(n, vis);
      return;
    }
    if (n.layer === 3) {
      obj.material = spMaterialFor(n, vis);
      return;
    }
    const parts = obj.userData.parts;
    if (!parts) return;
    const t = MAT.l1[n.type] ? n.type : "person";
    if (n.layer === 1) {
      parts.core.material = MAT.l1[t];
      parts.glow.material = MAT.l1Glow[t];
      parts.ring.material = MAT.ring[t];
      parts.core.material.opacity = vis === "dim" ? 0.06 : vis === "hi" ? 0.26 : 0.17;
      parts.glow.material.opacity = vis === "dim" ? 0.12 : vis === "hi" ? 0.75 : 0.46;
    } else {
      parts.core.material = MAT.rootCore;
      parts.glow.material = MAT.rootGlow;
      parts.halo.material = MAT.rootHalo;
      parts.ring.material = MAT.rootRing;
      const showOrbit = state.view === "galaxy" || state.view === "health";
      if (parts.disk) { parts.disk.material = MAT.rootDisk; parts.disk.visible = showOrbit; }
      if (parts.orbit1) { parts.orbit1.material = MAT.rootOrbit; parts.orbit1.visible = showOrbit; }
      if (parts.orbit2) { parts.orbit2.material = MAT.rootOrbit; parts.orbit2.visible = showOrbit; }
    }
  }

  /* ------------------------------------------------------------------ *
   * cluster folding
   * ------------------------------------------------------------------ */

  function clusterKeyOf(n) {
    if (!n || n.layer < 2 || state.clusterMode === "off") return null;
    if (state.clusterMode === "type") return "type|" + (n.type || "note");
    if (state.clusterMode === "community") {
      return "community|" + (n.community || ("unlinked:" + (n.type || "note")));
    }
    return null;
  }

  function clusterNameOf(cluster) {
    if (state.clusterMode === "type") return typeLabel(cluster.type) + "簇";
    return cluster.label || "未聚类";
  }

  function ensureClusters() {
    if (!scope) return;
    if (state.clusterMode === "off") {
      scope.__clusters = null;
      scope.__hubIds = null;
      clustersDirty = false;
      return;
    }
    if (!clustersDirty && scope.__clusters && scope.__hubIds) return;
    clustersDirty = false;
    const map = new Map();
    const hubs = [];
    for (const n of scope.nodes) {
      if (n.layer < 2 || isBaseBlocked(n)) continue;
      if (n.layer === 2) hubs.push(n);
      const key = clusterKeyOf(n);
      if (!key) continue;
      let cluster = map.get(key);
      if (!cluster) {
        cluster = {
          key,
          type: n.type || "note",
          label: n.communityLabel || typeLabel(n.type),
          nodes: [],
          count: 0,
          imp: 0,
        };
        map.set(key, cluster);
      }
      cluster.nodes.push(n);
      cluster.count++;
      cluster.imp += Number(n.importance) || 0;
      if (state.clusterMode === "community" && n.communityLabel) cluster.label = n.communityLabel;
    }
    hubs.sort((a, b) => (Number(b.importance) || 0) - (Number(a.importance) || 0)
      || (Number(b.degree) || 0) - (Number(a.degree) || 0)
      || String(a.id).localeCompare(String(b.id)));
    scope.__clusters = map;
    scope.__hubIds = new Set(hubs.slice(0, HUB_NODE_LIMIT).map((n) => n.id));
  }

  function isHubNode(n) {
    if (!n) return false;
    if (n.layer <= 1) return true;
    if (scope && state.clusterMode !== "off" && !scope.__hubIds) ensureClusters();
    return !!(scope && scope.__hubIds && scope.__hubIds.has(n.id));
  }

  function ensureClusterRoot() {
    if (!graph) return null;
    if (!clusterRoot) {
      const scene = graph.scene && graph.scene();
      if (!scene) return null;
      clusterRoot = new THREE.Group();
      scene.add(clusterRoot);
    }
    return clusterRoot;
  }

  function createClusterObject(key, cluster) {
    const root = ensureClusterRoot();
    if (!root) return null;
    const group = new THREE.Group();
    const radius = clamp(18 + Math.sqrt(cluster.count) * 2.4, 18, 72);
    const color = typeColor(cluster.type);
    const shellMat = new THREE.MeshBasicMaterial({
      color, transparent: true, opacity: 0.2, depthWrite: false, blending: blendMode(),
    });
    const shell = new THREE.Mesh(GEO.sphere, shellMat);
    shell.scale.setScalar(radius);
    const glowMat = new THREE.SpriteMaterial({
      map: TEX.glow, color, transparent: true, opacity: 0.32,
      blending: blendMode(), depthWrite: false, depthTest: true, sizeAttenuation: true,
    });
    const glow = new THREE.Sprite(glowMat);
    glow.scale.set(radius * 3.2, radius * 3.2, 1);
    group.add(shell, glow);
    group.userData = {
      clusterKey: key,
      radius,
      materials: [shellMat, glowMat],
      expanded: false,
    };
    root.add(group);
    clusterObjects.set(key, group);
    return group;
  }

  function disposeClusterObject(key) {
    const group = clusterObjects.get(key);
    if (!group) return;
    if (group.parent) group.parent.remove(group);
    for (const mat of group.userData.materials || []) {
      try { mat.dispose(); } catch (_) { /* ignore */ }
    }
    clusterObjects.delete(key);
  }

  function syncClusterObjects(forceRebuild) {
    const root = ensureClusterRoot();
    if (!root) return;
    const active = !!(scope && state.clusterMode !== "off" && state.view === "galaxy");
    root.visible = active;
    if (!active) {
      for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
      return;
    }
    ensureClusters();
    const clusters = scope.__clusters || new Map();
    if (forceRebuild) {
      for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
    } else {
      for (const key of [...clusterObjects.keys()]) {
        if (!clusters.has(key)) disposeClusterObject(key);
      }
    }
    for (const [key, cluster] of clusters) {
      if (!clusterObjects.has(key)) createClusterObject(key, cluster);
    }
    updateClusterStyles();
    updateClusterPositionsNow();
  }

  function updateClusterStyles() {
    ensureClusters();
    const clusters = (scope && scope.__clusters) || new Map();
    for (const [key, group] of clusterObjects) {
      const cluster = clusters.get(key);
      if (!cluster) continue;
      const expanded = state.expandedClusters.has(key);
      group.userData.expanded = expanded;
      const color = typeColor(cluster.type);
      const [shellMat, glowMat] = group.userData.materials || [];
      if (shellMat) {
        shellMat.color.set(color);
        shellMat.opacity = expanded ? 0.07 : 0.2;
        shellMat.blending = blendMode();
      }
      if (glowMat) {
        glowMat.color.set(color);
        glowMat.opacity = expanded ? 0.14 : 0.32;
        glowMat.blending = blendMode();
      }
      group.scale.setScalar(expanded ? 0.84 : 1);
    }
  }

  function updateClusterPositionsNow() {
    if (!scope || state.clusterMode === "off" || !scope.__clusters) return;
    for (const [key, group] of clusterObjects) {
      const cluster = scope.__clusters.get(key);
      if (!cluster || !cluster.nodes.length) continue;
      let x = 0, y = 0, z = 0;
      for (const n of cluster.nodes) {
        x += n.x || 0;
        y += n.y || 0;
        z += n.z || 0;
      }
      const inv = 1 / cluster.nodes.length;
      group.position.set(x * inv, y * inv, z * inv);
    }
  }

  function updateClusterPositions(now) {
    if (!scope || state.clusterMode === "off" || !clusterObjects.size) return;
    if (now - lastClusterT < 140) return;
    lastClusterT = now;
    updateClusterPositionsNow();
  }

  function expandClusterOfNode(n) {
    if (!n || state.clusterMode === "off" || n.layer < 2) return false;
    ensureClusters();
    if (isHubNode(n)) return false;
    const key = clusterKeyOf(n);
    if (!key || state.expandedClusters.has(key)) return false;
    state.expandedClusters.add(key);
    syncClusterObjects(true);
    labelsDirty = true;
    return true;
  }

  function toggleCluster(key, forceExpanded) {
    if (!scope || !key || state.clusterMode === "off") return;
    ensureClusters();
    const cluster = scope.__clusters && scope.__clusters.get(key);
    if (!cluster) return;
    const expanded = forceExpanded != null ? !!forceExpanded : !state.expandedClusters.has(key);
    if (expanded) state.expandedClusters.add(key);
    else state.expandedClusters.delete(key);
    if (!expanded) {
      const selected = state.selectedId ? nodeById.get(state.selectedId) : null;
      if (selected && clusterKeyOf(selected) === key && !isHubNode(selected)) {
        state.selectedId = null;
        state.selectedEdge = null;
        state.subgraphCenter = null;
        drawer.classList.remove("open");
      }
    }
    syncClusterObjects(true);
    labelsDirty = true;
    rebuildPrunedEdges();
    applyEdgePolicy();
    const name = truncate(clusterNameOf(cluster), 20);
    showToast(expanded ? `已展开簇：${name}（${cluster.count}）` : `已收起簇：${name}`);
  }

  function setClusterMode(mode) {
    const next = mode === "community" || mode === "type" ? mode : "off";
    if (next === state.clusterMode) return;
    state.clusterMode = next;
    state.expandedClusters = new Set();
    clustersDirty = true;
    closePickMenu();
    hidePickTip();
    resetLabelPool();
    if (state.clusterMode === "off") {
      for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
      if (clusterRoot) clusterRoot.visible = false;
      if (scope) { scope.__clusters = null; scope.__hubIds = null; }
      labelsDirty = true;
      rebuildPrunedEdges();
      applyEdgePolicy();
      showToast("已关闭聚类折叠");
      return;
    }
    ensureClusters();
    syncClusterObjects(true);
    labelsDirty = true;
    rebuildPrunedEdges();
    applyEdgePolicy();
    const count = scope && scope.__clusters ? scope.__clusters.size : 0;
    showToast(`聚类折叠：${state.clusterMode === "type" ? "按类型" : "按聚类"} · ${count} 个簇（点击球体展开）`);
  }

  /* ------------------------------------------------------------------ *
   * deterministic community partitions
   * ------------------------------------------------------------------ */

  function partitionActive() {
    return state.layoutMode === "community";
  }

  function partitionSignature() {
    if (!scope) return "";
    const viewKey = scope.overview
      ? "ov:" + (scope.overview.limit || "") + ":" + scope.nodes.length
      : "full:" + scope.nodes.length;
    return [state.layoutMode, scope.id, viewKey].join("|");
  }

  function partitionRegionColor(index) {
    const colors = [palette.p1, palette.p2, palette.p3, palette.p4, palette.p5];
    return colors[index % colors.length] || palette.accent;
  }

  function buildPartitionGroups() {
    const groups = new Map();
    for (const n of scope.nodes) {
      if (n.layer < 2) continue;
      const key = String(n.community || "unlinked");
      let region = groups.get(key);
      if (!region) {
        region = { key, label: n.communityLabel || key, nodes: [] };
        groups.set(key, region);
      }
      region.nodes.push(n);
    }
    return [...groups.values()].sort((a, b) => String(a.key).localeCompare(String(b.key)));
  }

  function assignPartitionTargets(regions) {
    if (!scope || !regions) return;
    for (const n of scope.nodes) {
      if (n.layer === 0) {
        n.__tx = 0; n.__tz = 0; n.__ty = 0;
        n.__2tx = 0; n.__2ty = 0;
        delete n.__prx0; delete n.__prx1; delete n.__pry0; delete n.__pry1;
        continue;
      }
      if (n.layer === 1) {
        const a = typeAngle(n.type, 0.16);
        const r = 72;
        const x = Math.cos(a) * r, y = Math.sin(a) * r;
        n.__tx = x; n.__tz = y; n.__ty = 0;
        n.__2tx = x; n.__2ty = y;
        delete n.__prx0; delete n.__prx1; delete n.__pry0; delete n.__pry1;
        continue;
      }
    }
    for (const region of regions) {
      const arr = region.nodes;
      const total = Math.max(1, arr.length);
      for (let i = 0; i < arr.length; i++) {
        const n = arr[i];
        // deterministic sunflower packing inside the region bounds.
        const angle = i * 2.399963229728653;
        const radius = Math.sqrt((i + 0.5) / total);
        const u = clamp(0.5 + 0.44 * radius * Math.cos(angle), 0, 1);
        const v = clamp(0.5 + 0.44 * radius * Math.sin(angle), 0, 1);
        const x = region.x0 + u * region.width;
        const y = region.y0 + v * region.height;
        n.__2tx = x; n.__2ty = y;
        n.__tx = x; n.__tz = y; n.__ty = (hash(n.id + "|py") - 0.5) * 42;
        n.__prx0 = region.x0; n.__prx1 = region.x1;
        n.__pry0 = region.y0; n.__pry1 = region.y1;
      }
    }
  }

  function rebuildPartitions() {
    if (!scope || !partitionActive()) {
      if (scope) { scope.__partitions = null; scope.__partitionSig = ""; }
      return [];
    }
    const list = buildPartitionGroups();
    if (!list.length) {
      scope.__partitions = [];
      scope.__partitionSig = partitionSignature();
      return [];
    }
    const count = list.length;
    const cols = Math.max(1, Math.ceil(Math.sqrt(count)));
    const rows = Math.max(1, Math.ceil(count / cols));
    const cellW = 228;
    const cellH = 174;
    const pad = 10;
    const regions = list.map((item, i) => {
      const row = Math.floor(i / cols);
      const col = i % cols;
      const rowItems = row === rows - 1 ? Math.min(cols, count - row * cols) : cols;
      const cx = (col - (rowItems - 1) / 2) * cellW;
      const cy = (row - (rows - 1) / 2) * cellH;
      const x0 = cx - cellW / 2 + pad;
      const x1 = cx + cellW / 2 - pad;
      const y0 = cy - cellH / 2 + pad;
      const y1 = cy + cellH / 2 - pad;
      return {
        key: item.key,
        label: item.label,
        color: partitionRegionColor(i),
        index: i,
        nodes: item.nodes.slice().sort((a, b) => a.id.localeCompare(b.id)),
        count: item.nodes.length,
        x0, x1, y0, y1, cx, cy,
        width: x1 - x0,
        height: y1 - y0,
      };
    });
    scope.__partitions = regions;
    scope.__partitionSig = partitionSignature();
    assignPartitionTargets(regions);
    return regions;
  }

  function ensurePartitions() {
    if (!scope || !partitionActive()) return null;
    const sig = partitionSignature();
    if (!scope.__partitions || scope.__partitionSig !== sig) return rebuildPartitions();
    return scope.__partitions;
  }

  function ensurePartitionTargets() {
    if (!scope || !partitionActive()) return null;
    const regions = ensurePartitions();
    if (regions) assignPartitionTargets(regions);
    return regions;
  }

  function disposePartitionObjects() {
    if (!partitionGroup) return;
    if (partitionGroup.parent) partitionGroup.parent.remove(partitionGroup);
    partitionGroup.traverse((obj) => {
      if (obj.geometry) {
        try { obj.geometry.dispose(); } catch (_) { /* ignore */ }
      }
      if (obj.material) {
        try { obj.material.dispose(); } catch (_) { /* ignore */ }
      }
    });
    partitionGroup = null;
    partitionGroupSig = "";
  }

  function buildPartitionObjects(regions, sig) {
    if (!graph || !graph.scene) return;
    const scene = graph.scene();
    if (!scene) return;
    disposePartitionObjects();
    const group = new THREE.Group();
    group.name = "partitions";
    for (const region of regions) {
      const width = Math.max(1, region.width);
      const height = Math.max(1, region.height);
      const planeGeo = new THREE.PlaneGeometry(width, height);
      const planeMat = new THREE.MeshBasicMaterial({
        color: region.color, transparent: true, opacity: 0.06, depthWrite: false,
        side: THREE.DoubleSide, blending: blendMode(),
      });
      const plane = new THREE.Mesh(planeGeo, planeMat);
      plane.rotation.x = -Math.PI / 2;
      plane.position.set(region.cx, -6, region.cy);
      group.add(plane);
      const corners = [
        new THREE.Vector3(region.x0, 0, region.y0),
        new THREE.Vector3(region.x1, 0, region.y0),
        new THREE.Vector3(region.x1, 0, region.y1),
        new THREE.Vector3(region.x0, 0, region.y1),
      ];
      const lineGeo = new THREE.BufferGeometry().setFromPoints(corners);
      const lineMat = new THREE.LineBasicMaterial({ color: region.color, transparent: true, opacity: 0.34 });
      group.add(new THREE.LineLoop(lineGeo, lineMat));
    }
    scene.add(group);
    partitionGroup = group;
    partitionGroupSig = sig;
  }

  function syncPartitionObjects(force) {
    if (is2DMode() || !graph || !graph.scene) {
      if (partitionGroup) partitionGroup.visible = false;
      return;
    }
    const active = !!(scope && partitionActive() && state.view !== "focus" && state.view !== "timeline");
    if (!active) {
      if (partitionGroup) partitionGroup.visible = false;
      return;
    }
    const regions = ensurePartitions();
    if (!regions || !regions.length) {
      if (partitionGroup) partitionGroup.visible = false;
      return;
    }
    const sig = scope.__partitionSig + "|" + effectiveTheme();
    if (!partitionGroup || partitionGroupSig !== sig || force) {
      buildPartitionObjects(regions, sig);
    }
    if (partitionGroup) partitionGroup.visible = true;
  }

  /* ------------------------------------------------------------------ *
   * true 2D view (independent canvas renderer + planar force layout)
   * ------------------------------------------------------------------ */

  function is2DMode() {
    return state.mode === "2d";
  }

  function init2D() {
    if (twoD) return twoD;
    const root = $("graph2d");
    const canvas = $("graph2dCanvas");
    if (!root || !canvas) return null;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    twoD = {
      root,
      canvas,
      ctx,
      width: 0,
      height: 0,
      dpr: 1,
      cam: { x: 0, y: 0, scale: 0.85 },
      camAnim: null,
      simActive: false,
      simAlpha: 0,
      needsRender: false,
      labelsBuiltAt: 0,
      labelsSig: "",
      labelsCamSig: "",
      pickFrame: 0,
      pointerDown: null,
      dragging: false,
      dragLast: null,
      pointers: new Map(),
      pinch: null,
      closedMenuOnDown: false,
      hoverCandidates: [],
    };
    bind2DEvents(twoD);
    sync2DSize();
    return twoD;
  }

  function sync2DSize() {
    const d = twoD;
    if (!d) return;
    const host = $("graph2d");
    const width = Math.max(280, Math.round((host && host.clientWidth) || window.innerWidth));
    const height = Math.max(280, Math.round((host && host.clientHeight) || window.innerHeight));
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    if (d.width !== width || d.height !== height || d.dpr !== dpr) {
      d.width = width;
      d.height = height;
      d.dpr = dpr;
      d.canvas.width = Math.round(width * dpr);
      d.canvas.height = Math.round(height * dpr);
      labelsDirty = true;
      schedule2DRender();
    }
  }

  function twoDCenterY() {
    if (orbit) return orbit.bounds.y;
    return (twoD ? twoD.height : window.innerHeight) * 0.5 + 20;
  }

  function worldToScreen2D(wx, wy) {
    const d = twoD;
    if (!d) return { x: 0, y: 0 };
    return {
      x: (orbit ? orbit.bounds.x : d.width * 0.5) + ((wx || 0) - d.cam.x) * d.cam.scale,
      y: twoDCenterY() + ((wy || 0) - d.cam.y) * d.cam.scale,
    };
  }

  function screenToWorld2D(sx, sy) {
    const d = twoD;
    if (!d) return { x: 0, y: 0 };
    return {
      x: d.cam.x + (sx - (orbit ? orbit.bounds.x : d.width * 0.5)) / d.cam.scale,
      y: d.cam.y + (sy - twoDCenterY()) / d.cam.scale,
    };
  }

  function schedule2DRender() {
    if (twoD) twoD.needsRender = true;
    wakeLoop();
  }

  function animate2DCamera(x, y, scale, ms = 0) {
    const d = twoD;
    if (!d) return;
    const wantedScale = clamp(scale, TWO_D_MIN_SCALE, TWO_D_MAX_SCALE);
    if (reducedMotion || !ms || ms <= 0) {
      d.cam.x = x;
      d.cam.y = y;
      d.cam.scale = wantedScale;
      d.camAnim = null;
      labelsDirty = true;
      schedule2DRender();
      return;
    }
    d.camAnim = {
      sx: d.cam.x, sy: d.cam.y, ss: d.cam.scale,
      ex: x, ey: y, es: wantedScale,
      start: performance.now(), ms,
    };
    schedule2DRender();
  }

  function update2DCameraAnim(now) {
    const d = twoD;
    if (!d || !d.camAnim) return false;
    const a = d.camAnim;
    const t = reducedMotion ? 1 : clamp((now - a.start) / Math.max(1, a.ms), 0, 1);
    const e = 1 - Math.pow(1 - t, 3);
    d.cam.x = a.sx + (a.ex - a.sx) * e;
    d.cam.y = a.sy + (a.ey - a.sy) * e;
    d.cam.scale = a.ss + (a.es - a.ss) * e;
    labelsDirty = true;
    if (t >= 1) d.camAnim = null;
    schedule2DRender();
    return true;
  }

  function fit2DCamera(animate = false) {
    const d = init2D();
    if (!d || !scope) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    let count = 0;
    for (const n of scope.nodes) {
      if (isBlocked(n)) continue;
      const x = Number.isFinite(n.__2x) ? n.__2x : null;
      const y = Number.isFinite(n.__2y) ? n.__2y : null;
      if (x == null || y == null) continue;
      minX = Math.min(minX, x); maxX = Math.max(maxX, x);
      minY = Math.min(minY, y); maxY = Math.max(maxY, y);
      count++;
    }
    if (!count) {
      animate2DCamera(0, 0, 0.85, animate ? 400 : 0);
      return;
    }
    const padX = 120, padY = 150;
    const bw = Math.max(80, maxX - minX + padX * 2);
    const bh = Math.max(80, maxY - minY + padY * 2);
    const scale = clamp(Math.min(d.width / bw, d.height / bh), 0.12, 2.6);
    animate2DCamera((minX + maxX) / 2, (minY + maxY) / 2, scale, animate ? 480 : 0);
  }

  function free2DLayoutTarget(n) {
    if (n.layer === 0) return [0, 0];
    if (n.layer === 1) {
      const a = typeAngle(n.type, 0.16);
      return [Math.cos(a) * 165, Math.sin(a) * 165];
    }
    if (n.layer === 2) {
      const a = typeAngle(n.type, 0.16 + (hash(n.id + "|2a") - 0.5) * 0.66);
      const r = 250 + (hash(n.id + "|2r") - 0.5) * 86;
      return [Math.cos(a) * r, Math.sin(a) * r];
    }
    const baseAngle = n.entityId
      ? typeAngle(n.type, 0.16 + (hash(n.entityId + "|2a") - 0.5) * 0.66)
      : typeAngle(n.type, 0.16);
    const spread = n.loose ? 1.05 : 0.5;
    const a = baseAngle + (hash(n.id + "|2a") - 0.5) * spread;
    const r = 342 + (hash(n.id + "|2r") - 0.5) * 126;
    return [Math.cos(a) * r, Math.sin(a) * r];
  }

  function computeFree2DTargets() {
    for (const n of scope.nodes) {
      const pos = free2DLayoutTarget(n);
      n.__2tx = pos[0];
      n.__2ty = pos[1];
      n.__2fx = 0;
      n.__2fy = 0;
    }
  }

  function seed2DPositions() {
    for (const n of scope.nodes) {
      const tx = Number.isFinite(n.__2tx) ? n.__2tx : 0;
      const ty = Number.isFinite(n.__2ty) ? n.__2ty : 0;
      const jitter = n.layer <= 1 ? 0 : 10;
      n.__2x = tx + (hash(n.id + "|2sx") - 0.5) * jitter;
      n.__2y = ty + (hash(n.id + "|2sy") - 0.5) * jitter;
      n.__2vx = 0;
      n.__2vy = 0;
      n.__2fx = 0;
      n.__2fy = 0;
    }
  }

  function twoDLayoutKey() {
    if (!scope) return "";
    const overviewKey = scope.overview ? "ov:" + (scope.overview.limit || "") + ":" + scope.nodes.length : "full:" + scope.nodes.length;
    return [scope.id, state.view, state.layoutMode || "force", overviewKey, state.focusHops,
      state.view === "focus" ? (state.selectedId || "") : ""].join("|");
  }

  function setup2DGalaxyLayout(force = false) {
    const d = init2D();
    if (!d || !scope) return;
    const key = twoDLayoutKey();
    if (!force && scope.__layout2DKey === key) {
      schedule2DRender();
      labelsDirty = true;
      return;
    }
    scope.__layout2DKey = key;
    if (partitionActive()) ensurePartitionTargets();
    else computeFree2DTargets();
    seed2DPositions();
    d.simAlpha = 0.9;
    d.simActive = true;
    schedule2DRender();
    labelsDirty = true;
    for (let i = 0; i < 8; i++) tick2DSimulation();
  }

  function tick2DSimulation() {
    const d = twoD;
    if (!d || !scope || !d.simActive) return;
    const alpha = d.simAlpha;
    const nodes = scope.nodes;
    if (alpha < 0.015) {
      d.simActive = false;
      d.simAlpha = 0;
      return;
    }
    for (const n of nodes) { n.__2fx = 0; n.__2fy = 0; }

    const partition = partitionActive();
    if (!partition) {
      for (const link of scope.__prunedLinks || []) {
        const a = link.source, b = link.target;
        if (!a || !b) continue;
        const dx = (b.__2x || 0) - (a.__2x || 0);
        const dy = (b.__2y || 0) - (a.__2y || 0);
        const dist = Math.sqrt(dx * dx + dy * dy) || 0.001;
        const kind = link.kind;
        const rest = kind === "relation" ? 112
          : kind === "layer" ? (link.layer === 1 ? 108 : 46)
          : kind === "loose" ? 30 : 24;
        const strength = kind === "relation" ? 0.034
          : kind === "layer" ? 0.045 : 0.026;
        const pull = ((dist - rest) / dist) * strength * alpha;
        const fx = dx * pull, fy = dy * pull;
        if (a.layer !== 0) { a.__2fx += fx; a.__2fy += fy; }
        if (b.layer !== 0) { b.__2fx -= fx; b.__2fy -= fy; }
      }
    }

    for (const n of nodes) {
      if (n.layer === 0) continue;
      const k = partition ? 0.2 * alpha
        : n.layer === 1 ? 0.055 * alpha : 0.012 * alpha;
      n.__2fx += ((n.__2tx || 0) - (n.__2x || 0)) * k;
      n.__2fy += ((n.__2ty || 0) - (n.__2y || 0)) * k;
    }

    const cell = 64;
    const grid = new Map();
    for (let i = 0; i < nodes.length; i++) {
      const n = nodes[i];
      const gx = Math.floor((n.__2x || 0) / cell);
      const gy = Math.floor((n.__2y || 0) / cell);
      const key = gx + "|" + gy;
      let bucket = grid.get(key);
      if (!bucket) { bucket = []; grid.set(key, bucket); }
      bucket.push(i);
    }
    for (let i = 0; i < nodes.length; i++) {
      const a = nodes[i];
      if (a.layer === 0) continue;
      const ax = a.__2x || 0, ay = a.__2y || 0;
      const gx = Math.floor(ax / cell), gy = Math.floor(ay / cell);
      let checked = 0;
      outer:
      for (let ox = -1; ox <= 1; ox++) {
        for (let oy = -1; oy <= 1; oy++) {
          const bucket = grid.get((gx + ox) + "|" + (gy + oy));
          if (!bucket) continue;
          for (let k = 0; k < bucket.length; k++) {
            const j = bucket[k];
            if (j <= i) continue;
            const b = nodes[j];
            let dx = (b.__2x || 0) - ax;
            let dy = (b.__2y || 0) - ay;
            let dist2 = dx * dx + dy * dy;
            if (dist2 > cell * cell * 2.25) continue;
            if (dist2 < 0.01) {
              dx = (hash(a.id + "|" + b.id) - 0.5) * 2 + 0.1;
              dy = (hash(b.id + "|" + a.id) - 0.5) * 2 + 0.1;
              dist2 = dx * dx + dy * dy;
            }
            const dist = Math.sqrt(Math.max(0.0001, dist2));
            const charge = (partition ? 26 : 120) * alpha;
            const rep = charge / Math.max(dist2, 36);
            const rfx = (dx / dist) * rep;
            const rfy = (dy / dist) * rep;
            if (a.layer !== 0) { a.__2fx -= rfx; a.__2fy -= rfy; }
            if (b.layer !== 0) { b.__2fx += rfx; b.__2fy += rfy; }
            const ra = a.layer === 3 ? 4.4 : a.layer === 2 ? 6.4 : 14;
            const rb = b.layer === 3 ? 4.4 : b.layer === 2 ? 6.4 : 14;
            const minD = ra + rb;
            if (dist < minD) {
              const push = ((minD - dist) / dist) * 0.5;
              if (a.layer !== 0) { a.__2fx -= dx * push; a.__2fy -= dy * push; }
              if (b.layer !== 0) { b.__2fx += dx * push; b.__2fy += dy * push; }
            }
            checked++;
            if (checked >= 120) break outer;
          }
        }
      }
    }

    const damping = 0.78;
    for (const n of nodes) {
      if (n.layer === 0) {
        n.__2x = 0; n.__2y = 0; n.__2vx = 0; n.__2vy = 0;
        continue;
      }
      n.__2vx = clamp(((n.__2vx || 0) + (n.__2fx || 0)) * damping, -26, 26);
      n.__2vy = clamp(((n.__2vy || 0) + (n.__2fy || 0)) * damping, -26, 26);
      n.__2x = (n.__2x || 0) + n.__2vx;
      n.__2y = (n.__2y || 0) + n.__2vy;
      if (partition && n.layer >= 2 && n.__prx0 != null) {
        n.__2x = clamp(n.__2x, n.__prx0, n.__prx1);
        n.__2y = clamp(n.__2y, n.__pry0, n.__pry1);
      }
    }
    d.simAlpha = alpha * (partition ? 0.9 : 0.93);
    if (d.simAlpha < 0.015) {
      d.simActive = false;
      d.simAlpha = 0;
    }
    schedule2DRender();
    labelsDirty = true;
  }

  function setup2DFocusLayout(startId, hopMap, hopLimit) {
    const d = init2D();
    if (!d || !scope) return;
    scope.__layout2DKey = "";
    d.simActive = false;
    d.simAlpha = 0;
    const groups = [[], [], []];
    const rest = [];
    for (const n of scope.nodes) {
      const h = hopMap.get(n.id);
      if (h === 0) groups[0].push(n);
      else if (h === 1) groups[1].push(n);
      else if (h === 2) groups[2].push(n);
      else rest.push(n);
    }
    const fix = (n, x, y) => {
      n.__2tx = x; n.__2ty = y;
      n.__2x = x; n.__2y = y;
      n.__2vx = 0; n.__2vy = 0;
    };
    const place = (list, radius, spread) => {
      list.sort((a, b) => a.id.localeCompare(b.id));
      list.forEach((n, i) => {
        const angle = (i / Math.max(1, list.length)) * Math.PI * 2 - Math.PI / 2;
        const r = radius + (hash(n.id + "|2fr") - 0.5) * spread;
        fix(n, Math.cos(angle) * r, Math.sin(angle) * r);
      });
    };
    groups[0].forEach((n) => fix(n, 0, 0));
    place(groups[1], FOCUS_RING_RADII_2D[1], 18);
    if (hopLimit >= 2) {
      place(groups[2], FOCUS_RING_RADII_2D[2], 30);
      place(rest, 286, 42);
    } else {
      place(rest, FOCUS_RING_RADII_2D[2], 30);
    }
    const outer = hopLimit >= 2 ? 350 : 250;
    const scale = clamp(Math.min(d.width, d.height) / (outer * 2), 0.32, 2.2);
    animate2DCamera(0, 0, scale, 360);
    labelsDirty = true;
    schedule2DRender();
  }

  function setup2DTimelineLayout() {
    const d = init2D();
    if (!d || !scope) return;
    scope.__layout2DKey = "";
    d.simActive = false;
    d.simAlpha = 0;
    const fix = (n, x, y) => {
      n.__2tx = x; n.__2ty = y;
      n.__2x = x; n.__2y = y;
      n.__2vx = 0; n.__2vy = 0;
    };
    const points = scope.nodes
      .filter((n) => n.layer === 3)
      .sort((a, b) => (a.__timeMs ?? scope.__minMs) - (b.__timeMs ?? scope.__minMs) || a.id.localeCompare(b.id));
    const dayBuckets = new Map();
    for (const n of points) {
      const ms = n.__timeMs ?? scope.__minMs;
      const day = n.day || new Date(ms).toISOString().slice(0, 10);
      let bucket = dayBuckets.get(day);
      if (!bucket) {
        bucket = { day, ms, points: [] };
        dayBuckets.set(day, bucket);
      }
      bucket.ms = Math.min(bucket.ms, ms);
      bucket.points.push(n);
    }
    const rawDays = [...dayBuckets.values()].sort((a, b) => a.ms - b.ms || a.day.localeCompare(b.day));
    const maxDayCount = rawDays.reduce((m, b) => Math.max(m, b.points.length), 1);
    const bandH = clamp(220 + Math.sqrt(maxDayCount) * 22, 280, 760);
    const bandTop = -bandH / 2;
    // Continuous adaptive date axis: every day owns a contiguous slice of the
    // x band whose width grows with sqrt(count). Dense days get room while
    // sparse days stay narrow instead of turning into isolated blocks. When
    // there are many sparse days the widths shrink together so the band keeps
    // a readable aspect ratio instead of stretching into a thin line.
    const DAY_BASE = 58, DAY_K = 27, DAY_MAX = 640;
    const narrow = d.width <= 760;
    const BAND_ASPECT = narrow ? 1.65 : 4.6;
    const rawWidth = (count) => clamp(DAY_BASE + Math.sqrt(count) * DAY_K, DAY_BASE, DAY_MAX);
    const rawTotal = rawDays.reduce((sum, b) => sum + rawWidth(b.points.length), 0) || 1;
    const widthFactor = Math.min((bandH * BAND_ASPECT) / rawTotal, 1.35);
    let cursorX = 0;
    const days = [];
    for (const bucket of rawDays) {
      const count = bucket.points.length;
      const w = rawWidth(count) * widthFactor;
      days.push({
        day: bucket.day,
        ms: bucket.ms,
        x0: cursorX,
        x1: cursorX + w,
        cx: cursorX + w / 2,
        w,
        count,
        points: bucket.points,
      });
      cursorX += w;
    }
    const totalW = Math.max(1, cursorX);
    const shift = -totalW / 2;
    for (const day of days) {
      day.x0 += shift; day.x1 += shift; day.cx += shift;
    }
    const bandBottom = bandH / 2;
    const GOLDEN = 0.6180339887498949;
    const pointPos = new Map();
    const l3Items = [];
    days.forEach((day, di) => {
      const count = day.points.length;
      const slotW = day.w / Math.max(1, count);
      const phase = (di * 0.37 + hash(day.day + "|2tphase")) % 1;
      day.points.forEach((n, i) => {
        // Local time-slot jitter: memories sharing one timestamp fan out over
        // the day's slice instead of stacking on a single vertical line.
        const slot = (i + 0.5) / count;
        const jx = (hash(n.id + "|2tx") - 0.5) * Math.min(slotW * 0.55, 12);
        const x = day.x0 + slot * day.w + jx;
        const fy = (phase + i * GOLDEN + hash(n.id + "|2ty") * 0.06) % 1;
        const y = bandTop + (0.06 + fy * 0.88) * bandH;
        const item = {
          id: n.id, node: n, x, y, seq: l3Items.length,
          minDist: 11,
          minX: day.x0 + Math.min(2, day.w / 10), maxX: day.x1 - Math.min(2, day.w / 10),
          minY: bandTop + 6, maxY: bandBottom - 6,
        };
        l3Items.push(item);
        pointPos.set(n.id, { x, y });
      });
    });
    // Lightweight spatial-hash collision relaxation: push overlapping dots
    // apart a few passes while keeping each dot inside its day slice and band.
    const collide = (items, passes) => {
      const CELL = 18;
      for (let pass = 0; pass < passes; pass++) {
        const grid = new Map();
        for (const it of items) {
          const key = `${Math.floor(it.x / CELL)},${Math.floor(it.y / CELL)}`;
          let cell = grid.get(key);
          if (!cell) { cell = []; grid.set(key, cell); }
          cell.push(it);
        }
        for (const it of items) {
          const gx = Math.floor(it.x / CELL), gy = Math.floor(it.y / CELL);
          for (let ox = -1; ox <= 1; ox++) {
            for (let oy = -1; oy <= 1; oy++) {
              const cell = grid.get(`${gx + ox},${gy + oy}`);
              if (!cell) continue;
              for (const other of cell) {
                if (other.seq <= it.seq) continue;
                const dx = it.x - other.x, dy = it.y - other.y;
                const minDist = Math.max(it.minDist, other.minDist);
                const distSq = dx * dx + dy * dy;
                if (distSq >= minDist * minDist) continue;
                const dist = Math.sqrt(distSq);
                let ux, uy;
                if (dist > 0.001) {
                  ux = dx / dist; uy = dy / dist;
                } else {
                  ux = hash(it.id + "|2tcx") - 0.5;
                  uy = hash(it.id + "|2tcy") - 0.5;
                  const l = Math.hypot(ux, uy) || 1;
                  ux /= l; uy /= l;
                }
                const push = (minDist - dist) * 0.5;
                it.x += ux * push; it.y += uy * push;
                other.x -= ux * push; other.y -= uy * push;
              }
            }
          }
        }
        for (const it of items) {
          it.x = clamp(it.x, it.minX, it.maxX);
          it.y = clamp(it.y, it.minY, it.maxY);
        }
      }
    };
    collide(l3Items, 4);
    const l2Items = [];
    const dayByMs = (ms) => {
      if (!days.length) return null;
      let lo = 0, hi = days.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (ms <= days[mid].ms) hi = mid; else lo = mid + 1;
      }
      return days[lo];
    };
    for (const n of scope.nodes) {
      if (n.layer !== 2) continue;
      const kids = [...(adj.get(n.id) || [])]
        .map((id) => pointPos.get(id))
        .filter(Boolean);
      let x, y;
      if (kids.length) {
        // Put the archive near its memories' centroid, nudged off the dots.
        const mx = kids.reduce((sum, item) => sum + item.x, 0) / kids.length;
        const my = kids.reduce((sum, item) => sum + item.y, 0) / kids.length;
        const ang = hash(n.id + "|2tla") * Math.PI * 2;
        const off = 14 + hash(n.id + "|2tld") * 16;
        x = mx + Math.cos(ang) * off;
        y = my + Math.sin(ang) * off;
      } else {
        const ms = n.__latestMs != null ? n.__latestMs : (n.__timeMs ?? scope.__minMs);
        const day = dayByMs(ms);
        x = (day ? day.cx : 0) + (hash(n.id + "|2tox") - 0.5) * 36;
        y = bandTop + (0.12 + hash(n.id + "|2toy") * 0.76) * bandH;
      }
      l2Items.push({
        id: n.id, node: n, x, y, seq: l3Items.length + l2Items.length,
        minDist: 20,
        minX: days.length ? days[0].x0 : -200,
        maxX: days.length ? days[days.length - 1].x1 : 200,
        minY: bandTop + 8, maxY: bandBottom - 8,
      });
    }
    collide(l3Items.concat(l2Items), 3);
    for (const it of l3Items.concat(l2Items)) {
      // Keep the time axis exact. Soften the silhouette of the band at both ends.
      const t = 2 * it.x / totalW;
      const taper = 1 - 0.25 * Math.pow(Math.min(1, Math.abs(t)), 4);
      fix(it.node, it.x, it.y * taper - Math.sin(t * Math.PI) * bandH * 0.06);
    }
    const typeNodes = scope.nodes.filter((n) => n.layer === 1).sort((a, b) => a.type.localeCompare(b.type));
    const typeY = bandTop - 84;
    const typeSpan = Math.max(0, typeNodes.length - 1) * 230;
    typeNodes.forEach((n, i) => { fix(n, -typeSpan / 2 + i * 230, typeY); });
    for (const n of scope.nodes) {
      if (n.layer === 0) fix(n, 0, typeY - 70);
    }
    const axisY = bandBottom + 34;
    const axisDays = days.map((day) => ({
      day: day.day, ms: day.ms, x0: day.x0, x1: day.x1, cx: day.cx, count: day.count,
    }));
    scope.__timelineAxis = {
      x0: days.length ? days[0].x0 : 0,
      x1: days.length ? days[days.length - 1].x1 : 0,
      y: axisY,
      bandTop,
      bandBottom,
      days: axisDays, narrow,
      spacing: Math.sqrt(totalW * bandH / Math.max(1, points.length)),
    };
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity, count = 0;
    for (const n of scope.nodes) {
      if (!Number.isFinite(n.__2x) || !Number.isFinite(n.__2y)) continue;
      minX = Math.min(minX, n.__2x);
      maxX = Math.max(maxX, n.__2x);
      minY = Math.min(minY, n.__2y);
      maxY = Math.max(maxY, n.__2y);
      count++;
    }
    if (count) {
      const padX = 90, padY = 100;
      const bw = Math.max(120, maxX - minX + padX * 2);
      const bh = Math.max(120, maxY - minY + padY * 2);
      const scale = clamp(Math.min(d.width / bw, d.height / bh), TWO_D_MIN_SCALE, 2.6);
      animate2DCamera((minX + maxX) / 2, (minY + maxY) / 2, scale, 360);
    } else {
      animate2DCamera(0, 0, 0.85, 360);
    }
    labelsDirty = true;
    schedule2DRender();
  }

  function nodeRadiusWorld2D(n) {
    if (n.layer === 0) return 13;
    if (n.layer === 1) return 7.5;
    const size = baseScale(n);
    if (n.layer === 2) return 2.8 + (size - 2.3) * 0.85;
    return 1.55 + (size - 5.0) * 0.33;
  }

  function nodeScreenRadius2D(n, scale, vis) {
    const z = clamp(scale || 0.85, TWO_D_MIN_SCALE, TWO_D_MAX_SCALE);
    const viewVis = vis || n.__vis || "normal";
    let r = nodeRadiusWorld2D(n) * stateScale(n, viewVis) * z;
    if (n.layer === 3 && scope && scope.nodes.length > 600) {
      // Dense full graphs converge memory dots so edges and entity dots stay readable.
      r *= clamp(1 - (scope.nodes.length - 600) / 16000, 0.78, 1);
    }
    const maxR = n.layer === 0 ? 26 : n.layer === 1 ? 15 : n.layer === 2 ? 10 : 6;
    let out = Math.min(r, maxR);
    if (state.view === "galaxy" && n.layer >= 2) {
      out = Math.max(out, (n.layer === 2 ? 2.4 : 1.35) * (scope.nodes.length > 1200 ? 0.65 : 1));
    }
    if (n.layer === 3 && z < 0.5 && viewVis === "normal" && state.view !== "timeline") out *= 0.75;
    if (n.layer === 3 && state.view === "timeline") {
      const spacing = (scope.__timelineAxis?.spacing || 12) * z;
      const cap = clamp(spacing * 0.23, 0.74, 3.4);
      out = viewVis === "hi" ? Math.max(3, out) : Math.min(cap, Math.max(out, 1.8));
    }
    return out;
  }

  function nodeColor2D(n) {
    if (state.view === "health") {
      if (n.layer === 3) return n.loose ? palette.danger : palette.muted;
      if (n.layer === 2) {
        const flags = n.flags || [];
        if (flags.includes("review:merge")) return palette.warn;
        if (n.archived || flags.includes("no-evidence")) return palette.muted;
      }
    }
    if (n.layer === 3) return palette.accent;
    return typeColor(n.type);
  }

  function glowSprite2D(color) {
    const key = String(color || "");
    let sprite = glowSpriteCache2D.get(key);
    if (sprite) return sprite;
    if (glowSpriteCache2D.size >= 48) glowSpriteCache2D.clear();
    const size = 64;
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = size;
    const g = canvas.getContext("2d");
    if (!g) return null;
    const [rr, gg, bb] = parseColor(color);
    const grad = g.createRadialGradient(size / 2, size / 2, 0, size / 2, size / 2, size / 2);
    grad.addColorStop(0, `rgba(${rr},${gg},${bb},0.92)`);
    grad.addColorStop(0.42, `rgba(${rr},${gg},${bb},0.34)`);
    grad.addColorStop(0.72, `rgba(${rr},${gg},${bb},0.09)`);
    grad.addColorStop(1, `rgba(${rr},${gg},${bb},0)`);
    g.fillStyle = grad;
    g.fillRect(0, 0, size, size);
    glowSpriteCache2D.set(key, canvas);
    return canvas;
  }

  // 2D point halo: small soft falloff, converging when zoomed out or the graph is dense.
  function nodeGlowProfile2D(n, d, vis) {
    if (n.layer !== 3) return null;
    const total = scope ? scope.nodes.length : 0;
    const density = clamp(1.18 - total / 4400, 0.35, 1);
    const zoom = clamp((d.cam.scale - 0.25) / 1.15, 0, 1);
    const strength = density * (0.42 + 0.58 * zoom);
    const emphasis = vis === "hi" ? 1.35 : vis === "dim" ? 0.55 : vis === "ghost" ? 0.32 : 1;
    return {
      radius: 1.05 + 0.32 * strength,
      alpha: (0.045 + 0.075 * strength) * emphasis,
    };
  }

  function clusterCenter2D(cluster) {
    if (!cluster || !cluster.nodes || !cluster.nodes.length) return { x: 0, y: 0 };
    let x = 0, y = 0;
    for (const n of cluster.nodes) { x += n.__2x || 0; y += n.__2y || 0; }
    const inv = 1 / cluster.nodes.length;
    return { x: x * inv, y: y * inv };
  }

  function clusterRadiusWorld2D(cluster) {
    return clamp(18 + Math.sqrt(cluster ? cluster.count : 1) * 2.4, 18, 72);
  }

  function pickRadius2D(n, r, opts = {}) {
    const timeline = state.view === "timeline";
    const touch = opts.pointerType === "touch" || opts.pointerType === "pen";
    let minR;
    if (timeline) minR = n.layer === 3 ? 15 : n.layer === 2 ? 16 : Math.max(12, r + 5);
    else minR = n.layer === 3 ? 11 : n.layer === 2 ? 12 : Math.max(10, r + 4);
    if (opts.hover) minR += 2;
    if (touch) minR += 5;
    return Math.max(minR, r + 3);
  }

  function snapRadius2D(opts = {}) {
    const timeline = state.view === "timeline";
    const touch = opts.pointerType === "touch" || opts.pointerType === "pen";
    let radius = timeline ? 34 : 27;
    if (opts.hover) radius -= 4;
    if (touch) radius += 5;
    return radius;
  }

  function collectCandidates2D(cx, cy, opts = {}) {
    if (orbit) return pickOrbit(cx, cy);
    const d = twoD;
    if (!d || !scope) return [];
    const camX = d.cam.x, camY = d.cam.y, scale = d.cam.scale;
    const originX = d.width * 0.5;
    const originY = twoDCenterY();
    const nodeHits = [];
    const seenNodes = new Set();
    let nearestNode = null;
    let nearestDist = Infinity;
    for (const n of scope.nodes) {
      if (isBlocked(n)) continue;
      const cachedX = n.__sx, cachedY = n.__sy;
      let px, py;
      if (Number.isFinite(cachedX) && Number.isFinite(cachedY)) {
        px = cachedX; py = cachedY;
      } else {
        if (!Number.isFinite(n.__2x) || !Number.isFinite(n.__2y)) continue;
        px = originX + (n.__2x - camX) * scale;
        py = originY + (n.__2y - camY) * scale;
      }
      if (px < -80 || px > d.width + 80 || py < -80 || py > d.height + 80) continue;
      const r = Number.isFinite(n.__sr) ? n.__sr : nodeScreenRadius2D(n, scale, n.__vis || "normal");
      const hitR = pickRadius2D(n, r, opts);
      const dx = px - cx, dy = py - cy;
      const dist = Math.sqrt(dx * dx + dy * dy);
      if (dist < nearestDist) { nearestDist = dist; nearestNode = n; }
      if (dist <= hitR) {
        nodeHits.push({ kind: "node", node: n, dist });
        seenNodes.add(n.id);
      }
    }
    if (state.showLabels && acceptedLabels.length) {
      for (const item of acceptedLabels) {
        const n = item.node;
        if (!n || seenNodes.has(n.id) || isBlocked(n)) continue;
        let anchorX, anchorY;
        if (Number.isFinite(n.__sx) && Number.isFinite(n.__sy)) {
          anchorX = n.__sx;
          anchorY = n.__sy - (item.lift || 0);
        } else {
          if (!Number.isFinite(n.__2x) || !Number.isFinite(n.__2y)) continue;
          anchorX = originX + (n.__2x - camX) * scale;
          anchorY = originY + (n.__2y - camY) * scale - (item.lift || 0);
        }
        const hw = (item.boxW || 60) / 2 + 4;
        const hh = (item.boxH || 18) / 2 + 4;
        if (Math.abs(cx - anchorX) <= hw && Math.abs(cy - anchorY) <= hh) {
          nodeHits.push({ kind: "node", node: n, dist: 0, viaLabel: true });
          seenNodes.add(n.id);
        }
      }
    }
    nodeHits.sort((a, b) => a.dist - b.dist
      || (b.viaLabel ? 1 : 0) - (a.viaLabel ? 1 : 0));

    const clusterHits = [];
    if (state.clusterMode !== "off" && state.view === "galaxy" && scope.__clusters) {
      for (const [key, cluster] of scope.__clusters) {
        const center = clusterCenter2D(cluster);
        const px = originX + (center.x - camX) * scale;
        const py = originY + (center.y - camY) * scale;
        const expanded = state.expandedClusters.has(key);
        const worldR = clusterRadiusWorld2D(cluster) * (expanded ? 0.84 : 1);
        const screenR = Math.min(180, worldR * scale);
        if (screenR < 10) continue;
        const dx = px - cx, dy = py - cy;
        const dist = Math.sqrt(dx * dx + dy * dy);
        if (dist <= Math.max(20, screenR)) {
          clusterHits.push({ kind: "cluster", key, cluster, dist });
        }
      }
      clusterHits.sort((a, b) => a.dist - b.dist);
    }

    const edgeHits = [];
    for (const e of linksFor2D()) {
      if (e.kind === "layer") continue;
      if (!linkVisibleFor(e)) continue;
      const a = e.source, b = e.target;
      if (!a || !b) continue;
      let pax, pay, pbx, pby;
      if (Number.isFinite(a.__sx) && Number.isFinite(a.__sy)) { pax = a.__sx; pay = a.__sy; }
      else {
        if (!Number.isFinite(a.__2x) || !Number.isFinite(a.__2y)) continue;
        pax = originX + (a.__2x - camX) * scale;
        pay = originY + (a.__2y - camY) * scale;
      }
      if (Number.isFinite(b.__sx) && Number.isFinite(b.__sy)) { pbx = b.__sx; pby = b.__sy; }
      else {
        if (!Number.isFinite(b.__2x) || !Number.isFinite(b.__2y)) continue;
        pbx = originX + (b.__2x - camX) * scale;
        pby = originY + (b.__2y - camY) * scale;
      }
      const dist = distToSegment(cx, cy, pax, pay, pbx, pby);
      if (dist <= EDGE_PICK_RADIUS + 1) edgeHits.push({ kind: "edge", edge: e.__edge || e, dist });
    }
    edgeHits.sort((a, b) => a.dist - b.dist);
    if (!nodeHits.length && !clusterHits.length && !edgeHits.length
      && nearestNode && nearestDist <= snapRadius2D(opts)) {
      return [{ kind: "node", node: nearestNode, dist: nearestDist, snapped: true }];
    }
    return nodeHits.concat(clusterHits, edgeHits);
  }

  function apply2DPickHover(candidates) {
    const primary = candidates[0] || null;
    const hoverId = primary && primary.kind === "node" ? primary.node.id : null;
    const hoverEdge = primary && primary.kind === "edge" ? primary.edge.id : null;
    const changed = hoverId !== state.hoverId || hoverEdge !== state.hoverEdge;
    state.hoverId = hoverId;
    state.hoverEdge = hoverEdge;
    if (changed) applyVisuals();
    updatePickTip(primary, candidates);
    if (twoD) {
      twoD.canvas.style.cursor = primary ? "pointer" : (twoD.dragging ? "grabbing" : "grab");
    }
  }

  function schedule2DHoverPick(sx, sy, pointerType) {
    const d = twoD;
    if (!d) return;
    if (d.pickFrame) return;
    d.pickFrame = requestAnimationFrame(() => {
      d.pickFrame = 0;
      if (!twoD || !scope || !lastPointer || orbit?.intro || twoD.dragging || (twoD.pointerDown && twoD.pointerDown.moved)) return;
      const candidates = collectCandidates2D(sx, sy, { hover: true, pointerType });
      twoD.hoverCandidates = candidates;
      apply2DPickHover(candidates);
    });
  }

  function handle2DClick(ev, candidates) {
    if (!scope || !twoD) return;
    if (!candidates.length) {
      closePickMenu();
      onBackground();
      return;
    }
    if (candidates.length === 1) {
      activateCandidate(candidates[0]);
      return;
    }
    const nodeHits = candidates.filter((c) => c.kind === "node");
    if (nodeHits.length) {
      const nearest = nodeHits[0];
      const second = nodeHits[1] || null;
      const nonNode = candidates.length - nodeHits.length;
      const clearlyNearest = nearest.dist <= 3
        || (!second && !nonNode)
        || (second && !nonNode && second.dist > nearest.dist * 1.35);
      if (clearlyNearest) {
        activateCandidate(nearest);
        return;
      }
    }
    openPickMenu(candidates, ev.clientX, ev.clientY);
  }

  function zoom2DAt(localX, localY, factor) {
    const d = twoD;
    if (!d) return;
    const before = screenToWorld2D(localX, localY);
    const nextScale = clamp(d.cam.scale * factor, TWO_D_MIN_SCALE, TWO_D_MAX_SCALE);
    d.cam.scale = nextScale;
    d.cam.x = before.x - (localX - (orbit ? orbit.bounds.x : d.width * 0.5)) / nextScale;
    d.cam.y = before.y - (localY - twoDCenterY()) / nextScale;
    d.camAnim = null;
    labelsDirty = true;
    schedule2DRender();
  }

  function bind2DEvents(d) {
    const canvas = d.canvas;
    canvas.addEventListener("pointerdown", (ev) => {
      if (ev.button != null && ev.button !== 0 && ev.pointerType === "mouse") return;
      const menu = $("pickMenu");
      d.closedMenuOnDown = !!(menu && menu.classList.contains("open"));
      if (d.closedMenuOnDown) closePickMenu();
      const rect = canvas.getBoundingClientRect();
      d.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
      d.pointerDown = {
        x: ev.clientX, y: ev.clientY,
        localX: ev.clientX - rect.left, localY: ev.clientY - rect.top,
        t: performance.now(), moved: false, pointerType: ev.pointerType || "mouse",
      };
      d.dragLast = { x: ev.clientX, y: ev.clientY };
      if (d.pointers.size === 2) {
        const pts = [...d.pointers.values()];
        d.pinch = {
          dist: Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y),
          scale: d.cam.scale,
        };
        d.pointerDown.moved = true;
      }
      try { canvas.setPointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
      lastInteraction = performance.now();
    });

    canvas.addEventListener("pointermove", (ev) => {
      const rect = canvas.getBoundingClientRect();
      const localX = ev.clientX - rect.left;
      const localY = ev.clientY - rect.top;
      lastPointer = { x: ev.clientX, y: ev.clientY };
      if (d.pointers.has(ev.pointerId)) d.pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
      if (d.pinch && d.pointers.size >= 2) {
        const pts = [...d.pointers.values()];
        const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
        if (d.pinch.dist > 1 && dist > 1) {
          const midX = (pts[0].x + pts[1].x) / 2 - rect.left;
          const midY = (pts[0].y + pts[1].y) / 2 - rect.top;
          const factor = dist / d.pinch.dist / (d.cam.scale / d.pinch.scale || 1);
          zoom2DAt(midX, midY, factor);
          d.pinch.dist = dist;
          d.pinch.scale = d.cam.scale;
        }
        return;
      }
      if (d.pointerDown) {
        const dx = ev.clientX - d.pointerDown.x;
        const dy = ev.clientY - d.pointerDown.y;
        const dragThreshold = (d.pointerDown.pointerType === "touch" || d.pointerDown.pointerType === "pen") ? 9 : 5;
        if (!d.pointerDown.moved && Math.hypot(dx, dy) > dragThreshold) {
          d.pointerDown.moved = true;
          d.dragging = true;
          d.root.classList.add("dragging");
          if (state.hoverId || state.hoverEdge) {
            state.hoverId = null;
            state.hoverEdge = null;
            applyVisuals();
          }
          hidePickTip();
        }
        if (d.pointerDown.moved) {
          const mx = ev.clientX - d.dragLast.x;
          const my = ev.clientY - d.dragLast.y;
          d.cam.x -= mx / d.cam.scale;
          d.cam.y -= my / d.cam.scale;
          d.dragLast = { x: ev.clientX, y: ev.clientY };
          d.camAnim = null;
          labelsDirty = true;
          schedule2DRender();
          lastPointer = null;
          return;
        }
      }
      schedule2DHoverPick(localX, localY, ev.pointerType);
    });

    const endPointer = (ev) => {
      const rect = canvas.getBoundingClientRect();
      const down = d.pointerDown;
      const wasClick = down && !down.moved && !d.closedMenuOnDown;
      const localX = ev.clientX - rect.left;
      const localY = ev.clientY - rect.top;
      d.pointers.delete(ev.pointerId);
      if (d.pointers.size < 2) d.pinch = null;
      try { canvas.releasePointerCapture(ev.pointerId); } catch (_) { /* ignore */ }
      if (down && down.moved) {
        d.pointerDown = null;
        d.dragging = false;
        d.root.classList.remove("dragging");
        d.closedMenuOnDown = false;
        canvas.style.cursor = "grab";
        return;
      }
      d.pointerDown = null;
      d.dragging = false;
      d.closedMenuOnDown = false;
      if (ev.type === "pointerup" && wasClick) {
        const pointerType = down ? down.pointerType : (ev.pointerType || "mouse");
        let candidates = [];
        if (down && Number.isFinite(down.localX) && Number.isFinite(down.localY)) {
          candidates = collectCandidates2D(down.localX, down.localY, { pointerType });
        }
        if (!candidates.length && (!down || Math.hypot(localX - down.localX, localY - down.localY) > 0.5)) {
          candidates = collectCandidates2D(localX, localY, { pointerType });
        }
        handle2DClick(ev, candidates);
      }
    };
    canvas.addEventListener("pointerup", endPointer);
    canvas.addEventListener("pointercancel", endPointer);
    canvas.addEventListener("pointerleave", () => {
      if (d.dragging || d.pointerDown) return;
      lastPointer = null;
      if (state.hoverId || state.hoverEdge) {
        state.hoverId = null;
        state.hoverEdge = null;
        applyVisuals();
      }
      hidePickTip();
      if (!d.dragging) d.canvas.style.cursor = "grab";
    });
    canvas.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const rect = canvas.getBoundingClientRect();
      const factor = Math.exp(-ev.deltaY * 0.0012);
      zoom2DAt(ev.clientX - rect.left, ev.clientY - rect.top, factor);
      lastInteraction = performance.now();
    }, { passive: false });
  }

  function draw2D() {
    const d = twoD;
    if (!d || !scope) return;
    if (orbit) orbit.dirty = true;
    d.needsRender = false;
    sync2DSize();
    d.needsRender = false;
    const ctx = d.ctx;
    const width = d.width, height = d.height;
    ctx.setTransform(d.dpr, 0, 0, d.dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);
    if (orbit) return;

    if (partitionActive()) {
      draw2DPartitions(ctx);
    }

    const camX = d.cam.x, camY = d.cam.y, scale = d.cam.scale;
    const originX = width * 0.5;
    const originY = twoDCenterY();

    if (state.view === "timeline") {
      const axis = scope.__timelineAxis;
      if (axis && axis.days && axis.days.length) {
        const nowMs = timelineNowMs();
        let lo = 0, hi = axis.days.length;
        while (lo < hi) {
          const mid = (lo + hi) >> 1;
          if (axis.days[mid].ms <= nowMs) lo = mid + 1; else hi = mid;
        }
        const day = axis.days[Math.max(0, lo - 1)];
        const next = axis.days[lo];
        const progress = clamp((nowMs - day.ms) / Math.max(1, (next?.ms ?? (day.ms + DAY_MS)) - day.ms), 0, 1);
        const worldX = state.timeCursor >= 1 ? axis.x1 : day.x0 + (day.x1-day.x0)*progress;
        const x = originX + (worldX-camX)*scale;
        const top = originY + (axis.bandTop-camY)*scale;
        const bottom = originY + (axis.bandBottom-camY)*scale;
        ctx.save();
        ctx.translate(x - 8, (top + bottom) / 2);
        ctx.scale(68, Math.max(1, (bottom - top) * 0.75));
        const beam = ctx.createRadialGradient(0, 0, 0, 0, 0, 1);
        beam.addColorStop(0, "#68e9ff65"); beam.addColorStop(1, "#54dfff00");
        ctx.fillStyle = beam;
        ctx.beginPath(); ctx.arc(0, 0, 1, 0, TAU); ctx.fill();
        ctx.restore();
        const streak = ctx.createLinearGradient(0,top,0,bottom);
        streak.addColorStop(0,"#aeffff00"); streak.addColorStop(0.5,"#aeffffee"); streak.addColorStop(1,"#aeffff00");
        ctx.fillStyle = streak;
        ctx.fillRect(x-1,top,2,bottom-top);
        const axisScreenY = originY + (axis.y - camY) * scale;
        ctx.save();
        glow(ctx, x, axisScreenY, 17, "#85edff");
        ctx.strokeStyle = palette.accent;
        ctx.lineWidth = 1.6;
        ctx.beginPath();ctx.moveTo(originX+(axis.x0-camX)*scale,axisScreenY);ctx.lineTo(x,axisScreenY);ctx.stroke();
        ctx.strokeStyle = palette.muted;
        ctx.lineWidth = 1;
        ctx.globalAlpha = 0.32;
        ctx.beginPath();
        ctx.moveTo(originX + (axis.x0 - camX) * scale, axisScreenY);
        ctx.lineTo(originX + (axis.x1 - camX) * scale, axisScreenY);
        ctx.stroke();
        ctx.globalAlpha = 0.5;
        ctx.beginPath();
        for (const day of axis.days) {
          const px = originX + (day.cx - camX) * scale;
          if (px < -40 || px > width + 40) continue;
          ctx.moveTo(px, axisScreenY);
          ctx.lineTo(px, axisScreenY + 6);
        }
        ctx.stroke();
        ctx.restore();
      }
    }

    const anyHover = !!(state.hoverId || state.hoverEdge);
    const nodeCount = scope.nodes.length;
    const dense = nodeCount > 1200;
    const edgeLod = dense && scale < 0.32;
    ctx.save();
    ctx.lineCap = "round";
    for (const e of state.view === "timeline" ? [] : linksFor2D()) {
      if (!linkVisibleFor(e)) continue;
      const a = e.source, b = e.target;
      if (!a || !b) continue;
      const ax = a.__2x || 0, ay = a.__2y || 0;
      const bx = b.__2x || 0, by = b.__2y || 0;
      if (!Number.isFinite(ax) || !Number.isFinite(bx)
        || !Number.isFinite(ay) || !Number.isFinite(by)) continue;
      const pax = originX + (ax - camX) * scale;
      const pay = originY + (ay - camY) * scale;
      const pbx = originX + (bx - camX) * scale;
      const pby = originY + (by - camY) * scale;
      const active = e.id === state.hoverEdge || e.id === state.selectedEdge
        || a.__vis === "hi" || b.__vis === "hi";
      if (edgeLod && !active) continue;
      const ghost = !active
        && (a.__vis === "ghost" || b.__vis === "ghost" || a.__vis === "dim" || b.__vis === "dim");
      ctx.strokeStyle = active ? palette.accent : (ghost ? mix(palette.muted, palette.bg0, 0.76) : linkColorFor(e));
      ctx.globalAlpha = active ? 0.72 : (ghost ? 0.10 : (anyHover ? 0.28 : 0.23));
      ctx.lineWidth = Math.max(0.5, Math.min(3, linkWidthFor(e) * clamp(scale * 0.85, 0.6, 1.8)));
      const dx = pbx - pax, dy = pby - pay;
      const len = Math.sqrt(dx * dx + dy * dy);
      const ra = nodeScreenRadius2D(a, scale, a.__vis || "normal");
      const rb = nodeScreenRadius2D(b, scale, b.__vis || "normal");
      ctx.beginPath();
      if (len > ra + rb + 1) {
        const ux = dx / len, uy = dy / len;
        ctx.moveTo(pax + ux * ra, pay + uy * ra);
        ctx.lineTo(pbx - ux * rb, pby - uy * rb);
      } else {
        ctx.moveTo(pax, pay);
        ctx.lineTo(pbx, pby);
      }
      ctx.stroke();
    }
    ctx.restore();

    if (state.clusterMode !== "off" && state.view === "galaxy" && scope.__clusters) {
      ctx.save();
      for (const [key, cluster] of scope.__clusters) {
        const center = clusterCenter2D(cluster);
        const px = originX + (center.x - camX) * scale;
        const py = originY + (center.y - camY) * scale;
        const expanded = state.expandedClusters.has(key);
        const r = clusterRadiusWorld2D(cluster) * (expanded ? 0.84 : 1) * scale;
        if (r < 4) continue;
        if (px < -120 || px > width + 120 || py < -120 || py > height + 120) continue;
        const color = typeColor(cluster.type);
        ctx.globalAlpha = expanded ? 0.06 : 0.16;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(px, py, r, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = expanded ? 0.22 : 0.5;
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.2;
        ctx.setLineDash([5, 4]);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      ctx.restore();
    }

    const timeline = state.view === "timeline";
    const haloLod = dense && (scale < 0.5 || timeline && scale < 0.9);
    const nodes = scope.nodes;
    for (const n of nodes) {
      if (isBlocked(n)) { n.__sx = NaN; continue; }
      const wx = n.__2x, wy = n.__2y;
      if (!Number.isFinite(wx) || !Number.isFinite(wy)) { n.__sx = NaN; continue; }
      const px = originX + (wx - camX) * scale;
      const py = originY + (wy - camY) * scale;
      if (px < -120 || px > width + 120 || py < -120 || py > height + 120) {
        n.__sx = NaN;
        continue;
      }
      const vis = n.__vis || "normal";
      const color = nodeColor2D(n);
      const r = nodeScreenRadius2D(n, scale, vis);
      n.__sx = px; n.__sy = py; n.__sr = r;
      if (r < 0.45) continue;
      let alpha = vis === "ghost" ? 0.18 : vis === "dim" ? 0.42 : 0.92;
      if (timeline && vis === "normal") {
        if (n.layer === 2) alpha *= dense ? 0.46 : 0.76;
        if (n.layer === 3 && dense) alpha *= 0.48 + 0.52 * (n.__size - 5) / 3.6;
      }
      ctx.globalAlpha = alpha;
      if (n.layer === 2 && vis !== "ghost" && vis !== "dim" && !haloLod && !timeline) {
        const hr = r * 3.7;
        ctx.drawImage(glowSprite2D(color), px - hr, py - hr, hr * 2, hr * 2);
      }
      if (state.view === "timeline" && n.layer === 3 && n.__timeMs != null
          && timelineNowMs() - n.__timeMs < DAY_MS) glow(ctx, px, py, r * 6.4, "#5adfff");
      if (vis === "hi") {
        ctx.save();
        ctx.shadowColor = color;
        ctx.shadowBlur = 8;
      }
      if (n.layer === 0) {
        ctx.fillStyle = palette.accent;
        ctx.beginPath();
        ctx.arc(px, py, r, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = alpha * 0.55;
        ctx.strokeStyle = palette.accent2;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.arc(px, py, r * 1.75, 0, Math.PI * 2);
        ctx.stroke();
      } else if (n.layer === 1) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(px, py, r * 0.72, 0, Math.PI * 2);
        ctx.fill();
        ctx.globalAlpha = alpha * 0.7;
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.arc(px, py, r * 1.35, 0, Math.PI * 2);
        ctx.stroke();
      } else if (n.layer === 2) {
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(px, py, r, 0, Math.PI * 2);
        ctx.fill();
        if (vis === "hi") {
          ctx.strokeStyle = lighten(color, 0.55);
          ctx.lineWidth = 1.4;
          ctx.stroke();
        }
      } else {
        if (!(haloLod && vis !== "hi")) {
          const halo = nodeGlowProfile2D(n, d, vis);
          if (halo) {
            const sprite = glowSprite2D(color);
            if (sprite) {
              const hr = r * halo.radius;
              ctx.globalAlpha = alpha * halo.alpha;
              ctx.drawImage(sprite, px - hr, py - hr, hr * 2, hr * 2);
              ctx.globalAlpha = alpha;
            }
          }
        }
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(px, py, r, 0, Math.PI * 2);
        ctx.fill();
      }
      if (vis === "hi") ctx.restore();
      if (n.id === state.selectedId) {
        ctx.globalAlpha = 0.9;
        ctx.strokeStyle = palette.accent;
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.arc(px, py, Math.max(4, r + 4), 0, Math.PI * 2);
        ctx.stroke();
      }
    }
    if (state.view === "timeline") {
      const axis = scope.__timelineAxis;
      if (axis && axis.days && axis.days.length) {
        ctx.save();
        ctx.textAlign = "center";
        ctx.textBaseline = "top";
        let lastX = -Infinity;
        let lastFont = "";
        const minGap = 64;
        const axisLabelY = originY + (axis.y + 13 - camY) * scale;
        for (const day of axis.days) {
          const px = originX + (day.cx - camX) * scale;
          if (px < -80 || px > width + 80) continue;
          if (px - lastX < minGap) continue;
          const dayPx = Math.abs(day.x1 - day.x0) * scale;
          const full = dayPx >= 76;
          const text = full ? day.day : day.day.slice(5);
          const font = `${full ? 10 : 9}px system-ui, "Segoe UI", sans-serif`;
          if (font !== lastFont) { ctx.font = font; lastFont = font; }
          const tw = ctx.measureText(text).width;
          ctx.globalAlpha = 0.58;
          ctx.fillStyle = palette.bg0;
          ctx.fillRect(px - tw / 2 - 4, axisLabelY - 1, tw + 8, 14);
          ctx.globalAlpha = 0.88;
          ctx.fillStyle = palette.muted;
          ctx.fillText(text, px, axisLabelY);
          lastX = px;
        }
        ctx.restore();
      }
    }
    ctx.globalAlpha = 1;
  }

  function draw2DPartitions(ctx) {
    const d = twoD;
    if (!d || !scope || !partitionActive()) return;
    if (state.view === "focus" || state.view === "timeline") return;
    const regions = ensurePartitions();
    if (!regions || !regions.length) return;
    const camX = d.cam.x, camY = d.cam.y, scale = d.cam.scale;
    const originX = d.width * 0.5;
    const originY = twoDCenterY();
    for (const region of regions) {
      const x0 = originX + (region.x0 - camX) * scale;
      const y0 = originY + (region.y0 - camY) * scale;
      const x1 = originX + (region.x1 - camX) * scale;
      const y1 = originY + (region.y1 - camY) * scale;
      const x = Math.min(x0, x1);
      const y = Math.min(y0, y1);
      const w = Math.abs(x1 - x0);
      const h = Math.abs(y1 - y0);
      if (x > d.width + 60 || y > d.height + 60 || x + w < -60 || y + h < -60) continue;
      ctx.save();
      ctx.globalAlpha = 0.075;
      ctx.fillStyle = region.color;
      ctx.fillRect(x, y, w, h);
      ctx.globalAlpha = 0.34;
      ctx.strokeStyle = region.color;
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 4]);
      ctx.strokeRect(x, y, w, h);
      ctx.setLineDash([]);
      ctx.restore();
    }
  }

  function selectLabels2D(width, height) {
    const d = twoD;
    if (!d) return [];
    const cam = d.cam;
    const camX = cam.x, camY = cam.y, scale = cam.scale;
    const originX = width * 0.5;
    const originY = twoDCenterY();
    const timeline = state.view === "timeline";
    const zoomFactor = clamp(scale / 0.8, 0.35, 1.5);
    let maxCount = Math.max(8, Math.round(clamp(72 * zoomFactor, 10, 96)));
    if (timeline) maxCount = Math.min(maxCount, 24);
    if (state.clusterMode !== "off" && state.view === "galaxy") maxCount = Math.max(maxCount, 48);
    const candidates = [];
    const seen = new Set();
    const addNode = (n, priority, force = false) => {
      if (!n || seen.has(n.id) || isBlocked(n)) return;
      if (!Number.isFinite(n.__2x) || !Number.isFinite(n.__2y)) return;
      const apparent = baseScale(n) * scale * (n.layer === 0 ? 2.6 : n.layer === 1 ? 1.5 : 1.2);
      if (!force) {
        const minApparent = n.layer === 0 ? 0 : n.layer === 1 ? 0.9 : n.layer === 2 ? 1.35
          : (timeline ? 3.0 : 2.1);
        if (apparent < minApparent) return;
        if (n.layer === 3 && scale < (timeline ? 0.5 : 0.42)) return;
      }
      const sx = originX + (n.__2x - camX) * scale;
      const sy = originY + (n.__2y - camY) * scale;
      if (sx < -100 || sx > width + 100 || sy < -60 || sy > height + 60) return;
      seen.add(n.id);
      const major = n.layer <= 1 || n.id === state.hoverId || n.id === state.selectedId;
      const text = n.layer <= 1 ? nameOf(n) : truncate(nameOf(n), 22);
      const fontSize = n.layer === 0 ? 13 : n.layer === 1 ? 12 : 11;
      const nodeR = nodeScreenRadius2D(n, scale, n.__vis || "normal");
      const lift = n.layer === 0 ? Math.max(14, nodeR + 9)
        : n.layer === 1 ? Math.max(10, nodeR + 7)
        : Math.max(6, nodeR + 5);
      candidates.push({
        id: n.id,
        node: n,
        priority,
        force,
        label: text,
        className: n.layer === 0 ? "root" : (major ? "major" : ""),
        color: state.view === "health" && n.layer === 3 && n.loose ? palette.danger : typeColor(n.type),
        lift,
        boxW: approxLabelWidth(text, fontSize),
        boxH: n.layer === 0 ? 26 : 18,
        anchorX: sx,
        anchorY: sy - lift,
        importance: Number(n.importance) || 0,
      });
    };

    const selectedNode = state.selectedId ? nodeById.get(state.selectedId) : null;
    if (selectedNode) addNode(selectedNode, 100, true);
    const hoverNode = state.hoverId ? nodeById.get(state.hoverId) : null;
    if (hoverNode) addNode(hoverNode, 110, true);
    const activeEdge = edgeById.get(state.hoverEdge || state.selectedEdge || "");
    if (activeEdge) edgeEnds(activeEdge).forEach((n) => addNode(n, 96, true));
    if (hoverNode) {
      let count = 0;
      for (const id of adj.get(hoverNode.id) || []) {
        if (count >= 12) break;
        const nb = nodeById.get(id);
        if (!nb || nb.layer === 1) continue;
        addNode(nb, 82, true);
        count++;
      }
    }
    if (selectedNode) {
      let count = 0;
      for (const id of adj.get(selectedNode.id) || []) {
        if (count >= 8) break;
        addNode(nodeById.get(id), 68, false);
        count++;
      }
    }

    if (state.query) {
      const matches = [...state.matches].map((id) => nodeById.get(id)).filter(Boolean);
      matches.sort((a, b) => a.layer - b.layer || (Number(b.importance) || 0) - (Number(a.importance) || 0));
      for (const n of matches.slice(0, 40)) addNode(n, 90, true);
      for (const n of scope.nodes) if (n.layer <= 1) addNode(n, 55, true);
    } else {
      for (const n of scope.nodes) if (n.layer <= 1) addNode(n, n.layer === 0 ? 72 : 62, true);
      const maxImp = Math.max(1, scope.__maxEntityImp || 0, scope.__maxPointImp || 0);
      const ranked = [];
      for (const n of scope.nodes) {
        if (n.layer < 2 || isBlocked(n)) continue;
        const norm = clamp((Number(n.importance) || 0) / maxImp, 0, 1);
        const degree = Math.min(1, Math.log1p(Number(n.degree) || 0) / 4.5);
        let priority = (n.layer === 2 ? 18 : 5) + norm * 22 + degree * 8;
        if (n.id === state.hoverId || n.id === state.selectedId) priority += 100;
        if (state.matches.has(n.id)) priority += 60;
        ranked.push({ n, priority });
      }
      ranked.sort((a, b) => b.priority - a.priority || String(a.n.id).localeCompare(String(b.n.id)));
      for (const item of ranked.slice(0, 220)) addNode(item.n, item.priority, false);
    }

    const regionBaseNames = new Set();
    if (!state.query && partitionActive() && (state.view === "galaxy" || state.view === "health")) {
      const regions = ensurePartitions() || [];
      for (const region of regions) {
        const p = {
          x: originX + (region.cx - camX) * scale,
          y: originY + (region.cy - camY) * scale,
        };
        if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;
        const rid = "region:" + region.key;
        if (seen.has(rid)) continue;
        seen.add(rid);
        regionBaseNames.add(region.label);
        const text = truncate(region.label, 14) + " · " + region.count;
        candidates.push({
          id: rid,
          regionKey: region.key,
          node: null,
          x: region.cx, y: region.cy,
          priority: 52 + Math.min(8, Math.log2(Math.max(1, region.count)) * 2),
          force: false,
          label: text,
          className: "region",
          color: region.color,
          lift: 0,
          boxW: approxLabelWidth(text, 10),
          boxH: LABEL_GRID_H,
          anchorX: p.x,
          anchorY: p.y,
          importance: region.count,
        });
      }
    }

    if (!state.query && state.view !== "timeline" && state.clusterMode !== "off" && state.view === "galaxy" && scope.__clusters) {
      for (const cluster of scope.__clusters.values()) {
        // 分区布局下分区标签已经标注了同名聚类，避免 cluster 与 region 标签叠影重复。
        if (partitionActive() && regionBaseNames.has(clusterNameOf(cluster))) continue;
        const center = clusterCenter2D(cluster);
        const p = {
          x: originX + (center.x - camX) * scale,
          y: originY + (center.y - camY) * scale,
        };
        if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;
        const cid = "cluster:" + cluster.key;
        if (seen.has(cid)) continue;
        seen.add(cid);
        const expanded = state.expandedClusters.has(cluster.key);
        const text = truncate(clusterNameOf(cluster), 14) + " · " + cluster.count + (expanded ? " · 已展开" : "");
        candidates.push({
          id: cid,
          clusterKey: cluster.key,
          node: null,
          x: center.x, y: center.y,
          priority: 42 + Math.min(20, Math.log2(Math.max(1, cluster.count)) * 4),
          force: false,
          label: text,
          className: "cluster",
          color: typeColor(cluster.type),
          lift: 0,
          boxW: approxLabelWidth(text, 10),
          boxH: LABEL_GRID_H,
          anchorX: p.x,
          anchorY: p.y,
          importance: cluster.imp,
        });
      }
    }

    candidates.sort((a, b) => b.priority - a.priority || b.importance - a.importance || String(a.id).localeCompare(String(b.id)));
    const rows = new Map();
    const occupied = (x, y, w, h) => {
      const c0 = Math.floor((x - w / 2) / LABEL_GRID_W);
      const c1 = Math.floor((x + w / 2) / LABEL_GRID_W);
      const r0 = Math.floor((y - h / 2) / LABEL_GRID_H);
      const r1 = Math.floor((y + h / 2) / LABEL_GRID_H);
      for (let r = r0; r <= r1; r++) {
        const set = rows.get(r);
        if (!set) continue;
        for (let c = c0; c <= c1; c++) if (set.has(c)) return true;
      }
      return false;
    };
    const occupy = (x, y, w, h) => {
      const c0 = Math.floor((x - w / 2) / LABEL_GRID_W);
      const c1 = Math.floor((x + w / 2) / LABEL_GRID_W);
      const r0 = Math.floor((y - h / 2) / LABEL_GRID_H);
      const r1 = Math.floor((y + h / 2) / LABEL_GRID_H);
      for (let r = r0; r <= r1; r++) {
        let set = rows.get(r);
        if (!set) { set = new Set(); rows.set(r, set); }
        for (let c = c0; c <= c1; c++) set.add(c);
      }
    };
    const accepted = [];
    for (const candidate of candidates) {
      const isRegion = candidate.className.indexOf("region") >= 0;
      if (accepted.length >= maxCount && !candidate.force && !isRegion) break;
      if (isRegion) {
        if (candidate.anchorX < 0 || candidate.anchorX > width
          || candidate.anchorY < 0 || candidate.anchorY > height) continue;
        // 每个视口内分区中心标签始终显示，仍占据网格让普通节点标签避让。
        occupy(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH);
        accepted.push(candidate);
        continue;
      }
      if (candidate.anchorX < -80 || candidate.anchorX > width + 80 || candidate.anchorY < -30 || candidate.anchorY > height + 30) continue;
      if (occupied(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH)) continue;
      occupy(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH);
      accepted.push(candidate);
    }
    return accepted;
  }

  function resetLabelPool() {
    acceptedLabels = [];
    labelsDirty = true;
    labelsSig = "";
    labelsBuiltAt = 0;
    if (twoD) {
      twoD.labelsSig = "";
      twoD.labelsCamSig = "";
      twoD.labelsBuiltAt = 0;
    }
    labelPool.forEach((el) => el.remove());
    labelPool.clear();
  }

  function updateLabels2D(force) {
    const d = twoD;
    if (!d || !scope) return;
    if (!state.showLabels) {
      acceptedLabels = [];
      for (const el of labelPool.values()) {
        if (el._shown !== false) { el.classList.remove("show"); el._shown = false; }
      }
      if (labelPool.size) {
        labelPool.forEach((el) => el.remove());
        labelPool.clear();
      }
      return;
    }
    const now = performance.now();
    const cam = d.cam;
    const camSig = [
      Math.round(cam.x / 6), Math.round(cam.y / 6), Math.round(cam.scale * 60),
    ].join("|");
    const rebuildByTime = now - d.labelsBuiltAt > 320;
    if (force || labelsDirty || rebuildByTime || camSig !== d.labelsCamSig) {
      let sig = d.labelsSig;
      if (force || labelsDirty || rebuildByTime || !sig) {
        sig = [
          scopeToken, state.view, state.query, state.hoverId || "", state.hoverEdge || "",
          state.selectedId || "", state.selectedEdge || "", state.recentDays,
          [...state.typeFilters].sort().join(","), state.clusterMode || "off",
          state.focusHops || "1", state.layoutMode || "force",
          [...state.expandedClusters].sort().join(","),
          scope.overview ? (scope.overview.collapsedNodes || 0) : "",
          scope.__partitionSig || "",
        ].join("|");
      }
      labelsDirty = false;
      d.labelsBuiltAt = now;
      d.labelsSig = sig;
      d.labelsCamSig = camSig;
      acceptedLabels = selectLabels2D(d.width, d.height);
    }
    const camX = cam.x, camY = cam.y, scale = cam.scale;
    const originX = d.width * 0.5;
    const originY = twoDCenterY();
    const keep = new Set();
    for (const item of acceptedLabels) {
      const n = item.node;
      if (state.view === "timeline" && n && (n.layer === 0 || isBlocked(n))) continue;
      let wx, wy;
      if (n) {
        wx = n.__2x || 0;
        wy = n.__2y || 0;
      } else if (item.clusterKey && scope.__clusters) {
        const center = clusterCenter2D(scope.__clusters.get(item.clusterKey));
        wx = center.x; wy = center.y;
      } else {
        wx = item.x || 0; wy = item.y || 0;
      }
      let sx, sy;
      if (item.fixedScreen) {
        sx = item.anchorX; sy = item.anchorY;
      } else {
        sx = originX + (wx - camX) * scale;
        sy = originY + (wy - camY) * scale - (n ? item.lift : 0);
      }
      const itemCls = item.className || "";
      if (itemCls.indexOf("region") >= 0 || itemCls.indexOf("cluster") >= 0) {
        if (sx < 0 || sx > d.width || sy < 0 || sy > d.height) continue;
      }
      let el = labelPool.get(item.id);
      if (!el) {
        el = document.createElement("div");
        el.className = "g-label";
        el.innerHTML = '<i></i><span class="txt"></span>';
        el._txt = el.querySelector(".txt");
        el._dot = el.querySelector("i");
        el._label = "";
        el._color = "";
        el._z = "";
        el._cls = "";
        el._tf = "";
        el._shown = false;
        labelsLayer.appendChild(el);
        labelPool.set(item.id, el);
      }
      keep.add(item.id);
      if (!el._shown) { el.classList.add("show"); el._shown = true; }
      const cls = (itemCls.indexOf("root") >= 0 ? "r" : "")
        + (itemCls.indexOf("major") >= 0 ? "m" : "")
        + (itemCls.indexOf("cluster") >= 0 ? "c" : "")
        + (itemCls.indexOf("region") >= 0 ? "g" : "");
      if (el._cls !== cls) {
        el._cls = cls;
        el.classList.toggle("root", cls.indexOf("r") >= 0);
        el.classList.toggle("major", cls.indexOf("m") >= 0);
        el.classList.toggle("cluster", cls.indexOf("c") >= 0);
        el.classList.toggle("region", cls.indexOf("g") >= 0);
      }
      const zOrder = item.priority >= 95 || itemCls.indexOf("root") >= 0 ? "4"
        : itemCls.indexOf("region") >= 0 ? "3" : itemCls.indexOf("cluster") >= 0 ? "0" : "2";
      if (el._z !== zOrder) { el._z = zOrder; el.style.zIndex = zOrder; }
      if (el._label !== item.label) {
        el._label = item.label;
        el._txt.textContent = item.label;
      }
      if (el._color !== item.color) {
        el._color = item.color;
        el._dot.style.setProperty("--c", item.color);
      }
      if (n?.id === state.selectedId && state.view === "timeline" && sx >= 0 && sx <= d.width) {
        const margin = Math.min(d.width / 2, item.boxW / 2 + 20);
        sx = clamp(sx, margin, d.width - margin);
      }
      const tf = `translate(${sx.toFixed(1)}px, ${sy.toFixed(1)}px) translate(-50%, -50%)`;
      if (el._tf !== tf) { el._tf = tf; el.style.transform = tf; }
    }
    for (const [id, el] of labelPool) {
      if (!keep.has(id) && el._shown !== false) {
        el.classList.remove("show");
        el._shown = false;
      }
    }
    for (const [id, el] of labelPool) {
      const structural = id.indexOf("region:") === 0 || id.indexOf("cluster:") === 0;
      if (!keep.has(id) && (structural || labelPool.size > 420)) {
        el.remove();
        labelPool.delete(id);
      }
    }
  }

  function update2DFrame(now) {
    const d = twoD;
    if (!d || !scope) return false;
    let active = false;
    if (update2DCameraAnim(now)) active = true;
    if (d.simActive) {
      tick2DSimulation();
      active = active || d.simActive;
    }
    if (d.needsRender || active) {
      draw2D();
      updateLabels();
      if (state.view === "focus") updateFocusGuide();
    }
    if (orbit && (orbit.intro || orbit.flash || orbit.dirty || active)) {
      if (drawOrbit(now)) active = true;
    }
    if (active && !orbit && state.view !== "timeline") updateRenderStatus();
    return active;
  }

  function dispose3DResources() {
    cameraFlight = null;
    disposePartitionObjects();
    if (axisGroup) disposeAxis();
    for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
    if (clusterRoot && clusterRoot.parent) clusterRoot.parent.remove(clusterRoot);
    clusterRoot = null;
    try { disposeMaterials(); } catch (_) { /* ignore */ }
    for (const key of Object.keys(GEO)) {
      try { if (GEO[key] && GEO[key].dispose) GEO[key].dispose(); } catch (_) { /* ignore */ }
      delete GEO[key];
    }
    if (TEX.glow) {
      try { TEX.glow.dispose(); } catch (_) { /* ignore */ }
      TEX.glow = null;
    }
    MAT = {};
    if (graph) {
      try { if (graph._destructor) graph._destructor(); } catch (_) { /* ignore */ }
      try {
        const renderer = graph.renderer && graph.renderer();
        if (renderer) {
          if (renderer.forceContextLoss) renderer.forceContextLoss();
          if (renderer.dispose) renderer.dispose();
        }
      } catch (_) { /* ignore */ }
    }
    graph = null;
    objects.clear();
    const host = $("graph");
    if (host) {
      host.innerHTML = "";
      host.hidden = true;
    }
  }

  function ensure3DGraph() {
    const host = $("graph");
    if (host) host.hidden = false;
    if (graph) return graph;
    if (!vendorReady()) throw new Error("3D 引擎尚未加载");
    if (!GEO.sphere) buildGeometry();
    if (!TEX.glow || !MAT.rootCore) buildMaterials();
    objects.clear();
    createGraph();
    syncGraphSize();
    return graph;
  }

  /* ------------------------------------------------------------------ *
   * graph
   * ------------------------------------------------------------------ */

  function createGraph() {
    graph = ForceGraph3D()($("graph"))
      .backgroundColor("rgba(0,0,0,0)")
      .showNavInfo(false)
      .nodeThreeObject(nodeThreeObject)
      .nodeThreeObjectExtend(false)
      .nodeLabel(() => "")
      .linkColor(linkColorFor)
      .linkWidth(linkWidthFor)
      .linkVisibility(linkVisibleFor)
      .linkOpacity(0.16)
      .linkDirectionalParticles(0)
      .enablePointerInteraction(false)
      .enableNodeDrag(false)
      .d3AlphaDecay(0.03)
      .cooldownTicks(220)
      .warmupTicks(40)
      // Hover and click are handled from projected screen coordinates below;
      // the renderer's own raycast only hits the solid core and misses edges.
      .onBackgroundClick(() => {})
      .onEngineStop(() => {
        if (firstFrameMs == null && scope) firstFrameMs = performance.now() - navStart;
      });

    const renderer = graph.renderer();
    if (renderer) {
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.setClearColor(0x000000, 0);
    }
    const camera = graph.camera();
    if (camera) {
      camera.fov = 50;
      camera.far = 10000;
      camera.updateProjectionMatrix();
    }
    spinning = true;
    lastInteraction = performance.now();
  }

  function endNode(value) {
    return value && typeof value === "object" ? value : nodeById.get(value);
  }
  function endId(value) {
    return value && typeof value === "object" ? value.id : value;
  }

  function linkActive(link) {
    const a = endNode(link.source), b = endNode(link.target);
    return (a && a.__vis === "hi") || (b && b.__vis === "hi");
  }

  function edgeWeight(edge) {
    if (typeof edge.weight === "number" && edge.weight > 0) return edge.weight;
    if (edge.kind === "relation") return 2.5;
    if (edge.kind === "mention") return 1.0;
    if (edge.kind === "loose") return 0.9;
    return 0.3;
  }

  // Keep only the strongest top-K edges per endpoint (both ends must accept
  // the edge) above the configured score threshold. Leaf points therefore only
  // keep the hub's preferred evidence while every node stays legible.
  function rebuildPrunedEdges() {
    if (!scope) return;
    const pruned = new Set();
    scope.__prunedEdgeIds = pruned;
    scope.__prunedLinks = [];
    const accepted = new Map();
    if (state.edgeMode !== "none") {
      if (state.edgeMode === "all") {
        for (const edge of scope.edges) pruned.add(edge.id);
      } else {
        const limit = Math.max(1, Number(state.edgeK) || DEFAULT_EDGE_K);
        const threshold = Number(state.edgeThreshold);
        const minScore = Number.isFinite(threshold) ? threshold : DEFAULT_EDGE_THRESHOLD;
        const byNode = new Map();
        const push = (nodeId, edge) => {
          let list = byNode.get(nodeId);
          if (!list) { list = []; byNode.set(nodeId, list); }
          list.push(edge);
        };
        for (const edge of scope.edges) {
          if (edgeWeight(edge) < minScore) continue;
          const s = endId(edge.source), t = endId(edge.target);
          if (!nodeById.has(s) || !nodeById.has(t)) continue;
          push(s, edge);
          push(t, edge);
        }
        for (const [nodeId, list] of byNode) {
          list.sort((a, b) => edgeWeight(b) - edgeWeight(a) || String(a.id).localeCompare(String(b.id)));
          accepted.set(nodeId, new Set(list.slice(0, limit).map((edge) => edge.id)));
        }
        for (const edge of scope.edges) {
          if (edgeWeight(edge) < minScore) continue;
          const s = endId(edge.source), t = endId(edge.target);
          const left = accepted.get(s), right = accepted.get(t);
          if (left && right && left.has(edge.id) && right.has(edge.id)) pruned.add(edge.id);
        }
        if (state.clusterMode !== "off" && state.expandedClusters.size) {
          for (const edge of scope.edges) {
            if (pruned.has(edge.id)) continue;
            const a = nodeById.get(endId(edge.source)), b = nodeById.get(endId(edge.target));
            if (!a || !b || a.layer < 2 || b.layer < 2) continue;
            const ka = clusterKeyOf(a);
            if (ka && ka === clusterKeyOf(b) && state.expandedClusters.has(ka)) pruned.add(edge.id);
          }
        }
      }
    }
    // 2D rendering / layout iterates this compact wrapper list instead of all
    // edges, and the cached node references avoid two Map lookups per edge per frame.
    const links = [];
    for (const edge of scope.edges) {
      if (!pruned.has(edge.id)) continue;
      const a = nodeById.get(endId(edge.source));
      const b = nodeById.get(endId(edge.target));
      if (!a || !b) continue;
      links.push(Object.assign({}, edge, { source: a, target: b, __edge: edge }));
    }
    scope.__prunedLinks = links;
    scope.__links2DKey = "";
    scope.__links2DCache = links;
  }

  // Hover/selected edges stay visible even when the edge policy pruned them.
  function linksFor2D() {
    if (!scope) return [];
    const key = (state.hoverEdge || "") + "|" + (state.selectedEdge || "");
    if (scope.__links2DKey === key && scope.__links2DCache) return scope.__links2DCache;
    const base = scope.__prunedLinks || [];
    const active = [];
    for (const id of [state.hoverEdge, state.selectedEdge]) {
      if (!id || (scope.__prunedEdgeIds && scope.__prunedEdgeIds.has(id))) continue;
      const edge = edgeById.get(id);
      if (!edge) continue;
      const a = nodeById.get(endId(edge.source));
      const b = nodeById.get(endId(edge.target));
      if (!a || !b) continue;
      active.push(Object.assign({}, edge, { source: a, target: b, __edge: edge }));
    }
    const out = active.length ? base.concat(active) : base;
    scope.__links2DKey = key;
    scope.__links2DCache = out;
    return out;
  }

  function renderLinksForScope() {
    const ids = (scope && scope.__prunedEdgeIds) || new Set();
    const links = [];
    for (const edge of scope ? scope.edges : []) {
      if (!ids.has(edge.id)) continue;
      links.push(Object.assign({}, edge, {
        source: endId(edge.source),
        target: endId(edge.target),
      }));
    }
    return links;
  }

  function applyEdgePolicy() {
    if (!scope) return;
    rebuildPrunedEdges();
    labelsDirty = true;
    if (is2DMode() || !graph) {
      schedule2DRender();
      applyVisuals();
      updateRenderStatus();
      return;
    }
    graph.graphData({ nodes: scope.nodes, links: renderLinksForScope() });
    setupGalaxyForces();
    if (state.view === "galaxy" || state.view === "health") {
      graph.cooldownTicks(90);
      graph.d3ReheatSimulation();
    } else {
      graph.cooldownTicks(1);
      graph.d3ReheatSimulation();
    }
    labelsDirty = true;
    applyVisuals();
    updateRenderStatus();
  }

  function linkColorFor(link) {
    const a = endNode(link.source), b = endNode(link.target);
    if (!a || !b) return mix(palette.muted, palette.bg0, 0.9);
    if (link.id && (link.id === state.hoverEdge || link.id === state.selectedEdge)) {
      return palette.accent;
    }
    const active = linkActive(link);
    const far = state.lod && !active;
    if (link.kind === "layer") {
      if (far) return mix(palette.accent, palette.bg0, 0.96);
      return active ? mix(palette.accent, palette.bg0, 0.4) : mix(palette.accent, palette.bg0, 0.86);
    }
    // Relation edges are the archive-to-archive network; they stand out from
    // the tree so the focus view reads as a social graph.
    if (link.kind === "relation") {
      if (far) return mix(palette.accent, palette.bg0, 0.94);
      return active ? palette.accent : mix(palette.accent, palette.bg0, 0.42);
    }
    if (state.view === "health") {
      if (a.loose || b.loose) {
        if (far) return mix(palette.danger, palette.bg0, 0.95);
        return active ? mix(palette.danger, palette.bg0, 0.42) : mix(palette.danger, palette.bg0, 0.9);
      }
      return active ? mix(palette.warn, palette.bg0, 0.55) : mix(palette.muted, palette.bg0, 0.93);
    }
    const c = typeColor(a.type);
    if (far) return mix(c, palette.bg0, 0.97);
    if (active) return mix(c, palette.bg0, 0.5);
    return mix(c, palette.bg0, 0.92);
  }

  function linkWidthFor(link) {
    if (!is2DMode() && link.id !== state.hoverEdge && link.id !== state.selectedEdge) return 0;
    if (link.id && (link.id === state.hoverEdge || link.id === state.selectedEdge)) return 3.2;
    const active = linkActive(link);
    const far = state.lod && !active;
    if (link.kind === "layer") return active ? 1.15 : (far ? 0.3 : 0.45);
    if (link.kind === "relation") return active ? 2.6 : (far ? 0.75 : 1.05);
    return active ? 1.8 : (far ? 0.35 : 0.5);
  }

  function linkVisibleFor(link) {
    if (orbit) return false;
    if (state.view === "timeline") return false;
    const selected = link.id && (link.id === state.hoverEdge || link.id === state.selectedEdge);
    if (selected) return true;
    if (state.edgeMode === "none") return false;
    if (scope && scope.__prunedEdgeIds && !scope.__prunedEdgeIds.has(link.id)) return false;
    const a = endNode(link.source), b = endNode(link.target);
    if (!a || !b) return true;
    if (isBlocked(a) || isBlocked(b)) return false;
    if (state.view === "focus") {
      const hopLimit = focusHopLimit();
      return (a.__hop != null && a.__hop <= hopLimit) || (b.__hop != null && b.__hop <= hopLimit);
    }
    if (scope && scope.__subgraphActive) {
      const s = endId(link.source), t = endId(link.target);
      return scope.__subgraphIds.has(s) && scope.__subgraphIds.has(t);
    }
    if (state.query) {
      return a.__vis === "hi" || b.__vis === "hi";
    }
    if (state.hoverId || state.hoverEdge) {
      return a.__vis === "hi" || b.__vis === "hi" || a.__vis === "normal" || b.__vis === "normal";
    }
    if (state.lod) return linkActive(link);
    return true;
  }

  function scheduleLinkRefresh() {
    if (is2DMode()) {
      schedule2DRender();
      return;
    }
    if (linkQueued || !graph) return;
    linkQueued = true;
    requestAnimationFrame(() => {
      linkQueued = false;
      if (!graph) return;
      graph.linkColor(linkColorFor);
      graph.linkWidth(linkWidthFor);
      graph.linkVisibility(linkVisibleFor);
      updateRenderStatus();
    });
  }

  function updateRenderStatus() {
    const el = $("renderStatus");
    if (!el || !scope) return;
    if (orbit) { el.textContent = $("sceneCount").textContent; return; }
    let visibleNodes = 0;
    for (const n of scope.nodes) {
      if (!isBlocked(n)) visibleNodes++;
    }
    let visibleEdges = 0;
    if (state.view === "timeline") {
      el.textContent = `已点亮 ${visibleNodes}/${scope.nodes.length} 个节点`;
      return;
    }
    if (is2DMode()) {
      for (const l of scope.__prunedLinks || []) {
        const a = l.source, b = l.target;
        if (a && b && !isBlocked(a) && !isBlocked(b)) visibleEdges++;
      }
    } else {
      for (const e of scope.edges) {
        if (scope.__prunedEdgeIds && !scope.__prunedEdgeIds.has(e.id)) continue;
        const a = nodeById.get(endId(e.source)), b = nodeById.get(endId(e.target));
        if (!a || !b) continue;
        if (isBlocked(a) || isBlocked(b)) continue;
        visibleEdges++;
      }
    }
    const totalNodes = scope.overview ? scope.overview.totalNodes : scope.nodes.length;
    const clusterInfo = state.clusterMode !== "off" && scope.__clusters ? ` · 簇 ${scope.__clusters.size}` : "";
    el.textContent = `节点 ${visibleNodes}/${totalNodes} · 边 ${visibleEdges}/${scope.edges.length}${clusterInfo}`;
  }

  /* ------------------------------------------------------------------ *
   * scope loading & layout
   * ------------------------------------------------------------------ */

  function initTime() {
    const days = (scope.stats.days || []).slice();
    let times = days.map(parseDay).filter((t) => t != null);
    let min = times.length ? Math.min(...times) : Date.now() - 86400000 * 2;
    let max = times.length ? Math.max(...times) : Date.now();
    if (max === min) max = min + 86400000;
    scope.__minMs = min;
    scope.__maxMs = max;
    scope.__wholeDays = true;

    for (const n of scope.nodes) {
      if (n.layer === 0) { n.__timeMs = null; n.__latestMs = null; continue; }
      const byDay = parseDay(n.day);
      const byTs = n.ts ? Date.parse(n.ts) : null;
      const own = byDay != null ? byDay : (Number.isFinite(byTs) ? byTs : null);
      n.__timeMs = own;
      if (own != null && own % DAY_MS !== 0) scope.__wholeDays = false;
      n.__latestMs = own;
    }
    for (const n of scope.nodes) {
      if (n.layer !== 2) continue;
      const pts = [...(adj.get(n.id) || [])]
        .map((id) => nodeById.get(id))
        .filter((x) => x && x.layer === 3 && x.__timeMs != null);
      if (pts.length) {
        const times = pts.map((p) => p.__timeMs);
        n.__timeMs = Math.min(...times);
        const latest = Math.max(...times);
        n.__latestMs = n.__latestMs != null ? Math.max(n.__latestMs, latest) : latest;
      }
    }
    for (const n of scope.nodes) {
      if (n.layer !== 1) continue;
      const kids = [...(adj.get(n.id) || [])]
        .map((id) => nodeById.get(id))
        .filter((x) => x && x.layer === 2 && x.__timeMs != null);
      if (kids.length) {
        const times = kids.map((p) => p.__timeMs);
        n.__timeMs = Math.min(...times);
        const latest = Math.max(...kids.map((p) => p.__latestMs != null ? p.__latestMs : p.__timeMs));
        n.__latestMs = n.__latestMs != null ? Math.max(n.__latestMs, latest) : latest;
      }
    }
  }

  function buildAdjacency() {
    adj = new Map();
    hopAdj = new Map();
    for (const n of scope.nodes) {
      adj.set(n.id, new Set());
      hopAdj.set(n.id, new Set());
    }
    for (const e of scope.edges) {
      const s = endId(e.source), t = endId(e.target);
      if (adj.has(s) && adj.has(t)) {
        adj.get(s).add(t);
        adj.get(t).add(s);
        // Focus hops follow evidence (mentions) and explicit relations only.
        // The type ring links every archive to its type hub; counting those
        // would make one hop reach the whole type and turn focus into a star.
        if (e.kind !== "layer" && e.kind !== "loose") {
          hopAdj.get(s).add(t);
          hopAdj.get(t).add(s);
        }
      }
    }
  }

  function readStore(key) {
    try { return localStorage.getItem(key); } catch (_) { return null; }
  }
  function writeStore(key, value) {
    try {
      if (value == null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (_) { /* private mode */ }
  }

  function catalogEntry(id) {
    return catalog.find((s) => s.id === id || (Array.isArray(s.aliases) && s.aliases.includes(id))) || null;
  }
  function labelOf(id) {
    const entry = catalogEntry(id);
    return entry ? (entry.label || entry.id) : (id || "选择群");
  }

  function trimScopeCache(keepKey) {
    // Keep a handful of recently opened galaxies (both overview and full).
    if (scopeCache.size <= 8) return;
    for (const key of scopeCache.keys()) {
      if (key !== keepKey) { scopeCache.delete(key); break; }
    }
  }

  async function loadScope(id, keepView, pushHistory, opts = {}) {
    if (!id) return false;
    const token = ++scopeToken;
    if (state.loadingFull) {
      stopFullLoadTicker(performance.now());
      state.fullLoadMs = null;
      updateOverviewBar();
    }
    const mode = opts.mode || "overview";
    const cacheKey = scopeCacheKey(id, mode);
    const cached = scopeCache.get(cacheKey);
    if (!cached) {
      scopeLoading = id;
      updateScopeTrigger();
    }
    let payload;
    try {
      payload = cached || await fetchScopePayload(id, mode, opts);
    } catch (error) {
      if (token !== scopeToken) return false;
      scopeLoading = null;
      updateScopeTrigger();
      showToast("加载失败：" + (error && error.message ? error.message : error));
      return false;
    }
    if (token !== scopeToken) return false;
    const next = payload.scopes && payload.scopes[0];
    scopeLoading = null;
    if (!next) {
      updateScopeTrigger();
      showToast("这个群还没有记忆数据");
      return false;
    }
    if (!cached) {
      scopeCache.set(cacheKey, payload);
      trimScopeCache(cacheKey);
    }
    state.dataMode = mode;
    state.fullLoadMs = null;
    applyScope(next, keepView, opts.applyOpts || {});
    syncScopeURL(id, pushHistory);
    writeStore(SCOPE_KEY, id);
    updateScopeTrigger();
    return true;
  }

  function syncScopeURL(id, push) {
    $("backToAdmin").href = "./index.html" + (id ? "?scope=" + encodeURIComponent(id) : "");
    try {
      const url = new URL(location.href);
      if (id) url.searchParams.set("scope", id);
      else url.searchParams.delete("scope");
      const next = url.pathname + url.search + url.hash;
      if (push) history.pushState({ scope: id }, "", next);
      else history.replaceState({ scope: id }, "", next);
    } catch (_) { /* ignore */ }
  }

  function trimToMaxPoints(graph) {
    if (!graph || !Array.isArray(graph.nodes)) return graph;
    const cap = Math.max(50, Number(state.maxPoints) || DEFAULT_MAX_POINTS);
    if (graph.nodes.length <= cap) return graph;
    const hubs = graph.nodes.filter((n) => n.layer <= 1);
    const rest = graph.nodes.filter((n) => n.layer > 1)
      .sort((a, b) => (Number(b.importance) || 0) - (Number(a.importance) || 0)
        || String(a.id).localeCompare(String(b.id)));
    const keep = new Set(hubs.map((n) => n.id));
    for (const n of rest) {
      if (keep.size >= cap) break;
      keep.add(n.id);
    }
    const nodes = graph.nodes.filter((n) => keep.has(n.id));
    const edges = (graph.edges || []).filter((e) => keep.has(endId(e.source)) && keep.has(endId(e.target)));
    const overview = Object.assign({}, graph.overview || {}, {
      active: true,
      limit: cap,
      totalNodes: graph.nodes.length,
      visibleNodes: nodes.length,
      collapsedNodes: graph.nodes.length - nodes.length,
      totalEdges: (graph.edges || []).length,
      visibleEdges: edges.length,
      maxPointsApplied: true,
    });
    return Object.assign({}, graph, { nodes, edges, overview });
  }

  function updateOverviewBar() {
    const bar = $("overviewBar");
    if (!bar) return;
    if (!scope) {
      bar.hidden = true;
      updateToolsToggle();
      syncChromeHeight();
      return;
    }
    bar.hidden = false;
    const textEl = $("overviewText");
    const loadBtn = $("loadFullBtn");
    const backBtn = $("backOverviewBtn");
    if (state.loadingFull) {
      const seconds = ((state.fullLoadMs || 0) / 1000).toFixed(1);
      textEl.innerHTML = `正在加载完整图谱… 已用 <b>${seconds}s</b>`;
      loadBtn.hidden = true;
      backBtn.hidden = true;
      bar.classList.remove("full");
      updateToolsToggle();
      syncChromeHeight();
      return;
    }
    const ov = scope.overview;
    if (ov && state.dataMode === "overview") {
      const total = ov.totalNodes != null ? ov.totalNodes : scope.nodes.length;
      const visible = ov.visibleNodes != null ? ov.visibleNodes : scope.nodes.length;
      const collapsed = ov.collapsedNodes != null ? ov.collapsedNodes : Math.max(0, total - visible);
      const edges = ov.totalEdges != null ? ov.totalEdges : scope.edges.length;
      const truncated = ov.maxPointsApplied ? "（已达 maxPoints 上限）" : "";
      textEl.innerHTML = `当前为概览，已折叠 <b>${collapsed}</b> 个节点${truncated}（显示 ${visible} / ${total}，${edges} 条边）`;
      loadBtn.hidden = collapsed === 0 && total === visible;
      loadBtn.disabled = false;
      loadBtn.textContent = "加载完整图谱";
      backBtn.hidden = true;
      bar.classList.remove("full");
    } else {
      const elapsed = state.fullLoadMs != null ? `（加载 ${(state.fullLoadMs / 1000).toFixed(1)}s）` : "";
      const name = ov?.maxPointsApplied ? "已达 maxPoints 上限" : "完整图谱";
      textEl.innerHTML = `${name} · <b>${scope.nodes.length}</b> 个节点 / <b>${scope.edges.length}</b> 条边${elapsed}`;
      loadBtn.hidden = true;
      backBtn.hidden = false;
      bar.classList.add("full");
    }
    updateToolsToggle();
    syncChromeHeight();
  }

  function startFullLoadTicker() {
    state.loadingFull = true;
    state.fullLoadMs = 0;
    const started = performance.now();
    updateOverviewBar();
    clearInterval(fullLoadTimer);
    fullLoadTimer = setInterval(() => {
      state.fullLoadMs = performance.now() - started;
      updateOverviewBar();
    }, 100);
    return started;
  }

  function stopFullLoadTicker(started) {
    clearInterval(fullLoadTimer);
    fullLoadTimer = 0;
    const elapsed = performance.now() - started;
    state.loadingFull = false;
    state.fullLoadMs = elapsed;
    return elapsed;
  }

  async function loadFullGraph(opts = {}) {
    if (!scope) return false;
    if (scopeLoading || state.loadingFull) return false;
    const expected = scopeToken;
    const scopeId = scope.id;
    if (!opts.auto) {
      const totalNodes = scope.overview ? (scope.overview.totalNodes || scope.nodes.length) : scope.nodes.length;
      const totalEdges = scope.overview ? (scope.overview.totalEdges || scope.edges.length) : scope.edges.length;
      const ok = await confirmDialog(
        "加载完整图谱",
        `完整图谱共有 ${totalNodes} 个节点、${totalEdges} 条边。\n加载与布局可能较慢，是否继续？`,
        "加载完整图谱"
      );
      if (!ok) return false;
    }
    if (scopeToken !== expected || scopeLoading || state.loadingFull || scope?.id !== scopeId) return false;
    const token = ++scopeToken;
    const cacheKey = scopeCacheKey(scopeId, "full");
    const cached = scopeCache.get(cacheKey);
    const started = startFullLoadTicker();
    try {
      const payload = cached || await fetchScopePayload(scopeId, "full");
      if (!alive || token !== scopeToken || scope?.id !== scopeId) return false;
      if (!cached) {
        scopeCache.set(cacheKey, payload);
        trimScopeCache(cacheKey);
      }
      const elapsed = stopFullLoadTicker(started);
      state.fullLoadMs = elapsed;
      const next = payload.scopes && payload.scopes[0];
      if (!next) {
        showToast("没有可加载的图谱数据");
        updateOverviewBar();
        return false;
      }
      state.dataMode = "full";
      applyScope(next, true, { preserve: true, fast: true });
      updateOverviewBar();
      showToast(cached ? "已从缓存打开完整图谱" : `完整图谱已加载（${(elapsed / 1000).toFixed(1)}s）`);
      return true;
    } catch (error) {
      if (token !== scopeToken) return false;
      stopFullLoadTicker(started);
      state.fullLoadMs = null;
      updateOverviewBar();
      showToast("加载完整图谱失败：" + (error && error.message ? error.message : error));
      return false;
    }
  }

  async function switchToOverview() {
    if (!scope || scopeLoading || state.loadingFull) return false;
    const token = ++scopeToken;
    const scopeId = scope.id;
    const cacheKey = scopeCacheKey(scopeId, "overview");
    const cached = scopeCache.get(cacheKey);
    try {
      const payload = cached || await fetchScopePayload(scopeId, "overview");
      if (!alive || token !== scopeToken || scope?.id !== scopeId) return false;
      if (!cached) {
        scopeCache.set(cacheKey, payload);
        trimScopeCache(cacheKey);
      }
      const next = payload.scopes && payload.scopes[0];
      if (!next) return false;
      state.dataMode = "overview";
      state.fullLoadMs = null;
      applyScope(next, true, { preserve: true, fast: true });
      updateOverviewBar();
      showToast("已切回概览");
      return true;
    } catch (error) {
      if (token !== scopeToken) return false;
      showToast("切回概览失败：" + (error && error.message ? error.message : error));
      return false;
    }
  }

  function focusHopLimit() {
    if (state.focusHops === "all") return 99;
    return Math.max(1, Number(state.focusHops) || 1);
  }

  function updateFocusControls() {
    const exitBtn = $("focusExitBtn");
    const active = !!(scope && (state.subgraphCenter || (state.view === "focus" && state.selectedId)));
    if (exitBtn) exitBtn.hidden = !active;
    const topExit = $("focusExitTopBtn");
    if (topExit) topExit.hidden = !(active && state.toolsCollapsed);
    const hopSelect = $("hopSelect");
    if (hopSelect) hopSelect.value = state.focusHops;
  }

  function applyScope(next, keepView, opts = {}) {
    const preserve = !!opts.preserve;
    const fast = !!opts.fast;
    if (!preserve) {
      foldedForTools = false;
      galaxyReturn = null;
      drawer.classList.remove("folded");
      $("sheetToggle").setAttribute("aria-expanded", "true");
      $("sheetToggle").textContent = "收起详情";
    }
    hideOrbit();
    disposeStarBatches();
    next = trimToMaxPoints(next);
    const previous = preserve ? {
      selectedId: state.selectedId,
      selectedEdge: state.selectedEdge,
      query: state.query,
      typeFilters: new Set(state.typeFilters),
      timeCursor: state.timeCursor,
      playing: state.playing,
      subgraphCenter: state.subgraphCenter,
      inboxHidden: new Set(state.inboxHidden),
    } : null;
    scope = next;
    state.scopeId = next.id;
    state.overview = next.overview || null;
    if (!keepView) {
      state.view = "galaxy";
      if (graph?.camera().view?.enabled) graph.camera().clearViewOffset();
      if (axisGroup) axisGroup.visible = false;
    }
    state.hoverId = null;
    state.hoverEdge = null;
    scope.__clusters = null;
    scope.__hubIds = null;
    clustersDirty = true;
    for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
    if (preserve) {
      state.selectedId = previous.selectedId;
      state.selectedEdge = previous.selectedEdge;
      state.query = previous.query;
      state.typeFilters = previous.typeFilters;
      state.timeCursor = previous.timeCursor;
      state.playing = previous.playing;
      state.subgraphCenter = previous.subgraphCenter;
      state.inboxHidden = previous.inboxHidden;
    } else {
      state.selectedId = null;
      state.selectedEdge = null;
      state.query = "";
      state.matches = new Set();
      state.typeFilters = new Set(TYPES);
      state.timeCursor = 1;
      state.playing = false;
      state.inboxHidden = new Set();
      state.subgraphCenter = null;
      state.fullLoadMs = null;
      state.expandedClusters = new Set();
      searchInput.value = "";
      searchHits.textContent = "";
      drawer.classList.remove("open");
    }
    closePickMenu();
    hidePickTip();
    closePicker();

    scope.__layout2DKey = "";
    scope.__partitions = null;
    scope.__partitionSig = "";
    scope.__timelineAxis = null;
    nodeById = new Map(scope.nodes.map((n) => [n.id, n]));
    edgeById = new Map(scope.edges.map((e) => [e.id, e]));
    let maxEntityImp = 0, maxPointImp = 0;
    for (const n of scope.nodes) {
      n.__vis = "normal";
      n.__hop = null;
      n.__hiddenTime = false;
      n.__lod = "mid";
      if (n.layer === 2) maxEntityImp = Math.max(maxEntityImp, Number(n.importance) || 0);
      else if (n.layer === 3) maxPointImp = Math.max(maxPointImp, Number(n.importance) || 0);
    }
    scope.__maxEntityImp = maxEntityImp || 1;
    scope.__maxPointImp = maxPointImp || 1;
    for (const n of scope.nodes) {
      if (n.layer === 2) {
        const t = clamp((Number(n.importance) || 0) / scope.__maxEntityImp, 0, 1);
        n.__size = 2.3 + 2.4 * Math.sqrt(t);
      } else if (n.layer === 3) {
        const t = clamp((Number(n.importance) || 0) / scope.__maxPointImp, 0, 1);
        n.__size = 5.0 + 3.6 * Math.sqrt(t);
      }
    }
    buildAdjacency();
    initTime();
    if (preserve) {
      if (state.query) {
        state.matches = new Set();
        for (const n of scope.nodes) {
          if (textOf(n).includes(state.query)) state.matches.add(n.id);
        }
      } else {
        state.matches = new Set();
      }
      searchHits.textContent = state.query ? `${state.matches.size} 命中` : "";
      if (state.selectedId && !nodeById.has(state.selectedId)) state.selectedId = null;
      if (state.selectedEdge && !edgeById.has(state.selectedEdge)) state.selectedEdge = null;
      if (state.subgraphCenter && !nodeById.has(state.subgraphCenter)) state.subgraphCenter = null;
      if (!state.selectedId && !state.selectedEdge) drawer.classList.remove("open");
    }
    $("searchFull").hidden = !state.query || state.matches.size || state.dataMode !== "overview";
    updateEmptyScene();
    rebuildPrunedEdges();

    // ForceGraph mutates link.source/target into node objects, so always hand
    // it fresh copies and keep the scope payload string-only.
    objects.clear();
    labelPool.forEach((el) => el.remove());
    labelPool.clear();
    acceptedLabels = [];
    labelsDirty = true;
    entranceEpoch = performance.now();
    entranceDone = is2DMode() || fast || reducedMotion;
    state.entranceActive = !is2DMode() && !fast && !reducedMotion;
    firstFrameMs = null;
    bootMs = performance.now() - navStart;

    if (is2DMode()) {
      if (graph) dispose3DResources();
      state.lod = false;
      const d = init2D();
      if ($("graph2d")) $("graph2d").hidden = false;
      if ($("graph")) $("graph").hidden = true;
      if (d) { d.simActive = false; d.camAnim = null; schedule2DRender(); }
    } else {
      disposePartitionObjects();
      const allLinks = renderLinksForScope();
      graph.graphData({ nodes: scope.nodes, links: allLinks });
      setupGalaxyForces();
      applyGalaxyTargets();
      seedGalaxyPositions();

      // graphData() starts the engine on the next render pass. Calling
      // d3ReheatSimulation() here would race that pass and tick a null layout.
      graph.cooldownTicks(fast ? 90 : 210);
      graph.warmupTicks(0);
    }

    renderScopePicker();
    updateScopeTrigger();
    renderTypeChips();
    renderStats();
    renderLegend();
    renderQueue();
    updateBreadcrumb();
    updateOverviewBar();
    updateFocusControls();
    if (!keepView) syncViewChrome();
    timelinePanel.classList.toggle("show", state.view === "timeline");
    healthPanel.classList.toggle("show", state.view === "health");

    if (is2DMode()) {
      setTimeout(() => {
        if (!alive || scope !== next || !is2DMode()) return;
        sync2DSize();
        if (state.view === "timeline") {
          setupTimeline();
        } else if (state.view === "focus") {
          scope.__layout2DKey = "";
          setupFocus();
        } else {
          scope.__layout2DKey = "";
          setup2DGalaxyLayout(true);
          fit2DCamera(false);
          if (!fast && !reducedMotion && !preserve && twoD) {
            const {x, y, scale} = twoD.cam;
            twoD.cam.scale *= 0.62;
            animate2DCamera(x, y, scale, 760);
          }
          applyVisuals();
        }
        if (preserve && state.selectedId) {
          renderDetail(nodeById.get(state.selectedId));
          drawer.classList.add("open");
        }
        updateBreadcrumb();
        updateRenderStatus();
        updateFocusGuide();
        setTimeout(() => { bootEl.classList.add("hide"); }, 320);
      }, 0);
      return;
    }

    // Let ForceGraph3D finish its first data/render pass (it assigns the
    // layout and camera there). Touching render props earlier can tick a null
    // layout in this build.
    setTimeout(() => {
      if (!alive || scope !== next || is2DMode()) return;
      applyVisuals();
      applyDecorationOrientation();
      syncGraphSize();
      if (preserve && state.selectedId) {
        renderDetail(nodeById.get(state.selectedId));
        drawer.classList.add("open");
      }
      if (state.view === "timeline") { setupTimeline(); }
      else if (state.view === "focus") { setupFocus(); }
      else if (!preserve) { flyGalaxy(1400); }
      // ForceGraph3D snaps the camera to its auto-fit position on the first
      // update pass; re-apply our framing after that pass lands.
      setTimeout(() => {
        if (!alive || scope !== next || is2DMode() || state.selectedId) return;
        if (!preserve && (state.view === "galaxy" || state.view === "health")) flyGalaxy(1000);
      }, 320);
      setTimeout(() => {
        bootEl.classList.add("hide");
      }, 650);
    }, 120);
  }

  function setupGalaxyForces() {
    graph.d3Force("galaxy", galaxyForce);
    const charge = graph.d3Force("charge");
    if (charge) {
      charge.strength(-9);
      if (charge.distanceMax) charge.distanceMax(520);
    }
    const link = graph.d3Force("link");
    if (link) {
      link.distance((l) => {
        if (l.kind === "layer") return l.layer === 1 ? 110 : 42;
        if (l.kind === "loose") return 26;
        if (l.kind === "relation") return 150;
        return 18;
      });
      // A relation must not collapse the type clusters; it only bends them
      // toward each other enough to read as a network.
      link.strength((l) => {
        if (l.kind === "mention") return 0.1;
        if (l.kind === "relation") return 0.045;
        return 0.32;
      });
    }
  }

  function isPlanar() { return state.mode === "2d"; }

  function galaxyForce(alpha) {
    const k = (partitionActive() ? 0.12 : 0.03) * alpha;
    const planar = isPlanar();
    for (const n of scope.nodes) {
      if (n.layer === 0) { n.fx = 0; n.fy = 0; n.fz = 0; continue; }
      n.fx = null; n.fy = null;
      // Pinning fz keeps the planar layout exactly on z=0 even while the 3D
      // link/charge forces are still running; without it they push nodes off
      // the plane and depth stops being a reliable picking signal.
      n.fz = planar ? 0 : null;
      n.vx += (n.__tx - n.x) * k;
      n.vy += (n.__ty - n.y) * k * (planar ? 1 : 1.15);
      n.vz += (n.__tz - n.z) * k;
      if (partitionActive() && n.layer >= 2 && n.__prx0 != null) {
        const m = 2;
        if (n.x < n.__prx0 + m) { n.x = n.__prx0 + m; n.vx = Math.max(0, n.vx); }
        else if (n.x > n.__prx1 - m) { n.x = n.__prx1 - m; n.vx = Math.min(0, n.vx); }
        if (n.z < n.__pry0 + m) { n.z = n.__pry0 + m; n.vz = Math.max(0, n.vz); }
        else if (n.z > n.__pry1 - m) { n.z = n.__pry1 - m; n.vz = Math.min(0, n.vz); }
      }
    }
  }

  function entityOffset(entityId) {
    return entityId ? (hash(entityId + "|e") - 0.5) * 0.7 : 0;
  }

  function applyGalaxyTargets() {
    if (partitionActive()) {
      const regions = ensurePartitionTargets();
      if (regions && regions.length) return;
    }
    const planar = isPlanar();
    const place = (n, a, r, jitter) => {
      n.__a = a;
      if (planar) {
        n.__tx = Math.cos(a) * r;
        n.__ty = Math.sin(a) * r;
        n.__tz = 0;
      } else {
        n.__tx = Math.cos(a) * r;
        n.__tz = Math.sin(a) * r;
        n.__ty = jitter;
      }
    };
    for (const n of scope.nodes) {
      if (n.layer === 0) {
        n.__tx = 0; n.__ty = 0; n.__tz = 0;
        continue;
      }
      if (n.layer === 1) {
        place(n, typeAngle(n.type, 0.16), 148, 0);
        continue;
      }
      if (n.layer === 2) {
        const r = 238 + (hash(n.id + "r") - 0.5) * 64;
        const a = typeAngle(n.type, 0.16 + entityOffset(n.id.split("|").pop())) + (r - 238) * 0.0052;
        place(n, a, r, (hash(n.id + "y") - 0.5) * 48);
        continue;
      }
      const parentBase = n.entityId
        ? typeAngle(n.type, 0.16 + entityOffset(n.entityId))
        : typeAngle(n.type, 0.16);
      const spread = n.loose ? 1.05 : 0.44;
      const r = 330 + (hash(n.id + "r") - 0.5) * 90;
      const a = parentBase + (hash(n.id + "a") - 0.5) * spread + (r - 330) * 0.0062;
      place(n, a, r, (hash(n.id + "y") - 0.5) * 88);
    }
  }

  function seedGalaxyPositions() {
    for (const n of scope.nodes) {
      n.x = n.__tx;
      n.y = n.__ty;
      n.z = n.__tz;
      n.vx = 0; n.vy = 0; n.vz = 0;
      n.fx = null; n.fy = null; n.fz = null;
    }
  }

  function enterGalaxyLayout() {
    setupGalaxyForces();
    applyGalaxyTargets();
    seedGalaxyPositions();
    graph.cooldownTicks(150);
    graph.d3ReheatSimulation();
  }

  function flyGalaxy(ms = 900) {
    if (reducedMotion) ms = 0;
    if (is2DMode()) {
      fit2DCamera(ms > 0);
      return;
    }
    if (!graph) return;
    if (partitionActive() && (state.view === "galaxy" || state.view === "health")) {
      // 分区是规则网格，抬高视角并后退，保证全部区域都落在画面内。
      moveCamera3D({ x: 0, y: 760, z: 1020 }, { x: 0, y: 0, z: 0 }, ms);
      return;
    }
    if (isPlanar()) {
      moveCamera3D({ x: 0, y: 0, z: 1040 }, { x: 0, y: 0, z: 0 }, ms);
      return;
    }
    moveCamera3D({ x: 0, y: 286, z: 788 }, { x: 0, y: 0, z: 0 }, ms);
  }

  // Planar mode reuses the same renderer, objects and data; only the fourth
  // coordinate is fixed. Decorations that lie in the horizontal plane in 3D
  // (root disk, orbit rings, type rings) are turned to face the camera so the
  // flat view does not draw them edge-on.
  function applyDecorationOrientation() {
    if (!scope) return;
    const planar = isPlanar();
    for (const n of scope.nodes) {
      const obj = objects.get(n.id);
      const parts = obj && obj.userData.parts;
      if (!parts) continue;
      if (n.layer === 0) {
        if (parts.ring) parts.ring.rotation.set(planar ? 0 : Math.PI / 2.2, 0, 0);
        if (parts.disk) parts.disk.rotation.set(planar ? 0 : -Math.PI / 2, 0, 0);
        if (parts.orbit1) parts.orbit1.rotation.set(planar ? 0 : Math.PI / 2.08, planar ? 0 : 0.1, 0);
        if (parts.orbit2) parts.orbit2.rotation.set(planar ? 0 : Math.PI / 1.92, planar ? 0 : -0.12, 0);
      } else if (n.layer === 1 && parts.ring) {
        parts.ring.rotation.set(planar ? 0 : Math.PI / 2.35, 0, 0);
      }
    }
  }

  function loadModePreference() {
    let mode = readStore(MODE_KEY);
    const param = new URLSearchParams(location.search).get("mode");
    if (param === "2d" || param === "flat") mode = "2d";
    else if (param === "3d") mode = "3d";
    state.mode = mode === "2d" ? "2d" : "3d";
  }

  function applyModeButton() {
    const button = $("modeBtn");
    if (!button) return;
    const planar = isPlanar();
    button.textContent = planar ? "2D" : "3D";
    button.classList.toggle("active", planar);
    button.setAttribute("aria-pressed", planar ? "true" : "false");
    button.title = planar
      ? "当前 2D 平面视图（独立 Canvas 渲染器），点击切回 3D 立体视图"
      : "当前 3D 立体视图（按需初始化 WebGL），点击切换到 2D 平面视图";
  }

  function normalizeLayoutMode(value) {
    if (value === "community" || value === "time") return "community";
    return "force";
  }

  function loadLayoutPreference() {
    let mode = readStore(LAYOUT_KEY);
    const param = new URLSearchParams(location.search).get("layout");
    if (param === "force" || param === "community" || param === "time") mode = param;
    state.layoutMode = normalizeLayoutMode(mode);
    // 旧的 layout=time / 已保存的 time 偏好安全回退到社区分区。
    if (mode === "time") writeStore(LAYOUT_KEY, state.layoutMode);
  }

  function applyLayoutSelect() {
    const select = $("layoutSelect");
    if (!select) return;
    select.value = state.layoutMode;
    select.title = "布局模式：" + (state.layoutMode === "force" ? "自由力导向"
      : "社区分区（确定性区域）");
  }

  function setLayoutMode(mode) {
    const next = normalizeLayoutMode(mode);
    if (next === state.layoutMode) {
      applyLayoutSelect();
      return;
    }
    state.layoutMode = next;
    writeStore(LAYOUT_KEY, next);
    applyLayoutSelect();
    closePickMenu();
    hidePickTip();
    resetLabelPool();
    if (!scope) return;
    scope.__layout2DKey = "";
    scope.__partitions = null;
    scope.__partitionSig = "";
    if (state.view !== "timeline") scope.__timelineAxis = null;
    if (!is2DMode()) disposePartitionObjects();
    if (state.view === "focus" || state.view === "timeline") {
      labelsDirty = true;
      if (is2DMode()) {
        schedule2DRender();
        applyVisuals();
      } else {
        applyVisuals();
      }
      showToast(next === "force" ? "布局已切换为自由力导向（返回星系视图生效）"
        : "布局已切换为社区分区（返回星系视图生效）");
      updateBreadcrumb();
      return;
    }
    if (is2DMode()) {
      init2D();
      setup2DGalaxyLayout(true);
      fit2DCamera(true);
      applyVisuals();
      updateRenderStatus();
    } else {
      ensure3DGraph();
      applyGalaxyTargets();
      seedGalaxyPositions();
      graph.cooldownTicks(170);
      graph.d3ReheatSimulation();
      applyVisuals();
      flyGalaxy(900);
    }
    renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
    updateBreadcrumb();
    updateFocusControls();
    showToast(next === "force" ? "布局：自由力导向"
      : "布局：社区分区（确定性区域）");
  }

  function setModeBusy(busy) {
    const btn = $("modeBtn");
    if (!btn) return;
    btn.disabled = !!busy;
    btn.classList.toggle("loading", !!busy);
    btn.setAttribute("aria-busy", busy ? "true" : "false");
  }

  async function setMode(mode) {
    const next = mode === "2d" ? "2d" : "3d";
    if (next === state.mode) {
      applyModeButton();
      return;
    }
    if (next === "3d" && !vendorReady()) {
      setModeBusy(true);
      showToast("正在加载 3D 引擎…");
      try {
        await loadVendorScripts();
      } catch (error) {
        setModeBusy(false);
        showToast("3D 引擎加载失败：" + (error && error.message ? error.message : error));
        return;
      }
      setModeBusy(false);
      if (toastEl.textContent === "正在加载 3D 引擎…") toastEl.classList.remove("show");
      if (!alive || state.mode === "3d") return;
    }
    state.mode = next;
    if (!reducedMotion) $(next === "2d" ? "graph2d" : "graph").animate?.(
      [{ opacity: 0.15 }, { opacity: 1 }], { duration: 360, easing: "ease-out" });
    writeStore(MODE_KEY, state.mode);
    applyModeButton();
    closePickMenu();
    hidePickTip();
    resetLabelPool();
    state.selectedEdge = null;
    state.hoverEdge = null;
    if (!scope) {
      if (next === "2d") {
        dispose3DResources();
        init2D();
        if ($("graph2d")) $("graph2d").hidden = false;
        if ($("graph")) $("graph").hidden = true;
      } else {
        if (twoD) twoD.root.hidden = true;
        if ($("graph2d")) $("graph2d").hidden = true;
        ensure3DGraph();
      }
      return;
    }
    if (next === "2d") {
      dispose3DResources();
      state.lod = false;
      if ($("graph2d")) $("graph2d").hidden = false;
      if ($("graph")) $("graph").hidden = true;
      const d = init2D();
      sync2DSize();
      if (d) { d.camAnim = null; d.simActive = false; schedule2DRender(); }
      labelsDirty = true;
      scope.__layout2DKey = "";
      if (state.view === "focus") {
        setupFocus();
      } else if (state.view === "timeline") {
        setupTimeline();
      } else {
        setup2DGalaxyLayout(true);
        fit2DCamera(false);
        applyVisuals();
        updateRenderStatus();
      }
      renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
      if (state.selectedId) drawer.classList.add("open");
      updateBreadcrumb();
      updateFocusControls();
      return;
    }
    // 2D -> 3D: 隐藏 2D 画布但保留其位置，按需重建 WebGL 与材质，再恢复当前 scope / 选择状态。
    if (twoD) { twoD.root.hidden = true; twoD.simActive = false; twoD.camAnim = null; }
    if ($("graph2d")) $("graph2d").hidden = true;
    ensure3DGraph();
    const host = $("graph");
    if (host) host.hidden = false;
    objects.clear();
    labelsDirty = true;
    entranceEpoch = performance.now();
    entranceDone = true;
    state.entranceActive = false;
    graph.graphData({ nodes: scope.nodes, links: renderLinksForScope() });
    setupGalaxyForces();
    applyGalaxyTargets();
    seedGalaxyPositions();
    graph.cooldownTicks(state.view === "galaxy" || state.view === "health" ? 150 : 1);
    graph.warmupTicks(0);
    syncGraphSize();
    if (orbit) centerOrbit();
    wakeLoop();
    const activeGraph = graph, activeScope = scope;
    setTimeout(() => {
      if (!alive || !scope || graph !== activeGraph || scope !== activeScope || is2DMode()) return;
      applyDecorationOrientation();
      applyVisuals();
      if (state.view === "focus") {
        setupFocus();
      } else if (state.view === "timeline") {
        setupTimeline();
      } else {
        graph.d3ReheatSimulation();
        flyGalaxy(900);
      }
      renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
      if (state.selectedId) drawer.classList.add("open");
      updateBreadcrumb();
      updateFocusControls();
      updateRenderStatus();
    }, 90);
  }

  function syncChromeHeight() {
    const chrome = $("chrome");
    if (!chrome) return;
    const bottom = chrome.getBoundingClientRect().bottom;
    document.documentElement.style.setProperty("--chrome-top", Math.round(bottom + 6) + "px");
    refreshScene();
  }

  function loadToolsPreference() {
    const saved = readStore(TOOLS_KEY);
    state.toolsCollapsed = saved !== "0";
  }

  function updateToolsToggle() {
    const chrome = $("chrome");
    if (chrome) chrome.classList.toggle("tools-collapsed", state.toolsCollapsed);
    const btn = $("toolsToggleBtn");
    if (btn) {
      btn.setAttribute("aria-expanded", state.toolsCollapsed ? "false" : "true");
      btn.title = state.toolsCollapsed ? "展开筛选与工具" : "收起筛选与工具";
    }
    const badge = $("toolsBadge");
    if (badge) {
      let text = "";
      if (state.toolsCollapsed && scope) {
        if (state.loadingFull) text = "…";
        else if (state.dataMode === "full") text = "完整";
        else if (state.overview && ((state.overview.collapsedNodes || 0) > 0
          || (state.overview.totalNodes || 0) > (state.overview.visibleNodes || 0))) text = "概览";
      }
      badge.hidden = !text;
      badge.textContent = text;
      badge.title = text === "概览" ? "当前为概览，展开可加载完整图谱"
        : text === "完整" ? "当前为完整图谱" : "";
    }
    updateFocusControls();
  }

  function setToolsCollapsed(collapsed) {
    state.toolsCollapsed = !!collapsed;
    if (!collapsed && innerWidth <= 760 && drawer.classList.contains("open") && !drawer.classList.contains("folded")) {
      foldedForTools = true;
      collapseSheet(true);
    } else if (collapsed && foldedForTools) {
      foldedForTools = false;
      collapseSheet(false);
    }
    writeStore(TOOLS_KEY, state.toolsCollapsed ? "1" : "0");
    updateToolsToggle();
    syncChromeHeight();
    labelsDirty = true;
    schedule2DRender();
  }

  function normTime(n) {
    if (n.__timeMs == null) return 0;
    const span = scope.__maxMs - scope.__minMs || 1;
    return clamp((n.__timeMs - scope.__minMs) / span, 0, 1);
  }
  function zAt(t) {
    return -330 + clamp(t, 0, 1) * 660;
  }
  function timelineNowMs() {
    return scope.__minMs + state.timeCursor * (scope.__maxMs - scope.__minMs);
  }

  function fixNode(n, x, y, z) {
    n.x = x; n.y = y; n.z = z;
    n.fx = x; n.fy = y; n.fz = z;
    n.vx = 0; n.vy = 0; n.vz = 0;
  }

  /* ------------------------------------------------------------------ *
   * views
   * ------------------------------------------------------------------ */

  function updateFocusGuide() {
    const guide = $("focusGuide");
    if (!guide) return;
    if (orbit || state.view !== "focus") { guide.classList.remove("show"); return; }
    const use2D = is2DMode() && twoD;
    const height = use2D ? twoD.height
      : ((graph && graph.height && graph.height()) || window.innerHeight);
    const scale = use2D
      ? twoD.cam.scale
      : (height / 2) / (620 * Math.tan((25 * Math.PI) / 180));
    // 2D 下参考圆环和圆心必须跟随 Canvas 相机（worldToScreen2D）平移/缩放，
    // 否则拖动或滚轮后圆环仍停在屏幕中心，与节点和标签错位。
    const center = use2D ? worldToScreen2D(0, 0) : null;
    const rings = use2D
      ? [["fgRing1", FOCUS_RING_RADII_2D[1]], ["fgRing2", FOCUS_RING_RADII_2D[2]]]
      : [["fgRing1", 88], ["fgRing2", 186]];
    rings.forEach(([id, radius]) => {
      const el = $(id);
      if (!el) return;
      const size = 2 * radius * scale;
      el.style.width = size.toFixed(0) + "px";
      el.style.height = size.toFixed(0) + "px";
      if (center) {
        el.style.left = center.x.toFixed(1) + "px";
        el.style.top = center.y.toFixed(1) + "px";
      } else {
        el.style.left = "";
        el.style.top = "";
      }
    });
    const dot = guide.querySelector(".fg-center");
    if (dot) {
      if (center) {
        dot.style.left = center.x.toFixed(1) + "px";
        dot.style.top = center.y.toFixed(1) + "px";
      } else {
        dot.style.left = "";
        dot.style.top = "";
      }
    }
    guide.classList.add("show");
  }

  function setupFocus() {
    if (!scope) return;
    let target = state.selectedId && nodeById.get(state.selectedId);
    const parent = nodeById.get(state.subgraphCenter);
    if (target?.layer === 3 && parent?.layer === 2 && hopAdj.get(parent.id)?.has(target.id)) target = parent;
    if (!target || target.layer === 0) {
      let best = null;
      for (const n of scope.nodes) {
        if (n.layer !== 2) continue;
        if (!best || (n.counts && n.counts.points || 0) > (best.counts && best.counts.points || 0)) best = n;
      }
      target = best || scope.nodes.find(n => n.layer === 3);
      if (!target) { hideOrbit(); renderDetail(null); updateEmptyScene(); return; }
      state.selectedId = target.id;
    }
    const startId = target.id;
    const hopLimit = focusHopLimit();
    const hop = new Map([[startId, 0]]);
    const queue = [startId];
    for (let i = 0; i < queue.length; i++) {
      const id = queue[i];
      const h = hop.get(id);
      if (h >= hopLimit) continue;
      for (const nb of hopAdj.get(id) || []) {
        if (!hop.has(nb)) { hop.set(nb, h + 1); queue.push(nb); }
      }
    }
    for (const n of scope.nodes) {
      n.__hop = hop.has(n.id) ? hop.get(n.id) : UNREACHABLE_HOP;
      n.fx = null; n.fy = null; n.fz = null;
    }
    if (target.layer === 2) { showOrbit(target, hop); return; }
    hideOrbit();
    if (is2DMode()) {
      setup2DFocusLayout(startId, hop, hopLimit);
      applyVisuals();
      renderDetail(nodeById.get(startId));
      drawer.classList.add("open");
      updateBreadcrumb();
      renderLegend();
      updateFocusGuide();
      updateFocusControls();
      return;
    }
    const groups = [0, 1, 2].map(() => []);
    const rest = [];
    for (const n of scope.nodes) {
      const h = hop.get(n.id);
      if (h === 0) groups[0].push(n);
      else if (h === 1) groups[1].push(n);
      else if (h === 2) groups[2].push(n);
      else rest.push(n);
    }
    const place = (list, radius, zSpread) => {
      list.sort((a, b) => a.id.localeCompare(b.id));
      list.forEach((n, i) => {
        const angle = (i / Math.max(1, list.length)) * Math.PI * 2 - Math.PI / 2;
        const r = radius + (hash(n.id + "r") - 0.5) * (radius > 200 ? 34 : 12);
        const z = isPlanar() ? 0 : (hash(n.id + "z") - 0.5) * zSpread;
        fixNode(n, Math.cos(angle) * r, Math.sin(angle) * r, z);
      });
    };
    groups[0].forEach((n) => fixNode(n, 0, 0, 0));
    place(groups[1], 88, 22);
    if (hopLimit >= 2) {
      place(groups[2], 186, 34);
      place(rest, 268, 46);
    } else {
      place(rest, 186, 34);
    }

    graph.d3Force("galaxy", null);
    graph.cooldownTicks(1);
    graph.d3ReheatSimulation();
    moveCamera3D(isPlanar()
      ? { x: 0, y: 0, z: 700 }
      : { x: 0, y: 0, z: 620 }, { x: 0, y: 0, z: 0 }, reducedMotion ? 0 : 440);

    applyVisuals();
    renderDetail(nodeById.get(startId));
    drawer.classList.add("open");
    updateBreadcrumb();
    renderLegend();
    updateFocusGuide();
    updateFocusControls();
  }

  function frameTimeline() {
    const b = sceneBounds();
    if (is2DMode()) {
      const axis = scope.__timelineAxis;
      if (!axis || !twoD) return;
      const scale = clamp(Math.min((b.right - 44) / Math.max(1, axis.x1 - axis.x0),
        (b.bottom-b.top-90) / Math.max(1, axis.y-axis.bandTop)), TWO_D_MIN_SCALE, 2.2);
      animate2DCamera((axis.x0+axis.x1)/2 + (twoD.width/2-b.x)/scale,
        (axis.bandTop+axis.y)/2 + (twoDCenterY()-b.y)/scale, scale, 0);
    } else if (graph) {
      const camera = graph.camera();
      camera.setViewOffset(b.w,b.h,b.w/2-b.x,b.h/2-b.y,b.w,b.h);
      const z = Math.max(650, b.h * 970 / b.right, b.h * 650 / Math.max(160,b.bottom-b.top));
      moveCamera3D({ x: -z, y: z*0.18, z: -z*0.1 }, { x: 0, y: 0, z: 0 }, 0, {x:0, y:1, z:0});
    }
  }

  function setupTimeline() {
    if (!scope) return;
    if (is2DMode()) {
      setup2DTimelineLayout();
      frameTimeline();
      updatePlayIcon();
      updateTimelineUI();
      applyVisuals();
      labelsDirty = true;
      updateBreadcrumb();
      renderLegend();
      return;
    }
    // Spread the chronological sequence over a disk perpendicular to Z.
    // The golden angle avoids bright clumps on busy days.
    const points = scope.nodes
      .filter((n) => n.layer === 3)
      .sort((a, b) => (a.__timeMs ?? scope.__minMs) - (b.__timeMs ?? scope.__minMs) || a.id.localeCompare(b.id));
    const pointPos = new Map();
    points.forEach((n, i) => {
      const t = normTime(n);
      const a = i * 2.399963;
      const r = 184 * Math.sqrt(hash(n.id + "r"));
      const x = Math.cos(a) * r;
      const y = Math.sin(a) * r;
      const z = zAt(t) + (hash(n.id + "z") - 0.5) * 14;
      fixNode(n, x, y, z);
      pointPos.set(n.id, { x, y, z });
    });
    for (const n of scope.nodes) {
      if (n.layer === 2) {
        const kids = [...(adj.get(n.id) || [])].map((id) => pointPos.get(id)).filter(Boolean);
        if (kids.length) {
          const mx = kids.reduce((s, p) => s + p.x, 0) / kids.length;
          const my = kids.reduce((s, p) => s + p.y, 0) / kids.length;
          const mz = kids.reduce((s, p) => s + p.z, 0) / kids.length;
          fixNode(n, mx, my, mz);
        } else {
          const a = typeAngle(n.type, (hash(n.id) - 0.5) * 0.6);
          const r = 100 + hash(n.id + "r") * 46;
          fixNode(n, Math.cos(a) * r, Math.sin(a) * r, zAt(normTime(n)));
        }
      }
    }
    for (const n of scope.nodes) {
      if (n.layer === 1) {
        const a = typeAngle(n.type);
        fixNode(n, Math.cos(a) * 62, Math.sin(a) * 62, -350);
      } else if (n.layer === 0) {
        fixNode(n, 0, 0, -410);
      }
    }
    graph.d3Force("galaxy", null);
    graph.cooldownTicks(1);
    graph.d3ReheatSimulation();
    frameTimeline();
    updatePlayIcon();
    updateTimelineUI();
    buildTimelineAxis();
    applyVisuals();
    timelineVisibility(true);
    updateBreadcrumb();
    renderLegend();
  }

  function makeDateSprite(text) {
    const canvas = document.createElement("canvas");
    canvas.width = 512;
    canvas.height = 128;
    const ctx = canvas.getContext("2d");
    ctx.font = '600 44px system-ui, "Segoe UI", sans-serif';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = palette.text;
    ctx.fillText(text, 256, 64);
    const tex = new THREE.CanvasTexture(canvas);
    tex.colorSpace = THREE.SRGBColorSpace;
    const mat = new THREE.SpriteMaterial({ map: tex, transparent: true, opacity: 0.85, depthWrite: false, depthTest: false });
    const sprite = new THREE.Sprite(mat);
    sprite.scale.set(138, 34.5, 1);
    sprite.renderOrder = 30;
    return sprite;
  }

  function disposeAxis() {
    if (!axisGroup) return;
    if (axisGroup.parent) axisGroup.parent.remove(axisGroup);
    axisGroup.traverse((obj) => {
      if (obj.geometry) obj.geometry.dispose();
      if (obj.material) {
        if (obj.material.map) obj.material.map.dispose();
        obj.material.dispose();
      }
    });
    axisGroup = null;
  }

  function buildTimelineAxis() {
    if (!graph || !graph.scene) return;
    disposeAxis();
    axisGroup = new THREE.Group();
    const zmin = zAt(0), zmax = zAt(1);
    const lineMat = new THREE.LineBasicMaterial({ color: palette.accent, transparent: true, opacity: 0.24, blending: blendMode() });
    const lineGeo = new THREE.BufferGeometry().setFromPoints([
      new THREE.Vector3(0, 0, zmin),
      new THREE.Vector3(0, 0, zmax),
    ]);
    axisGroup.add(new THREE.Line(lineGeo, lineMat));

    const tickGeo = new THREE.TorusGeometry(1, 0.002, 5, 64);
    const tickMat = new THREE.MeshBasicMaterial({
      color: palette.accent, transparent: true, opacity: 0.22,
      blending: blendMode(), depthWrite: false,
    });
    const days = (scope.stats.days || []).map(parseDay).filter((t) => t != null);
    const midMs = days.length ? days[Math.floor(days.length / 2)] : (scope.__minMs + scope.__maxMs) / 2;
    const tickAt = (ms) => zmin + ((ms - scope.__minMs) / Math.max(1, scope.__maxMs - scope.__minMs)) * (zmax - zmin);
    [[scope.__minMs, zmin], [midMs, tickAt(midMs)], [scope.__maxMs, zmax]].forEach(([ms, z]) => {
      const ring = new THREE.Mesh(tickGeo, tickMat);
      ring.position.z = z;
      ring.scale.setScalar(185);
      axisGroup.add(ring);
      const sprite = makeDateSprite(new Date(ms).toISOString().slice(0, 10));
      sprite.position.set(0, -213, z);
      axisGroup.add(sprite);
    });

    const playhead = new THREE.Mesh(
      new THREE.TorusGeometry(1, 0.004, 6, 96),
      new THREE.MeshBasicMaterial({
        color: palette.accent, transparent: true, opacity: 0.78,
        blending: blendMode(), depthWrite: false,
      })
    );
    playhead.scale.setScalar(194);
    axisGroup.add(playhead);
    axisGroup.userData.playhead = playhead;
    axisGroup.visible = true;
    graph.scene().add(axisGroup);
    updatePlayhead();
  }

  function updatePlayhead() {
    if (!axisGroup || !axisGroup.userData.playhead) return;
    axisGroup.userData.playhead.position.z = zAt(state.timeCursor);
  }

  function setView(view) {
    if (view !== "timeline" && graph?.camera().view?.enabled) graph.camera().clearViewOffset();
    if (!scope) return;
    if (view === state.view && view !== "focus") {
      if (view === "galaxy" || view === "health") flyGalaxy(900);
      return;
    }
    const saved = state.view === "focus" && view === "galaxy" && galaxyReturn?.layout === state.layoutMode ? galaxyReturn : null;
    if (state.view === "galaxy" && view === "focus") rememberGalaxy();
    if (state.view === "timeline") { state.playing = false; updatePlayIcon(); }
    if (view !== "focus") {
      hideOrbit();
      galaxyReturn = null;
      state.subgraphCenter = null;
    }
    state.view = view;
    updateEmptyScene();
    state.hoverId = null;
    state.hoverEdge = null;
    state.selectedEdge = null;
    ensureClusters();
    syncClusterObjects(false);
    closePickMenu();
    hidePickTip();
    applyModeButton();
    syncViewChrome();
    if (view !== "focus") $("focusGuide").classList.remove("show");
    if (axisGroup) axisGroup.visible = view === "timeline";
    timelinePanel.classList.toggle("show", view === "timeline");
    healthPanel.classList.toggle("show", view === "health");
    if (view === "health") renderQueue();
    if (view === "timeline") renderDetail(nodeById.get(state.selectedId));
    if (is2DMode()) {
      if (view === "focus") {
        setupFocus();
      } else if (view === "timeline") {
        setupTimeline();
      } else {
        for (const n of scope.nodes) { n.__hop = null; }
        scope.__layout2DKey = "";
        setup2DGalaxyLayout(true);
        if (!saved || saved.mode !== state.mode) fit2DCamera(true);
        applyVisuals();
        updateRenderStatus();
        renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
      }
    } else if (view === "focus") {
      setupFocus();
    } else if (view === "timeline") {
      setupTimeline();
    } else {
      for (const n of scope.nodes) { n.__hop = null; n.fx = null; n.fy = null; n.fz = null; }
      enterGalaxyLayout();
      applyVisuals();
      if (!saved || saved.mode !== state.mode) flyGalaxy(580);
      renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
    }
    if (saved) restoreGalaxy(saved);
    updateBreadcrumb();
    renderLegend();
    updateFocusControls();
  }

  function syncViewChrome() {
    document.querySelectorAll(".view-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === state.view);
    });
  }

  function resetCamera() {
    if (orbit) { centerOrbit(); orbit.dirty = true; return; }
    if (state.view === "timeline") { frameTimeline(); return; }
    if (is2DMode()) {
      fit2DCamera(true);
      return;
    }
    if (state.view === "focus") {
      moveCamera3D({ x: 0, y: 0, z: isPlanar() ? 700 : 620 }, { x: 0, y: 0, z: 0 }, reducedMotion ? 0 : 800);
    } else {
      flyGalaxy(800);
    }
  }

  /* ------------------------------------------------------------------ *
   * visibility / visuals
   * ------------------------------------------------------------------ */

  function isBaseBlocked(n) {
    if (state.typeFilters.size && n.layer > 0 && !state.typeFilters.has(n.type)) return true;
    if (state.recentDays > 0 && n.layer >= 2 && scope) {
      const latest = n.__latestMs != null ? n.__latestMs : n.__timeMs;
      if (latest == null || latest < scope.__maxMs - state.recentDays * DAY_MS) return true;
    }
    if (state.view === "timeline" && n.layer > 0 && n.__timeMs != null && n.__timeMs > timelineNowMs()) return true;
    return false;
  }

  function isClusterHidden(n) {
    if (!n || state.clusterMode === "off" || state.view !== "galaxy" || n.layer < 2) return false;
    if (state.query && state.matches.has(n.id)) return false;
    if (isHubNode(n)) return false;
    const key = clusterKeyOf(n);
    if (!key) return false;
    return !state.expandedClusters.has(key);
  }

  function isBlocked(n) {
    return isBaseBlocked(n) || isClusterHidden(n);
  }

  function applyVisuals() {
    if (!scope) return;
    ensureClusters();
    syncClusterObjects(false);
    syncPartitionObjects(false);
    if (orbit) {
      const key = [...state.typeFilters].join() + ":" + state.recentDays;
      if (orbit.filters !== key) { orbit.filters = key; layoutOrbit(); }
      orbit.dirty = true;
      if (!is2DMode()) {
        if (!orbit.hiddenGraph) {
          for (const obj of objects.values()) obj.visible = false;
          scheduleLinkRefresh();
          orbit.hiddenGraph = true;
        }
      } else schedule2DRender();
      updateFocusControls();
      return;
    }
    const hover = state.hoverId;
    const hoverEdgeId = state.hoverEdge;
    const selectedEdgeId = state.selectedEdge;
    const hoverSet = new Set();
    if (hover && nodeById.has(hover)) {
      hoverSet.add(hover);
      for (const id of adj.get(hover) || []) hoverSet.add(id);
    }
    if (hoverEdgeId) {
      const edge = edgeById.get(hoverEdgeId);
      if (edge) {
        hoverSet.add(endId(edge.source));
        hoverSet.add(endId(edge.target));
      }
    }
    const selected = state.selectedId;
    const selectedNeighbors = new Set();
    if (selected) {
      for (const id of adj.get(selected) || []) selectedNeighbors.add(id);
    }
    const selectedEdgeFocus = new Set();
    if (selectedEdgeId) {
      const edge = edgeById.get(selectedEdgeId);
      if (edge) {
        selectedEdgeFocus.add(endId(edge.source));
        selectedEdgeFocus.add(endId(edge.target));
      }
    }
    const focusView = state.view === "focus" && selected;
    const hoverCenter = hover || (hoverEdgeId && edgeById.get(hoverEdgeId)
      ? endId(edgeById.get(hoverEdgeId).source) : null);
    const hopLimit = focusHopLimit();
    const subgraphActive = !state.query && !hover && !hoverEdgeId && !selectedEdgeId
      && state.view !== "timeline" && state.view !== "focus"
      && !!state.subgraphCenter && nodeById.has(state.subgraphCenter)
      && hopLimit < 99;
    let subgraphIds = null;
    if (subgraphActive) {
      subgraphIds = new Set();
      const hopMap = new Map([[state.subgraphCenter, 0]]);
      const queue = [state.subgraphCenter];
      subgraphIds.add(state.subgraphCenter);
      while (queue.length) {
        const id = queue.shift();
        const h = hopMap.get(id);
        if (h >= hopLimit) continue;
        for (const nb of hopAdj.get(id) || []) {
          if (!hopMap.has(nb)) {
            hopMap.set(nb, h + 1);
            subgraphIds.add(nb);
            queue.push(nb);
          }
        }
      }
    }
    scope.__subgraphActive = subgraphActive;
    scope.__subgraphIds = subgraphIds;

    for (const n of scope.nodes) {
      let vis = "normal";
      if (state.query) {
        vis = state.matches.has(n.id) ? "hi" : "dim";
      } else if (hover || hoverEdgeId) {
        if (hoverEdgeId && hoverSet.has(n.id)) vis = "hi";
        else if (n.id === hoverCenter) vis = "hi";
        else if (hoverSet.has(n.id)) vis = "normal";
        else vis = "dim";
      } else if (focusView) {
        vis = n.id === selected ? "hi" : (n.__hop != null && n.__hop <= hopLimit) ? "normal" : "ghost";
      } else if (subgraphActive) {
        vis = n.id === state.subgraphCenter ? "hi" : (subgraphIds.has(n.id) ? "normal" : "ghost");
      } else if (selected && n.id === selected) {
        vis = "hi";
      } else if (selectedEdgeFocus.has(n.id)) {
        vis = "hi";
      }
      n.__vis = vis;
      if (is2DMode()) continue;
      const obj = objects.get(n.id);
      if (!obj) continue;
      applyNodeMaterial(n, obj, vis);
      if (entranceDone) {
        const blocked = isBlocked(n);
        obj.visible = !blocked;
        setObjectScale(obj, n, nodeScale(n, vis));
      }
    }
    if (!entranceDone) {
      // keep entrance pacing, but never reveal filtered nodes
      for (const n of scope.nodes) {
        const obj = objects.get(n.id);
        if (obj && isBlocked(n) && performance.now() > obj.userData.enterAt) obj.visible = false;
      }
    }
    labelsDirty = true;
    if (is2DMode()) {
      schedule2DRender();
      updateLabels(true);
      updateFocusControls();
      updateRenderStatus();
      return;
    }
    scheduleLinkRefresh();
    updateLabels(true);
    updateFocusControls();
  }

  function startEntrance() {
    state.entranceActive = true;
    entranceDone = false;
    if (entranceEpoch === 0) entranceEpoch = performance.now();
  }

  function updateEntrance(now) {
    if (!state.entranceActive) return;
    let pending = 0;
    let maxAt = 0;
    for (const n of scope.nodes) {
      const obj = objects.get(n.id);
      if (!obj) { pending++; continue; }
      const startAt = obj.userData.enterAt;
      maxAt = Math.max(maxAt, startAt);
      if (now < startAt) { obj.visible = false; pending++; continue; }
      if (isBlocked(n)) { obj.visible = false; continue; }
      const p = clamp((now - startAt) / 720, 0, 1);
      const e = easeOutBack(p);
      const s = nodeScale(n, n.__vis || "normal") * e;
      setObjectScale(obj, n, s);
      obj.visible = true;
      if (p < 1) pending++;
    }
    if (!pending && now > maxAt + 60) {
      state.entranceActive = false;
      entranceDone = true;
      for (const n of scope.nodes) {
        const obj = objects.get(n.id);
        if (!obj) continue;
        obj.visible = !isBlocked(n);
        setObjectScale(obj, n, nodeScale(n, n.__vis || "normal"));
      }
      applyVisuals();
    }
  }

  function easeOutBack(t) {
    const c1 = 1.70158;
    const c3 = c1 + 1;
    return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
  }

  function approxLabelWidth(text, fontSize) {
    let units = 0;
    for (const ch of String(text || "")) units += ch.charCodeAt(0) > 255 ? 1 : 0.58;
    return Math.min(190, Math.round(units * fontSize + 22));
  }

  function selectLabels(camera, camDist, zoom) {
    const width = graph.width() || window.innerWidth;
    const height = graph.height() || window.innerHeight;
    const vec = new THREE.Vector3();
    const project = (x, y, z) => {
      vec.set(x || 0, y || 0, z || 0).project(camera);
      if (vec.z < -1 || vec.z > 1) return null;
      return { x: (vec.x * 0.5 + 0.5) * width, y: (-vec.y * 0.5 + 0.5) * height };
    };
    let maxCount = Math.max(8, Math.round(clamp(72 * zoom, 10, 96) * (state.lod ? 0.5 : 1)));
    if (state.clusterMode !== "off" && state.view === "galaxy") maxCount = Math.max(maxCount, 48);
    const candidates = [];
    const seen = new Set();

    const addNode = (n, priority, force = false) => {
      if (!n || seen.has(n.id) || isBlocked(n)) return;
      const obj = objects.get(n.id);
      if (obj && entranceDone && !obj.visible) return;
      const dx = (n.x || 0) - camera.position.x;
      const dy = (n.y || 0) - camera.position.y;
      const dz = (n.z || 0) - camera.position.z;
      const dist = Math.sqrt(dx * dx + dy * dy + dz * dz);
      const apparent = baseScale(n) * 700 / Math.max(1, dist);
      if (!force) {
        const minApparent = n.layer === 0 ? 0 : n.layer === 1 ? 0.9 : n.layer === 2 ? 1.35 : 2.1;
        if (apparent < minApparent) return;
        if (n.layer === 3 && camDist > 1400) return;
      }
      const p = project(n.x, n.y, n.z);
      if (!p) return;
      seen.add(n.id);
      const major = n.layer <= 1 || n.id === state.hoverId || n.id === state.selectedId;
      const text = n.layer <= 1 ? nameOf(n) : truncate(nameOf(n), 22);
      const fontSize = n.layer === 0 ? 13 : n.layer === 1 ? 12 : 11;
      const lift = n.layer === 0 ? 20 : n.layer === 1 ? 15 : 10;
      candidates.push({
        id: n.id,
        node: n,
        priority,
        force,
        label: text,
        className: n.layer === 0 ? "root" : (major ? "major" : ""),
        color: state.view === "health" && n.layer === 3 && n.loose ? palette.danger : typeColor(n.type),
        lift,
        boxW: approxLabelWidth(text, fontSize),
        boxH: n.layer === 0 ? 26 : 18,
        anchorX: p.x,
        anchorY: p.y - lift,
        importance: Number(n.importance) || 0,
      });
    };

    const selectedNode = state.selectedId ? nodeById.get(state.selectedId) : null;
    if (selectedNode) addNode(selectedNode, 100, true);
    const hoverNode = state.hoverId ? nodeById.get(state.hoverId) : null;
    if (hoverNode) addNode(hoverNode, 110, true);
    const activeEdge = edgeById.get(state.hoverEdge || state.selectedEdge || "");
    if (activeEdge) {
      edgeEnds(activeEdge).forEach((n) => addNode(n, 96, true));
    }
    if (hoverNode) {
      let count = 0;
      for (const id of adj.get(hoverNode.id) || []) {
        if (count >= 12) break;
        const nb = nodeById.get(id);
        if (!nb || nb.layer === 1) continue;
        addNode(nb, 82, true);
        count++;
      }
    }
    if (selectedNode) {
      let count = 0;
      for (const id of adj.get(selectedNode.id) || []) {
        if (count >= 8) break;
        addNode(nodeById.get(id), 68, false);
        count++;
      }
    }

    if (state.query) {
      const matches = [...state.matches].map((id) => nodeById.get(id)).filter(Boolean);
      matches.sort((a, b) => a.layer - b.layer || (Number(b.importance) || 0) - (Number(a.importance) || 0));
      for (const n of matches.slice(0, 40)) addNode(n, 90, true);
      for (const n of scope.nodes) if (n.layer <= 1) addNode(n, 55, true);
    } else {
      for (const n of scope.nodes) if (n.layer <= 1) addNode(n, n.layer === 0 ? 72 : 62, true);
      let maxImp = 1;
      for (const n of scope.nodes) {
        if (n.layer >= 2) maxImp = Math.max(maxImp, Number(n.importance) || 0);
      }
      const ranked = [];
      for (const n of scope.nodes) {
        if (n.layer < 2 || isBlocked(n)) continue;
        const obj = objects.get(n.id);
        if (obj && entranceDone && !obj.visible) continue;
        const norm = clamp((Number(n.importance) || 0) / maxImp, 0, 1);
        const degree = Math.min(1, Math.log1p(Number(n.degree) || 0) / 4.5);
        let priority = (n.layer === 2 ? 18 : 5) + norm * 22 + degree * 8;
        if (n.id === state.hoverId || n.id === state.selectedId) priority += 100;
        if (state.matches.has(n.id)) priority += 60;
        ranked.push({ n, priority });
      }
      ranked.sort((a, b) => b.priority - a.priority || String(a.n.id).localeCompare(String(b.n.id)));
      for (const item of ranked.slice(0, state.lod ? 120 : 240)) addNode(item.n, item.priority, false);
    }

    const regionBaseNames = new Set();
    if (!state.query && partitionActive() && (state.view === "galaxy" || state.view === "health")) {
      const regions = ensurePartitions() || [];
      for (const region of regions) {
        const p = project(region.cx, 0, region.cy);
        if (!p) continue;
        if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;
        const rid = "region:" + region.key;
        if (seen.has(rid)) continue;
        seen.add(rid);
        regionBaseNames.add(region.label);
        const text = truncate(region.label, 14) + " · " + region.count;
        candidates.push({
          id: rid,
          regionKey: region.key,
          node: null,
          x: region.cx, y: 0, z: region.cy,
          priority: 52 + Math.min(8, Math.log2(Math.max(1, region.count)) * 2),
          force: false,
          label: text,
          className: "region",
          color: region.color,
          lift: 0,
          boxW: approxLabelWidth(text, 10),
          boxH: LABEL_GRID_H,
          anchorX: p.x,
          anchorY: p.y,
          importance: region.count,
        });
      }
    }

    // Community labels only for groups large enough (>=6 visible members).
    // In cluster folding mode the cluster spheres themselves get a label with
    // the folded member count and expansion state.
    if (!state.query && state.view !== "timeline" && state.clusterMode !== "off" && state.view === "galaxy" && scope.__clusters) {
      for (const cluster of scope.__clusters.values()) {
        if (partitionActive() && regionBaseNames.has(clusterNameOf(cluster))) continue;
        const group = clusterObjects.get(cluster.key);
        if (!group) continue;
        const pos = group.position;
        const p = project(pos.x, pos.y, pos.z);
        if (!p) continue;
        if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;
        const cid = "cluster:" + cluster.key;
        if (seen.has(cid)) continue;
        seen.add(cid);
        const expanded = state.expandedClusters.has(cluster.key);
        const name = clusterNameOf(cluster);
        const text = truncate(name, 14) + " · " + cluster.count + (expanded ? " · 已展开" : "");
        candidates.push({
          id: cid,
          clusterKey: cluster.key,
          node: null,
          x: pos.x, y: pos.y, z: pos.z,
          priority: 42 + Math.min(20, Math.log2(Math.max(1, cluster.count)) * 4),
          force: false,
          label: text,
          className: "cluster",
          color: typeColor(cluster.type),
          lift: 0,
          boxW: approxLabelWidth(text, 10),
          boxH: LABEL_GRID_H,
          anchorX: p.x,
          anchorY: p.y,
          importance: cluster.imp,
        });
      }
    } else if (!state.query && state.view !== "timeline") {
      const groups = new Map();
      for (const n of scope.nodes) {
        if (n.layer < 2 || isBlocked(n)) continue;
        const obj = objects.get(n.id);
        if (obj && entranceDone && !obj.visible) continue;
        const cid = n.community;
        if (!cid) continue;
        let group = groups.get(cid);
        if (!group) {
          group = { id: cid, label: n.communityLabel || cid, type: n.type, count: 0, x: 0, y: 0, z: 0, imp: 0 };
          groups.set(cid, group);
        }
        group.count++;
        group.x += n.x || 0;
        group.y += n.y || 0;
        group.z += n.z || 0;
        group.imp += Number(n.importance) || 0;
      }
      const clusterGroups = [...groups.values()]
        .filter((g) => g.count >= 6)
        .sort((a, b) => b.count - a.count)
        .slice(0, 18);
      for (const group of clusterGroups) {
        if (partitionActive() && regionBaseNames.has(group.label)) continue;
        const cx = group.x / group.count, cy = group.y / group.count, cz = group.z / group.count;
        const p = project(cx, cy, cz);
        if (!p) continue;
        if (p.x < 0 || p.x > width || p.y < 0 || p.y > height) continue;
        const cid = "cluster:" + group.id;
        if (seen.has(cid)) continue;
        seen.add(cid);
        const text = truncate(group.label, 16) + " · " + group.count;
        candidates.push({
          id: cid,
          node: null,
          x: cx, y: cy, z: cz,
          priority: 16 + Math.min(16, Math.log2(group.count) * 3),
          force: false,
          label: text,
          className: "cluster",
          color: typeColor(group.type),
          lift: 0,
          boxW: approxLabelWidth(text, 10),
          boxH: LABEL_GRID_H,
          anchorX: p.x,
          anchorY: p.y,
          importance: group.imp,
        });
      }
    }

    candidates.sort((a, b) => b.priority - a.priority || b.importance - a.importance || String(a.id).localeCompare(String(b.id)));
    const rows = new Map();
    const occupied = (x, y, w, h) => {
      const c0 = Math.floor((x - w / 2) / LABEL_GRID_W);
      const c1 = Math.floor((x + w / 2) / LABEL_GRID_W);
      const r0 = Math.floor((y - h / 2) / LABEL_GRID_H);
      const r1 = Math.floor((y + h / 2) / LABEL_GRID_H);
      for (let r = r0; r <= r1; r++) {
        const set = rows.get(r);
        if (!set) continue;
        for (let c = c0; c <= c1; c++) if (set.has(c)) return true;
      }
      return false;
    };
    const occupy = (x, y, w, h) => {
      const c0 = Math.floor((x - w / 2) / LABEL_GRID_W);
      const c1 = Math.floor((x + w / 2) / LABEL_GRID_W);
      const r0 = Math.floor((y - h / 2) / LABEL_GRID_H);
      const r1 = Math.floor((y + h / 2) / LABEL_GRID_H);
      for (let r = r0; r <= r1; r++) {
        let set = rows.get(r);
        if (!set) { set = new Set(); rows.set(r, set); }
        for (let c = c0; c <= c1; c++) set.add(c);
      }
    };
    const accepted = [];
    for (const candidate of candidates) {
      const isRegion = candidate.className.indexOf("region") >= 0;
      if (accepted.length >= maxCount && !candidate.force && !isRegion) break;
      if (isRegion) {
        if (candidate.anchorX < 0 || candidate.anchorX > width
          || candidate.anchorY < 0 || candidate.anchorY > height) continue;
        // 每个视口内分区中心标签始终显示，仍占据网格让普通节点标签避让。
        occupy(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH);
        accepted.push(candidate);
        continue;
      }
      if (candidate.anchorX < -80 || candidate.anchorX > width + 80 || candidate.anchorY < -30 || candidate.anchorY > height + 30) continue;
      if (occupied(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH)) continue;
      occupy(candidate.anchorX, candidate.anchorY, candidate.boxW, candidate.boxH);
      accepted.push(candidate);
    }
    return accepted;
  }

  function updateLabels(force) {
    if (orbit) return;
    if (is2DMode()) { updateLabels2D(force); return; }
    if (!graph || !scope) return;
    if (!state.showLabels) {
      acceptedLabels = [];
      for (const el of labelPool.values()) el.classList.remove("show");
      if (labelPool.size) {
        labelPool.forEach((el) => el.remove());
        labelPool.clear();
      }
      return;
    }
    const camera = graph.camera();
    if (!camera) return;
    const now = performance.now();
    const camDist = Math.hypot(camera.position.x, camera.position.y, camera.position.z) || DEFAULT_LABEL_DIST;
    state.cameraDist = camDist;
    const zoom = clamp(DEFAULT_LABEL_DIST / camDist, 0.25, 2.2);
    const distBucket = Math.round(camDist / 120);
    let sig = labelsSig;
    if (force || labelsDirty || now - lastLabelSigAt > 140) {
      lastLabelSigAt = now;
      sig = [
        scopeToken, state.view, state.query, state.hoverId || "", state.hoverEdge || "",
        state.selectedId || "", state.selectedEdge || "", state.recentDays,
        [...state.typeFilters].sort().join(","), state.lod ? 1 : 0, distBucket,
        state.clusterMode || "off", state.focusHops || "1", state.layoutMode || "force",
        [...state.expandedClusters].sort().join(","),
        scope.overview ? (scope.overview.collapsedNodes || 0) : "",
        scope.__partitionSig || "",
      ].join("|");
    }
    if (force || labelsDirty || now - labelsBuiltAt > 320 || sig !== labelsSig) {
      labelsDirty = false;
      labelsBuiltAt = now;
      labelsSig = sig;
      acceptedLabels = selectLabels(camera, camDist, zoom);
    }
    const width = graph.width() || window.innerWidth;
    const height = graph.height() || window.innerHeight;
    const vec = updateLabels.vec || (updateLabels.vec = new THREE.Vector3());
    const keep = new Set();
    for (const item of acceptedLabels) {
      const n = item.node;
      if (state.view === "timeline" && n && (n.layer === 0 || isBlocked(n))) continue;
      const group = item.clusterKey ? clusterObjects.get(item.clusterKey) : null;
      const x = n ? (n.x || 0) : group ? group.position.x : item.x;
      const y = n ? (n.y || 0) : group ? group.position.y : item.y;
      const z = n ? (n.z || 0) : group ? group.position.z : item.z;
      vec.set(x, y, z).project(camera);
      if (vec.z > 1 || vec.z < -1) continue;
      let sx = (vec.x * 0.5 + 0.5) * width;
      if (n?.id === state.selectedId && state.view === "timeline" && sx >= 0 && sx <= width) {
        const margin = Math.min(width / 2, item.boxW / 2 + 20);
        sx = clamp(sx, margin, width - margin);
      }
      const sy = (-vec.y * 0.5 + 0.5) * height - item.lift;
      const itemCls = item.className || "";
      if (itemCls.indexOf("region") >= 0 || itemCls.indexOf("cluster") >= 0) {
        if (sx < 0 || sx > width || sy < 0 || sy > height) continue;
      } else if (sx < -60 || sx > width + 60 || sy < -30 || sy > height + 30) {
        continue;
      }
      let el = labelPool.get(item.id);
      if (!el) {
        el = document.createElement("div");
        el.className = "g-label";
        el.innerHTML = '<i></i><span class="txt"></span>';
        el._txt = el.querySelector(".txt");
        el._dot = el.querySelector("i");
        el._cls = "";
        el._z = "";
        el._label = "";
        el._color = "";
        el._tf = "";
        el._shown = false;
        labelsLayer.appendChild(el);
        labelPool.set(item.id, el);
      }
      keep.add(item.id);
      if (!el._shown) { el._shown = true; el.classList.add("show"); }
      const cls = (itemCls.indexOf("root") >= 0 ? "r" : "")
        + (itemCls.indexOf("major") >= 0 ? "m" : "")
        + (itemCls.indexOf("cluster") >= 0 ? "c" : "")
        + (itemCls.indexOf("region") >= 0 ? "g" : "");
      if (el._cls !== cls) {
        el._cls = cls;
        el.classList.toggle("root", cls.indexOf("r") >= 0);
        el.classList.toggle("major", cls.indexOf("m") >= 0);
        el.classList.toggle("cluster", cls.indexOf("c") >= 0);
        el.classList.toggle("region", cls.indexOf("g") >= 0);
      }
      const zOrder = item.priority >= 95 || itemCls.indexOf("root") >= 0 ? "4"
        : itemCls.indexOf("region") >= 0 ? "3" : itemCls.indexOf("cluster") >= 0 ? "0" : "2";
      if (el._z !== zOrder) { el._z = zOrder; el.style.zIndex = zOrder; }
      if (el._label !== item.label) {
        el._label = item.label;
        el._txt.textContent = item.label;
      }
      if (el._color !== item.color) {
        el._color = item.color;
        el._dot.style.setProperty("--c", item.color);
      }
      const tf = `translate(${sx.toFixed(1)}px, ${sy.toFixed(1)}px) translate(-50%, -50%)`;
      if (el._tf !== tf) { el._tf = tf; el.style.transform = tf; }
    }
    for (const [id, el] of labelPool) {
      if (!keep.has(id)) {
        el.classList.remove("show");
        el.remove();
        labelPool.delete(id);
      }
    }
  }

  function updateBreadcrumb() {
    const el = $("breadcrumb");
    if (!scope) { el.innerHTML = ""; return; }
    const selected = state.selectedId ? nodeById.get(state.selectedId) : null;
    const counts = scope.stats;
    if (state.view === "focus" && selected) {
      let h1 = 0, h2 = 0, rest = 0;
      for (const n of scope.nodes) {
        if (n.__hop === 1) h1++;
        else if (n.__hop === 2) h2++;
        else if (n.__hop >= UNREACHABLE_HOP) rest++;
      }
      const modeText = state.focusHops === "all" ? "全图" : state.focusHops + " 跳";
      el.innerHTML = `聚焦 <span class="hl">${esc(truncate(nameOf(selected), 28))}</span>
        <span class="sep">·</span> ${esc(modeText)}聚焦
        <span class="sep">·</span> 1 跳 <b>${h1}</b>
        <span class="sep">·</span> 2 跳 <b>${h2}</b>
        <span class="sep">·</span> 其余 <b>${rest}</b> 淡出`;
      return;
    }
    if (state.view === "timeline") {
      const day = new Date(timelineNowMs()).toISOString().slice(0, 10);
      el.innerHTML = `时间线 <span class="hl">${day}</span>
        <span class="sep">·</span> ${counts.points} 条记忆点沿时间轴生长
        <span class="sep">·</span> 拖动滑杆或播放`;
      return;
    }
    if (state.view === "health") {
      el.innerHTML = `健康诊断 <span class="sep">·</span> 未归档 <b style="color:var(--danger)">${counts.loose}</b>
        <span class="sep">·</span> 疑似重复 <b style="color:var(--warn)">${counts.dupPairs}</b>
        <span class="sep">·</span> 右侧审核队列可直接合并`;
      return;
    }
    if (state.selectedEdge) {
      const edge = edgeById.get(state.selectedEdge);
      if (edge) {
        const [a, b] = edgeEnds(edge);
        el.innerHTML = `<b>${esc(edgeTitle(edge))}</b>
          <span class="sep">·</span> ${esc(truncate(a ? nameOf(a) : "?", 18))} ↔ ${esc(truncate(b ? nameOf(b) : "?", 18))}
          <span class="sep">·</span> 点击两端可打开档案`;
        return;
      }
    }
    if (selected) {
      const deg = (adj.get(selected.id) || new Set()).size;
      const focusHint = state.subgraphCenter
        ? ` <span class="sep">·</span> 聚焦 ${state.focusHops === "all" ? "全图" : state.focusHops + " 跳"}（Esc 退出）`
        : "";
      el.innerHTML = `<b>${esc(truncate(nameOf(selected), 30))}</b>
        <span class="sep">·</span> ${LAYER_NAME[selected.layer]} ${typeLabel(selected.type)}
        <span class="sep">·</span> 1 跳邻域 <b>${deg}</b>${focusHint}`;
      return;
    }
    el.innerHTML = `拖拽旋转 <span class="sep">·</span> 滚轮缩放 <span class="sep">·</span> 悬停节点 / 线条高亮 <span class="sep">·</span> 点击打开档案`;
  }

  /* ------------------------------------------------------------------ *
   * interaction
   * ------------------------------------------------------------------ */

  /* Screen-space candidate picking.
     The stock raycast only hits a node's small solid core and cannot hit a
     line at all. Here every visible node and evidence/relation edge is
     projected to screen pixels; the pointer then gets every target within a
     forgiving radius. That is what makes the crowded centre usable: several
     overlapping targets are offered as a list instead of guessing one. */

  // Created lazily so loading the module in 2D mode never needs THREE.
  let pickVec = null;
  function pickVector() {
    return pickVec || (pickVec = new THREE.Vector3());
  }
  const NODE_PICK_RADIUS = [20, 16, 12, 9];
  const EDGE_PICK_RADIUS = 6.5;

  function edgeEnds(edge) {
    return [nodeById.get(endId(edge.source)), nodeById.get(endId(edge.target))];
  }
  function edgeTitle(edge) {
    if (edge.kind === "relation") return edge.label || "档案关系";
    if (edge.kind === "mention") return "记忆证据";
    if (edge.kind === "loose") return "未归档证据";
    return "结构连接";
  }
  function distToSegment(px, py, ax, ay, bx, by) {
    const dx = bx - ax, dy = by - ay;
    const len2 = dx * dx + dy * dy;
    let t = len2 ? ((px - ax) * dx + (py - ay) * dy) / len2 : 0;
    t = clamp(t, 0, 1);
    const ex = px - (ax + t * dx), ey = py - (ay + t * dy);
    return Math.sqrt(ex * ex + ey * ey);
  }
  function projectToScreen(n, width, height) {
    const camera = graph && graph.camera();
    if (!camera) return null;
    const vec = pickVector();
    vec.set(n.x || 0, n.y || 0, n.z || 0).project(camera);
    if (vec.z < -1 || vec.z > 1) return null;
    return {
      x: (vec.x * 0.5 + 0.5) * width,
      y: (-vec.y * 0.5 + 0.5) * height,
    };
  }

  function collectCandidates(cx, cy) {
    if (orbit) return pickOrbit(cx, cy);
    if (!graph || !scope) return [];
    const width = graph.width() || window.innerWidth;
    const height = graph.height() || window.innerHeight;
    const nodeHits = [];
    for (const n of scope.nodes) {
      if (isBlocked(n)) continue;
      const obj = objects.get(n.id);
      if (!obj || !obj.visible) continue;
      const p = projectToScreen(n, width, height);
      if (!p) continue;
      const d = Math.hypot(p.x - cx, p.y - cy);
      if (d <= NODE_PICK_RADIUS[n.layer] + 2) nodeHits.push({ kind: "node", node: n, dist: d });
    }
    const clusterHits = [];
    if (clusterRoot && clusterRoot.visible && state.clusterMode !== "off" && scope.__clusters) {
      const camera = graph.camera();
      const fov = (camera && camera.fov) || 50;
      const fovScale = (height * 0.5) / Math.tan((fov * Math.PI / 180) / 2);
      for (const [key, group] of clusterObjects) {
        const p = projectToScreen({ x: group.position.x, y: group.position.y, z: group.position.z }, width, height);
        if (!p) continue;
        const dx = group.position.x - (camera ? camera.position.x : 0);
        const dy = group.position.y - (camera ? camera.position.y : 0);
        const dz = group.position.z - (camera ? camera.position.z : 0);
        const depth = Math.max(1, Math.hypot(dx, dy, dz));
        const worldR = group.userData.radius * (group.userData.expanded ? 0.84 : 1);
        const screenR = Math.min(180, worldR * fovScale / depth);
        const d = Math.hypot(p.x - cx, p.y - cy);
        if (d <= Math.max(22, screenR)) {
          clusterHits.push({
            kind: "cluster",
            key,
            cluster: scope.__clusters.get(key) || null,
            group,
            dist: d,
          });
        }
      }
      clusterHits.sort((a, b) => a.dist - b.dist);
    }
    const edgeHits = [];
    for (const e of scope.edges) {
      if (e.kind === "layer") continue; // scaffolding, not a meaningful target
      if (!linkVisibleFor(e)) continue;
      const a = nodeById.get(endId(e.source));
      const b = nodeById.get(endId(e.target));
      if (!a || !b) continue;
      const pa = projectToScreen(a, width, height);
      const pb = projectToScreen(b, width, height);
      if (!pa || !pb) continue;
      const d = distToSegment(cx, cy, pa.x, pa.y, pb.x, pb.y);
      if (d <= EDGE_PICK_RADIUS) edgeHits.push({ kind: "edge", edge: e, dist: d });
    }
    nodeHits.sort((a, b) => a.dist - b.dist);
    edgeHits.sort((a, b) => a.dist - b.dist);
    // Nodes come first as a group: an edge is a long line that happens to pass
    // under the pointer, while a node inside the pick radius is a deliberate
    // target. Without this, a dense core lists a hundred edges before the
    // star someone aimed at. Distance still orders within each group.
    return nodeHits.concat(clusterHits, edgeHits);
  }

  function applyPickHover(candidates) {
    const primary = candidates[0] || null;
    const hoverId = primary && primary.kind === "node" ? primary.node.id : null;
    const hoverEdge = primary && primary.kind === "edge" ? primary.edge.id : null;
    const changed = hoverId !== state.hoverId || hoverEdge !== state.hoverEdge;
    state.hoverId = hoverId;
    state.hoverEdge = hoverEdge;
    if (changed) applyVisuals();
    updatePickTip(primary, candidates);
  }

  function onGraphPointerMove(ev) {
    if (!scope || !graph || !entranceDone || orbit?.intro) return;
    lastPointer = { x: ev.clientX, y: ev.clientY };
    if (pickFrame) return;
    pickFrame = requestAnimationFrame(() => {
      pickFrame = 0;
      if (!lastPointer || !scope) return;
      const host = $("graph");
      if (!host) return;
      const rect = host.getBoundingClientRect();
      pickList = collectCandidates(lastPointer.x - rect.left, lastPointer.y - rect.top);
      applyPickHover(pickList);
    });
  }

  function hidePickTip() {
    const tip = $("pickTip");
    if (tip) tip.classList.remove("show");
  }

  function updatePickTip(primary, candidates) {
    const tip = $("pickTip");
    if (!tip || !lastPointer) return;
    if (!primary) { tip.classList.remove("show"); return; }
    let html;
    if (primary.kind === "cluster") {
      const cluster = primary.cluster;
      const expanded = state.expandedClusters.has(primary.key);
      const name = cluster ? clusterNameOf(cluster) : "簇";
      const count = cluster ? cluster.count : 0;
      html = `<i style="--c:${cluster ? typeColor(cluster.type) : palette.muted}"></i>
        <b>${esc(truncate(name, 30))}</b>
        <span>${state.clusterMode === "type" ? "类型簇" : "聚类簇"} · ${count} 个节点 · ${expanded ? "点击收起" : "点击展开"}</span>`;
    } else if (primary.kind === "node") {
      const n = primary.node;
      html = `<i style="--c:${typeColor(n.type)}"></i>
        <b>${esc(truncate(nameOf(n), 34))}</b>
        <span>${LAYER_NAME[n.layer]} · ${esc(typeLabel(n.type))}</span>`;
    } else {
      const [a, b] = edgeEnds(primary.edge);
      html = `<i class="edge"></i><b>${esc(edgeTitle(primary.edge))}</b>
        <span>${esc(truncate(a ? nameOf(a) : "?", 20))} ↔ ${esc(truncate(b ? nameOf(b) : "?", 20))}</span>`;
    }
    if (candidates.length > 1) {
      html += `<span class="more">${candidates.length} 个目标重叠 · 点击可挑选</span>`;
    }
    tip.innerHTML = html;
    tip.classList.add("show");
    const pad = 12;
    let left = lastPointer.x + 16;
    let top = lastPointer.y + 18;
    const box = tip.getBoundingClientRect();
    if (left + box.width > window.innerWidth - pad) left = lastPointer.x - box.width - 14;
    if (top + box.height > window.innerHeight - pad) top = lastPointer.y - box.height - 14;
    tip.style.left = Math.max(pad, left) + "px";
    tip.style.top = Math.max(pad, top) + "px";
  }

  function candidateInfo(c) {
    if (c.kind === "cluster") {
      const cluster = c.cluster || (scope && scope.__clusters ? scope.__clusters.get(c.key) : null);
      const expanded = state.expandedClusters.has(c.key);
      return {
        name: cluster ? clusterNameOf(cluster) : "簇",
        sub: `团簇 · ${cluster ? cluster.count : 0} 个节点 · ${expanded ? "点击收起" : "点击展开"}`,
        color: cluster ? typeColor(cluster.type) : palette.muted,
        edge: false,
      };
    }
    if (c.kind === "node") {
      return { name: nameOf(c.node), sub: `${LAYER_NAME[c.node.layer]} · ${typeLabel(c.node.type)}`, color: typeColor(c.node.type), edge: false };
    }
    const [a, b] = edgeEnds(c.edge);
    return {
      name: edgeTitle(c.edge),
      sub: `${a ? truncate(nameOf(a), 18) : "?"} ↔ ${b ? truncate(nameOf(b), 18) : "?"}`,
      color: palette.accent, edge: true,
    };
  }

  function openPickMenu(candidates, clientX, clientY) {
    const menu = $("pickMenu");
    if (!menu) return;
    // Show every hit; the tip and the header quote the same number.
    const list = candidates;
    const rows = list.map((c, i) => {
      const info = candidateInfo(c);
      return `<button class="pm-row" type="button" data-i="${i}">
        <i class="${info.edge ? "edge" : ""}" style="--c:${info.color}"></i>
        <span class="pm-main">
          <span class="pm-name">${esc(info.name)}</span>
          <span class="pm-sub">${esc(info.sub)}</span>
        </span>
      </button>`;
    }).join("");
    menu.innerHTML = `<div class="pm-head">这里有 ${candidates.length} 个目标重叠 · 选择一个</div>${rows}`;
    menu._candidates = list;
    menu.querySelectorAll(".pm-row").forEach((row) => {
      row.addEventListener("click", () => activateCandidate(menu._candidates[Number(row.dataset.i)]));
    });
    menu.classList.add("open");
    menu.style.left = "0px";
    menu.style.top = "0px";
    const box = menu.getBoundingClientRect();
    const left = clamp(clientX + 10, 8, Math.max(8, window.innerWidth - box.width - 10));
    const top = clamp(clientY + 12, 8, Math.max(8, window.innerHeight - box.height - 10));
    menu.style.left = left + "px";
    menu.style.top = top + "px";
  }

  function closePickMenu() {
    const menu = $("pickMenu");
    if (!menu) return;
    menu.classList.remove("open");
    menu.innerHTML = "";
    menu._candidates = null;
  }

  function activateCandidate(c) {
    if (!c) return;
    closePickMenu();
    hidePickTip();
    if (c.kind === "cluster") {
      toggleCluster(c.key);
      return;
    }
    if (c.kind === "node") {
      selectNode(c.node.id, { open: true, focusCamera: true });
      return;
    }
    openEdgeDetail(c.edge);
  }

  function openGraphClick(ev) {
    if (!scope || !graph || !entranceDone) return;
    const host = $("graph");
    const rect = host.getBoundingClientRect();
    const candidates = collectCandidates(ev.clientX - rect.left, ev.clientY - rect.top);
    if (!candidates.length) {
      closePickMenu();
      onBackground();
      return;
    }
    if (candidates.length === 1) {
      activateCandidate(candidates[0]);
      return;
    }
    openPickMenu(candidates, ev.clientX, ev.clientY);
  }

  function bindPicking() {
    const host = $("graph");
    if (!host) return;
    host.addEventListener("pointermove", onGraphPointerMove, { passive: true });
    host.addEventListener("pointerleave", () => {
      lastPointer = null;
      if (state.hoverId || state.hoverEdge) {
        state.hoverId = null;
        state.hoverEdge = null;
        applyVisuals();
      }
      hidePickTip();
    });
    host.addEventListener("pointerdown", (ev) => {
      const hadMenu = $("pickMenu").classList.contains("open");
      pointerDown = { x: ev.clientX, y: ev.clientY, t: performance.now() };
      suppressClick = hadMenu;
      closePickMenu();
    });
    host.addEventListener("pointerup", (ev) => {
      if (!pointerDown) return;
      const moved = Math.hypot(ev.clientX - pointerDown.x, ev.clientY - pointerDown.y);
      if (moved > 6 || performance.now() - pointerDown.t > 900) suppressClick = true;
      pointerDown = null;
    });
    host.addEventListener("click", (ev) => {
      if (suppressClick) { suppressClick = false; return; }
      openGraphClick(ev);
    });
    document.addEventListener("pointerdown", (ev) => {
      const menu = $("pickMenu");
      if (menu && menu.classList.contains("open") && !menu.contains(ev.target)) closePickMenu();
    });
  }

  function onBackground() {
    if (!state.selectedId && !state.selectedEdge && !drawer.classList.contains("open")) {
      closePickMenu();
      return;
    }
    clearSelection();
  }

  function selectNode(id, opts = {}) {
    const n = nodeById.get(id);
    if (!n) return;
    if (orbit && (orbit.star === n || (n.layer === 3 && hopAdj.get(orbit.star.id)?.has(id)))) {
      selectSatellite(n);
      return;
    }
    const toFocus = state.view === "galaxy" && n.layer === 2 && n.type === "person" && opts.open !== false;
    if (toFocus || orbit) {
      orbitOrigin = orbit ? orbit.hits.find(h => h.node === n) : is2DMode()
        ? worldToScreen2D(n.__2x, n.__2y) : projectToScreen(n, innerWidth, innerHeight);
    }
    if (drawer.classList.contains("folded") || (!state.toolsCollapsed && innerWidth <= 760)) collapseSheet(false);
    state.selectedId = id;
    state.selectedEdge = null;
    if (opts.subgraph !== false && state.view !== "timeline") {
      state.subgraphCenter = id;
    }
    if (state.view === "galaxy" && state.clusterMode !== "off" && n.layer >= 2 && expandClusterOfNode(n)) {
      rebuildPrunedEdges();
      applyEdgePolicy();
    }
    if (toFocus) { setView("focus"); return; }
    if (state.view === "focus") {
      setupFocus();
      updateBreadcrumb();
      updateFocusControls();
      return;
    }
    if (opts.open !== false) {
      renderDetail(n);
      drawer.classList.add("open");
    }
    applyVisuals();
    if (state.view === "timeline") frameTimeline();
    else if (opts.focusCamera !== false) flyToNode(n);
    updateBreadcrumb();
    updateFocusControls();
  }

  function clearSelection() {
    state.selectedId = null;
    state.selectedEdge = null;
    state.hoverId = null;
    state.hoverEdge = null;
    state.subgraphCenter = null;
    closePickMenu();
    hidePickTip();
    drawer.classList.remove("open");
    updateFocusControls();
    if (state.view === "focus") {
      setView("galaxy");
      updateBreadcrumb();
      return;
    }
    applyVisuals();
    updateBreadcrumb();
    if (state.view === "galaxy" || state.view === "health") {
      flyGalaxy(850);
    } else if (state.view === "timeline") {
      if (is2DMode()) {
        // Keep the user's pan/zoom in the 2D timeline; a near miss on a small
        // node should clear the selection, not snap the camera back to overview.
        schedule2DRender();
        labelsDirty = true;
      } else if (graph) {
        frameTimeline();
      }
    }
  }

  function flyToNode(n) {
    if (is2DMode()) {
      const d = init2D();
      if (!d) return;
      const wx = Number.isFinite(n.__2x) ? n.__2x : 0;
      const wy = Number.isFinite(n.__2y) ? n.__2y : 0;
      const scale = clamp(Math.max(d.cam.scale, n.layer <= 1 ? 0.85 : 1.15), 0.35, 2.4);
      animate2DCamera(wx, wy, scale, 420);
      return;
    }
    if (!graph) return;
    const dist = n.layer === 0 ? 460 : n.layer === 1 ? 320 : n.layer === 2 ? 170 : 92;
    const x = n.x || 0, y = n.y || 0, z = n.z || 0;
    if (isPlanar()) {
      // Stay square to the plane so the picked node is not foreshortened.
      moveCamera3D({ x, y, z: z + dist }, { x, y, z }, reducedMotion ? 0 : 420);
      return;
    }
    let dx = x, dy = y, dz = z;
    const len = Math.hypot(dx, dy, dz);
    if (len < 1e-4) { dx = 0; dy = 0; dz = 1; }
    else { dx /= len; dy /= len; dz /= len; }
    moveCamera3D(
      { x: x + dx * dist, y: y + dy * dist + dist * 0.22, z: z + dz * dist },
      { x, y, z },
      reducedMotion ? 0 : 420
    );
  }

  function rerunSearch() {
    if (!scope) return;
    const q = compact(searchInput.value);
    state.query = q;
    if (q) {
      state.matches = new Set();
      for (const n of scope.nodes) {
        if (textOf(n).includes(q)) state.matches.add(n.id);
      }
    } else {
      state.matches.clear();
    }
    searchHits.textContent = q ? `${state.matches.size} 命中` : "";
    $("searchFull").hidden = !q || state.matches.size || state.dataMode !== "overview";
    applyVisuals();
  }

  function focusFirstMatch() {
    if (!state.query) return;
    const first = [...state.matches]
      .map((id) => nodeById.get(id))
      .filter(Boolean)
      .sort((a, b) => a.layer - b.layer || (Number(b.importance) || 0) - (Number(a.importance) || 0))[0];
    if (!first) return;
    setMobileSearch(false);
    selectNode(first.id, { open: true, focusCamera: true });
  }

  /* ------------------------------------------------------------------ *
   * node list & deep-link location
   * ------------------------------------------------------------------ */

  function openNodeList() {
    const modal = $("nodeListModal");
    if (!modal || !scope) return;
    closePickMenu();
    hidePickTip();
    modal.hidden = false;
    const input = $("nodeListSearch");
    if (input) input.value = "";
    renderNodeList();
    if (input) setTimeout(() => input.focus(), 0);
  }

  function closeNodeList() {
    const modal = $("nodeListModal");
    if (modal) modal.hidden = true;
  }

  function renderNodeList() {
    if (!scope) return;
    const itemsEl = $("nodeListItems");
    const metaEl = $("nodeListMeta");
    if (!itemsEl) return;
    const query = compact(($("nodeListSearch") || {}).value || "");
    const sort = ($("nodeListSort") || {}).value || "importance";
    let list = scope.nodes.slice();
    if (query) list = list.filter((n) => textOf(n).includes(query));
    list.sort((a, b) => {
      if (sort === "name") return String(nameOf(a)).localeCompare(String(nameOf(b)), "zh-CN");
      if (sort === "degree") {
        return (Number(b.degree) || 0) - (Number(a.degree) || 0)
          || (Number(b.importance) || 0) - (Number(a.importance) || 0);
      }
      return (Number(b.importance) || 0) - (Number(a.importance) || 0)
        || (Number(b.degree) || 0) - (Number(a.degree) || 0);
    });
    const limit = 300;
    const shown = list.slice(0, limit);
    const sortLabel = sort === "degree" ? "连接度" : sort === "name" ? "名称" : "权重";
    if (metaEl) {
      metaEl.textContent = query
        ? `匹配 ${list.length} 个节点，显示前 ${shown.length} 个`
        : `共 ${list.length} 个节点，按${sortLabel}排序，显示前 ${shown.length} 个`;
    }
    if (!shown.length) {
      itemsEl.innerHTML = '<div class="empty-note" style="padding:18px;text-align:center">没有匹配的节点</div>';
      return;
    }
    itemsEl.innerHTML = shown.map((n) => {
      const color = state.view === "health" && n.layer === 3 && n.loose ? palette.danger : typeColor(n.type);
      const layerLabel = n.layer === 0 ? "ROOT" : LAYER_NAME[n.layer];
      const community = n.communityLabel ? ` · ${esc(truncate(n.communityLabel, 16))}` : "";
      return `<button class="nl-row" type="button" data-id="${esc(n.id)}">
        <span class="nl-dot" style="--c:${color}"></span>
        <span class="nl-main">
          <span class="nl-name">${esc(truncate(nameOf(n), 48))}</span>
          <span class="nl-sub">${layerLabel} · ${esc(typeLabel(n.type))} · 权重 ${(Number(n.importance) || 0).toFixed(1)} · 连接 ${Number(n.degree) || 0}${community}</span>
        </span>
        <span class="nl-go">定位</span>
      </button>`;
    }).join("");
  }

  function locateNode(id) {
    const n = nodeById.get(id);
    if (!n) return;
    if (state.view === "timeline") setView("galaxy");
    selectNode(n.id, { open: true, focusCamera: true });
  }

  function resolveFocusNode(raw) {
    if (!raw || !scope) return null;
    const text = String(raw).trim();
    if (!text) return null;
    if (nodeById.has(text)) return nodeById.get(text);
    const id = text.indexOf("|") >= 0 ? text.split("|").pop() : text;
    return nodeById.get(`e|${scope.id}|${id}`)
      || nodeById.get(`p|${scope.id}|${id}`)
      || nodeById.get(`t|${scope.id}|${id}`)
      || null;
  }

  async function handleFocusQuery(raw) {
    if (!raw || !scope) return;
    let target = resolveFocusNode(raw);
    if (!target && state.dataMode === "overview") {
      const loaded = await loadFullGraph({ auto: true });
      if (loaded) target = resolveFocusNode(raw);
    }
    if (!target) {
      showToast("图谱中没有找到要定位的记忆");
      return;
    }
    setTimeout(() => {
      if (!nodeById.has(target.id)) return;
      locateNode(target.id);
      showToast("已定位：" + truncate(nameOf(target), 24));
    }, 280);
  }

  /* ------------------------------------------------------------------ *
   * chrome rendering
   * ------------------------------------------------------------------ */

  function updateScopeTrigger() {
    const label = $("scopeCurrent");
    const trigger = $("scopeTrigger");
    if (!label || !trigger) return;
    trigger.classList.toggle("loading", !!scopeLoading);
    if (scopeLoading) {
      label.textContent = "加载中 · " + labelOf(scopeLoading);
      return;
    }
    label.textContent = state.scopeId ? labelOf(state.scopeId) : "选择群或会话";
    trigger.title = state.scopeId ? `${labelOf(state.scopeId)}\n${state.scopeId}` : "选择群或会话";
  }

  function scopeMatches(entry, query) {
    if (!query) return true;
    const aliases = Array.isArray(entry.aliases) ? entry.aliases.join(" ") : "";
    return compact((entry.label || "") + " " + entry.id + " " + aliases).includes(query);
  }

  function renderScopePicker() {
    const root = $("scopeList");
    const foot = $("scopeFoot");
    if (!root) return;
    const query = compact($("scopeFilter") ? $("scopeFilter").value : "");
    const items = catalog.filter((s) => scopeMatches(s, query));
    root.innerHTML = "";
    for (const s of items) {
      const active = s.id === state.scopeId;
      const row = document.createElement("button");
      row.type = "button";
      row.className = "scope-row" + (active ? " active" : "");
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", active ? "true" : "false");
      row.dataset.scope = s.id;
      row.title = s.id;
      row.innerHTML = `
        <span class="scope-dot"></span>
        <span class="scope-row-main">
          <span class="scope-row-name">${esc(s.label || s.id)}</span>
          <span class="scope-row-id">${esc(s.id)}</span>
        </span>
        ${active ? '<svg class="check" viewBox="0 0 24 24"><path d="m5 12 5 5L20 7"></path></svg>' : ""}`;
      row.addEventListener("click", () => chooseScope(s.id));
      root.appendChild(row);
    }
    if (!items.length) {
      root.innerHTML = '<div class="scope-empty">没有匹配的群或会话</div>';
    }
    if (foot) {
      foot.innerHTML = `<span>${catalog.length} 个群 / 会话</span><span>输入名称或 ID 过滤</span>`;
    }
  }

  function chooseScope(id) {
    closePicker();
    if (id === state.scopeId) return;
    loadScope(id, false, true);
  }

  function togglePicker(force) {
    const pop = $("scopePop");
    const trigger = $("scopeTrigger");
    if (!pop || !trigger) return;
    const open = force != null ? force : !pop.classList.contains("open");
    pop.classList.toggle("open", open);
    trigger.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      const filter = $("scopeFilter");
      if (filter) filter.value = "";
      renderScopePicker();
      const active = $("scopeList").querySelector(".scope-row.active");
      if (active) active.scrollIntoView({ block: "nearest" });
      if (filter) setTimeout(() => filter.focus(), 0);
    }
  }
  function closePicker() { togglePicker(false); }

  function bindScopePicker() {
    const trigger = $("scopeTrigger");
    const filter = $("scopeFilter");
    if (trigger) trigger.addEventListener("click", (ev) => { ev.stopPropagation(); togglePicker(); });
    if (filter) {
      filter.addEventListener("input", renderScopePicker);
      filter.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") { closePicker(); trigger.focus(); }
        if (ev.key === "Enter") {
          const first = $("scopeList").querySelector(".scope-row");
          if (first) chooseScope(first.dataset.scope);
        }
      });
    }
    document.addEventListener("pointerdown", (ev) => {
      const picker = $("scopePicker");
      if (picker && !picker.contains(ev.target)) closePicker();
    });
  }

  function renderTypeChips() {
    const root = $("typeFilters");
    root.innerHTML = "";
    const types = scope.types && scope.types.length ? scope.types : TYPES.map((t) => ({
      type: t, entityCount: 0, pointCount: 0, loose: 0,
    }));
    for (const t of types) {
      if (!TYPE_META[t.type]) continue;
      const on = state.typeFilters.has(t.type);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chip " + (on ? "on" : "off");
      btn.style.setProperty("--c", typeColor(t.type));
      btn.innerHTML = `<i></i>${esc(typeLabel(t.type))}<b>${t.entityCount}</b>`;
      btn.title = `${t.entityCount} 档案 · ${t.pointCount} 记忆点`;
      btn.addEventListener("click", () => {
        if (state.typeFilters.has(t.type)) state.typeFilters.delete(t.type);
        else state.typeFilters.add(t.type);
        clustersDirty = true;
        renderTypeChips();
        applyVisuals();
      });
      root.appendChild(btn);
    }
  }

  function renderStats() {
    const s = scope.stats;
    $("statStrip").innerHTML = `
      <span><b>${s.entities}</b> L2</span>
      <span><b>${s.points}</b> L3</span>
      <span><b>${Math.round((s.linked / Math.max(1, s.points)) * 100)}%</b> 已关联</span>
      <span class="danger"><b>${s.loose}</b> 未归档</span>
      <span class="warn"><b>${s.dupPairs}</b> 疑似重复</span>`;
  }

  function renderLegend() {
    const body = $("legendBody");
    const hint = $("legendHint");
    if (!body || !scope) return;
    if (orbit) {
      body.innerHTML = '<div class="lg-row"><i style="--c:#ffda92"></i>当前档案</div>'
        + '<div class="lg-row"><i class="diamond"></i>记忆点</div>'
        + '<div class="lg-row"><i style="--c:#a09fff"></i>关联档案</div>';
      hint.textContent = is2DMode() ? "拖动平移 · 滚轮缩放" : "拖动旋转 · 滚轮缩放";
      return;
    }
    const rows = [];
    rows.push(`<div class="lg-row"><i class="hollow" style="--c:${palette.accent}"></i>root · 群作用域</div>`);
    rows.push(`<div class="lg-row"><i class="hollow" style="--c:${palette.accent}"></i>L1 · 类型索引</div>`);
    for (const t of TYPES) {
      rows.push(`<div class="lg-row"><i style="--c:${typeColor(t)}"></i>${typeLabel(t)} · L2 档案</div>`);
    }
    if (state.view === "health") {
      rows.push(`<div class="lg-row"><i style="--c:${palette.danger}"></i>未归档 L3</div>`);
      rows.push(`<div class="lg-row"><i style="--c:${palette.warn}"></i>待合并档案</div>`);
      rows.push(`<div class="lg-row"><i class="hollow" style="--c:${palette.muted}"></i>缺证据 / 已归档</div>`);
      hint.textContent = "点击队列项定位 · 合并会写回记忆库";
    } else if (state.view === "timeline") {
      rows.push(`<div class="lg-row"><i class="line" style="--c:${palette.accent}"></i>${is2DMode() ? "横轴" : "Z 轴"} = 日期</div>`);
      hint.textContent = "播放记忆生长";
    } else {
      rows.push(`<div class="lg-row"><i style="--c:${palette.accent}"></i>L3 · additive 粒子</div>`);
      hint.textContent = state.view === "focus" ? "按跳数分层" : "悬停高亮 · 点击详情";
    }
    body.innerHTML = rows.join("");
  }

  function renderQueue() {
    if (!scope) return;
    const items = scope.inbox.filter((item) => !state.inboxHidden.has(item.id));
    const mergeCount = items.filter((i) => i.kind === "merge").length;
    const looseCount = items.filter((i) => i.kind === "unlinked").length;
    const reviewCount = items.filter((i) => i.kind === "review").length;
    const head = healthPanel.querySelector(".queue-head p");
    if (head) head.textContent = `${reviewCount} 条待复核 / ${looseCount} 组未归档 / ${mergeCount} 组疑似重复，矛盾修正会直接写入正文。`;
    if (!items.length) {
      queueList.innerHTML = `<div class="queue-empty">当前没有待审核项<br>健康视图仍然可以查看档案着色。</div>`;
      return;
    }
    queueList.innerHTML = items.map((item) => {
      const merge = item.kind === "merge";
      const review = item.kind === "review";
      const color = merge ? palette.warn : review ? palette.warn : palette.danger;
      const kind = merge ? "MERGE" : review ? "REVIEW" : "UNLINKED";
      const score = merge && typeof item.score === "number" ? `<span class="qi-score">${item.score.toFixed(2)}</span>` : "";
      const sample = Array.isArray(item.sample) && item.sample.length
        ? `<div class="qi-sample">${item.sample.map((s) => esc(truncate(s, 34))).join(" · ")}</div>`
        : "";
      return `
        <div class="queue-item" data-id="${esc(item.id)}">
          <div class="qi-top">
            <span class="qi-kind" style="--c:${color}">${kind}</span>
            <span style="font-size:10.5px;color:var(--faint)">${esc(typeLabel(item.type))}</span>
            ${score}
          </div>
          <div class="qi-title">${esc(item.title)}</div>
          <div class="qi-note">${esc(item.note)}</div>
          ${sample}
          <div class="qi-actions">
            <button class="qi-btn primary" data-act="act" type="button">${merge ? "合并" : review ? "查看" : "查看"}</button>
            <button class="qi-btn" data-act="locate" type="button">定位</button>
            <button class="qi-btn" data-act="ignore" type="button">忽略</button>
          </div>
        </div>`;
    }).join("");
    queueList.querySelectorAll(".queue-item").forEach((row) => {
      const id = row.dataset.id;
      const item = scope.inbox.find((x) => x.id === id);
      if (!item) return;
      const merge = item.kind === "merge";
      const review = item.kind === "review";
      row.querySelector('[data-act="act"]').addEventListener("click", async (ev) => {
        if (review) {
          if (item.target) selectNode(item.target, { open: true, focusCamera: true });
          return;
        }
        if (!merge) {
          if (item.target) selectNode(item.target, { open: true, focusCamera: true });
          showToast("这个点还没有挂靠档案：在详情里点「挂靠到档案…」输入名字即可。");
          return;
        }
        const fromId = archiveId(item.target2);
        const intoId = archiveId(item.target);
        const from = nodeById.get(item.target2);
        const into = nodeById.get(item.target);
        if (!fromId || !intoId) return;
        const question = "把「" + (from ? from.name : fromId) + "」合并到「" +
          (into ? into.name : intoId) + "」？\n原档案会保留为墓碑，可回滚。";
        if (!(await confirmDialog("合并档案", question, "合并"))) return;
        await runAction(ev.currentTarget, () => postForm("/memory/merge", {
          scope: state.scopeId, from: fromId, into: intoId, note: item.note || "",
        }), "已合并，正在刷新…");
      });
      row.querySelector('[data-act="locate"]').addEventListener("click", () => {
        if (item.target) selectNode(item.target, { open: false, focusCamera: true });
        if (item.target2) showToast("另一侧档案已高亮为待合并候选");
      });
      row.querySelector('[data-act="ignore"]').addEventListener("click", () => {
        state.inboxHidden.add(id);
        renderQueue();
      });
    });
  }

  /* ------------------------------------------------------------------ *
   * detail drawer
   * ------------------------------------------------------------------ */

  function typeChip(n) {
    const color = state.view === "health" && n.layer === 3 && n.loose ? palette.danger : typeColor(n.type);
    return `<span class="type-chip" style="--c:${color}">${esc(typeLabel(n.type))}</span>`;
  }

  function closeButton() {
    return `<button class="close" type="button" data-close="1" title="关闭">
      <svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6 6 18"></path></svg></button>`;
  }

  function actionRow() {
    return `<div class="actions">
      <button class="action" data-act="edit" type="button">编辑</button>
      <button class="action" data-act="archive" type="button">归档</button>
      <button class="action primary" data-act="merge" type="button">合并到…</button>
      <button class="action danger" data-act="delete" type="button">删除</button>
    </div>`;
  }

  // An edge has no entry of its own: it is derived from a point's entity_ids
  // or an archive's explicit relation. The drawer therefore shows the relation
  // and both endpoints instead of pretending the edge is editable.
  function openEdgeDetail(edge) {
    if (!edge) return;
    state.selectedId = null;
    state.selectedEdge = edge.id;
    applyVisuals();
    updateBreadcrumb();
    closePickMenu();
    hidePickTip();
    const [a, b] = edgeEnds(edge);
    const label = edgeTitle(edge);
    const kind = edge.kind === "relation" ? "RELATION" : edge.kind === "mention" ? "EVIDENCE" : "LOOSE";
    drawerHead.innerHTML = `
      <span class="layer-chip">${kind}</span>
      <span class="type-chip" style="--c:${palette.accent}">${esc(label)}</span>
      ${closeButton()}`;
    drawerHead.querySelector("[data-close]").addEventListener("click", clearSelection);
    const linkRow = (n) => n ? `<button class="entity-link" data-id="${esc(n.id)}" type="button">
        <span class="dot" style="--c:${typeColor(n.type)}"></span>
        <span>${esc(nameOf(n))}</span>
        <span class="sub" style="margin-left:auto;color:var(--faint);font-size:10.5px">${LAYER_NAME[n.layer]} · ${esc(typeLabel(n.type))}</span>
      </button>` : "";
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(label)}</h2>
      <div class="detail-sub">这条线连接下面两个记忆对象。${edge.note ? "关系备注：" + esc(edge.note) : "点击任一端点可打开它的档案。"}</div>
      <div class="section">
        <div class="section-head"><h3>端点</h3><span class="count">2</span></div>
        <div class="point-list">${linkRow(a)}${linkRow(b)}</div>
      </div>
      <div class="section">
        <div class="section-head"><h3>关系数据</h3></div>
        <div class="meta-grid">
          <dt>连接类型</dt><dd>${esc(edge.kind)}</dd>
          <dt>关系名</dt><dd>${esc(edge.label || "—")}</dd>
          <dt>记忆层级</dt><dd>L${edge.layer}</dd>
        </div>
      </div>`;
    drawerScroll.querySelectorAll(".entity-link").forEach((row) => {
      row.addEventListener("click", () => selectNode(row.dataset.id, { open: true, focusCamera: true }));
    });
    drawer.classList.add("open");
  }

  function renderDetail(n) {
    if (!n) {
      drawer.classList.remove("open");
      return;
    }
    drawerScroll.scrollTop = 0;
    drawerHead.innerHTML = `
      <span class="layer-chip">${n.layer === 0 ? "ROOT" : LAYER_NAME[n.layer]}</span>
      <span class="drawer-name">${esc(truncate(nameOf(n), 24))}</span>
      ${typeChip(n)}
      ${closeButton()}`;
    drawerHead.querySelector("[data-close]").addEventListener("click", () => {
      if (orbit && orbit.star !== n) selectSatellite(orbit.star);
      else clearSelection();
    });

    if (n.layer === 0) renderRootDetail(n);
    else if (n.layer === 1) renderTypeDetail(n);
    else if (n.layer === 2) renderEntityDetail(n);
    else renderPointDetail(n);
    if (orbit && n.layer === 3) {
      const back = document.createElement("button");
      back.type = "button";
      back.className = "tool-btn";
      back.id = "backToStar";
      back.textContent = "← 返回「" + truncate(orbit.star.name, 16) + "」档案";
      back.addEventListener("click", () => selectSatellite(orbit.star));
      drawerScroll.prepend(back);
    }
    bindActionButtons();
  }

  function bindActionButtons() {
    const node = nodeById.get(state.selectedId);
    drawerScroll.querySelectorAll(".action").forEach((btn) => {
      btn.addEventListener("click", async () => {
        if (!node || node.layer < 2) {
          showToast("这一层没有可编辑的档案。");
          return;
        }
        const archive = archiveId(node.id);
        if (!archive) return;
        const act = btn.dataset.act;
        if (act === "edit") {
          const before = node.content || "";
          const next = await promptDialog("编辑记忆正文", "", before, "保存");
          if (next == null || next === before) return;
          await runAction(btn, () => postForm("/memory/edit", {
            scope: state.scopeId, id: archive, content: next,
          }), "已保存，正在刷新…");
        } else if (act === "archive") {
          if (!(await confirmDialog("归档记忆", "归档后这条记忆不再参与检索，可在管理页恢复。继续？", "归档"))) return;
          await runAction(btn, () => postForm("/memory/archive", {
            scope: state.scopeId, id: archive, archived: "1",
          }), "已归档，正在刷新…");
        } else if (act === "delete") {
          if (!(await confirmDialog("永久删除", "永久删除这条记忆及其全部修订？此操作不可撤销。", "永久删除"))) return;
          await runAction(btn, () => postForm("/memory/delete", {
            scope: state.scopeId, id: archive,
          }), "已删除，正在刷新…");
        } else if (act === "merge") {
          const answer = await promptDialog("合并到目标档案", "输入要合并到的目标档案 ID 或名称\n（当前档案会变成墓碑）", "", "下一步");
          if (!answer) return;
          const target = findArchive(answer.trim(), archive);
          if (!target) {
            showToast("没有找到唯一的目标档案，请检查 ID 或名称。");
            return;
          }
          if (!(await confirmDialog("确认合并", `把「${node.name}」合并到「${target.name}」？`, "合并"))) return;
          await runAction(btn, () => postForm("/memory/merge", {
            scope: state.scopeId, from: archive, into: archiveId(target.id),
          }), "已合并，正在刷新…");
        } else {
          showToast(`未知操作：${act}`);
        }
      });
    });
  }

  function renderRootDetail(n) {
    const s = scope.stats;
    const typeRows = scope.types.map((t) => `
      <button class="entity-link" data-type="${esc(t.type)}" type="button">
        <span class="dot" style="--c:${typeColor(t.type)}"></span>
        <span>${esc(typeLabel(t.type))}</span>
        <span class="sub" style="margin-left:auto;color:var(--faint);font-size:10.5px">${t.entityCount} 档案 / ${t.pointCount} 点</span>
      </button>`).join("");
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(nameOf(n))}</h2>
      <div class="detail-sub">记忆以会话作用域隔离：中心是群，向外依次是类型索引、实体档案与记忆点。</div>
      <div class="meta-grid">
        <dt>L2 档案</dt><dd>${s.entities}</dd>
        <dt>L3 记忆点</dt><dd>${s.points}</dd>
        <dt>已关联</dt><dd>${s.linked} · ${Math.round((s.linked / Math.max(1, s.points)) * 100)}%</dd>
        <dt>未归档</dt><dd style="color:var(--danger)">${s.loose}</dd>
        <dt>疑似重复</dt><dd style="color:var(--warn)">${s.dupPairs} 组</dd>
        <dt>待复核</dt><dd style="color:var(--warn)">${s.review || 0}</dd>
        <dt>覆盖日期</dt><dd>${esc((s.days[0] || "—") + " → " + (s.days[s.days.length - 1] || "—"))}</dd>
      </div>
      <div class="section">
        <div class="section-head"><h3>类型索引</h3><span class="count">L1</span></div>
        <div class="point-list">${typeRows}</div>
      </div>
      <div class="section">
        <div class="section-head"><h3>数据来源</h3></div>
        <div class="empty-note">生成于 ${esc(DATA.generatedAt)}，实时读取自记忆库。视图间的搜索、过滤与选中会保持。</div>
      </div>`;
    drawerScroll.querySelectorAll(".entity-link").forEach((row) => {
      row.addEventListener("click", () => {
        const id = `t|${scope.id}|${row.dataset.type}`;
        selectNode(id, { open: true, focusCamera: true });
      });
    });
  }

  function renderTypeDetail(n) {
    const list = scope.nodes
      .filter((x) => x.layer === 2 && x.type === n.type)
      .sort((a, b) => (b.counts.points || 0) - (a.counts.points || 0));
    const rows = list.map((e) => `
      <button class="entity-link" data-id="${esc(e.id)}" type="button">
        <span class="dot" style="--c:${typeColor(e.type)}"></span>
        <span>${esc(e.name)}</span>
        <span class="sub" style="margin-left:auto;color:var(--faint);font-size:10.5px">${e.counts.points} 点</span>
      </button>`).join("");
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(nameOf(n))}</h2>
      <div class="detail-sub">${esc(n.summary || "")}</div>
      <div class="meta-grid">
        <dt>档案</dt><dd>${n.counts.l2}</dd>
        <dt>记忆点</dt><dd>${n.counts.l3}</dd>
        <dt>未归档</dt><dd>${n.counts.loose || 0}</dd>
      </div>
      <div class="section">
        <div class="section-head"><h3>档案列表</h3><span class="count">${list.length}</span></div>
        <div class="point-list">${rows || '<div class="empty-note">该类型暂无档案。</div>'}</div>
      </div>`;
    drawerScroll.querySelectorAll(".entity-link").forEach((row) => {
      row.addEventListener("click", () => selectNode(row.dataset.id, { open: true, focusCamera: true }));
    });
  }

  function renderEntityDetail(n) {
    const points = memoriesOf(n);
    const total = Math.max(points.length, Number(n.counts?.points) || 0);
    const partial = total > points.length;
    const count = partial ? points.length + " / " + total : String(points.length);
    const flags = n.flags || [];
    const status = [
      n.archived ? "已归档" : "活跃",
      n.review ? (REVIEW_LABELS[n.review] || n.review) : "",
      n.staleAfter && Date.parse(n.staleAfter) <= Date.now() ? "已过期" : "",
      flags.includes("review:merge") ? "待合并" : "",
      flags.includes("no-evidence") ? "缺证据" : "",
    ].filter(Boolean).join(" · ");
    const rows = points.map((p) => `
      <button class="point-row" data-id="${esc(p.id)}" type="button">
        <span class="day">${esc(p.day || "—")}</span>
        <span class="txt">${esc(truncate(p.summary || p.name, 90))}</span>
      </button>`).join("");
    const tags = (n.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
    const people = renderParticipantChips(n.participants);
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(n.name)}</h2>
      <div class="detail-sub">${esc(n.summary || "暂无摘要")}</div>
      <div class="section memory-list">
        <div class="section-head"><h3>记忆点</h3><span class="count">${count}</span><span class="sort-note">最新在前</span>
          ${points.length && state.view !== "timeline" ? '<button id="memoryTimeline" class="tool-btn" type="button">查看时间线　→</button>' : ""}</div>
        <div class="point-list">${rows || (partial ? "" : '<div class="empty-note">该档案还没有记忆点。</div>')}</div>
        ${partial ? state.dataMode === "overview" ? '<button type="button" class="tool-btn" id="loadMentions">加载完整图谱查看其余记忆</button>' : '<div class="empty-note">当前图谱只包含部分关联记忆。</div>' : ""}
      </div>
      <div class="meta-grid">
        <dt>档案 ID</dt><dd style="font-family:var(--mono);font-size:10.5px">${esc(n.id.split("|")[2])}</dd>
        <dt>状态</dt><dd>${esc(status)}</dd>
        <dt>更新</dt><dd>${esc(fmtDay(n.ts))}</dd>
        <dt>记忆点</dt><dd>${count}</dd>
        <dt>修订</dt><dd>${n.revisions || 0}</dd>
      </div>
      ${tags ? `<div class="section"><div class="section-head"><h3>标签</h3></div><div class="tags">${tags}</div></div>` : ""}
      ${people ? `<div class="section"><div class="section-head"><h3>参与者</h3><span class="count">${(n.participants || []).length}</span></div><div class="tags">${people}</div></div>` : ""}
      ${n.review || n.reviewPatch ? `<div class="section" id="reviewSection">
        <div class="section-head"><h3>证据复核</h3><span class="count">${esc(REVIEW_LABELS[n.review] || n.review || "已过期")}</span></div>
        <div class="empty-note">${esc(n.reviewNote || "夜间复核标记了这条档案。")}</div>
        ${n.reviewPatch ? `<div class="section-head" style="margin-top:10px"><h3>建议正文</h3></div><div class="prose">${esc(n.reviewPatch)}</div>` : ""}
        <div style="margin-top:8px;display:flex;gap:8px">
          ${n.reviewPatch ? `<button class="action primary" id="adoptPatch" type="button">采纳建议正文</button>` : ""}
          <button class="action" id="clearReview" type="button">标记已处理</button>
        </div>
      </div>` : ""}
      <div class="section"><div class="section-head"><h3>操作</h3></div>${actionRow()}</div>`;
    drawerScroll.querySelector(".point-list").addEventListener("click", ev => {
      const row = ev.target.closest(".point-row");
      if (row) selectNode(row.dataset.id, { open: true, focusCamera: true });
    });
    $("loadMentions")?.addEventListener("click", () => loadFullGraph());
    $("memoryTimeline")?.addEventListener("click", () => {
      state.timeCursor = normTime(points[0]);
      state.selectedId = points[0].id;
      setView("timeline");
    });
    drawerScroll.querySelectorAll("[data-participant]").forEach((btn) => {
      btn.addEventListener("click", () => openParticipant(btn.dataset.participant));
    });
    const archive = n.id.split("|")[2];
    const adopt = $("adoptPatch");
    if (adopt) {
      adopt.addEventListener("click", async () => {
        if (!(await confirmDialog("采纳建议正文", "用建议正文替换当前档案？原正文会保留在修订快照里。", "采纳"))) return;
        await runAction(adopt, async () => {
          await postForm("/memory/edit", { scope: state.scopeId, id: archive, content: n.reviewPatch });
          await postForm("/memory/review", { scope: state.scopeId, id: archive, review: "", note: "" });
        }, "已采纳建议正文，正在刷新…");
      });
    }
    const clear = $("clearReview");
    if (clear) {
      clear.addEventListener("click", async () => {
        await runAction(clear, () => postForm("/memory/review", {
          scope: state.scopeId, id: archive, review: "", note: "",
        }), "已标记处理，正在刷新…");
      });
    }
  }

  function renderPointDetail(n) {
    const parents = linkedNodes(n, 2);
    const tags = (n.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
    const people = renderParticipantChips(n.participants);
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(n.summary || n.name)}</h2>
      <div class="detail-sub">${esc(truncate(n.content, 160))}</div>
      <div class="meta-grid">
        <dt>日期</dt><dd>${esc(n.day || fmtDay(n.ts))}</dd>
        <dt>类型</dt><dd>${esc(typeLabel(n.type))}</dd>
        <dt>归属</dt><dd>${parents.length ? esc(parents.map((p) => p.name).join("、")) : '<span style="color:var(--danger)">未归档</span>'}</dd>
        <dt>记忆点 ID</dt><dd style="font-family:var(--mono);font-size:10.5px">${esc(n.id.split("|")[2])}</dd>
      </div>
      ${n.content ? `<div class="section"><div class="section-head"><h3>内容</h3></div><div class="prose">${esc(n.content)}</div></div>` : ""}
      <div class="section">
        <div class="section-head"><h3>所属档案</h3><span class="count">${parents.length}</span></div>
        ${parents.length
          ? parents.map((p) => `<button class="entity-link" data-goto="${esc(p.id)}" type="button"><span class="dot" style="--c:${typeColor(p.type)}"></span><span>${esc(p.name)}</span><span class="arrow">→</span></button>`).join("")
          : '<div class="empty-note">这条记忆还没有归属。点击下面的「挂靠到档案」选择它属于谁。</div>'}
        <div style="margin-top:8px"><button class="action primary" id="attachBtn" type="button">${parents.length ? "再挂靠一个档案…" : "挂靠到档案…"}</button></div>
      </div>
      ${tags ? `<div class="section"><div class="section-head"><h3>标签</h3></div><div class="tags">${tags}</div></div>` : ""}
      ${people ? `<div class="section"><div class="section-head"><h3>参与者</h3></div><div class="tags">${people}</div></div>` : ""}
      <div class="section">
        <div class="section-head"><h3>证据</h3></div>
        <div class="empty-note">该记忆没有证据消息 ID（evidence=0），无法跳转到原始消息。</div>
      </div>
      <div class="section"><div class="section-head"><h3>操作</h3></div>${actionRow()}</div>`;
    drawerScroll.querySelectorAll("[data-participant]").forEach((btn) => {
      btn.addEventListener("click", () => openParticipant(btn.dataset.participant));
    });
    drawerScroll.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectNode(btn.dataset.goto, { open: true, focusCamera: false });
        if (state.view !== "focus") setView("focus");
      });
    });
    const attach = $("attachBtn");
    if (attach) {
      attach.addEventListener("click", async () => {
        const pointId = archiveId(n.id);
        const answer = await promptDialog("挂靠到档案", "输入要挂靠到的档案名称或 ID（可用逗号分隔多个；输入 -档案名 取消该归属）", "", "挂靠");
        if (!answer) return;
        const actions = [];
        for (const name of answer.split(/[,，]/).map((x) => x.trim()).filter(Boolean)) {
          const detach = name.startsWith("-");
          const query = detach ? name.slice(1).trim() : name;
          const target = findArchive(query, "");
          if (!target) {
            showToast("没有找到唯一档案：" + query);
            return;
          }
          actions.push({ entity: archiveId(target.id), detach });
        }
        if (!actions.length) return;
        attach.disabled = true;
        try {
          for (const action of actions) {
            await postForm("/memory/link", {
              scope: state.scopeId, id: pointId, entity: action.entity,
              detach: action.detach ? "1" : "0",
            });
          }
          showToast("归属已更新，正在刷新…");
          setTimeout(reloadGraph, 450);
        } catch (error) {
          attach.disabled = false;
          showToast("操作失败：" + (error && error.message ? error.message : error));
        }
      });
    }
  }

  /* ------------------------------------------------------------------ *
   * timeline UI
   * ------------------------------------------------------------------ */

  function updateTimelineUI() {
    if (!scope) return;
    const now = new Date(timelineNowMs()).toISOString().slice(0, 10);
    $("timelineAxisLabel").textContent = is2DMode() ? "时间线 · 横轴日期" : "时间线 · Z 轴日期";
    $("tlDate").textContent = now;
    $("tlStart").textContent = new Date(scope.__minMs).toISOString().slice(0, 10);
    $("tlEnd").textContent = new Date(scope.__maxMs).toISOString().slice(0, 10);
    const range = $("tlRange");
    range.value = String(Math.round(state.timeCursor * 1000));
    range.style.setProperty("--pct", `${state.timeCursor * 100}%`);
    updatePlayhead();
  }

  function timelineVisibility(force = false) {
    if (!scope || state.view !== "timeline") return;
    const now = timelineNowMs();
    const changed = scope.__labelDay !== $("tlDate").textContent;
    if (changed) {
      scope.__labelDay = $("tlDate").textContent;
      labelsDirty = true;
      updateRenderStatus();
    }
    if (is2DMode()) { schedule2DRender(); return; }
    // The playhead still moves every frame. Date-only data changes visibility once per day.
    if (!changed && scope.__wholeDays && !force) return;
    for (const n of scope.nodes) {
      const obj = objects.get(n.id);
      if (!obj) continue;
      obj.visible = !isBlocked(n);
      if (n.layer !== 3) continue;
      const lit = obj.visible && n.__timeMs != null && now - n.__timeMs < DAY_MS;
      if (lit === n.__lit) continue;
      n.__lit = lit;
      applyNodeMaterial(n, obj, n.__vis);
      setObjectScale(obj, n, nodeScale(n, n.__vis));
    }
    updateLabels();
  }

  function togglePlay() {
    if (state.view !== "timeline") setView("timeline");
    state.playing = !state.playing;
    if (state.playing && state.timeCursor >= 1) state.timeCursor = 0;
    updatePlayIcon();
    updateTimelineUI();
    timelineVisibility();
    wakeLoop();
  }

  function updatePlayIcon() {
    $("playBtn").title = state.playing ? "暂停" : "播放记忆生长";
    $("playBtn").setAttribute("aria-label", $("playBtn").title);
    const icon = $("playIcon");
    if (!icon) return;
    icon.innerHTML = state.playing
      ? '<path d="M7 5h4v14H7zM13 5h4v14h-4z"></path>'
      : '<path d="M8 5v14l11-7z"></path>';
  }

  function advanceTimeline(dt) {
    state.timeCursor = clamp(state.timeCursor + dt / 16000, 0, 1);
    if (state.timeCursor >= 1) {
      state.playing = false;
      updatePlayIcon();
    }
    updateTimelineUI();
    timelineVisibility();
  }

  /* ------------------------------------------------------------------ *
   * theme + dust
   * ------------------------------------------------------------------ */

  // Cache low-resolution fractal value noise once. Only its CSS transform moves.
  function paintNebula() {
    const canvas = $("nebula");
    const w = canvas.width = 768, h = canvas.height = 512;
    const ctx = canvas.getContext("2d");
    const image = ctx.createImageData(w, h);
    const random = mulberry32(716);
    const field = Float32Array.from({ length: 256 * 256 }, random);
    const sample = (x, y) => field[(x & 255) + ((y & 255) << 8)];
    const noise = (x, y) => {
      const i = Math.floor(x), j = Math.floor(y);
      const u = x - i, v = y - j;
      const a = u*u*(3-2*u), b = v*v*(3-2*v);
      return (sample(i,j)*(1-a)+sample(i+1,j)*a)*(1-b) + (sample(i,j+1)*(1-a)+sample(i+1,j+1)*a)*b;
    };
    for (let i = 0; i < w*h; ++i) {
      const x = (i % w) / w, y = Math.floor(i/w) / h;
      const u = 4*x - 2*y, v = (y + x*0.76 - 0.84) * 8;
      const bend = noise(u, v*0.41) * 1.5;
      let n = 0;
      for (let k = 1; k <= 128; k *= 2) n += (noise(k*u, k*(v + bend)) - 0.46) / Math.pow(k,0.61);
      const plume = Math.pow(Math.max(0,n+0.4), 2.65) * Math.exp(-0.092*v*v);
      const purple = Math.exp(-0.29*(v-1.1)**2 - 8*(x-0.46)**2);
      image.data[i*4] = 5 + 22*plume + 21*purple;
      image.data[i*4+1] = 11 + 57*plume + 8*purple;
      image.data[i*4+2] = 31 + 113*plume + 48*purple;
      image.data[i*4+3] = 255;
    }
    ctx.putImageData(image,0,0);
    for (let i=0; i<3400; ++i) {
      const x = random()*w, y = (0.84-0.76*x/w + (random()+random()-1)*0.48)*h;
      ctx.fillStyle = "rgba(170,203,255," + (0.16 + 0.47*random()) + ")";
      ctx.fillRect(x,y,random(),random());
    }
  }

  function effectiveTheme() {
    return document.documentElement.dataset.theme
      || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }

  function applyTheme(next) {
    if (next) document.documentElement.dataset.theme = next;
    palette = readPalette();
    if (orbit) orbit.dirty = true;
    if (is2DMode() || !graph) {
      labelsDirty = true;
      schedule2DRender();
      drawDust();
      updateThemeButton();
      updateLabels();
      return;
    }
    disposeMaterials();
    TEX.glow?.dispose();
    buildMaterials();
    for (const n of scope ? scope.nodes : []) {
      const obj = objects.get(n.id);
      if (obj) applyNodeMaterial(n, obj, n.__vis || "normal");
    }
    if (scope && state.clusterMode !== "off") syncClusterObjects(true);
    scheduleLinkRefresh();
    drawDust();
    if (state.view === "timeline") buildTimelineAxis();
    syncPartitionObjects(true);
    updateThemeButton();
  }

  function updateThemeButton() {
    const btn = $("themeBtn");
    const dark = effectiveTheme() === "dark";
    btn.innerHTML = dark
      ? '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="4.2"></circle><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"></path></svg>'
      : '<svg viewBox="0 0 24 24"><path d="M21 12.8A8.5 8.5 0 1 1 11.2 3a6.6 6.6 0 0 0 9.8 9.8Z"></path></svg>';
    btn.title = dark ? "切换到浅色" : "切换到深色";
  }

  function setupDust() {
    const canvas = $("dustCanvas");
    const ctx = canvas.getContext("2d");
    let dpr = 1;
    const rebuild = () => {
      dpr = Math.min(window.devicePixelRatio || 1, 2);
      canvas.width = Math.floor(window.innerWidth * dpr);
      canvas.height = Math.floor(window.innerHeight * dpr);
      const rnd = mulberry32(20261126);
      const count = Math.max(520, Math.min(1400, Math.round(window.innerWidth * window.innerHeight / 1500)));
      dust.stars = [];
      for (let i = 0; i < count; i++) {
        dust.stars.push({
          x: rnd(),
          y: rnd(),
          z: rnd(),
          r: 0.26 + Math.pow(rnd(), 3.5) * 0.94,
          a: 0.12 + rnd() * 0.52,
          colored: rnd() < 0.14,
        });
      }
      drawDust();
    };
    const move = (ev) => {
      if (reducedMotion) return;
      const nx = (ev.clientX / window.innerWidth - 0.5) * 2;
      const ny = (ev.clientY / window.innerHeight - 0.5) * 2;
      if (nx === dust.tx && ny === dust.ty) return;
      dust.tx = nx;
      dust.ty = ny;
      wakeLoop();
    };
    window.addEventListener("pointermove", move, { passive: true });
    window.addEventListener("resize", () => setTimeout(rebuild, 80));
    window.__dustDraw = () => drawDust();
    dust.ctx = ctx;
    dust.canvas = canvas;
    dust.dpr = () => dpr;
    dust.rebuild = rebuild;
    rebuild();
  }

  function drawDust() {
    const ctx = dust.ctx;
    if (!ctx || !dust.canvas) return;
    const dpr = dust.dpr ? dust.dpr() : 1;
    const w = dust.canvas.width;
    const h = dust.canvas.height;
    ctx.clearRect(0, 0, w, h);
    const base = effectiveTheme() === "dark" ? 235 : 80;
    const accent = parseColor(palette.accent);
    for (const s of dust.stars) {
      const depth = 0.25 + s.z * 0.75;
      let x = s.x * w + dust.px * 42 * dpr * depth;
      let y = s.y * h + dust.py * 42 * dpr * depth;
      x = ((x % (w + 40)) + w + 40) % (w + 40) - 20;
      y = ((y % (h + 40)) + h + 40) % (h + 40) - 20;
      if (s.colored) {
        ctx.fillStyle = `rgba(${accent[0]},${accent[1]},${accent[2]},${s.a * 0.75})`;
      } else {
        ctx.fillStyle = `rgba(${base},${base},${base},${s.a})`;
      }
      ctx.beginPath();
      ctx.arc(x, y, s.r * dpr * (0.7 + depth * 0.7), 0, Math.PI * 2);
      ctx.fill();
    }
  }

  function dustMoving() {
    return Math.abs(dust.tx - dust.px) > 0.001 || Math.abs(dust.ty - dust.py) > 0.001;
  }

  function dustTick(now) {
    if (reducedMotion) return false;
    if (now - lastDustT < 110) return dustMoving();
    lastDustT = now;
    const ease = 0.08;
    dust.px += (dust.tx - dust.px) * ease;
    dust.py += (dust.ty - dust.py) * ease;
    if (dustMoving()) {
      drawDust();
      return true;
    }
    return false;
  }

  function mulberry32(seed) {
    let a = seed >>> 0;
    return function () {
      a |= 0;
      a = (a + 0x6D2B79F5) | 0;
      let t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  /* ------------------------------------------------------------------ *
   * loop
   * ------------------------------------------------------------------ */

  function animateSpins(now) {
    if (reducedMotion || orbit) return;
    if (!scope) return;
    for (const n of scope.nodes) {
      if (n.layer > 1) continue;
      const obj = objects.get(n.id);
      if (!obj || !obj.userData.parts) continue;
      const ring = obj.userData.parts.ring;
      if (ring) ring.rotation.z = now * (n.layer === 0 ? 0.00035 : 0.00022) + hash(n.id) * Math.PI;
      if (n.layer === 0) {
        const glow = obj.userData.parts.glow;
        if (glow) glow.material.opacity = 0.78 + 0.12 * Math.sin(now / 900);
        // A y-spin tilts the ring out of a flat view; only roll in 3D.
        if (ring && !isPlanar()) ring.rotation.y = now * 0.0002;
      }
    }
  }

  function updateHealthPulse(now) {
    if (state.view !== "health" || !MAT.healthL2.warn) return;
    healthPulse = 0.6 + 0.4 * (0.5 + 0.5 * Math.sin(now / 380));
    MAT.healthL2.warn.emissiveIntensity = 0.5 + healthPulse * 0.8;
    if (MAT.healthSp.danger) MAT.healthSp.danger.opacity = 0.6 + healthPulse * 0.4;
    if (MAT.healthL2.muted) MAT.healthL2.muted.opacity = 0.42;
  }

  // autoOrbit keeps the galaxy drifting once the user turns it on in the
  // toolbar. This build bundles TrackballControls, which has no autoRotate:
  // every update() re-reads the camera position into its internal eye vector,
  // so rotating the position around the target here is stable and a user drag
  // simply overrides it (the idle timer restarts on pointer/wheel input).
  function loadOrbitPreference() {
    try { orbitEnabled = localStorage.getItem(ORBIT_KEY) === "1"; } catch (_) { orbitEnabled = false; }
  }

  function applyOrbitButton() {
    const button = $("orbitBtn");
    if (!button) return;
    button.classList.toggle("active", orbitEnabled);
    button.setAttribute("aria-pressed", orbitEnabled ? "true" : "false");
    button.title = orbitEnabled ? "自转：开（点击关闭）" : "自转：关（点击开启）";
  }

  function toggleOrbit() {
    orbitEnabled = !orbitEnabled;
    try { localStorage.setItem(ORBIT_KEY, orbitEnabled ? "1" : "0"); } catch (_) { /* ignore */ }
    applyOrbitButton();
    lastInteraction = 0;
    showToast(orbitEnabled ? "星系自转已开启" : "星系自转已关闭");
  }

  function autoOrbit(now, dt) {
    if (reducedMotion || !graph || !orbitEnabled || !entranceDone || state.selectedId) return;
    if (state.view !== "galaxy" && state.view !== "health") return;
    // Orbiting around Y would tilt the plane and reintroduce depth occlusion.
    if (isPlanar()) return;
    if (now - lastInteraction < ORBIT_IDLE_MS) return;
    const controls = graph.controls();
    const camera = graph.camera();
    if (!controls || !camera) return;
    const target = controls.target || { x: 0, y: 0, z: 0 };
    const angle = ORBIT_RADIANS_PER_MS * dt;
    const dx = camera.position.x - target.x;
    const dz = camera.position.z - target.z;
    camera.position.x = target.x + dx * Math.cos(angle) - dz * Math.sin(angle);
    camera.position.z = target.z + dx * Math.sin(angle) + dz * Math.cos(angle);
    camera.lookAt(target);
  }

  function updateLod(now) {
    if (!graph || !scope) return;
    const cam = graph.camera();
    if (!cam) return;
    const camDist = Math.hypot(cam.position.x, cam.position.y, cam.position.z);
    state.cameraDist = camDist;
    const farFlag = camDist > 1250;
    if (farFlag !== state.lod) {
      state.lod = farFlag;
      labelsDirty = true;
      scheduleLinkRefresh();
    }
    if (state.view === "timeline" || now - lastLodT < 180) return;
    lastLodT = now;
    const cx = cam.position.x, cy = cam.position.y, cz = cam.position.z;
    for (const n of scope.nodes) {
      if (n.layer <= 1) { n.__lod = "near"; continue; }
      const d = Math.hypot((n.x || 0) - cx, (n.y || 0) - cy, (n.z || 0) - cz);
      const lod = d < 675 ? "near" : d > 1000 ? "far" : "mid";
      if (n.__lod === lod) continue;
      n.__lod = lod;
      const obj = objects.get(n.id);
      if (!obj) continue;
      applyNodeMaterial(n, obj, n.__vis || "normal");
      if (entranceDone && obj.visible) setObjectScale(obj, n, nodeScale(n, n.__vis || "normal"));
    }
    labelsDirty = true;
  }

  function updateFps(now) {
    frames++;
    if (!fpsAt) fpsAt = now;
    if (now - fpsAt >= 500) {
      fps = Math.round((frames * 1000) / (now - fpsAt));
      frames = 0;
      fpsAt = now;
      const el = $("fps");
      if (el) el.textContent = `${fps} fps`;
    }
  }

  function wakeLoop() {
    if (!alive || document.hidden) return;
    if (loopHandle || loopActive) return;
    loopHandle = requestAnimationFrame(loop);
  }

  function loop(t) {
    loopHandle = 0;
    if (!alive || document.hidden) {
      loopActive = false;
      return;
    }
    loopActive = true;
    const now = t || performance.now();
    const dt = lastFrameT ? Math.min(80, now - lastFrameT) : 16;
    lastFrameT = now;
    let keepRunning = false;
    if (scope) {
      if (is2DMode()) {
        let active = false;
        if (state.playing && state.view === "timeline") {
          advanceTimeline(dt);
          active = true;
        }
        if (update2DFrame(now)) active = true;
        if (firstFrameMs == null && entranceEpoch && now - entranceEpoch > 50) {
          firstFrameMs = now - navStart;
        }
        if (dustTick(now)) active = true;
        keepRunning = active;
      } else {
        if (cameraFlight) updateCamera3D(now);
        if (orbit) drawOrbit(now);
        updateEntrance(now);
        autoOrbit(now, dt);
        animateSpins(now);
        updateHealthPulse(now);
        if (!orbit) updateClusterPositions(now);
        if (state.playing && state.view === "timeline") advanceTimeline(dt);
        syncStarBatches();
        if (firstFrameMs == null && entranceEpoch && now - entranceEpoch > 50) {
          firstFrameMs = now - navStart;
        }
        if (!orbit) {
          if (labelsActive()) updateLabels();
          updateLod(now);
        }
        dustTick(now);
        keepRunning = true;
      }
    } else {
      keepRunning = true;
    }
    updateFps(now);
    loopActive = false;
    if (keepRunning && !document.hidden) {
      loopHandle = requestAnimationFrame(loop);
    }
  }

  function labelsActive() {
    return state.showLabels;
  }

  function cleanupGalaxy() {
    ++scopeToken;
    hideOrbit();
    galaxyReturn = null;
    clearInterval(fullLoadTimer);
    alive = false;
    loopActive = false;
    if (loopHandle) cancelAnimationFrame(loopHandle);
    loopHandle = 0;
    if (pickFrame) cancelAnimationFrame(pickFrame);
    if (twoD && twoD.pickFrame) cancelAnimationFrame(twoD.pickFrame);
    twoD = null;
    clearTimeout(toastTimer);
    closeDialog(null);
    labelPool.forEach((el) => el.remove());
    labelPool.clear();
    acceptedLabels = [];
    if (graph) {
      dispose3DResources();
    } else {
      disposeAxis();
      for (const key of [...clusterObjects.keys()]) disposeClusterObject(key);
      if (clusterRoot && clusterRoot.parent) clusterRoot.parent.remove(clusterRoot);
      clusterRoot = null;
      try { disposeMaterials(); } catch (_) { /* ignore */ }
    }
  }

  /* ------------------------------------------------------------------ *
   * boot / API
   * ------------------------------------------------------------------ */

  // ForceGraph3D only sizes its canvas to the window it saw at creation; after
  // the browser window is maximised or resized the canvas keeps the old
  // dimensions and the galaxy renders in the top-left corner instead of the
  // centre of the screen. Resizing the renderer from the host element keeps
  // the projection centre aligned with the visible stage.
  function syncGraphSize() {
    if (!graph) return;
    const host = $("graph");
    if (!host) return;
    const width = Math.max(280, Math.round(host.clientWidth || window.innerWidth));
    const height = Math.max(280, Math.round(host.clientHeight || window.innerHeight));
    if (Math.round(graph.width() || 0) !== width || Math.round(graph.height() || 0) !== height) {
      if (orbit && graph.height() > 0 && graph.height() !== height) {
        const target = graph.controls().target;
        graph.camera().position.sub(target).multiplyScalar(height / graph.height()).add(target);
      }
      graph.width(width).height(height);
    }
  }

  function updateEmptyScene() {
    const empty = $("emptyGalaxy");
    const timeline = state.view === "timeline";
    empty.hidden = !!scope?.nodes.some(n => timeline ? n.layer === 3 : n.layer >= 2);
    empty.textContent = timeline ? "还没有可播放的记忆点" : "这个群还没有记忆，换个群看看";
    $("playBtn").disabled = $("tlRange").disabled = timeline && !empty.hidden;
  }

  function setMobileSearch(show) {
    $("chrome").classList.toggle("searching", show);
    $("mobileSearch").setAttribute("aria-expanded", String(show));
    if (show) searchInput.focus();
    syncChromeHeight();
  }

  function bindChrome() {
    bindDialog();
    $("sheetToggle").addEventListener("click", () => collapseSheet(!drawer.classList.contains("folded")));
    $("returnGalaxy").addEventListener("click", clearSelection);
    $("fitOrbit").addEventListener("click", resetCamera);
    $("mobileSearch").addEventListener("click", () => setMobileSearch(!$("chrome").classList.contains("searching")));
    $("searchFull").addEventListener("click", async () => {
      if (await loadFullGraph()) { rerunSearch(); focusFirstMatch(); }
    });
    $("orbitPage").addEventListener("click", () => {
      if (!orbit) return;
      selectSatellite(orbit.star);
      orbit.page = (orbit.page + 1) % orbit.pages;
      layoutOrbit();
    });
    document.querySelectorAll(".view-tab").forEach((btn) => {
      btn.addEventListener("click", () => setView(btn.dataset.view));
    });
    const recentSelect = $("recentSelect");
    if (recentSelect) {
      recentSelect.value = String(state.recentDays);
      recentSelect.addEventListener("change", () => {
        state.recentDays = Number(recentSelect.value) || 0;
        clustersDirty = true;
        labelsDirty = true;
        applyVisuals();
        updateRenderStatus();
        showToast(state.recentDays ? `只看最近 ${state.recentDays} 天` : "显示全部时间");
      });
    }
    const edgeSelect = $("edgeSelect");
    if (edgeSelect) {
      edgeSelect.value = state.edgeMode;
      edgeSelect.addEventListener("change", () => {
        state.edgeMode = edgeSelect.value;
        applyEdgePolicy();
        showToast(state.edgeMode === "smart" ? "智能边：每个节点只保留最强几条"
          : state.edgeMode === "all" ? "显示全部关系边" : "已隐藏关系边");
      });
    }
    const layoutSelect = $("layoutSelect");
    if (layoutSelect) {
      layoutSelect.value = state.layoutMode;
      layoutSelect.addEventListener("change", () => setLayoutMode(layoutSelect.value));
    }
    const clusterSelect = $("clusterSelect");
    if (clusterSelect) {
      clusterSelect.value = state.clusterMode;
      clusterSelect.addEventListener("change", () => setClusterMode(clusterSelect.value));
    }
    const hopSelect = $("hopSelect");
    if (hopSelect) {
      hopSelect.value = state.focusHops;
      hopSelect.addEventListener("change", () => {
        state.focusHops = hopSelect.value;
        labelsDirty = true;
        if (state.view === "focus") {
          setupFocus();
        } else {
          applyVisuals();
          if (state.subgraphCenter) showToast(state.focusHops === "all" ? "聚焦：显示全图" : `聚焦：${state.focusHops} 跳邻域`);
        }
        updateBreadcrumb();
      });
    }
    const focusExitBtn = $("focusExitBtn");
    if (focusExitBtn) focusExitBtn.addEventListener("click", clearSelection);
    const focusExitTopBtn = $("focusExitTopBtn");
    if (focusExitTopBtn) focusExitTopBtn.addEventListener("click", clearSelection);
    const toolsToggleBtn = $("toolsToggleBtn");
    if (toolsToggleBtn) toolsToggleBtn.addEventListener("click", () => setToolsCollapsed(!state.toolsCollapsed));
    const nodesBtn = $("nodesBtn");
    if (nodesBtn) nodesBtn.addEventListener("click", openNodeList);
    const nodeListClose = $("nodeListClose");
    if (nodeListClose) nodeListClose.addEventListener("click", closeNodeList);
    const nodeListSearch = $("nodeListSearch");
    let nodeListTimer = 0;
    if (nodeListSearch) {
      nodeListSearch.addEventListener("input", () => {
        clearTimeout(nodeListTimer);
        nodeListTimer = setTimeout(renderNodeList, 120);
      });
      nodeListSearch.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape") { ev.preventDefault(); closeNodeList(); }
      });
    }
    const nodeListSort = $("nodeListSort");
    if (nodeListSort) nodeListSort.addEventListener("change", renderNodeList);
    const nodeListModal = $("nodeListModal");
    if (nodeListModal) {
      nodeListModal.addEventListener("click", (ev) => {
        if (ev.target === nodeListModal) closeNodeList();
      });
    }
    const nodeListItems = $("nodeListItems");
    if (nodeListItems) {
      nodeListItems.addEventListener("click", (ev) => {
        const row = ev.target && ev.target.closest ? ev.target.closest(".nl-row") : null;
        if (!row) return;
        closeNodeList();
        locateNode(row.dataset.id);
      });
    }
    const loadFullBtn = $("loadFullBtn");
    if (loadFullBtn) loadFullBtn.addEventListener("click", () => loadFullGraph());
    const backOverviewBtn = $("backOverviewBtn");
    if (backOverviewBtn) backOverviewBtn.addEventListener("click", () => switchToOverview());
    const labelsBtn = $("labelsBtn");
    if (labelsBtn) {
      labelsBtn.classList.toggle("active", state.showLabels);
      labelsBtn.setAttribute("aria-pressed", state.showLabels ? "true" : "false");
      labelsBtn.addEventListener("click", () => {
        state.showLabels = !state.showLabels;
        labelsBtn.classList.toggle("active", state.showLabels);
        labelsBtn.setAttribute("aria-pressed", state.showLabels ? "true" : "false");
        labelsDirty = true;
        updateLabels(true);
        showToast(state.showLabels ? "标签已显示" : "标签已隐藏");
      });
    }
    searchInput.addEventListener("input", rerunSearch);
    searchInput.addEventListener("keydown", (ev) => {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.key === "Enter") focusFirstMatch();
      if (ev.key === "Escape") { searchInput.value = ""; rerunSearch(); searchInput.blur(); }
    });
    $("resetBtn").addEventListener("click", resetCamera);
    const orbitBtn = $("orbitBtn");
    if (orbitBtn) orbitBtn.addEventListener("click", toggleOrbit);
    const modeBtn = $("modeBtn");
    if (modeBtn) {
      modeBtn.addEventListener("click", () => {
        Promise.resolve(setMode(isPlanar() ? "3d" : "2d")).catch((error) => {
          showToast("切换视图失败：" + (error && error.message ? error.message : error));
        });
      });
    }
    bindScopePicker();
    bindPicking();
    $("themeBtn").addEventListener("click", () => {
      const next = effectiveTheme() === "dark" ? "light" : "dark";
      try { localStorage.setItem("wxbot-theme", next); } catch (_) { /* ignore */ }
      applyTheme(next);
    });
    $("playBtn").addEventListener("click", togglePlay);
    $("tlRange").addEventListener("input", (ev) => {
      state.timeCursor = clamp(Number(ev.target.value) / 1000, 0, 1);
      state.playing = false;
      updatePlayIcon();
      updateTimelineUI();
      timelineVisibility();
    });
    const graphHost = $("graph");
    if (graphHost) {
      graphHost.addEventListener("pointerdown", () => {
        cameraFlight = null;
        lastInteraction = performance.now();
        if (state.view === "focus") $("focusGuide").classList.remove("show");
      });
      graphHost.addEventListener("wheel", () => {
        cameraFlight = null;
        lastInteraction = performance.now();
      }, { passive: true });
    }
    let resizeTimer = 0;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        syncGraphSize();
        if (is2DMode()) {
          sync2DSize();
          if (twoD && state.view === "timeline" && scope?.__timelineAxis?.narrow !== (twoD.width <= 760)) setup2DTimelineLayout();
          if (twoD) { schedule2DRender(); labelsDirty = true; }
        }
        syncChromeHeight();
        if (state.view === "focus") updateFocusGuide();
      }, 120);
    });
    window.addEventListener("keydown", (ev) => {
      if (ev.isComposing || ev.keyCode === 229) return;
      const nodeListModal = $("nodeListModal");
      if (nodeListModal && !nodeListModal.hidden) {
        if (ev.key === "Escape") { ev.preventDefault(); closeNodeList(); }
        return;
      }
      const modal = $("gModal");
      if (modal && !modal.hidden) {
        if (ev.key === "Escape") { ev.preventDefault(); closeDialog(null); }
        if (ev.key === "Enter" && ev.target === $("gModalInput") && !ev.shiftKey) {
          ev.preventDefault();
          closeDialog($("gModalInput").value);
        }
        if (ev.key === "Enter" && ev.target === $("gModalOk")) { ev.preventDefault(); $("gModalOk").click(); }
        return;
      }
      if (ev.defaultPrevented || ev.altKey || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.target.isContentEditable
          || ev.target.closest?.("input, textarea, select, [role=textbox]")) return;
      if (ev.key === "Escape") {
        if ($("pickMenu").classList.contains("open")) { closePickMenu(); return; }
        if ($("scopePop").classList.contains("open")) { closePicker(); return; }
        clearSelection();
      }
      if (ev.key === "1") setView("galaxy");
      if (ev.key === "2") setView("focus");
      if (ev.key === "3") setView("timeline");
      if (ev.key === "4") setView("health");
    });
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) {
        graph?.pauseAnimation?.();
        if (loopHandle) { cancelAnimationFrame(loopHandle); loopHandle = 0; }
        loopActive = false;
      } else if (alive) {
        graph?.resumeAnimation?.();
        wakeLoop();
      }
    });
    window.addEventListener("pagehide", cleanupGalaxy);
    window.addEventListener("beforeunload", cleanupGalaxy);
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      if (mq.addEventListener) {
        mq.addEventListener("change", () => {
          if (!document.documentElement.dataset.theme) applyTheme(null);
        });
      }
      const rmq = window.matchMedia("(prefers-reduced-motion: reduce)");
      const syncReduced = () => {
        reducedMotion = !!rmq.matches;
        if (reducedMotion) {
          state.entranceActive = false;
          entranceDone = true;
          if (is2DMode() && twoD) schedule2DRender();
        }
      };
      syncReduced();
      if (rmq.addEventListener) rmq.addEventListener("change", syncReduced);
    }
  }

  function statsSnapshot() {
    const byLayer = { 0: 0, 1: 0, 2: 0, 3: 0 };
    const byKind = {};
    for (const n of scope ? scope.nodes : []) {
      byLayer[n.layer] = (byLayer[n.layer] || 0) + 1;
    }
    for (const e of scope ? scope.edges : []) {
      byKind[e.kind] = (byKind[e.kind] || 0) + 1;
    }
    return {
      scopeId: state.scopeId,
      scopeLabel: scope ? scope.label : "",
      scopeCount: catalog.length,
      cachedScopes: scopeCache.size,
      view: state.view,
      mode: state.mode,
      layoutMode: state.layoutMode || "force",
      webgl: !!graph,
      nodes: scope ? scope.nodes.length : 0,
      edges: scope ? scope.edges.length : 0,
      byLayer,
      byKind,
      stats: scope ? scope.stats : null,
      inbox: scope ? scope.inbox.length : 0,
      selected: state.selectedId,
      selectedEdge: state.selectedEdge,
      hover: state.hoverId,
      hoverEdge: state.hoverEdge,
      pickCandidates: pickList.length,
      query: state.query,
      fps,
      firstFrameMs: firstFrameMs == null ? null : Math.round(firstFrameMs),
      bootMs: bootMs == null ? null : Math.round(bootMs),
      entranceDone,
      objects: objects.size,
      visibleObjects: [...objects.values()].filter((o) => o.visible).length,
      labels: [...labelPool.values()].filter((el) => el.classList.contains("show")).length,
      camera: graph && graph.camera() ? {
        x: +graph.camera().position.x.toFixed(1),
        y: +graph.camera().position.y.toFixed(1),
        z: +graph.camera().position.z.toFixed(1),
      } : null,
      camera2d: is2DMode() && twoD ? {
        x: +twoD.cam.x.toFixed(1),
        y: +twoD.cam.y.toFixed(1),
        scale: +twoD.cam.scale.toFixed(3),
      } : null,
      simActive: !!(twoD && twoD.simActive),
      errors: errors.slice(),
      generatedAt: DATA.generatedAt,
    };
  }

  function showBootError(message) {
    bootEl.innerHTML = `<div class="boot-inner">
      <div class="boot-text boot-error">${message}<br><a href="./index.html">返回记忆管理</a></div>
      <button class="tool-btn primary boot-retry" type="button">重试</button>
    </div>`;
    const btn = bootEl.querySelector(".boot-retry");
    if (btn) btn.addEventListener("click", () => location.reload());
  }

  async function boot() {
    const bootParams = new URLSearchParams(location.search);
    const edgeParam = bootParams.get("edge");
    if (edgeParam === "smart" || edgeParam === "all" || edgeParam === "none") state.edgeMode = edgeParam;
    const kParam = Number(bootParams.get("edgeK"));
    if (Number.isFinite(kParam) && kParam > 0) state.edgeK = clamp(Math.round(kParam), 1, 24);
    const minEdgeParam = Number(bootParams.get("minEdge"));
    if (Number.isFinite(minEdgeParam) && minEdgeParam >= 0) state.edgeThreshold = minEdgeParam;
    if (bootParams.get("labels") === "0") state.showLabels = false;
    const limitParam = Number(bootParams.get("limit"));
    if (Number.isFinite(limitParam) && limitParam > 0) state.overviewLimit = clamp(Math.round(limitParam), 24, 5000);
    const maxPointsParam = Number(bootParams.get("maxPoints"));
    if (Number.isFinite(maxPointsParam) && maxPointsParam > 0) state.maxPoints = clamp(Math.round(maxPointsParam), 50, 50000);
    const hopParam = bootParams.get("hops");
    if (hopParam === "1" || hopParam === "2" || hopParam === "all") state.focusHops = hopParam;

    reducedMotion = prefersReducedMotion();
    if (readStore("wxbot-theme") === "light") document.documentElement.dataset.theme = "light";
    loadOrbitPreference();
    loadModePreference();
    loadLayoutPreference();
    loadToolsPreference();

    const bootText = $("bootText");
    const wants3D = !is2DMode();
    let vendorTask = null;
    if (wants3D) {
      if (bootText) bootText.textContent = "正在加载 3D 引擎…";
      // Load WebGL vendor scripts in parallel with the catalog request.
      vendorTask = loadVendorScripts().then(() => null, (error) => error || new Error("加载失败"));
    }
    const requestedScope = bootParams.get("scope");
    const savedScope = readStore(SCOPE_KEY);
    if (requestedScope) prefetchScope(requestedScope);
    else if (savedScope) prefetchScope(savedScope);

    let cat = null;
    try {
      cat = await fetchCatalog();
    } catch (error) {
      showBootError(`无法加载记忆图谱：${esc(String(error.message || error))}`);
      return;
    }
    catalog = Array.isArray(cat.scopes) ? cat.scopes : [];
    DATA = { generatedAt: cat.generatedAt || "", scopes: catalog };

    palette = readPalette();
    applyOrbitButton();
    if (bootText) bootText.textContent = "正在点亮记忆星系";
    if (wants3D) {
      const vendorError = await vendorTask;
      if (vendorError) {
        showBootError(`3D 引擎加载失败：${esc(String(vendorError.message || vendorError))}`);
        return;
      }
      if (bootText) bootText.textContent = "正在初始化 3D 场景…";
      ensure3DGraph();
    } else {
      if ($("graph2d")) $("graph2d").hidden = false;
      if ($("graph")) $("graph").hidden = true;
      init2D();
      sync2DSize();
    }
    syncGraphSize();
    applyModeButton();
    applyLayoutSelect();
    updateToolsToggle();
    bindChrome();
    updateThemeButton();
    paintNebula();
    setupDust();
    renderScopePicker();
    updateScopeTrigger();
    syncChromeHeight();
    window.addEventListener("popstate", () => {
      const id = new URLSearchParams(location.search).get("scope");
      if (id && id !== state.scopeId && catalogEntry(id)) loadScope(id, true, false);
    });

    let initial = requestedScope ? catalogEntry(requestedScope) : null;
    if (!initial) initial = savedScope ? catalogEntry(savedScope) : null;
    if (!initial) initial = catalog[0];
    if (!initial) {
      showBootError("当前还没有记忆文件。");
      return;
    }
    const focusRaw = bootParams.get("focus");
    const ok = await loadScope(initial.id, false, false);
    if (!ok) {
      showBootError(`无法加载这个群的记忆：${esc(labelOf(initial.id))}`);
      return;
    }
    if (focusRaw) await handleFocusQuery(focusRaw);
    wakeLoop();
    setTimeout(() => bootEl.classList.add("hide"), 900);
    setTimeout(syncChromeHeight, 60);
    window.__GALAXY__ = {
      state,
      DATA,
      get graph() { return graph; },
      get twoD() { return twoD; },
      get webglActive() { return !!graph; },
      get vendorLoaded() { return vendorReady(); },
      get scope() { return scope; },
      get catalog() { return catalog; },
      get cache() { return scopeCache; },
      setView,
      setMode,
      setLayoutMode,
      loadScope: (id, opts) => loadScope(id, true, true, opts || {}),
      loadFullGraph,
      switchToOverview,
      openNodeList,
      locateNode,
      setFocusHops: (value) => {
        state.focusHops = value === "2" || value === "all" ? value : "1";
        updateFocusControls();
        if (state.view === "focus") setupFocus(); else applyVisuals();
        updateBreadcrumb();
      },
      chooseScope,
      selectNode,
      openEdgeDetail,
      clearSelection,
      closeDrawer: () => { drawer.classList.remove("open"); refreshScene(); },
      openDrawer: () => { if (state.selectedId) { renderDetail(nodeById.get(state.selectedId)); drawer.classList.add("open"); refreshScene(); } },
      setHover: (id) => { state.hoverId = id; state.hoverEdge = null; applyVisuals(); },
      setQuery: (q) => { searchInput.value = q; rerunSearch(); },
      pick: (x, y) => (is2DMode() ? collectCandidates2D(x, y) : collectCandidates(x, y)),
      fit2DCamera,
      zoom2DAt,
      openPicker: () => togglePicker(true),
      stats: statsSnapshot,
      resetCamera,
      flyGalaxy,
      wakeLoop,
      loadVendorScripts,
      ready: true,
    };
  }

  window.addEventListener("error", (ev) => {
    errors.push(String(ev.message || ev.error || "error"));
  });
  window.addEventListener("unhandledrejection", (ev) => {
    errors.push(String(ev.reason && ev.reason.message ? ev.reason.message : ev.reason));
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => { boot(); });
  } else {
    boot();
  }
})();
