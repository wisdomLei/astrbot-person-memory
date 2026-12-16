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
  function fetchScopeGraph(id) {
    return fetchJSON("/api/memory/graph?scope=" + encodeURIComponent(id));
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

  function archiveId(nodeId) {
    const parts = String(nodeId || "").split("|");
    return parts.length >= 3 ? parts[2] : "";
  }

  function findArchive(query, selfId) {
    const matches = (scope ? scope.nodes : []).filter((n) => n.layer === 2 && n.id !== selfId &&
      (archiveId(n.id) === query || n.name === query || (n.aliases || []).includes(query)));
    return matches.length === 1 ? matches[0] : null;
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
    conflict: "待确认修正",
    unverified: "证据未确认",
    stale: "可能过期",
    dangling: "断链",
    thin: "信息过薄",
    ambiguous: "待人工确认",
    merge: "待合并",
  };
  const LAYER_DELAY = [0, 170, 430, 780];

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
    timeCursor: 1,
    playing: false,
    includeMerged: false,
    matches: new Set(),
    inboxHidden: new Set(),
    entranceActive: true,
    lod: false,
  };

  const errors = [];
  const navStart = performance.now();

  let catalog = [];
  const scopeCache = new Map();
  let scopeToken = 0;
  let scopeLoading = null;

  let graph = null;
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
  // Auto-orbit is opt-in: the page opens with a still galaxy, and the toolbar
  // button turns the idle drift on for anyone who wants it. The choice is
  // remembered per browser, the idle timer still pauses it after a drag.
  const ORBIT_KEY = "wxbot-galaxy-orbit";
  const SCOPE_KEY = "wxbot-galaxy-scope";
  const MODE_KEY = "wxbot-galaxy-mode";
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

  const dust = { stars: [], px: 0, py: 0, tx: 0, ty: 0 };
  const $ = (id) => document.getElementById(id);
  const stage = $("stage");
  const drawer = $("drawer");
  const drawerHead = $("drawerHead");
  const drawerScroll = $("drawerScroll");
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
  function parseColor(value) {
    const s = String(value || "").trim();
    if (s.startsWith("#")) {
      let hex = s.slice(1);
      if (hex.length === 3) hex = hex.split("").map((c) => c + c).join("");
      const num = parseInt(hex.slice(0, 6), 16);
      if (!Number.isFinite(num)) return [128, 128, 128];
      return [(num >> 16) & 255, (num >> 8) & 255, num & 255];
    }
    const m = s.match(/rgba?\(([^)]+)\)/);
    if (m) {
      const parts = m[1].split(/[,\s/]+/).map(Number);
      return [parts[0] || 0, parts[1] || 0, parts[2] || 0];
    }
    return [128, 128, 128];
  }
  function mix(a, b, t) {
    const ca = parseColor(a), cb = parseColor(b);
    const f = clamp(t, 0, 1);
    return `rgb(${Math.round(ca[0] + (cb[0] - ca[0]) * f)},${Math.round(ca[1] + (cb[1] - ca[1]) * f)},${Math.round(ca[2] + (cb[2] - ca[2]) * f)})`;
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
    if (n.layer === 2) return 3.4;
    if (n.layer === 3) return 7.4;
    return 1;
  }
  function stateScale(n, vis) {
    let s = 1;
    if (vis === "hi") s = n.layer === 3 ? 1.55 : n.layer === 2 ? 1.45 : 1.12;
    else if (vis === "dim") s = n.layer === 3 ? 0.7 : n.layer === 2 ? 0.74 : 0.85;
    else if (vis === "ghost") s = n.layer === 3 ? 0.55 : n.layer === 2 ? 0.5 : 0.65;
    if (state.lod && n.layer === 3) s *= 0.7;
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
    if (vis === "dim") return MAT.l2dim[t];
    return MAT.l2[t];
  }
  function spMaterialFor(n, vis) {
    if (state.view === "health") {
      return n.loose ? MAT.healthSp.danger : MAT.healthSp.muted;
    }
    const t = MAT.sp[n.type] ? n.type : "person";
    if (vis === "ghost") return MAT.spghost[t];
    if (vis === "hi") return MAT.sphi[t];
    if (vis === "dim") return MAT.spdim[t];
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
      .linkOpacity(1)
      .linkDirectionalParticles(0)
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

  function linkColorFor(link) {
    const a = endNode(link.source), b = endNode(link.target);
    if (!a || !b) return mix(palette.muted, palette.bg0, 0.9);
    if (link.id && (link.id === state.hoverEdge || link.id === state.selectedEdge)) {
      return palette.accent;
    }
    const active = linkActive(link);
    if (link.kind === "layer") {
      return active ? mix(palette.accent, palette.bg0, 0.4) : mix(palette.accent, palette.bg0, 0.86);
    }
    // Relation edges are the archive-to-archive network; they stand out from
    // the tree so the focus view reads as a social graph.
    if (link.kind === "relation") {
      return active ? palette.accent : mix(palette.accent, palette.bg0, 0.35);
    }
    if (state.view === "health") {
      if (a.loose || b.loose) {
        return active ? mix(palette.danger, palette.bg0, 0.42) : mix(palette.danger, palette.bg0, 0.9);
      }
      return active ? mix(palette.warn, palette.bg0, 0.55) : mix(palette.muted, palette.bg0, 0.93);
    }
    const c = typeColor(a.type);
    if (active) return mix(c, palette.bg0, 0.5);
    return mix(c, palette.bg0, 0.92);
  }

  function linkWidthFor(link) {
    if (link.id && (link.id === state.hoverEdge || link.id === state.selectedEdge)) return 3.2;
    const active = linkActive(link);
    if (link.kind === "layer") return active ? 1.15 : 0.45;
    if (link.kind === "relation") return active ? 2.6 : 1.2;
    return active ? 1.8 : 0.55;
  }

  function linkVisibleFor(link) {
    if (state.view === "timeline") return false;
    const a = endNode(link.source), b = endNode(link.target);
    if (!a || !b) return true;
    if (isBlocked(a) || isBlocked(b)) return false;
    if (state.view === "focus") {
      return (a.__hop != null && a.__hop <= 2) || (b.__hop != null && b.__hop <= 2);
    }
    return true;
  }

  function scheduleLinkRefresh() {
    if (linkQueued || !graph) return;
    linkQueued = true;
    requestAnimationFrame(() => {
      linkQueued = false;
      if (!graph) return;
      graph.linkColor(linkColorFor);
      graph.linkWidth(linkWidthFor);
      graph.linkVisibility(linkVisibleFor);
    });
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

    for (const n of scope.nodes) {
      if (n.layer === 0) { n.__timeMs = null; continue; }
      const byDay = parseDay(n.day);
      const byTs = n.ts ? Date.parse(n.ts) : null;
      n.__timeMs = byDay != null ? byDay : (Number.isFinite(byTs) ? byTs : null);
    }
    for (const n of scope.nodes) {
      if (n.layer !== 2) continue;
      const pts = [...(adj.get(n.id) || [])]
        .map((id) => nodeById.get(id))
        .filter((x) => x && x.layer === 3 && x.__timeMs != null);
      if (pts.length) n.__timeMs = Math.min(...pts.map((p) => p.__timeMs));
    }
    for (const n of scope.nodes) {
      if (n.layer !== 1) continue;
      const kids = [...(adj.get(n.id) || [])]
        .map((id) => nodeById.get(id))
        .filter((x) => x && x.layer === 2 && x.__timeMs != null);
      if (kids.length) n.__timeMs = Math.min(...kids.map((p) => p.__timeMs));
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
    return catalog.find((s) => s.id === id) || null;
  }
  function labelOf(id) {
    const entry = catalogEntry(id);
    return entry ? (entry.label || entry.id) : (id || "选择群");
  }

  async function loadScope(id, keepView, pushHistory) {
    if (!id) return false;
    const token = ++scopeToken;
    const cached = scopeCache.get(id);
    if (!cached) {
      scopeLoading = id;
      updateScopeTrigger();
    }
    let payload;
    try {
      payload = cached || await fetchScopeGraph(id);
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
      scopeCache.set(id, payload);
      // Keep a handful of recently opened galaxies; reopen is then instant.
      if (scopeCache.size > 6) {
        for (const key of scopeCache.keys()) {
          if (key !== id) { scopeCache.delete(key); break; }
        }
      }
    }
    applyScope(next, keepView);
    syncScopeURL(id, pushHistory);
    writeStore(SCOPE_KEY, id);
    updateScopeTrigger();
    return true;
  }

  function syncScopeURL(id, push) {
    try {
      const url = new URL(location.href);
      if (id) url.searchParams.set("scope", id);
      else url.searchParams.delete("scope");
      const next = url.pathname + url.search + url.hash;
      if (push) history.pushState({ scope: id }, "", next);
      else history.replaceState({ scope: id }, "", next);
    } catch (_) { /* ignore */ }
  }

  function applyScope(next, keepView) {
    scope = next;
    state.scopeId = next.id;
    state.selectedId = null;
    state.selectedEdge = null;
    state.hoverId = null;
    state.hoverEdge = null;
    state.query = "";
    state.matches = new Set();
    state.typeFilters = new Set(TYPES);
    state.timeCursor = 1;
    state.playing = false;
    state.inboxHidden = new Set();
    searchInput.value = "";
    searchHits.textContent = "";
    drawer.classList.remove("open");
    closePickMenu();
    hidePickTip();
    closePicker();

    nodeById = new Map(scope.nodes.map((n) => [n.id, n]));
    edgeById = new Map(scope.edges.map((e) => [e.id, e]));
    for (const n of scope.nodes) {
      n.__vis = "normal";
      n.__hop = null;
      n.__hiddenTime = false;
    }
    buildAdjacency();
    initTime();

    // ForceGraph mutates link.source/target into node objects, so always hand
    // it fresh copies and keep the scope payload string-only.
    const allLinks = scope.edges.map((e) => Object.assign({}, e, {
      source: endId(e.source),
      target: endId(e.target),
    }));
    objects.clear();
    entranceEpoch = performance.now();
    entranceDone = false;
    state.entranceActive = true;
    firstFrameMs = null;
    bootMs = performance.now() - navStart;

    graph.graphData({ nodes: scope.nodes, links: allLinks });
    setupGalaxyForces();
    applyGalaxyTargets();
    seedGalaxyPositions();

    // graphData() starts the engine on the next render pass. Calling
    // d3ReheatSimulation() here would race that pass and tick a null layout.
    graph.cooldownTicks(210);
    graph.warmupTicks(0);

    renderScopePicker();
    updateScopeTrigger();
    renderTypeChips();
    renderStats();
    renderLegend();
    renderQueue();
    updateBreadcrumb();
    if (!keepView) {
      state.view = "galaxy";
      syncViewChrome();
    }
    timelinePanel.classList.toggle("show", state.view === "timeline");
    healthPanel.classList.toggle("show", state.view === "health");

    // Let ForceGraph3D finish its first data/render pass (it assigns the
    // layout and camera there). Touching render props earlier can tick a null
    // layout in this build.
    setTimeout(() => {
      applyVisuals();
      applyDecorationOrientation();
      syncGraphSize();
      if (state.view === "timeline") { setupTimeline(); }
      else if (state.view === "focus") { setupFocus(); }
      else { flyGalaxy(1400); }
      // ForceGraph3D snaps the camera to its auto-fit position on the first
      // update pass; re-apply our framing after that pass lands.
      setTimeout(() => {
        if (state.view === "galaxy" || state.view === "health") flyGalaxy(1000);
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
    const k = 0.03 * alpha;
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
    }
  }

  function entityOffset(entityId) {
    return entityId ? (hash(entityId + "|e") - 0.5) * 0.7 : 0;
  }

  function applyGalaxyTargets() {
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
    if (!graph) return;
    if (isPlanar()) {
      graph.cameraPosition({ x: 0, y: 0, z: 1040 }, { x: 0, y: 0, z: 0 }, ms);
      return;
    }
    graph.cameraPosition({ x: 0, y: 286, z: 788 }, { x: 0, y: 0, z: 0 }, ms);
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
    // The timeline places dates along Z, so the toggle only previews its
    // effect there; say so instead of implying the current view is flat.
    button.title = state.view === "timeline"
      ? "时间线沿时间轴纵深排列，始终是立体视图；此设置用于星系 / 聚焦"
      : (planar ? "当前平面视图，点击切回立体" : "当前立体视图，点击切换平面");
  }

  function setMode(mode) {
    state.mode = mode === "2d" ? "2d" : "3d";
    writeStore(MODE_KEY, state.mode);
    applyModeButton();
    closePickMenu();
    hidePickTip();
    state.selectedEdge = null;
    state.hoverEdge = null;
    if (!scope) return;
    if (state.view === "timeline") {
      // The timeline reads dates along Z; it stays three-dimensional by design.
      showToast(isPlanar() ? "平面布局已就绪，切到星系/聚焦查看" : "立体布局已就绪，切到星系/聚焦查看");
      return;
    }
    applyDecorationOrientation();
    if (state.view === "focus") {
      setupFocus();
    } else {
      for (const n of scope.nodes) { n.__hop = null; n.fx = null; n.fy = null; n.fz = null; }
      enterGalaxyLayout();
      applyVisuals();
      flyGalaxy(900);
      renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
    }
    showToast(isPlanar() ? "已切换到平面视图：点选更准，深度遮挡消失" : "已切换到立体视图");
  }

  function syncChromeHeight() {
    const chrome = $("chrome");
    if (!chrome) return;
    const bottom = chrome.getBoundingClientRect().bottom;
    document.documentElement.style.setProperty("--chrome-top", Math.round(bottom + 6) + "px");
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
    if (state.view !== "focus") { guide.classList.remove("show"); return; }
    const height = (graph && graph.height && graph.height()) || window.innerHeight;
    const scale = (height / 2) / (620 * Math.tan((25 * Math.PI) / 180));
    [["fgRing1", 88], ["fgRing2", 186]].forEach(([id, radius]) => {
      const el = $(id);
      if (!el) return;
      const size = 2 * radius * scale;
      el.style.width = size.toFixed(0) + "px";
      el.style.height = size.toFixed(0) + "px";
    });
    guide.classList.add("show");
  }

  function setupFocus() {
    if (!scope) return;
    let target = state.selectedId && nodeById.get(state.selectedId);
    if (!target || target.layer === 0) {
      let best = null;
      for (const n of scope.nodes) {
        if (n.layer !== 2) continue;
        if (!best || (n.counts && n.counts.points || 0) > (best.counts && best.counts.points || 0)) best = n;
      }
      target = best || scope.nodes[0];
      state.selectedId = target.id;
    }
    const startId = target.id;
    const hop = new Map([[startId, 0]]);
    const queue = [startId];
    while (queue.length) {
      const id = queue.shift();
      const h = hop.get(id);
      if (h >= 2) continue;
      for (const nb of hopAdj.get(id) || []) {
        if (!hop.has(nb)) { hop.set(nb, h + 1); queue.push(nb); }
      }
    }
    for (const n of scope.nodes) {
      n.__hop = hop.has(n.id) ? hop.get(n.id) : 99;
      n.fx = null; n.fy = null; n.fz = null;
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
    place(groups[2], 186, 34);
    place(rest, 268, 46);

    graph.d3Force("galaxy", null);
    graph.cooldownTicks(1);
    graph.d3ReheatSimulation();
    graph.cameraPosition(isPlanar()
      ? { x: 0, y: 0, z: 700 }
      : { x: 0, y: 0, z: 620 }, { x: 0, y: 0, z: 0 }, 900);

    applyVisuals();
    renderDetail(nodeById.get(startId));
    drawer.classList.add("open");
    updateBreadcrumb();
    renderLegend();
    updateFocusGuide();
  }

  function setupTimeline() {
    if (!scope) return;
    // A single ordered helix: angle advances with creation order, z with the
    // memory day. Radius widens over time so the newest memories sit outside.
    const points = scope.nodes
      .filter((n) => n.layer === 3)
      .sort((a, b) => (a.__timeMs ?? scope.__minMs) - (b.__timeMs ?? scope.__minMs) || a.id.localeCompare(b.id));
    const span = Math.max(1, points.length - 1);
    const pointPos = new Map();
    points.forEach((n, i) => {
      const frac = i / span;
      const t = normTime(n);
      const a = frac * Math.PI * 5.8 + typeAngle(n.type) * 0.1 + (hash(n.id + "a") - 0.5) * 0.18;
      const r = 138 + frac * 118 + (hash(n.id + "r") - 0.5) * 26;
      const x = Math.cos(a) * r;
      const y = Math.sin(a) * r + (hash(n.id + "y") - 0.5) * 34;
      const z = zAt(t) + (hash(n.id + "z") - 0.5) * 30;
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
    graph.cameraPosition({ x: -1080, y: 250, z: -240 }, { x: 0, y: 0, z: 0 }, 950);
    state.timeCursor = 1;
    state.playing = false;
    updatePlayIcon();
    updateTimelineUI();
    buildTimelineAxis();
    applyVisuals();
    timelineVisibility();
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
    const zmin = -368, zmax = 352;
    const lineMat = new THREE.LineBasicMaterial({ color: palette.accent, transparent: true, opacity: 0.24, blending: blendMode() });
    const lineGeo = new THREE.BufferGeometry().setFromPoints([
      new THREE.Vector3(0, 0, zmin),
      new THREE.Vector3(0, 0, zmax),
    ]);
    axisGroup.add(new THREE.Line(lineGeo, lineMat));

    const tickGeo = new THREE.TorusGeometry(1, 0.012, 5, 64);
    const tickMat = new THREE.MeshBasicMaterial({
      color: palette.accent, transparent: true, opacity: 0.22,
      blending: blendMode(), depthWrite: false,
    });
    // A faint thread through every memory point in creation order makes the
    // underlying spiral legible even when a day lands on one coil.
    const ordered = scope.nodes.filter((n) => n.layer === 3)
      .sort((a, b) => (a.__timeMs ?? scope.__minMs) - (b.__timeMs ?? scope.__minMs) || a.id.localeCompare(b.id));
    if (ordered.length > 1) {
      const spiralGeo = new THREE.BufferGeometry().setFromPoints(
        ordered.map((n) => new THREE.Vector3(n.x, n.y, n.z))
      );
      const spiralMat = new THREE.LineBasicMaterial({
        color: palette.accent, transparent: true, opacity: 0.2,
        blending: blendMode(), depthWrite: false,
      });
      axisGroup.add(new THREE.Line(spiralGeo, spiralMat));
    }

    const days = (scope.stats.days || []).map(parseDay).filter((t) => t != null);
    const midMs = days.length ? days[Math.floor(days.length / 2)] : (scope.__minMs + scope.__maxMs) / 2;
    const tickAt = (ms) => zmin + ((ms - scope.__minMs) / Math.max(1, scope.__maxMs - scope.__minMs)) * (zmax - zmin);
    [[scope.__minMs, zmin], [midMs, tickAt(midMs)], [scope.__maxMs, zmax]].forEach(([ms, z]) => {
      const ring = new THREE.Mesh(tickGeo, tickMat);
      ring.position.z = z;
      ring.scale.setScalar(54);
      axisGroup.add(ring);
      const sprite = makeDateSprite(new Date(ms).toISOString().slice(0, 10));
      sprite.position.set(0, -56, z);
      axisGroup.add(sprite);
    });

    const playhead = new THREE.Mesh(
      new THREE.TorusGeometry(1, 0.012, 6, 96),
      new THREE.MeshBasicMaterial({
        color: palette.accent2, transparent: true, opacity: 0.22,
        blending: blendMode(), depthWrite: false,
      })
    );
    playhead.scale.setScalar(236);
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
    if (!scope) return;
    if (view === state.view && view !== "focus") {
      if (view === "galaxy" || view === "health") flyGalaxy(900);
      return;
    }
    state.view = view;
    state.hoverId = null;
    state.hoverEdge = null;
    state.selectedEdge = null;
    closePickMenu();
    hidePickTip();
    applyModeButton();
    syncViewChrome();
    if (view !== "focus") $("focusGuide").classList.remove("show");
    if (axisGroup) axisGroup.visible = view === "timeline";
    timelinePanel.classList.toggle("show", view === "timeline");
    healthPanel.classList.toggle("show", view === "health");
    if (view === "health") renderQueue();
    if (view === "focus") {
      setupFocus();
    } else if (view === "timeline") {
      setupTimeline();
    } else {
      for (const n of scope.nodes) { n.__hop = null; n.fx = null; n.fy = null; n.fz = null; }
      enterGalaxyLayout();
      applyVisuals();
      flyGalaxy(950);
      renderDetail(state.selectedId ? nodeById.get(state.selectedId) : null);
    }
    updateBreadcrumb();
    renderLegend();
  }

  function syncViewChrome() {
    document.querySelectorAll(".view-tab").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.view === state.view);
    });
  }

  function resetCamera() {
    if (state.view === "focus") {
      graph.cameraPosition({ x: 0, y: 0, z: isPlanar() ? 700 : 620 }, { x: 0, y: 0, z: 0 }, 800);
    } else if (state.view === "timeline") {
      graph.cameraPosition({ x: -1080, y: 250, z: -240 }, { x: 0, y: 0, z: 0 }, 800);
    } else {
      flyGalaxy(800);
    }
  }

  /* ------------------------------------------------------------------ *
   * visibility / visuals
   * ------------------------------------------------------------------ */

  function isBlocked(n) {
    if (state.typeFilters.size && n.layer > 0 && !state.typeFilters.has(n.type)) return true;
    if (state.view === "timeline" && n.layer > 0 && n.__timeMs != null && n.__timeMs > timelineNowMs()) return true;
    return false;
  }

  function applyVisuals() {
    if (!scope) return;
    const hover = state.hoverId;
    const hoverEdgeId = state.hoverEdge;
    const selectedEdgeId = state.selectedEdge;
    const focus = new Set();
    if (hover && nodeById.has(hover)) {
      focus.add(hover);
      for (const id of adj.get(hover) || []) focus.add(id);
    }
    if (hoverEdgeId) {
      const edge = edgeById.get(hoverEdgeId);
      if (edge) {
        focus.add(endId(edge.source));
        focus.add(endId(edge.target));
      }
    }
    const selected = state.selectedId;
    const selectedFocus = new Set();
    if (selected) {
      selectedFocus.add(selected);
      for (const id of adj.get(selected) || []) selectedFocus.add(id);
    }
    // A selected edge keeps its endpoints bright without dimming the rest of
    // the galaxy, so reading the drawer does not blank the context.
    const selectedEdgeFocus = new Set();
    if (selectedEdgeId) {
      const edge = edgeById.get(selectedEdgeId);
      if (edge) {
        selectedEdgeFocus.add(endId(edge.source));
        selectedEdgeFocus.add(endId(edge.target));
      }
    }

    for (const n of scope.nodes) {
      const obj = objects.get(n.id);
      if (!obj) continue;
      let vis = "normal";
      if (state.query) {
        vis = state.matches.has(n.id) ? "hi" : "dim";
      } else if (hover || hoverEdgeId) {
        vis = focus.has(n.id) ? "hi" : "dim";
      } else if (selected && selectedFocus.has(n.id) && n.id !== selected) {
        vis = "hi";
      } else if (selectedEdgeFocus.has(n.id)) {
        vis = "hi";
      }
      if (!state.query && !hover && !hoverEdgeId && state.view === "focus" && selected) {
        vis = n.id === selected ? "hi" : (n.__hop != null && n.__hop <= 2) ? "normal" : "ghost";
      }
      n.__vis = vis;
      applyNodeMaterial(n, obj, vis);
      if (entranceDone) {
        const blocked = isBlocked(n);
        obj.visible = !blocked;
        const s = baseScale(n) * stateScale(n, vis);
        setObjectScale(obj, n, s);
      }
    }
    if (!entranceDone) {
      // keep entrance pacing, but never reveal filtered nodes
      for (const n of scope.nodes) {
        const obj = objects.get(n.id);
        if (obj && isBlocked(n) && performance.now() > obj.userData.enterAt) obj.visible = false;
      }
    }
    scheduleLinkRefresh();
    updateLabels();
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
      const s = baseScale(n) * stateScale(n, n.__vis || "normal") * e;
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
        setObjectScale(obj, n, baseScale(n) * stateScale(n, n.__vis || "normal"));
      }
      applyVisuals();
    }
  }

  function easeOutBack(t) {
    const c1 = 1.70158;
    const c3 = c1 + 1;
    return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
  }

  function updateLabels() {
    if (!graph || !scope) return;
    const camera = graph.camera();
    if (!camera) return;
    const wanted = new Map();
    const put = (n) => { if (n && !wanted.has(n.id) && !isBlocked(n)) wanted.set(n.id, n); };
    // In the timeline the type/root nodes all sit at the past end and would
    // stack into an unreadable pile, so only show them outside that view.
    if (state.view !== "timeline") {
      for (const n of scope.nodes) if (n.layer <= 1) put(n);
    }
    if (state.query) {
      // A search is explicit intent: label the hits even if the pointer is
      // resting over some unrelated node.
      let budget = 40;
      for (const n of scope.nodes) {
        if (budget <= 0) break;
        if (state.matches.has(n.id)) { put(n); budget--; }
      }
    } else if (state.hoverId) {
      // Hover is the only mode that labels a whole 1-hop neighbourhood, and
      // even then we cap it so busy archives stay readable.
      put(nodeById.get(state.hoverId));
      const neighbors = [...(adj.get(state.hoverId) || [])]
        .map((id) => nodeById.get(id))
        .filter(Boolean)
        .sort((a, b) => a.layer - b.layer || String(a.day).localeCompare(String(b.day)));
      let budget = 12;
      for (const n of neighbors) {
        if (budget <= 0) break;
        if (n.layer === 1) continue;
        put(n);
        budget--;
      }
    } else if (state.hoverEdge || state.selectedEdge) {
      const edge = edgeById.get(state.hoverEdge || state.selectedEdge);
      if (edge) edgeEnds(edge).forEach(put);
    } else if (state.selectedId) {
      put(nodeById.get(state.selectedId));
    }
    if (state.lod) for (const [id, n] of wanted) if (n.layer === 3) wanted.delete(id);

    const list = [...wanted.values()].slice(0, 60);
    const keep = new Set();
    const width = graph.width() || window.innerWidth;
    const height = graph.height() || window.innerHeight;
    const vec = updateLabels.vec || (updateLabels.vec = new THREE.Vector3());
    for (const n of list) {
      keep.add(n.id);
      let el = labelPool.get(n.id);
      if (!el) {
        el = document.createElement("div");
        el.className = "g-label";
        el.innerHTML = '<i></i><span class="txt"></span>';
        labelsLayer.appendChild(el);
        labelPool.set(n.id, el);
      }
      el.classList.add("show");
      el.classList.toggle("root", n.layer === 0);
      el.classList.toggle("major", n.layer === 1 || n.id === state.hoverId || n.id === state.selectedId);
      if (n.id === state.hoverId || n.id === state.selectedId) el.style.zIndex = "3";
      else el.style.zIndex = "1";
      const txt = el.querySelector(".txt");
      const label = n.layer <= 1 ? nameOf(n) : truncate(nameOf(n), 22);
      if (txt.textContent !== label) txt.textContent = label;
      const dot = el.querySelector("i");
      const color = state.view === "health" && n.layer === 3 && n.loose
        ? palette.danger
        : typeColor(n.type);
      dot.style.setProperty("--c", color);
      vec.set(n.x || 0, n.y || 0, n.z || 0).project(camera);
      const x = (vec.x * 0.5 + 0.5) * width;
      const y = (-vec.y * 0.5 + 0.5) * height;
      if (vec.z > 1 || vec.z < -1) {
        el.classList.remove("show");
        continue;
      }
      const lift = n.layer === 0 ? 20 : n.layer === 1 ? 15 : 10;
      el.style.transform = `translate(${x.toFixed(1)}px, ${(y - lift).toFixed(1)}px) translate(-50%, -50%)`;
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
        else if (n.__hop === 99) rest++;
      }
      el.innerHTML = `聚焦 <span class="hl">${esc(truncate(nameOf(selected), 28))}</span>
        <span class="sep">·</span> 1 跳 <b>${h1}</b>
        <span class="sep">·</span> 2 跳 <b>${h2}</b>
        <span class="sep">·</span> 其余 <b>${rest}</b> 淡出`;
      return;
    }
    if (state.view === "timeline") {
      const day = new Date(timelineNowMs()).toISOString().slice(0, 10);
      el.innerHTML = `时间线 <span class="hl">${day}</span>
        <span class="sep">·</span> ${counts.points} 条记忆点沿 Z 轴生长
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
      el.innerHTML = `<b>${esc(truncate(nameOf(selected), 30))}</b>
        <span class="sep">·</span> ${LAYER_NAME[selected.layer]} ${typeLabel(selected.type)}
        <span class="sep">·</span> 1 跳邻域 <b>${deg}</b>`;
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

  const pickVec = new THREE.Vector3();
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
    return Math.hypot(px - (ax + t * dx), py - (ay + t * dy));
  }
  function projectToScreen(n, width, height) {
    const camera = graph && graph.camera();
    if (!camera) return null;
    pickVec.set(n.x || 0, n.y || 0, n.z || 0).project(camera);
    if (pickVec.z < -1 || pickVec.z > 1) return null;
    return {
      x: (pickVec.x * 0.5 + 0.5) * width,
      y: (-pickVec.y * 0.5 + 0.5) * height,
    };
  }

  function collectCandidates(cx, cy) {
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
    return nodeHits.concat(edgeHits);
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
    if (!scope || !graph || !entranceDone) return;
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
    if (primary.kind === "node") {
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
    if (c.kind === "node") {
      if (state.view === "focus") {
        state.selectedId = c.node.id;
        state.selectedEdge = null;
        setupFocus();
        updateBreadcrumb();
      } else {
        selectNode(c.node.id, { open: true, focusCamera: true });
      }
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
    state.selectedId = id;
    state.selectedEdge = null;
    if (opts.open !== false) {
      renderDetail(n);
      drawer.classList.add("open");
    }
    applyVisuals();
    if (opts.focusCamera !== false) flyToNode(n);
    updateBreadcrumb();
  }

  function clearSelection() {
    state.selectedId = null;
    state.selectedEdge = null;
    state.hoverId = null;
    state.hoverEdge = null;
    closePickMenu();
    hidePickTip();
    drawer.classList.remove("open");
    applyVisuals();
    updateBreadcrumb();
    if (state.view === "focus") {
      setupFocus();
    } else if (state.view === "galaxy" || state.view === "health") {
      flyGalaxy(850);
    } else if (state.view === "timeline") {
      graph.cameraPosition({ x: -1080, y: 250, z: -240 }, { x: 0, y: 0, z: 0 }, 800);
    }
  }

  function flyToNode(n) {
    const dist = n.layer === 0 ? 460 : n.layer === 1 ? 320 : n.layer === 2 ? 170 : 92;
    const x = n.x || 0, y = n.y || 0, z = n.z || 0;
    if (isPlanar()) {
      // Stay square to the plane so the picked node is not foreshortened.
      graph.cameraPosition({ x, y, z: z + dist }, { x, y, z }, 800);
      return;
    }
    let dx = x, dy = y, dz = z;
    const len = Math.hypot(dx, dy, dz);
    if (len < 1e-4) { dx = 0; dy = 0; dz = 1; }
    else { dx /= len; dy /= len; dz /= len; }
    graph.cameraPosition(
      { x: x + dx * dist, y: y + dy * dist + dist * 0.22, z: z + dz * dist },
      { x, y, z },
      800
    );
  }

  function rerunSearch() {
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
    applyVisuals();
  }

  function focusFirstMatch() {
    if (!state.query) return;
    const first = [...state.matches]
      .map((id) => nodeById.get(id))
      .filter(Boolean)
      .sort((a, b) => a.layer - b.layer)[0];
    if (first) selectNode(first.id, { open: true, focusCamera: true });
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
    return compact((entry.label || "") + " " + entry.id).includes(query);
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
      rows.push(`<div class="lg-row"><i class="line" style="--c:${palette.accent}"></i>Z 轴 = 日期</div>`);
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
    if (head) head.textContent = `${reviewCount} 条待复核 / ${looseCount} 组未归档 / ${mergeCount} 组疑似重复，复核项只标记、不改正文。`;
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
        if (!window.confirm(question)) return;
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
    drawerHead.innerHTML = `
      <span class="layer-chip">${n.layer === 0 ? "ROOT" : LAYER_NAME[n.layer]}</span>
      ${typeChip(n)}
      ${closeButton()}`;
    drawerHead.querySelector("[data-close]").addEventListener("click", clearSelection);

    if (n.layer === 0) renderRootDetail(n);
    else if (n.layer === 1) renderTypeDetail(n);
    else if (n.layer === 2) renderEntityDetail(n);
    else renderPointDetail(n);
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
          const next = window.prompt("编辑记忆正文", before);
          if (next == null || next === before) return;
          await runAction(btn, () => postForm("/memory/edit", {
            scope: state.scopeId, id: archive, content: next,
          }), "已保存，正在刷新…");
        } else if (act === "archive") {
          if (!window.confirm("归档后这条记忆不再参与检索，可在管理页恢复。继续？")) return;
          await runAction(btn, () => postForm("/memory/archive", {
            scope: state.scopeId, id: archive, archived: "1",
          }), "已归档，正在刷新…");
        } else if (act === "delete") {
          if (!window.confirm("永久删除这条记忆及其全部修订？此操作不可撤销。")) return;
          await runAction(btn, () => postForm("/memory/delete", {
            scope: state.scopeId, id: archive,
          }), "已删除，正在刷新…");
        } else if (act === "merge") {
          const answer = window.prompt("输入要合并到的目标档案 ID 或名称\n（当前档案会变成墓碑）");
          if (!answer) return;
          const target = findArchive(answer.trim(), archive);
          if (!target) {
            showToast("没有找到唯一的目标档案，请检查 ID 或名称。");
            return;
          }
          if (!window.confirm(`把「${node.name}」合并到「${target.name}」？`)) return;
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
    const points = scope.nodes
      .filter((x) => x.layer === 3 && x.entityId === n.id.split("|")[2])
      .sort((a, b) => String(a.day).localeCompare(String(b.day)));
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
    const people = (n.participants || []).slice(0, 12).map((t) => `<span class="tag neutral">${esc(t)}</span>`).join("");
    drawerScroll.innerHTML = `
      <h2 class="detail-title">${esc(n.name)}</h2>
      <div class="detail-sub">${esc(n.summary || "暂无摘要")}</div>
      <div class="meta-grid">
        <dt>档案 ID</dt><dd style="font-family:var(--mono);font-size:10.5px">${esc(n.id.split("|")[2])}</dd>
        <dt>状态</dt><dd>${esc(status)}</dd>
        <dt>更新</dt><dd>${esc(fmtDay(n.ts))}</dd>
        <dt>记忆点</dt><dd>${points.length}</dd>
        <dt>修订</dt><dd>${n.revisions || 0}</dd>
      </div>
      ${tags ? `<div class="section"><div class="section-head"><h3>标签</h3></div><div class="tags">${tags}</div></div>` : ""}
      ${people ? `<div class="section"><div class="section-head"><h3>参与者</h3><span class="count">${people.length ? (n.participants || []).length : 0}</span></div><div class="tags">${people}</div></div>` : ""}
      ${n.review || n.reviewPatch ? `<div class="section" id="reviewSection">
        <div class="section-head"><h3>证据复核</h3><span class="count">${esc(REVIEW_LABELS[n.review] || n.review || "已过期")}</span></div>
        <div class="empty-note">${esc(n.reviewNote || "夜间复核标记了这条档案。")}</div>
        ${n.reviewPatch ? `<div class="section-head" style="margin-top:10px"><h3>建议正文</h3></div><div class="prose">${esc(n.reviewPatch)}</div>` : ""}
        <div style="margin-top:8px;display:flex;gap:8px">
          ${n.reviewPatch ? `<button class="action primary" id="adoptPatch" type="button">采纳建议正文</button>` : ""}
          <button class="action" id="clearReview" type="button">标记已处理</button>
        </div>
      </div>` : ""}
      <div class="section">
        <div class="section-head"><h3>记忆点</h3><span class="count">${points.length}</span></div>
        <div class="point-list">${rows || '<div class="empty-note">该档案还没有记忆点。</div>'}</div>
      </div>
      <div class="section"><div class="section-head"><h3>操作</h3></div>${actionRow()}</div>`;
    drawerScroll.querySelectorAll(".point-row").forEach((row) => {
      row.addEventListener("click", () => selectNode(row.dataset.id, { open: true, focusCamera: true }));
    });
    const archive = n.id.split("|")[2];
    const adopt = $("adoptPatch");
    if (adopt) {
      adopt.addEventListener("click", async () => {
        if (!window.confirm("用建议正文替换当前档案？原正文会保留在修订快照里。")) return;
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
    const parents = (scope.edges || [])
      .filter((e) => e.kind === "mention" && endId(e.target) === n.id)
      .map((e) => nodeById.get(endId(e.source)))
      .filter(Boolean);
    const tags = (n.tags || []).map((t) => `<span class="tag">${esc(t)}</span>`).join("");
    const people = (n.participants || []).slice(0, 12).map((t) => `<span class="tag neutral">${esc(t)}</span>`).join("");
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
    drawerScroll.querySelectorAll("[data-goto]").forEach((btn) => {
      btn.addEventListener("click", () => {
        selectNode(btn.dataset.goto, { open: true, focusCamera: false });
        setView("focus");
      });
    });
    const attach = $("attachBtn");
    if (attach) {
      attach.addEventListener("click", async () => {
        const pointId = archiveId(n.id);
        const answer = window.prompt("输入要挂靠到的档案名称或 ID（可用逗号分隔多个；输入 -档案名 取消该归属）");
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
    $("tlDate").textContent = now;
    $("tlStart").textContent = new Date(scope.__minMs).toISOString().slice(0, 10);
    $("tlEnd").textContent = new Date(scope.__maxMs).toISOString().slice(0, 10);
    const range = $("tlRange");
    range.value = String(Math.round(state.timeCursor * 1000));
    range.style.setProperty("--pct", `${state.timeCursor * 100}%`);
    updatePlayhead();
  }

  function timelineVisibility() {
    if (!scope || state.view !== "timeline") return;
    const now = timelineNowMs();
    for (const n of scope.nodes) {
      const obj = objects.get(n.id);
      if (!obj) continue;
      const hidden = state.typeFilters.size > 0 && n.layer > 0 && !state.typeFilters.has(n.type)
        || (n.layer > 0 && n.__timeMs != null && n.__timeMs > now);
      obj.visible = !hidden;
    }
    updateLabels();
  }

  function togglePlay() {
    if (state.view !== "timeline") setView("timeline");
    state.playing = !state.playing;
    if (state.playing && state.timeCursor >= 1) state.timeCursor = 0;
    updatePlayIcon();
    if (!state.playing) timelineVisibility();
  }

  function updatePlayIcon() {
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

  function effectiveTheme() {
    return document.documentElement.dataset.theme
      || (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  }

  function applyTheme(next) {
    if (next) document.documentElement.dataset.theme = next;
    palette = readPalette();
    disposeMaterials();
    buildMaterials();
    for (const n of scope ? scope.nodes : []) {
      const obj = objects.get(n.id);
      if (obj) applyNodeMaterial(n, obj, n.__vis || "normal");
    }
    scheduleLinkRefresh();
    drawDust();
    if (state.view === "timeline") buildTimelineAxis();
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
          r: 0.35 + Math.pow(rnd(), 2.4) * 1.8,
          a: 0.12 + Math.random() * 0.65,
          colored: rnd() < 0.14,
        });
      }
      drawDust();
    };
    const move = (ev) => {
      const nx = (ev.clientX / window.innerWidth - 0.5) * 2;
      const ny = (ev.clientY / window.innerHeight - 0.5) * 2;
      dust.tx = nx;
      dust.ty = ny;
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

  function dustTick(now) {
    if (now - lastDustT < 110) return;
    lastDustT = now;
    const ease = 0.08;
    dust.px += (dust.tx - dust.px) * ease;
    dust.py += (dust.ty - dust.py) * ease;
    if (Math.abs(dust.tx - dust.px) > 0.001 || Math.abs(dust.ty - dust.py) > 0.001) {
      drawDust();
    }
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
    if (!graph || !orbitEnabled || !entranceDone || state.selectedId) return;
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
    if (now - lastLodT < 450 || !graph) return;
    lastLodT = now;
    const cam = graph.camera();
    if (!cam) return;
    const dist = Math.hypot(cam.position.x, cam.position.y, cam.position.z);
    const lod = dist > 1250;
    if (lod !== state.lod) {
      state.lod = lod;
      applyVisuals();
    }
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

  function loop(t) {
    requestAnimationFrame(loop);
    const now = t || performance.now();
    const dt = lastFrameT ? Math.min(80, now - lastFrameT) : 16;
    lastFrameT = now;
    if (scope) {
      updateEntrance(now);
      autoOrbit(now, dt);
      animateSpins(now);
      updateHealthPulse(now);
      if (state.playing && state.view === "timeline") advanceTimeline(dt);
      if (firstFrameMs == null && entranceEpoch && now - entranceEpoch > 50) {
        firstFrameMs = now - navStart;
      }
      if (labelsActive()) updateLabels();
      updateLod(now);
      dustTick(now);
    }
    updateFps(now);
  }

  function labelsActive() {
    return state.hoverId || state.selectedId || state.query || true;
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
      graph.width(width).height(height);
    }
  }

  function bindChrome() {
    document.querySelectorAll(".view-tab").forEach((btn) => {
      btn.addEventListener("click", () => setView(btn.dataset.view));
    });
    searchInput.addEventListener("input", rerunSearch);
    searchInput.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter") focusFirstMatch();
      if (ev.key === "Escape") { searchInput.value = ""; rerunSearch(); searchInput.blur(); }
    });
    $("resetBtn").addEventListener("click", resetCamera);
    const orbitBtn = $("orbitBtn");
    if (orbitBtn) orbitBtn.addEventListener("click", toggleOrbit);
    const modeBtn = $("modeBtn");
    if (modeBtn) modeBtn.addEventListener("click", () => setMode(isPlanar() ? "3d" : "2d"));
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
        lastInteraction = performance.now();
        if (state.view === "focus") $("focusGuide").classList.remove("show");
      });
      graphHost.addEventListener("wheel", () => {
        lastInteraction = performance.now();
      }, { passive: true });
    }
    let resizeTimer = 0;
    window.addEventListener("resize", () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        syncGraphSize();
        syncChromeHeight();
        if (state.view === "focus") updateFocusGuide();
      }, 120);
    });
    window.addEventListener("keydown", (ev) => {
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
    if (window.matchMedia) {
      const mq = window.matchMedia("(prefers-color-scheme: dark)");
      if (mq.addEventListener) {
        mq.addEventListener("change", () => {
          if (!document.documentElement.dataset.theme) applyTheme(null);
        });
      }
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
      errors: errors.slice(),
      generatedAt: DATA.generatedAt,
    };
  }

  async function boot() {
    let cat = null;
    try {
      cat = await fetchCatalog();
    } catch (error) {
      bootEl.innerHTML = `<div class="boot-inner"><div class="boot-text">无法加载记忆图谱：${esc(String(error.message || error))}<br><a href="./index.html">返回记忆管理</a></div></div>`;
      return;
    }
    catalog = Array.isArray(cat.scopes) ? cat.scopes : [];
    DATA = { generatedAt: cat.generatedAt || "", scopes: catalog };

    palette = readPalette();
    buildGeometry();
    buildMaterials();
    createGraph();
    syncGraphSize();
    loadOrbitPreference();
    applyOrbitButton();
    loadModePreference();
    applyModeButton();
    bindChrome();
    updateThemeButton();
    setupDust();
    renderScopePicker();
    updateScopeTrigger();
    syncChromeHeight();
    window.addEventListener("popstate", () => {
      const id = new URLSearchParams(location.search).get("scope");
      if (id && id !== state.scopeId && catalogEntry(id)) loadScope(id, true, false);
    });

    const requested = new URLSearchParams(location.search).get("scope");
    let initial = requested ? catalogEntry(requested) : null;
    if (!initial) {
      const saved = readStore(SCOPE_KEY);
      initial = saved ? catalogEntry(saved) : null;
    }
    if (!initial) initial = catalog[0];
    if (!initial) {
      bootEl.innerHTML = `<div class="boot-inner"><div class="boot-text">当前还没有记忆文件。<br><a href="./index.html">返回记忆管理</a></div></div>`;
      return;
    }
    const ok = await loadScope(initial.id, false, false);
    if (!ok) {
      bootEl.innerHTML = `<div class="boot-inner"><div class="boot-text">无法加载这个群的记忆：${esc(labelOf(initial.id))}<br><a href="./index.html">返回记忆管理</a></div></div>`;
      return;
    }
    requestAnimationFrame(loop);
    setTimeout(() => bootEl.classList.add("hide"), 1500);
    setTimeout(syncChromeHeight, 60);
    window.__GALAXY__ = {
      state,
      DATA,
      get graph() { return graph; },
      get scope() { return scope; },
      get catalog() { return catalog; },
      get cache() { return scopeCache; },
      setView,
      setMode,
      loadScope: (id) => loadScope(id, true, true),
      chooseScope,
      selectNode,
      openEdgeDetail,
      clearSelection,
      closeDrawer: () => drawer.classList.remove("open"),
      openDrawer: () => { if (state.selectedId) { renderDetail(nodeById.get(state.selectedId)); drawer.classList.add("open"); } },
      setHover: (id) => { state.hoverId = id; state.hoverEdge = null; applyVisuals(); },
      setQuery: (q) => { searchInput.value = q; rerunSearch(); },
      pick: (x, y) => collectCandidates(x, y),
      openPicker: () => togglePicker(true),
      stats: statsSnapshot,
      resetCamera,
      flyGalaxy,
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
