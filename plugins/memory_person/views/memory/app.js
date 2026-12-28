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
  pageSize: 50,
  graphEnabled: true,
  isAdmin: false,
  query: "",
  archived: false,
  detail: null,
  loadingEntries: false,
  loadingScopes: false,
};

const els = {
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
  if (input == null) els.modalOk.focus();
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
  if (els.modal.hidden) return;
  if (event.key === "Escape") { closeModal(null); return; }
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
    throw new Error(data.message || ("HTTP " + response.status));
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

// ---------- scope ----------

function scopeRowMatches(row, scope) {
  if (!row || !scope) return false;
  return row.id === scope || (Array.isArray(row.aliases) && row.aliases.includes(scope));
}

let scopesToken = 0;
const scopeBusy = new Set();

async function loadScopes(keepSelection = true) {
  const token = ++scopesToken;
  state.loadingScopes = true;
  els.refreshBtn.disabled = true;
  els.refreshBtn.setAttribute("aria-busy", "true");
  if (!state.scopes.length) {
    els.scopeList.innerHTML = '<p class="empty">正在加载会话…</p>';
  }
  let data;
  try {
    data = await apiGet("scopes", null, { silent: true });
  } finally {
    if (token === scopesToken) {
      state.loadingScopes = false;
      els.refreshBtn.disabled = false;
      els.refreshBtn.removeAttribute("aria-busy");
    }
  }
  if (token !== scopesToken) return;
  state.scopes = Array.isArray(data.scopes) ? data.scopes : [];
  state.pageSize = Number(data.pageSize) || 50;
  state.limit = state.pageSize;
  state.graphEnabled = data.graphEnabled !== false;
  state.isAdmin = data.isAdmin === true;

  els.roleBadge.textContent = state.isAdmin ? "管理员 · 可编辑" : "只读";
  els.roleBadge.className = "badge" + (state.isAdmin ? " ok" : "");
  els.galaxyLink.hidden = !state.graphEnabled;
  els.addScopeForm.hidden = !state.isAdmin;

  const exists = state.scopes.some((row) => scopeRowMatches(row, state.selected));
  if (!keepSelection || !exists) {
    const requested = new URLSearchParams(location.search).get("scope");
    const preferred = state.scopes.find((row) => scopeRowMatches(row, requested));
    state.selected = preferred ? preferred.id : (state.scopes[0] ? state.scopes[0].id : "");
    state.offset = 0;
  }
  renderScopes();
  if (state.selected) await loadEntries();
  else renderEmpty();
}

function renderScopes() {
  els.scopeCount.textContent = `${state.scopes.length} 个`;
  if (!state.scopes.length) {
    els.scopeList.innerHTML = '<p class="empty">还没有可管理的会话。</p>';
    return;
  }
  els.scopeList.innerHTML = state.scopes.map((row) => {
    const active = row.id === state.selected;
    const aliasTip = Array.isArray(row.aliases) && row.aliases.length > 1
      ? ` title="${esc(row.aliases.join("\n"))}"`
      : "";
    const busy = scopeBusy.has(row.id);
    return `
      <div class="scope-row${active ? " active" : ""}">
        <button class="scope-main" type="button" data-scope="${esc(row.id)}"${aliasTip}${active ? ' aria-current="true"' : ""}>
          <span class="scope-name">${esc(row.label || row.id)}</span>
          <span class="scope-id">${esc(row.id)}</span>
          <span class="scope-meta">${esc(row.count)} 条 · ${row.enabled ? "已开启" : "关闭"}</span>
        </button>
        <button class="btn tiny ${row.enabled ? "warn" : "ok"}" type="button" data-toggle="${esc(row.id)}"
          aria-pressed="${row.enabled ? "true" : "false"}"${busy ? " disabled" : ""}${state.isAdmin ? "" : " hidden"}>
          ${busy ? "…" : (row.enabled ? "关闭" : "开启")}
        </button>
      </div>`;
  }).join("");
}

let scopeListBound = false;
function bindScopeList() {
  if (scopeListBound) return;
  scopeListBound = true;
  els.scopeList.addEventListener("click", async (event) => {
    const main = event.target.closest(".scope-main");
    if (main) {
      selectScope(main.dataset.scope);
      return;
    }
    const toggle = event.target.closest("[data-toggle]");
    if (!toggle) return;
    event.stopPropagation();
    const id = toggle.dataset.toggle;
    const row = state.scopes.find((item) => item.id === id);
    if (!row || scopeBusy.has(id)) return;
    scopeBusy.add(id);
    renderScopes();
    try {
      await apiPost("scope", { scope: row.id, enabled: !row.enabled });
      await loadScopes(true);
      toast(row.enabled ? "已关闭这个会话的记忆" : "已开启这个会话的记忆");
    } catch (_) {
      /* apiPost 已提示 */
    } finally {
      scopeBusy.delete(id);
      renderScopes();
    }
  });
}

async function selectScope(scope) {
  if (!scope) return;
  state.selected = scope;
  state.offset = 0;
  renderScopes();
  const url = new URL(location.href);
  url.searchParams.set("scope", scope);
  history.replaceState(null, "", url);
  await loadEntries();
}

// ---------- entries ----------

const entriesCache = new Map();
const entriesPending = new Map();
let entriesToken = 0;

function entriesKey(scope, query, archived, limit, offset) {
  return [scope, query || "", archived ? 1 : 0, limit, offset].join("|");
}

function invalidateEntriesCache(scope) {
  if (!scope) { entriesCache.clear(); return; }
  for (const key of [...entriesCache.keys()]) {
    if (key.startsWith(scope + "|")) entriesCache.delete(key);
  }
}

function renderEmpty() {
  els.scopeTitle.textContent = "选择一个会话";
  els.scopeMeta.textContent = "";
  els.entryList.innerHTML = '<p class="empty">从左侧选择一个会话查看记忆。</p>';
  els.pager.innerHTML = "";
  els.entryList.removeAttribute("aria-busy");
  state.loadingEntries = false;
}

function setEntriesBusy(busy) {
  state.loadingEntries = busy;
  els.entryList.classList.toggle("is-loading", busy);
  if (busy) els.entryList.setAttribute("aria-busy", "true");
  else els.entryList.removeAttribute("aria-busy");
  els.refreshBtn.disabled = busy || state.loadingScopes;
  els.refreshBtn.setAttribute("aria-busy", busy ? "true" : "false");
}

function renderEntriesError(message, scope, key) {
  els.entryList.innerHTML = `<div class="list-error" role="alert">
    <p>加载记忆失败：${esc(message)}</p>
    <button class="btn ghost" type="button" data-retry-entries="1">重试</button>
  </div>`;
  const retry = els.entryList.querySelector("[data-retry-entries]");
  if (retry) {
    retry.addEventListener("click", () => {
      if (state.selected !== scope) return;
      loadEntries({ force: true, retryKey: key }).catch(() => {});
    });
  }
}

async function loadEntries(opts = {}) {
  if (!state.selected) {
    renderEmpty();
    return;
  }
  const scope = state.selected;
  const key = entriesKey(scope, state.query, state.archived, state.limit, state.offset);
  const token = ++entriesToken;
  const cached = entriesCache.get(key);
  if (!opts.force && cached && Date.now() - cached.at < ENTRIES_TTL) {
    applyEntriesData(cached.data, scope);
    return;
  }
  setEntriesBusy(true);
  if (!state.entries.length) {
    els.entryList.innerHTML = '<div class="skeleton-list" aria-hidden="true"><span></span><span></span><span></span></div>';
  }
  try {
    let pending = opts.force ? null : entriesPending.get(key);
    if (!pending) {
      pending = apiGet("entries", {
        scope,
        q: state.query,
        archived: state.archived ? "1" : "",
        limit: String(state.limit),
        offset: String(state.offset),
      }, { silent: true });
      if (!opts.force) {
        entriesPending.set(key, pending);
        pending.then(
          () => { if (entriesPending.get(key) === pending) entriesPending.delete(key); },
          () => { if (entriesPending.get(key) === pending) entriesPending.delete(key); }
        );
      }
    }
    const data = await pending;
    if (token !== entriesToken || scope !== state.selected) return;
    entriesCache.set(key, { at: Date.now(), data });
    applyEntriesData(data, scope);
  } catch (error) {
    if (token !== entriesToken || scope !== state.selected) return;
    els.entryList.innerHTML = "";
    renderEntriesError(error.message || String(error), scope, key);
    toast("读取失败：" + (error.message || error));
  } finally {
    if (token === entriesToken) setEntriesBusy(false);
  }
}

function applyEntriesData(data, scope) {
  state.entries = Array.isArray(data.entries) ? data.entries : [];
  state.total = Number(data.total) || 0;
  const row = state.scopes.find((item) => item.id === scope);
  els.scopeTitle.textContent = row ? (row.label || row.id) : scope;
  els.scopeMeta.textContent = `${scope} · 共 ${state.total} 条`
    + (state.archived ? "（含已归档）" : "");
  setEntriesBusy(false);
  renderEntries();
  renderPager();
}

function renderEntries() {
  if (!state.entries.length) {
    els.entryList.innerHTML = '<p class="empty">这个作用域还没有匹配的记忆。</p>';
    return;
  }
  const scope = state.selected;
  els.entryList.innerHTML = state.entries.map((row) => {
    const title = esc(row.name || row.id);
    const kind = esc(row.kind);
    const type = esc(row.type || row.kind);
    const time = esc(fmtTime(row.updatedAt));
    const archivedBadge = row.archived ? '<span class="badge">已归档</span>' : "";
    const summaryText = row.summary ? `<span class="entry-summary">— ${esc(row.summary)}</span>` : "";
    const locate = state.graphEnabled
      ? `<a class="entry-locate" href="${esc(galaxyHref(scope, row.id))}" title="在记忆星系中定位这条记忆">在星系中定位</a>`
      : "";
    return `<details class="entry" data-id="${esc(row.id)}">
      <summary>
        <span class="entry-title">${title}</span>
        <span class="entry-kind">[${kind}/${type}]</span>
        <span class="entry-time">${time}</span>
        ${archivedBadge}
        ${summaryText}
        ${locate}
      </summary>
      <div class="entry-body"><p class="muted">展开后加载正文…</p></div>
    </details>`;
  }).join("");
}

let entryListBound = false;
function bindEntryList() {
  if (entryListBound) return;
  entryListBound = true;
  // 定位链接位于 summary 内，捕获阶段阻止事件冒泡，避免展开条目。
  els.entryList.addEventListener("click", (event) => {
    const link = event.target.closest ? event.target.closest(".entry-locate") : null;
    if (link) event.stopPropagation();
  }, true);
  // toggle 事件不冒泡，只能在捕获阶段委托。
  els.entryList.addEventListener("toggle", (event) => {
    const details = event.target;
    if (!details || !details.matches || !details.matches("details.entry")) return;
    if (details.open && !details.dataset.loaded) {
      details.dataset.loaded = "1";
      const id = details.dataset.id;
      loadDetail(details.querySelector(".entry-body"), id).catch(() => {});
    }
  }, true);
}

function renderPager() {
  const start = state.total ? state.offset + 1 : 0;
  const end = Math.min(state.offset + state.limit, state.total);
  const busy = state.loadingEntries ? " disabled" : "";
  els.pager.innerHTML = `
    <span class="muted">${start}-${end} / ${state.total}</span>
    <span class="pager-actions">
      <button class="btn ghost" id="prevPage" type="button" ${state.offset <= 0 ? "disabled" : busy}>上一页</button>
      <button class="btn ghost" id="nextPage" type="button" ${end >= state.total ? "disabled" : busy}>下一页</button>
    </span>`;
  const prev = document.getElementById("prevPage");
  const next = document.getElementById("nextPage");
  if (prev) prev.addEventListener("click", () => changePage(-1));
  if (next) next.addEventListener("click", () => changePage(1));
}

async function changePage(direction) {
  const offset = state.offset + direction * state.limit;
  if (offset < 0 || offset >= state.total) return;
  state.offset = offset;
  await loadEntries();
  els.entryList.scrollIntoView({ block: "nearest" });
}

// ---------- detail ----------

async function loadDetail(container, entryId) {
  if (!container) return;
  const scope = state.selected;
  const token = (container._detailSeq || 0) + 1;
  container._detailSeq = token;
  const stale = () => token !== container._detailSeq || !container.isConnected || scope !== state.selected;
  container.innerHTML = '<p class="muted">正在加载正文…</p>';
  let data;
  try {
    data = await apiGet("entry", { scope, id: entryId }, { silent: true });
  } catch (error) {
    if (stale()) return;
    container.innerHTML = `<div class="list-error" role="alert">
      <p>加载正文失败：${esc(error.message || error)}</p>
      <button class="btn ghost" type="button" data-retry-detail="1">重试</button>
    </div>`;
    const retry = container.querySelector("[data-retry-detail]");
    if (retry) retry.addEventListener("click", () => loadDetail(container, entryId).catch(() => {}));
    toast("读取失败：" + (error.message || error));
    return;
  }
  if (stale()) return;
  state.detail = data;
  container.innerHTML = "";

  const meta = document.createElement("div");
  meta.className = "detail-meta";
  const tags = Array.isArray(data.tags) ? data.tags : [];
  meta.innerHTML = `
    <span class="mono">${esc(data.id)}</span>
    ${data.mergedInto ? `<span class="badge">已合并 → ${esc(data.mergedInto)}</span>` : ""}
    ${data.review ? `<span class="badge warn">复核：${esc(data.review)}</span>` : ""}
    ${tags.length ? `<span class="muted">标签：${esc(tags.join(" / "))}</span>` : ""}
    ${state.graphEnabled ? `<a class="entry-locate" href="${esc(galaxyHref(scope, data.id))}" title="在记忆星系中定位这条记忆">在星系中定位</a>` : ""}`;
  container.appendChild(meta);

  if (data.reviewNote || data.reviewPatch) {
    const note = document.createElement("div");
    note.className = "review-note";
    note.innerHTML = `${data.reviewNote ? `<div>${esc(data.reviewNote)}</div>` : ""}`
      + `${data.reviewPatch ? `<details><summary>模型提出的修正稿</summary><pre>${esc(data.reviewPatch)}</pre></details>` : ""}`;
    container.appendChild(note);
  }

  const editor = document.createElement("div");
  editor.className = "editor";
  editor.innerHTML = `
    <textarea class="content" rows="12" spellcheck="false" aria-label="记忆正文"></textarea>
    <div class="editor-actions">
      <button class="btn primary" data-act="save" type="button">保存正文</button>
      <button class="btn ghost" data-act="archive" type="button">${data.archived ? "恢复" : "归档"}</button>
      <button class="btn danger" data-act="delete" type="button">永久删除</button>
    </div>`;
  editor.querySelector(".content").value = data.content || "";
  editor.querySelectorAll("button").forEach((button) => {
    button.hidden = !state.isAdmin && button.dataset.act !== "save";
  });
  if (!state.isAdmin) {
    editor.querySelector('[data-act="save"]').hidden = true;
    editor.querySelector(".content").readOnly = true;
  }
  container.appendChild(editor);

  const revisions = document.createElement("div");
  revisions.className = "revisions";
  if (Array.isArray(data.revisions) && data.revisions.length) {
    const options = data.revisions
      .map((name) => `<option value="${esc(name)}">${esc(name)}</option>`)
      .join("");
    revisions.innerHTML = `
      <div class="revision-head">最近修订（最多 ${data.revisions.length} 个）</div>
      <div class="revision-row">
        <select class="revision-select" aria-label="选择要回滚的修订">${options}</select>
        <button class="btn ghost" data-act="rollback" type="button">回滚到所选版本</button>
      </div>`;
    if (!state.isAdmin) revisions.querySelector("[data-act='rollback']").hidden = true;
  } else {
    revisions.innerHTML = '<div class="revision-head muted">还没有历史修订。</div>';
  }
  container.appendChild(revisions);

  const setBusy = (busy) => {
    container.querySelectorAll(".editor-actions button, .revision-row button, .content, .revision-select")
      .forEach((el) => {
        if (busy) el.dataset.wasDisabled = el.disabled ? "1" : "";
        el.disabled = busy || (el.dataset.wasDisabled === "1" && !el.classList.contains("content"));
        if (el.classList.contains("content")) el.readOnly = busy || !state.isAdmin;
        if (el.tagName === "BUTTON") el.setAttribute("aria-busy", busy ? "true" : "false");
      });
  };

  const runAction = async (button, fn) => {
    if (button && button.disabled) return;
    setBusy(true);
    try {
      await fn();
    } catch (_) {
      /* apiPost 已提示 */
    } finally {
      if (container.isConnected && !stale()) setBusy(false);
    }
  };

  const rollbackButton = revisions.querySelector("[data-act='rollback']");
  if (rollbackButton) {
    rollbackButton.addEventListener("click", () => runAction(rollbackButton, async () => {
      const revision = revisions.querySelector(".revision-select").value;
      const ok = await confirmAction(
        "回滚记忆",
        `确定把这条记忆回滚到 ${revision}？当前版本会先保存为新的修订。`
      );
      if (!ok) return;
      await apiPost("restore", { scope, id: data.id, revision });
      toast("已回滚到所选版本");
      invalidateEntriesCache(scope);
      await loadDetail(container, data.id);
      await loadEntries({ force: true });
    }));
  }

  const saveButton = editor.querySelector('[data-act="save"]');
  saveButton.addEventListener("click", () => runAction(saveButton, async () => {
    const content = editor.querySelector(".content").value;
    await apiPost("edit", { scope, id: data.id, content });
    toast("正文已保存");
    invalidateEntriesCache(scope);
    await loadDetail(container, data.id);
    await loadEntries({ force: true });
  }));

  const archiveButton = editor.querySelector('[data-act="archive"]');
  archiveButton.addEventListener("click", () => runAction(archiveButton, async () => {
    const next = !data.archived;
    const ok = await confirmAction(
      next ? "归档记忆" : "恢复记忆",
      next ? "归档后这条记忆不再参与检索，可在管理页恢复。继续？" : "恢复后这条记忆会重新参与检索。"
    );
    if (!ok) return;
    await apiPost("archive", { scope, id: data.id, archived: next });
    toast(next ? "已归档" : "已恢复");
    invalidateEntriesCache(scope);
    await loadDetail(container, data.id);
    await loadEntries({ force: true });
  }));

  const deleteButton = editor.querySelector('[data-act="delete"]');
  deleteButton.addEventListener("click", () => runAction(deleteButton, async () => {
    const ok = await confirmAction(
      "永久删除记忆",
      "永久删除这条记忆及其全部历史版本？此操作不可恢复。"
    );
    if (!ok) return;
    await apiPost("delete", { scope, id: data.id });
    toast("已永久删除");
    invalidateEntriesCache(scope);
    await loadEntries({ force: true });
  }));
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

els.searchInput.addEventListener("compositionstart", () => { composing = true; });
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
  if (event.key === "Enter") {
    event.preventDefault();
    runSearchNow();
  } else if (event.key === "Escape" && els.searchInput.value) {
    event.preventDefault();
    els.searchInput.value = "";
    runSearchNow();
  }
});

els.archivedToggle.addEventListener("change", () => {
  state.archived = els.archivedToggle.checked;
  state.offset = 0;
  loadEntries().catch(() => {});
});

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
    await apiPost("scope", { scope, enabled: true });
    els.addScopeInput.value = "";
    state.selected = scope;
    state.offset = 0;
    invalidateEntriesCache(scope);
    await loadScopes(true);
    toast("已添加并开启");
  } catch (_) {
    /* apiPost 已提示 */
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

bindScopeList();
bindEntryList();
boot();
