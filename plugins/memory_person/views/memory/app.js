/* 记忆管理页：原生 JS + AstrBot Plugin View bridge。
 *
 * 读操作沿用 Dashboard 登录态（bridge 负责鉴权）；写操作由后端校验
 * Dashboard 管理员。页面内不使用 alert/confirm/prompt —— 插件 iframe 的
 * sandbox 没有 allow-modals，这些 API 会被静默吞掉。
 */

// 只有嵌在 Dashboard 的插件 iframe 里才走 bridge；独立打开时直接同源请求。
const embedded = window.parent !== window;
const bridge = embedded ? window.AstrBotPluginView : null;
const API_BASE = "/api/v1/plugins/extensions/memory_person/";
const ENTRIES_TTL = 15000;

const state = {
  scopes: [],
  selected: "",
  entries: [],
  total: 0,
  offset: 0,
  limit: 50,
  graphEnabled: true,
  isAdmin: false,
  query: "",
  archived: false,
  activeId: "",
  kind: "",
  loadingEntries: false,
  loadingScopes: false,
};

const els = {
  ...Object.fromEntries([
    "scopes", "scopeSwitch", "addBtn", "scopeIndex", "starTarget", "starCode",
    "filterBtn", "filters", "kindFilter", "tableHead", "entryDate",
  ].map(id => [id, document.getElementById(id)])),
  scopeList: document.getElementById("scopeList"),
  scopeCount: document.getElementById("scopeCount"),
  addScopeForm: document.getElementById("addScopeForm"),
  addScopeInput: document.getElementById("addScopeInput"),
  scopeTitle: document.getElementById("scopeTitle"),
  scopeMeta: document.getElementById("scopeMeta"),
  searchInput: document.getElementById("searchInput"),
  archivedToggle: document.getElementById("archivedToggle"),
  refreshBtn: document.getElementById("refreshBtn"),
  entryList: document.getElementById("entryList"),
  pager: document.getElementById("pager"),
  galaxyLink: document.getElementById("galaxyLink"),
  roleBadge: document.getElementById("roleBadge"),
  modal: document.getElementById("modal"),
  modalTitle: document.getElementById("modalTitle"),
  modalText: document.getElementById("modalText"),
  modalInput: document.getElementById("modalInput"),
  modalOk: document.getElementById("modalOk"),
  modalCancel: document.getElementById("modalCancel"),
  toast: document.getElementById("toast"),
};

function esc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function toast(message) {
  els.toast.textContent = message;
  els.toast.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { els.toast.hidden = true; }, 2600);
}

function galaxyHref(scope, entryId) {
  const params = new URLSearchParams();
  if (scope) params.set("scope", scope);
  if (entryId) params.set("focus", entryId);
  const query = params.toString();
  return "./galaxy.html" + (query ? "?" + query : "");
}

function fmtTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

// ---------- 页内对话框（iframe 不允许 window.confirm/prompt） ----------

let modalResolve = null;
let modalLastFocus = null;

function modalFocusables() {
  return [...els.modal.querySelectorAll('button, textarea, input, select, a[href]')]
    .filter((el) => !el.hidden && !el.disabled);
}

function openModal({ title, text = "", input = null, okLabel = "确定" }) {
  modalLastFocus = document.activeElement;
  els.modalTitle.textContent = title;
  els.modalText.textContent = text;
  els.modalText.hidden = !text;
  els.modalOk.textContent = okLabel;
  if (input == null) {
    els.modalInput.hidden = true;
    els.modalInput.value = "";
  } else {
    els.modalInput.hidden = false;
    els.modalInput.value = input;
  }
  els.modal.hidden = false;
  if (input == null) els.modalCancel.focus();
  else els.modalInput.focus();
  return new Promise((resolve) => { modalResolve = resolve; });
}

function closeModal(value) {
  els.modal.hidden = true;
  const resolve = modalResolve;
  modalResolve = null;
  const restore = modalLastFocus;
  modalLastFocus = null;
  if (restore && typeof restore.focus === "function" && restore.isConnected) restore.focus();
  if (resolve) resolve(value);
}

els.modalOk.addEventListener("click", () => {
  const value = els.modalInput.hidden ? true : els.modalInput.value;
  closeModal(value);
});
els.modalCancel.addEventListener("click", () => closeModal(null));
els.modal.addEventListener("click", (event) => {
  if (event.target === els.modal) closeModal(null);
});
document.addEventListener("keydown", (event) => {
  if (els.modal.hidden || event.isComposing) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeModal(null);
    return;
  }
  if (event.key === "Enter" && event.target === els.modalInput && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    els.modalOk.click();
    return;
  }
  if (event.key === "Tab") {
    const items = modalFocusables();
    if (!items.length) return;
    const first = items[0];
    const last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }
});

async function confirmAction(title, text) {
  return (await openModal({ title, text, okLabel: "继续" })) === true;
}

async function promptText(title, text, value) {
  const result = await openModal({ title, text, input: value || "", okLabel: "保存" });
  return typeof result === "string" ? result : null;
}

// ---------- API ----------

// 独立打开页面时没有 bridge，仍可用 Dashboard 登录态直接请求同源接口。
async function requestJSON(method, endpoint, params, payload, options = {}) {
  if (bridge) {
    if (typeof bridge.ready === "function") await bridge.ready();
    if (method === "GET") return (await bridge.apiGet(endpoint, params || {})) || {};
    return (await bridge.apiPost(endpoint, payload || {})) || {};
  }
  let url = API_BASE + endpoint;
  if (params && Object.keys(params).length) {
    url += "?" + new URLSearchParams(params).toString();
  }
  const opts = { method, credentials: "same-origin", headers: {} };
  if (options.signal) opts.signal = options.signal;
  if (payload != null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(payload);
  }
  const response = await fetch(url, opts);
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.status === "error") {
    throw new Error(data.message || data.error || ("HTTP " + response.status));
  }
  return data;
}

async function apiGet(endpoint, params, options = {}) {
  try {
    return await requestJSON("GET", endpoint, params, null, options);
  } catch (error) {
    if (!options.silent) toast("读取失败：" + error.message);
    throw error;
  }
}

async function apiPost(endpoint, payload, options = {}) {
  try {
    return await requestJSON("POST", endpoint, null, payload, options);
  } catch (error) {
    if (!options.silent) toast("操作失败：" + error.message);
    throw error;
  }
}

// ---------- 观测站与会话 ----------

const two = n => String(n).padStart(2, "0");
const count = n => Number(n || 0).toLocaleString("zh-CN");
const icon = name => `<svg aria-hidden="true"><use href="#i-${name}"/></svg>`;
const compact = matchMedia("(max-width: 760px)");
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const hero = document.querySelector(".hero");
let pulse;

// 仅合成图层运动。滚离视口或宿主切到后台时停止，退出页面时断开观察。
let inView = true;
function syncSky() {
  hero.classList.toggle("paused", !inView || document.hidden);
  if (!inView || document.hidden || reducedMotion.matches) pulse?.cancel();
}
reducedMotion.addEventListener("change", syncSky);
const visibility = new IntersectionObserver(([entry]) => {
  inView = entry.isIntersecting;
  syncSky();
});
visibility.observe(hero);
document.addEventListener("visibilitychange", syncSky);
window.addEventListener("pagehide", () => {
  visibility.disconnect();
  pulse?.cancel();
  hero.classList.add("paused");
  clearTimeout(searchTimer);
  els.toast.hidden = true;
  clearTimeout(toast.timer);
});
window.addEventListener("pageshow", event => {
  visibility.observe(hero);
  if (event.persisted) runSearchNow();
});

function constellation(index) {
  const points = [
    [[3,26],[11,12],[19,22],[29,7],[31,27],[19,22]],
    [[2,12],[14,24],[20,13],[31,7],[28,21],[14,24]],
    [[2,18],[9,8],[18,24],[26,5],[32,14]],
    [[3,26],[10,18],[7,7],[26,13],[31,26],[10,18]],
    [[3,12],[12,24],[20,14],[29,5],[32,19],[20,14]],
  ][index % 5];
  return `<svg viewBox="0 0 36 34" class="constellation c${index % 5}" aria-hidden="true">
    <polyline points="${points.join(" ")}"/>
    ${points.map(([x,y]) => `<circle cx="${x}" cy="${y}" r="2"/>`).join("")}</svg>`;
}

function disclosure(button, panel, open) {
  button.setAttribute("aria-expanded", String(open));
  panel.classList.toggle("expanded", open);
}
els.scopeSwitch.onclick = () => {
  const opening = !els.scopes.classList.contains("expanded");
  disclosure(els.scopeSwitch, els.scopes, opening);
  if (opening) {
    const active = els.scopeList.querySelector(".active button");
    active?.focus({ preventScroll: true });
    active?.scrollIntoView({ block: "nearest" });
  }
};
document.addEventListener("click", event => {
  if (compact.matches && !event.composedPath().includes(els.scopes) && !els.scopeSwitch.contains(event.target)) {
    disclosure(els.scopeSwitch, els.scopes, false);
  }
});
els.filterBtn.onclick = () => disclosure(els.filterBtn, els.filters, !els.filters.classList.contains("expanded"));
els.addBtn.onclick = () => {
  els.addScopeForm.hidden = !els.addScopeForm.hidden;
  els.addBtn.setAttribute("aria-expanded", String(!els.addScopeForm.hidden));
  if (!els.addScopeForm.hidden) els.addScopeInput.focus();
};

document.addEventListener("keydown", event => {
  if (!els.modal.hidden || event.defaultPrevented || event.isComposing) return;
  if (event.key === "Escape" && compact.matches) {
    if (els.scopes.classList.contains("expanded")) {
      els.scopeSwitch.click();
      els.scopeSwitch.focus();
    } else if (els.filters.classList.contains("expanded")) {
      els.filterBtn.click();
      els.filterBtn.focus();
    }
  }
  if (event.key === "/" && !event.ctrlKey && !event.altKey && !event.metaKey &&
      !event.target.matches("input, textarea, select, [contenteditable]")) {
    event.preventDefault();
    els.searchInput.focus();
  }
});

function scopeRowMatches(row, scope) {
  return scope && (row.id === scope || row.aliases?.includes(scope));
}

let scopesToken = 0;
const scopeBusy = new Set();

async function loadScopes(keepSelection = true, added = "") {
  const token = ++scopesToken;
  state.loadingScopes = true;
  els.refreshBtn.disabled = true;
  els.refreshBtn.setAttribute("aria-busy", "true");
  if (!state.scopes.length) els.scopeList.innerHTML = '<p class="empty">正在加载会话…</p>';
  let data;
  try {
    data = await apiGet("scopes", null, { silent: true });
  } finally {
    if (token === scopesToken) {
      state.loadingScopes = false;
      setEntriesBusy(state.loadingEntries);
    }
  }
  if (token !== scopesToken) return;
  state.scopes = Array.isArray(data.scopes) ? data.scopes : [];
  state.limit = Math.min(200, Math.max(1, Math.trunc(data.pageSize) || 50));
  state.graphEnabled = data.graphEnabled !== false;
  state.isAdmin = data.isAdmin === true;
  els.roleBadge.textContent = state.isAdmin ? "管理员" : "只读";
  els.galaxyLink.hidden = !state.graphEnabled;
  els.addBtn.hidden = !state.isAdmin;
  if (!state.isAdmin) els.addScopeForm.hidden = true;
  const requested = new URLSearchParams(location.search).get("scope");
  const wanted = added || (keepSelection && state.selected) || requested;
  const row = state.scopes.find(item => scopeRowMatches(item, wanted)) || state.scopes[0];
  const id = row?.id || "";
  if (id !== state.selected || added) {
    await selectScope(id, !!added);
  } else {
    renderScopes();
    renderHeading();
    await loadEntries();
  }
}

function renderHeading(total) {
  const index = state.scopes.findIndex(row => row.id === state.selected);
  const row = state.scopes[index];
  els.scopeIndex.textContent = row ? "/　" + two(index + 1) : "";
  els.scopeTitle.textContent = row ? row.label || row.id : "选择一个会话";
  els.scopeTitle.title = row ? `${row.label || ""}\n${row.id}` : "";
  els.scopeMeta.textContent = "";
  els.galaxyLink.href = galaxyHref(state.selected);
  if (!row) return;
  const unit = state.archived ? "条（含已归档）" : "条未归档";
  const number = total == null ? "" : state.query || state.kind ? `匹配 ${count(total)} 条` : `${count(total)} ${unit}`;
  els.scopeMeta.innerHTML = `<span class="${row.enabled ? "enabled" : ""}">记忆已${row.enabled ? "开启" : "关闭"}</span>
    ${number ? `<span>${number}</span>` : ""}`;
}

function renderScopes() {
  els.scopeCount.textContent = two(state.scopes.length);
  els.scopeList.innerHTML = state.scopes.map((row, index) => {
    const active = row.id === state.selected;
    const label = row.label || row.id;
    const tip = [label, row.id, ...(row.aliases || []).filter(id => id !== row.id)].join("\n");
    const action = `${row.enabled ? "关闭" : "开启"}${label}的记忆`;
    return `<div class="scope-row${active ? " active" : ""}">
      <button class="scope-main" type="button" data-scope="${esc(row.id)}" title="${esc(tip)}"${active ? ' aria-current="true"' : ""}>
        ${constellation(index)}
        <span class="scope-name">${esc(label)}</span>
        <span class="scope-meta">${count(row.count)} 条记忆${row.enabled ? "" : " · 已关闭"}</span>
        <span class="scope-id">${esc(row.id)}</span>
      </button>
      <button class="power" type="button" data-toggle="${esc(row.id)}" aria-label="${esc(action)}" title="${esc(action)}"
        aria-pressed="${!!row.enabled}"${scopeBusy.has(row.id) ? " disabled" : ""}${state.isAdmin ? "" : " hidden"}></button>
      </div>`;
  }).join("") || '<p class="empty">还没有可管理的会话。</p>';
}

els.scopeList.addEventListener("click", async event => {
  const main = event.target.closest(".scope-main");
  if (main) return selectScope(main.dataset.scope);
  const toggle = event.target.closest("[data-toggle]");
  if (!toggle || !state.isAdmin) return;
  const id = toggle.dataset.toggle;
  const row = state.scopes.find(item => item.id === id);
  if (!row || scopeBusy.has(id)) return;
  scopeBusy.add(id);
  toggle.disabled = true;
  try {
    await apiPost("scope", { scope: row.id, enabled: !row.enabled }, { silent: true });
    await loadScopes(true);
    toast(row.enabled ? "已关闭这个会话的记忆" : "已开启这个会话的记忆");
  } catch (error) {
    toast("更新会话失败：" + error.message);
  } finally {
    scopeBusy.delete(id);
    renderScopes();
  }
});

async function selectScope(scope, userAction = true) {
  // 同步撤掉旧作用域的行、页码与高亮，任何异步响应都不能跨会话复用同一 ID。
  state.selected = scope;
  state.activeId = "";
  state.offset = 0;
  state.total = 0;
  state.entries = [];
  els.entryList.replaceChildren();
  els.pager.replaceChildren();
  els.tableHead.hidden = true;
  clearStar();
  relatedCache.clear();
  renderScopes();
  renderHeading();
  disclosure(els.scopeSwitch, els.scopes, false);
  if (userAction) {
    const url = new URL(location.href);
    url.searchParams.set("scope", scope);
    try { history.replaceState(null, "", url); } catch { /* 沙箱可禁用历史记录 */ }
    window.scrollTo(0, 0);
    els.scopeTitle.focus({ preventScroll: true });
  }
  await loadEntries();
}

// ---------- 列表、翻页与选中状态 ----------

const entriesCache = new Map();
const entriesPending = new Map();
const drafts = new Map(); // 仅驻留在当前文档，正文不进入 URL 或本地存储。
const writing = new Set();
const entryKey = (scope, id) => JSON.stringify([scope, id]);
let entriesToken = 0;

function invalidateEntriesCache(scope) {
  for (const cache of [entriesCache, entriesPending]) {
    for (const key of cache.keys()) {
      if (!scope || JSON.parse(key).scope === scope) cache.delete(key);
    }
  }
  if (!scope || scope === state.selected) relatedCache.clear();
}

function setEntriesBusy(busy) {
  state.loadingEntries = busy;
  els.entryList.classList.toggle("is-loading", busy);
  els.entryList.setAttribute("aria-busy", String(busy));
  els.refreshBtn.disabled = busy || state.loadingScopes;
  els.refreshBtn.setAttribute("aria-busy", String(els.refreshBtn.disabled));
  if (busy) els.pager.querySelectorAll("button").forEach(button => { button.disabled = true; });
}

function moveToFirst() {
  const first = els.entryList.querySelector(".entry > summary, button");
  if (!first) return;
  first.focus({ preventScroll: true });
  first.scrollIntoView({ block: "start" });
}

async function loadEntries(opts = {}) {
  const scope = state.selected;
  const token = ++entriesToken;
  if (!scope) {
    setEntriesBusy(false);
    els.entryList.innerHTML = '<p class="empty">选择一个会话查看记忆。</p>';
    return;
  }
  const params = {
    scope, q: state.query, kind: state.kind, archived: state.archived ? "1" : "",
    limit: String(state.limit), offset: String(state.offset),
  };
  const key = JSON.stringify(params);
  const cached = entriesCache.get(key);
  const stale = () => token !== entriesToken || scope !== state.selected;
  setEntriesBusy(true);
  if (!state.entries.length) {
    els.entryList.innerHTML = '<div class="skeleton-list" aria-hidden="true"><span></span><span></span><span></span></div>';
  }
  try {
    let data;
    if (!opts.force && cached && Date.now() - cached.at < ENTRIES_TTL) {
      data = cached.data;
    } else {
      let pending = !opts.force && entriesPending.get(key);
      if (!pending) {
        pending = apiGet("entries", params, { silent: true });
        entriesPending.set(key, pending);
        const release = () => { if (entriesPending.get(key) === pending) entriesPending.delete(key); };
        pending.then(release, release);
      }
      data = await pending;
      if (stale()) return;
      if (data.scope && data.scope !== scope) throw new Error("返回的会话不匹配");
      entriesCache.set(key, { at: Date.now(), data });
      if (entriesCache.size > 12) entriesCache.delete(entriesCache.keys().next().value);
    }
    state.total = Number(data.total) || 0;
    if (state.offset && state.offset >= state.total) {
      state.offset = Math.max(0, Math.ceil(state.total / state.limit) - 1) * state.limit;
      return loadEntries({ ...opts, page: true });
    }
    const opened = !opts.page && els.entryList.querySelector(".entry[open]")?.dataset.id;
    state.entries = Array.isArray(data.entries) ? data.entries : [];
    renderHeading(state.total);
    renderEntries(opts.reopen || opened);
    renderPager();
    if (opts.page) moveToFirst();
  } catch (error) {
    if (stale()) return;
    state.entries = [];
    state.total = 0;
    clearStar();
    renderHeading();
    els.tableHead.hidden = true;
    els.pager.replaceChildren();
    els.entryList.innerHTML = `<div class="list-error" role="alert">
      <p>加载记忆失败：${esc(error.message || error)}</p>
      <button class="btn ghost" type="button" data-retry-entries>重试</button></div>`;
    els.entryList.querySelector("[data-retry-entries]").onclick = () => {
      if (!stale()) loadEntries({ ...opts, force: true });
    };
    if (opts.page) moveToFirst();
  } finally {
    if (!stale()) setEntriesBusy(false);
  }
}

function renderPager() {
  const start = state.total ? state.offset + 1 : 0;
  const end = Math.min(state.offset + state.limit, state.total);
  els.pager.innerHTML = state.total ? `<span class="muted">${start}–${end} / ${state.total}</span>
    <span class="pager-actions">
      <button class="btn ghost" id="prevPage" type="button" ${state.offset <= 0 ? "disabled" : ""}>上一页</button>
      <button class="btn ghost" id="nextPage" type="button" ${end >= state.total ? "disabled" : ""}>下一页</button>
    </span>` : "";
}

els.pager.addEventListener("click", event => {
  const button = event.target.closest("button");
  if (!button || button.disabled || state.loadingEntries || event.detail > 1) return;
  const offset = state.offset + (button.id === "prevPage" ? -1 : 1) * state.limit;
  if (offset < 0 || offset >= state.total) return;
  state.offset = offset;
  loadEntries({ page: true });
});

const types = new Map(Object.entries({ person: "人物", event: "事件", topic: "话题", place: "地点", item: "物品" }));
const kindLabel = row => row.kind === "entity" ? "档案" : "记忆点";
const hasMatch = text => text && text.toLowerCase().includes(state.query.toLowerCase());

function highlight(text) {
  if (!state.query || !text) return esc(text);
  const i = text.toLowerCase().indexOf(state.query.toLowerCase());
  if (i < 0) return esc(text);
  const end = i + state.query.length;
  return esc(text.slice(0, i)) + `<mark>${esc(text.slice(i, end))}</mark>` + esc(text.slice(end));
}

function summaryLine(row) {
  if (!state.query || hasMatch(row.name) || hasMatch(row.summary)) return highlight(row.summary);
  const tag = row.tags?.find(hasMatch);
  return tag ? `标签 · ${highlight(tag)}` : `<span class="hit">正文匹配</span> ${esc(row.summary)}`;
}

function clearStar() {
  pulse?.cancel();
  els.starCode.textContent = "";
  els.starTarget.hidden = true;
  hero.classList.remove("lit");
}

function selectEntry(details, opening = false) {
  if (!details || details.dataset.scope !== state.selected || !details.isConnected) return;
  const previous = els.entryList.querySelector(".selected");
  if (previous !== details) {
    previous?.classList.remove("selected");
    if (previous?.open) previous.open = false;
    details.classList.add("selected");
  }
  state.activeId = details.dataset.id;
  const id = state.activeId;
  const code = (id.match(/^[a-z]+/i)?.[0].slice(0, 3).toUpperCase() || "") + " " + id.slice(-4).toUpperCase();
  els.starCode.textContent = code;
  els.starTarget.hidden = false;
  els.starTarget.title = "定位到 " + details.querySelector(".entry-title").textContent;
  els.starTarget.setAttribute("aria-label", els.starTarget.title);
  els.starTarget.textContent = code + (details.dataset.links ? `　·　${details.dataset.links} 个关联档案` : "");
  hero.classList.add("lit");
  if ((opening || previous !== details) && !reducedMotion.matches && inView && !document.hidden) {
    pulse?.cancel();
    pulse = hero.querySelector(".sun").animate([
      { transform: "scale(.8)", opacity: .82 }, { transform: "scale(1.32)", opacity: 1 },
      { transform: "scale(1)", opacity: 1 },
    ], { duration: 720, easing: "ease-out" });
  }
}

els.starTarget.onclick = () => {
  const details = els.entryList.querySelector(".selected");
  if (!details) return;
  details.open = true;
  details.querySelector("summary").focus({ preventScroll: true });
  details.scrollIntoView({ block: "nearest" });
};

function renderEntries(reopen) {
  els.tableHead.hidden = !state.entries.length;
  if (!state.entries.length) {
    clearStar();
    const filtered = state.query || state.kind || state.archived;
    els.entryList.innerHTML = `<div class="empty">${icon("star")}<p>${filtered
      ? `没有匹配${state.query ? "「" + esc(state.query) + "」" : "当前筛选条件"}的记忆` : "这个会话还没有未归档的记忆"}</p>
      <button class="btn ghost" type="button">${filtered ? "清空搜索与筛选" : "查看已归档记忆"}</button></div>`;
    els.entryList.querySelector("button").onclick = () => {
      els.searchInput.value = "";
      els.kindFilter.value = "";
      els.archivedToggle.checked = !filtered;
      applyFilters();
      els.searchInput.focus();
    };
    return;
  }
  const scope = state.selected;
  const date = fmtTime(state.entries[0].updatedAt).slice(0, 10);
  const today = fmtTime(new Date()).slice(0, 10);
  els.entryDate.textContent = (date && date === today ? "今天　" : "") + (date.replaceAll("-", ".") || "日期未知");
  els.entryList.innerHTML = state.entries.map(row => {
    const name = row.name || row.id;
    const type = types.has(row.type) ? row.type : "topic";
    const label = types.get(row.type) || kindLabel(row);
    const time = fmtTime(row.updatedAt);
    const day = time.slice(0, 10);
    const otherDay = day !== date ? day.slice(day.slice(0, 4) === date.slice(0, 4) ? 5 : 0) : "";
    const draft = drafts.has(entryKey(scope, row.id));
    const locate = state.graphEnabled ? `<a class="entry-locate" href="${esc(galaxyHref(scope, row.id))}"
      aria-label="在星系中定位${esc(name)}" title="在星系中定位">${icon("target")}</a>` : "";
    return `<details class="entry type-${type}" data-id="${esc(row.id)}" data-scope="${esc(scope)}">
      <summary${otherDay.length > 5 ? ' class="full-date"' : ""}>
        <span class="type-icon">${icon(type)}</span>
        <span class="entry-copy">
          <span class="entry-line"><span class="entry-title" title="${esc(name)}">${highlight(name)}</span>
            <span class="entry-kind" title="${kindLabel(row)}">${label}</span>
            ${row.archived ? '<span class="badge">已归档</span>' : ""}
            <span class="badge draft" ${draft ? "" : "hidden"}>草稿</span>
          </span>
          <span class="entry-summary" title="${esc(row.summary)}">${summaryLine(row)}</span>
        </span>
        <time class="entry-time" title="${esc(time)}" datetime="${esc(row.updatedAt)}">${esc(time.slice(11) || "—")}<small>${esc(otherDay)}</small></time>
        ${locate}<span class="chevron">${icon("down")}</span>
      </summary>
      <div class="entry-body"></div>
    </details>`;
  }).join("");
  const rows = [...els.entryList.children];
  const next = rows.find(item => item.dataset.id === (reopen || state.activeId)) || rows[0];
  selectEntry(next);
  if (next.dataset.id === reopen) next.open = true;
}

// toggle 不冒泡。折叠时释放关联预览和编辑器，草稿另存于作用域与条目组合键下。
els.entryList.addEventListener("toggle", event => {
  const details = event.target;
  if (!details.matches("details.entry") || details.dataset.scope !== state.selected) return;
  const body = details.querySelector(".entry-body");
  if (!details.open) {
    body.replaceChildren();
    return;
  }
  selectEntry(details, true);
  if (details.matches(":focus-within") && details.getBoundingClientRect().top < 0) {
    details.scrollIntoView({ block: "start" });
  }
  loadDetail(details, body);
}, true);

// ---------- 档案与关联星图 ----------

const relatedCache = new Map();
const LINK_PAGE = 6;
const BODY_LIMIT = 8000; // 与 MemoryStore.edit_body 的码点限额一致。

function bodyLength(text) {
  // 与 Python str.strip 一致。JS 的 trim 会额外移除 BOM，可能漏报超限。
  const whitespace = /[\p{White_Space}\x1c-\x1f]/u;
  let length = 0, spaces = 0;
  for (const char of text) {
    if (whitespace.test(char)) {
      if (length) spaces++;
    } else {
      length += spaces + 1;
      spaces = 0;
    }
  }
  return length;
}

const reviewLabels = new Map(Object.entries({
  merge: "待合并", unlinked: "未关联", ambiguous: "有歧义", conflict: "存在冲突",
  unverified: "待验证", stale: "待更新", dangling: "关联缺失", thin: "信息不足",
}));

function relatedIds(data) {
  const ids = [...(data.entityIds || []), ...(data.relations || []).map(link => link.to)];
  return [...new Set(ids.filter(id => id && id !== data.id))];
}

async function readEntry(scope, id) {
  const data = await apiGet("entry", { scope, id }, { silent: true });
  if (data.id !== id || (data.scope && data.scope !== scope)) throw new Error("返回的条目不匹配");
  return data;
}

function readRelated(scope, id) {
  const key = entryKey(scope, id);
  const cached = relatedCache.get(key);
  if (cached && Date.now() - cached.at < ENTRIES_TTL) return cached.pending;
  const pending = readEntry(scope, id);
  relatedCache.set(key, { at: Date.now(), pending });
  pending.catch(() => { if (relatedCache.get(key)?.pending === pending) relatedCache.delete(key); });
  if (relatedCache.size > 36) relatedCache.delete(relatedCache.keys().next().value);
  return pending;
}

function renderRelations(panel, scope, data, ids) {
  const locate = state.graphEnabled ? `<a class="entry-locate" title="在星系中定位" aria-label="在星系中定位" href="${esc(galaxyHref(scope, data.id))}"><span>在星系中定位</span>${icon("arrow")}</a>` : "";
  const heading = `关联档案 <b>${two(ids.length)}</b>`;
  if (!ids.length) {
    panel.innerHTML = `<div class="subhead"><h3>${heading}</h3>${locate}</div><p class="muted">暂无直接关联</p>`;
    return;
  }
  panel.innerHTML = `<div class="subhead">
    <h3><button type="button" class="link-toggle">${heading}${icon("down")}</button></h3>${locate}
    </div><div class="links"></div>`;
  const links = panel.querySelector(".links");
  const toggle = panel.querySelector(".link-toggle");
  function expand(open) {
    toggle.setAttribute("aria-expanded", String(open));
    links.hidden = !open;
    if (open && !links.childElementCount) showRelatedPage(links, scope, ids, 0);
  }
  toggle.onclick = () => expand(links.hidden);
  expand(!compact.matches);
}

function showRelatedPage(panel, scope, ids, start) {
  const page = ids.slice(start, start + LINK_PAGE);
  // 成对错开标签，连线终点和可聚焦按钮共享同一坐标。
  const positions = [[29, 21], [67, 17], [84, 46], [71, 78], [34, 82], [16, 54]];
  const points = page.map((_, i) => positions[Math.floor(i * LINK_PAGE / page.length)]);
  panel.innerHTML = `<div class="map">
      <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
        ${points.map(([x,y]) => `<path d="M50 50L${x} ${y}" vector-effect="non-scaling-stroke"/>`).join("")}
      </svg>
      ${points.map(() => '<button type="button" class="node" aria-pressed="false"><span>读取中…</span></button>').join("")}
    </div>
    ${ids.length > LINK_PAGE ? `<button class="next-links" type="button">${start + 1}–${start + page.length} / ${ids.length}　换一组 ↻</button>` : ""}
    <div class="related-preview" aria-live="polite" hidden></div>`;
  const more = panel.querySelector(".next-links");
  if (more) more.onclick = () => {
    showRelatedPage(panel, scope, ids, start + LINK_PAGE >= ids.length ? 0 : start + LINK_PAGE);
    panel.querySelector(".node").focus({ preventScroll: true });
  };
  const nodes = [...panel.querySelectorAll(".node")];
  const preview = panel.querySelector(".related-preview");
  let current = null;
  function label(node, item) {
    node.firstElementChild.textContent = item.name || item.id;
    node.title = (item.name || item.id) + (item.archived ? "（已归档）" : "");
  }
  const missing = [];
  nodes.forEach((node, i) => {
    const [x,y] = points[i];
    node.style.left = x + "%";
    node.style.top = y + "%";
    node.classList.toggle("upper", y < 30);
    const id = page[i];
    const existing = state.entries.find(item => item.id === id);
    if (existing) label(node, existing);
    else missing.push({ node, id });
    node.onclick = async () => {
      if (scope !== state.selected) return;
      current?.setAttribute("aria-pressed", "false");
      current = current === node ? null : node;
      preview.hidden = !current;
      if (!current) return;
      node.setAttribute("aria-pressed", "true");
      preview.textContent = "加载中…";
      try {
        const item = await readRelated(scope, id);
        if (current !== node || !preview.isConnected) return;
        label(node, item);
        preview.innerHTML = `<strong>${esc(node.title)}</strong>
          ${state.graphEnabled ? `<a class="entry-locate" href="${esc(galaxyHref(scope, id))}">在星系中定位 ${icon("arrow")}</a>` : ""}
          <p>${esc(item.content || item.summary || "暂无正文")}</p>`;
        if (node.getBoundingClientRect().top > 0 && preview.getBoundingClientRect().bottom > innerHeight) {
          preview.scrollIntoView({ block: "nearest", behavior: reducedMotion.matches ? "instant" : "smooth" });
        }
      } catch {
        if (current === node) preview.textContent = "无法读取这份关联档案。";
      }
    };
  });
  // 每批最多六个真实关联。只为缺名节点补查详情，最多两路并发，不加载整张图。
  async function resolveNames() {
    while (missing.length && preview.isConnected && scope === state.selected) {
      const { node, id } = missing.shift();
      try { label(node, await readRelated(scope, id)); }
      catch { node.firstElementChild.textContent = "读取失败"; node.title = id; }
    }
  }
  resolveNames();
  resolveNames();
}

function revisionLabel(name) {
  const m = name.match(/(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})/);
  return m ? `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}:${m[6]} UTC` : name;
}

async function loadDetail(details, container) {
  const { scope, id } = details.dataset;
  if (scope !== state.selected || !details.isConnected) return;
  container.inert = false;
  const loading = document.createElement("p");
  loading.className = "muted";
  loading.textContent = "正在加载正文…";
  container.replaceChildren(loading);
  let data;
  try {
    data = await readEntry(scope, id);
  } catch (error) {
    if (!loading.isConnected) return;
    container.innerHTML = `<div class="list-error" role="alert"><p>加载正文失败：${esc(error.message || error)}</p>
      <button class="btn ghost" type="button" data-retry-detail>重试</button></div>`;
    container.querySelector("[data-retry-detail]").onclick = () => loadDetail(details, container);
    return;
  }
  if (!loading.isConnected || !details.open || scope !== state.selected) return;
  const ids = relatedIds(data);
  details.dataset.links = String(ids.length);
  selectEntry(details);
  const key = entryKey(scope, id);
  const tags = data.tags || [];
  const revisions = data.revisions || [];
  const admin = state.isAdmin;
  container.innerHTML = `<div class="detail-grid">
    <div class="record">
      <div class="subhead"><h3>记忆正文</h3>
        ${admin ? `<button type="button" data-act="edit">${icon("edit")} 编辑</button>` : ""}
      </div>
      <div class="prose">${highlight(data.content || "暂无正文")}</div>
      ${admin ? `<div class="editor" hidden>
        <textarea class="content" rows="7" spellcheck="false" aria-label="记忆正文"></textarea>
        <div class="editor-note"><span>只更新正文，摘要保持不变</span><output></output></div>
        <button type="button" data-act="discard">放弃修改</button>
      </div>` : ""}
      ${tags.length ? `<div class="tags">${tags.map(tag => `<span># ${highlight(tag)}</span>`).join("")}</div>` : ""}
      ${data.mergedInto ? `<p class="badge">已合并至 ${esc(data.mergedInto)}</p>` : ""}
      ${data.review || data.reviewNote || data.reviewPatch ? `<div class="review-note">
        ${data.review ? `<b>复核 · ${esc(reviewLabels.get(data.review) || data.review)}</b>` : ""}
        ${data.reviewNote ? `<div>${esc(data.reviewNote)}</div>` : ""}
        ${data.reviewPatch ? `<details><summary>模型提出的修正稿</summary><pre>${esc(data.reviewPatch)}</pre></details>` : ""}
      </div>` : ""}
    </div>
    <div class="relations"></div>
  </div>
  <div class="detail-footer">
    <div class="revisions muted">${icon("clock")}
      ${revisions.length ? `<select class="revision-select" aria-label="选择要回滚的修订">
        ${revisions.map(name => `<option value="${esc(name)}" title="${esc(name)}">${esc(revisionLabel(name))}</option>`).join("")}
        </select>${admin ? '<button class="btn ghost" data-act="rollback" type="button">回滚</button>' : ""}` : "暂无历史修订"}
    </div>
    <div class="editor-actions">
      ${admin ? `<button class="btn ghost" data-act="archive" type="button">${icon("archive")}${data.archived ? "恢复" : "归档"}</button>
        <button class="btn primary" data-act="save" type="button">${icon("save")}保存正文</button>` : ""}
      <button type="button" data-act="more" aria-expanded="false" aria-label="更多条目信息和操作">•••</button>
    </div>
  </div>
  <div class="detail-meta" hidden>
    <span>${kindLabel(data)} · ${esc(id)} · ${esc(fmtTime(data.updatedAt))}</span>
    ${data.summary ? `<p>摘要　${highlight(data.summary)}</p>` : ""}
    ${admin ? '<button class="btn danger" data-act="delete" type="button">永久删除</button>' : ""}
  </div>`;
  renderRelations(container.querySelector(".relations"), scope, data, ids);
  const button = act => container.querySelector(`[data-act="${act}"]`);
  const more = button("more");
  more.onclick = () => {
    const meta = container.querySelector(".detail-meta");
    meta.hidden = !meta.hidden;
    more.setAttribute("aria-expanded", String(!meta.hidden));
  };
  if (!admin) return;
  const textarea = container.querySelector("textarea");
  const editor = container.querySelector(".editor");
  const save = button("save");
  const edit = button("edit");
  const original = data.content || "";
  const current = () => textarea.isConnected && state.isAdmin && scope === state.selected;
  textarea.value = drafts.get(key) ?? original;
  function validate() {
    const length = bodyLength(textarea.value);
    const excess = length - BODY_LIMIT;
    const output = editor.querySelector("output");
    output.textContent = excess > 0 ? `超出 ${excess} 字，请缩短后保存` : `${length} / ${BODY_LIMIT}`;
    textarea.setCustomValidity(excess > 0 ? output.textContent : "");
    textarea.setAttribute("aria-invalid", String(excess > 0));
    details.querySelector(".draft").hidden = !drafts.has(key);
    save.disabled = excess > 0 || !drafts.has(key) || writing.has(key);
  }
  function setEditing(editing) {
    editor.hidden = !editing;
    container.querySelector(".prose").hidden = editing;
    edit.hidden = editing;
    validate();
  }
  textarea.oninput = () => {
    if (textarea.value === original) drafts.delete(key);
    else drafts.set(key, textarea.value);
    validate();
  };
  edit.onclick = () => { setEditing(true); textarea.focus(); };
  button("discard").onclick = async () => {
    if (drafts.has(key) && !await confirmAction("放弃修改", "将丢弃这份尚未保存的正文草稿。")) return;
    if (!current()) return;
    drafts.delete(key);
    textarea.value = original;
    setEditing(false);
    edit.focus();
  };
  setEditing(drafts.has(key));
  if (writing.has(key)) container.inert = true;
  const run = async (action, payload, message, title, question) => {
    if (!current() || writing.has(key)) return;
    if (title && !await confirmAction(title, question)) return;
    if (!current() || writing.has(key)) return;
    writing.add(key);
    container.inert = true;
    try {
      await apiPost(action, { scope, id, ...payload });
      if (action === "edit" || action === "delete") drafts.delete(key);
      if (action === "delete") {
        const row = state.scopes.find(item => item.id === scope);
        if (row) row.count = Math.max(0, row.count - 1);
        renderScopes();
      }
      invalidateEntriesCache(scope);
      toast(message);
      if (scope === state.selected) {
        const reopen = current() && action !== "delete" ? id : "";
        await loadEntries({ force: true, reopen });
      }
    } catch {
      // apiPost 已提示，保留可重试的编辑内容。
    } finally {
      writing.delete(key);
      if (current()) {
        container.inert = false;
        validate();
      } else if (scope === state.selected) {
        const reopened = els.entryList.querySelector(".entry[open]");
        if (reopened?.dataset.id === id) {
          const body = reopened.querySelector(".entry-body");
          if (body.inert) {
            body.inert = false;
            loadDetail(reopened, body);
          }
        }
      }
    }
  };
  save.onclick = () => {
    validate();
    if (!save.disabled) run("edit", { content: textarea.value }, "正文已保存，摘要未更新");
  };
  button("archive").onclick = () => {
    const next = !data.archived;
    run("archive", { archived: next }, next ? "已归档" : "已恢复", next ? "归档记忆" : "恢复记忆",
      next ? "归档后这条记忆不再参与检索，可在管理页恢复。" : "恢复后这条记忆会重新参与检索。");
  };
  button("delete").onclick = () => run("delete", {}, "已永久删除", "永久删除记忆",
    "永久删除这条记忆、草稿及其全部历史版本？此操作不可恢复。");
  if (button("rollback")) button("rollback").onclick = () => {
    if (drafts.has(key)) return toast("请先保存或放弃正文草稿");
    const revision = container.querySelector(".revision-select").value;
    run("restore", { revision }, "已回滚到所选版本", "回滚记忆", `确定回滚到 ${revision}？当前版本会先保存为新的修订。`);
  };
}

// ---------- 绑定 ----------

let searchTimer = null;
let composing = false;

function runSearchNow() {
  clearTimeout(searchTimer);
  const next = els.searchInput.value.trim();
  if (next === state.query) return;
  state.query = next;
  state.offset = 0;
  loadEntries().catch(() => {});
}

els.searchInput.addEventListener("compositionstart", () => { clearTimeout(searchTimer); composing = true; });
els.searchInput.addEventListener("compositionend", () => {
  composing = false;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearchNow, 220);
});
els.searchInput.addEventListener("input", () => {
  if (composing) return;
  clearTimeout(searchTimer);
  searchTimer = setTimeout(runSearchNow, 220);
});
els.searchInput.addEventListener("keydown", (event) => {
  if (composing || event.isComposing) return;
  if (event.key === "Enter") {
    event.preventDefault();
    runSearchNow();
  } else if (event.key === "Escape" && els.searchInput.value) {
    event.preventDefault();
    els.searchInput.value = "";
    runSearchNow();
  }
});

function applyFilters() {
  clearTimeout(searchTimer);
  state.query = els.searchInput.value.trim();
  state.archived = els.archivedToggle.checked;
  state.kind = els.kindFilter.value;
  state.offset = 0;
  els.filterBtn.classList.toggle("filtered", !!state.kind || state.archived);
  loadEntries();
}

els.archivedToggle.addEventListener("change", applyFilters);
els.kindFilter.addEventListener("change", applyFilters);

els.refreshBtn.addEventListener("click", () => {
  invalidateEntriesCache();
  loadScopes(true).catch((error) => {
    toast("读取失败：" + (error.message || error));
    if (!state.scopes.length) {
      els.entryList.innerHTML = `<div class="list-error" role="alert">
        <p>无法加载记忆：${esc(error.message || error)}</p>
        <button class="btn ghost" type="button" data-retry-boot="1">重试</button>
      </div>`;
      const retry = els.entryList.querySelector("[data-retry-boot]");
      if (retry) retry.addEventListener("click", () => boot());
    }
  });
});

els.addScopeForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const scope = els.addScopeInput.value.trim();
  if (!scope) { els.addScopeInput.focus(); return; }
  const submit = els.addScopeForm.querySelector('button[type="submit"]');
  if (submit && submit.disabled) return;
  if (submit) { submit.disabled = true; submit.setAttribute("aria-busy", "true"); }
  try {
    await apiPost("scope", { scope, enabled: true }, { silent: true });
    els.addScopeInput.value = "";
    if (!els.addScopeForm.hidden) els.addBtn.click();
    invalidateEntriesCache(scope);
    await loadScopes(true, scope);
    toast("已添加并开启");
  } catch (error) {
    toast("添加或刷新会话失败：" + error.message);
  } finally {
    if (submit) { submit.disabled = false; submit.removeAttribute("aria-busy"); }
  }
});

async function boot() {
  els.roleBadge.textContent = "读取中…";
  try {
    if (bridge && typeof bridge.ready === "function") await bridge.ready();
    await loadScopes(false);
  } catch (error) {
    els.scopeList.innerHTML = '<p class="empty">会话列表加载失败。</p>';
    els.entryList.innerHTML = `<div class="list-error" role="alert">
      <p>无法加载记忆：${esc(error.message || error)}</p>
      <button class="btn ghost" type="button" data-retry-boot="1">重试</button>
    </div>`;
    const retry = els.entryList.querySelector("[data-retry-boot]");
    if (retry) retry.addEventListener("click", () => boot());
    toast("读取失败：" + (error.message || error));
  }
}

boot();
