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

function openModal({ title, text = "", input = null, okLabel = "确定" }) {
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
  if (event.key === "Escape" && !els.modal.hidden) closeModal(null);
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
async function requestJSON(method, endpoint, params, payload) {
  if (bridge) {
    if (typeof bridge.ready === "function") await bridge.ready();
    if (method === "GET") return (await bridge.apiGet(endpoint, params || {})) || {};
    return (await bridge.apiPost(endpoint, payload || {})) || {};
  }
  let url = API_BASE + endpoint;
  if (params && Object.keys(params).length) {
    url += "?" + new URLSearchParams(params).toString();
  }
  const options = { method, credentials: "same-origin", headers: {} };
  if (payload != null) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(url, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.status === "error") {
    throw new Error(data.message || ("HTTP " + response.status));
  }
  return data;
}

async function apiGet(endpoint, params) {
  try {
    return await requestJSON("GET", endpoint, params);
  } catch (error) {
    toast("读取失败：" + error.message);
    throw error;
  }
}

async function apiPost(endpoint, payload) {
  try {
    return await requestJSON("POST", endpoint, null, payload);
  } catch (error) {
    toast("操作失败：" + error.message);
    throw error;
  }
}

// ---------- scope ----------

async function loadScopes(keepSelection = true) {
  const data = await apiGet("scopes");
  state.scopes = Array.isArray(data.scopes) ? data.scopes : [];
  state.pageSize = Number(data.pageSize) || 50;
  state.limit = state.pageSize;
  state.graphEnabled = data.graphEnabled !== false;
  state.isAdmin = data.isAdmin === true;

  els.roleBadge.textContent = state.isAdmin ? "管理员 · 可编辑" : "只读";
  els.roleBadge.className = "badge" + (state.isAdmin ? " ok" : "");
  els.galaxyLink.hidden = !state.graphEnabled;
  document.getElementById("addScopeForm").hidden = !state.isAdmin;

  const exists = state.scopes.some((row) => row.id === state.selected);
  if (!keepSelection || !exists) {
    const requested = new URLSearchParams(location.search).get("scope");
    const preferred = state.scopes.find((row) => row.id === requested);
    state.selected = preferred ? preferred.id : (state.scopes[0] ? state.scopes[0].id : "");
    state.offset = 0;
  }
  renderScopes();
  if (state.selected) await loadEntries();
  else renderEmpty();
}

function renderScopes() {
  els.scopeCount.textContent = `${state.scopes.length} 个`;
  els.scopeList.innerHTML = "";
  if (!state.scopes.length) {
    els.scopeList.innerHTML = '<p class="empty">还没有可管理的会话。</p>';
    return;
  }
  for (const row of state.scopes) {
    const item = document.createElement("div");
    item.className = "scope-row" + (row.id === state.selected ? " active" : "");
    item.innerHTML = `
      <button class="scope-main" type="button">
        <span class="scope-name">${esc(row.label || row.id)}</span>
        <span class="scope-id">${esc(row.id)}</span>
        <span class="scope-meta">${row.count} 条 · ${row.enabled ? "已开启" : "关闭"}</span>
      </button>
      <button class="btn tiny ${row.enabled ? "warn" : "ok"}" type="button" data-toggle="1">
        ${row.enabled ? "关闭" : "开启"}
      </button>`;
    item.querySelector(".scope-main").addEventListener("click", () => selectScope(row.id));
    const toggle = item.querySelector("[data-toggle]");
    toggle.hidden = !state.isAdmin;
    toggle.addEventListener("click", async (event) => {
      event.stopPropagation();
      await apiPost("scope", { scope: row.id, enabled: !row.enabled });
      await loadScopes(true);
      toast(row.enabled ? "已关闭这个会话的记忆" : "已开启这个会话的记忆");
    });
    els.scopeList.appendChild(item);
  }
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

function renderEmpty() {
  els.scopeTitle.textContent = "选择一个会话";
  els.scopeMeta.textContent = "";
  els.entryList.innerHTML = '<p class="empty">从左侧选择一个会话查看记忆。</p>';
  els.pager.innerHTML = "";
}

async function loadEntries() {
  if (!state.selected) {
    renderEmpty();
    return;
  }
  const data = await apiGet("entries", {
    scope: state.selected,
    q: state.query,
    archived: state.archived ? "1" : "",
    limit: String(state.limit),
    offset: String(state.offset),
  });
  state.entries = Array.isArray(data.entries) ? data.entries : [];
  state.total = Number(data.total) || 0;
  const row = state.scopes.find((item) => item.id === state.selected);
  els.scopeTitle.textContent = row ? (row.label || row.id) : state.selected;
  els.scopeMeta.textContent = `${state.selected} · 共 ${state.total} 条`
    + (state.archived ? "（含已归档）" : "");
  renderEntries();
  renderPager();
}

function renderEntries() {
  els.entryList.innerHTML = "";
  if (!state.entries.length) {
    els.entryList.innerHTML = '<p class="empty">这个作用域还没有匹配的记忆。</p>';
    return;
  }
  for (const row of state.entries) {
    const details = document.createElement("details");
    details.className = "entry";
    details.dataset.id = row.id;
    const summary = document.createElement("summary");
    summary.innerHTML = `
      <span class="entry-title">${esc(row.name || row.id)}</span>
      <span class="entry-kind">[${esc(row.kind)}/${esc(row.type || row.kind)}]</span>
      <span class="entry-time">${esc(fmtTime(row.updatedAt))}</span>
      ${row.archived ? '<span class="badge">已归档</span>' : ""}
      ${row.summary ? `<span class="entry-summary">— ${esc(row.summary)}</span>` : ""}
      ${state.graphEnabled ? `<a class="entry-locate" href="${esc(galaxyHref(state.selected, row.id))}" title="在记忆星系中定位这条记忆">在星系中定位</a>` : ""}`;
    const locateLink = summary.querySelector(".entry-locate");
    if (locateLink) {
      locateLink.addEventListener("click", (event) => event.stopPropagation());
    }
    details.appendChild(summary);
    const body = document.createElement("div");
    body.className = "entry-body";
    body.innerHTML = '<p class="muted">展开后加载正文…</p>';
    details.appendChild(body);
    details.addEventListener("toggle", () => {
      if (details.open && !details.dataset.loaded) {
        details.dataset.loaded = "1";
        loadDetail(details, row.id).catch(() => {});
      }
    });
    els.entryList.appendChild(details);
  }
}

function renderPager() {
  const start = state.total ? state.offset + 1 : 0;
  const end = Math.min(state.offset + state.limit, state.total);
  els.pager.innerHTML = `
    <span class="muted">${start}-${end} / ${state.total}</span>
    <span class="pager-actions">
      <button class="btn ghost" id="prevPage" type="button" ${state.offset <= 0 ? "disabled" : ""}>上一页</button>
      <button class="btn ghost" id="nextPage" type="button" ${end >= state.total ? "disabled" : ""}>下一页</button>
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
}

// ---------- detail ----------

async function loadDetail(container, entryId) {
  const data = await apiGet("entry", { scope: state.selected, id: entryId });
  state.detail = data;
  container.innerHTML = "";

  const meta = document.createElement("div");
  meta.className = "detail-meta";
  meta.innerHTML = `
    <span class="mono">${esc(data.id)}</span>
    ${data.mergedInto ? `<span class="badge">已合并 → ${esc(data.mergedInto)}</span>` : ""}
    ${data.review ? `<span class="badge warn">复核：${esc(data.review)}</span>` : ""}
    ${data.tags.length ? `<span class="muted">标签：${esc(data.tags.join(" / "))}</span>` : ""}
    ${state.graphEnabled ? `<a class="entry-locate" href="${esc(galaxyHref(state.selected, data.id))}" title="在记忆星系中定位这条记忆">在星系中定位</a>` : ""}`;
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
    <textarea class="content" rows="12" spellcheck="false"></textarea>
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
        <select class="revision-select">${options}</select>
        <button class="btn ghost" data-act="rollback" type="button">回滚到所选版本</button>
      </div>`;
    if (!state.isAdmin) revisions.querySelector("[data-act='rollback']").hidden = true;
    revisions.querySelector("[data-act='rollback']").addEventListener("click", async () => {
      const revision = revisions.querySelector(".revision-select").value;
      const ok = await confirmAction(
        "回滚记忆",
        `确定把这条记忆回滚到 ${revision}？当前版本会先保存为新的修订。`
      );
      if (!ok) return;
      await apiPost("restore", { scope: state.selected, id: data.id, revision });
      toast("已回滚到所选版本");
      container.dataset.loaded = "";
      await loadDetail(container, data.id);
      await loadEntries();
    });
  } else {
    revisions.innerHTML = '<div class="revision-head muted">还没有历史修订。</div>';
  }
  container.appendChild(revisions);

  const saveButton = editor.querySelector('[data-act="save"]');
  saveButton.addEventListener("click", async () => {
    const content = editor.querySelector(".content").value;
    await apiPost("edit", { scope: state.selected, id: data.id, content });
    toast("正文已保存");
    container.dataset.loaded = "";
    await loadDetail(container, data.id);
    await loadEntries();
  });

  editor.querySelector('[data-act="archive"]').addEventListener("click", async () => {
    const next = !data.archived;
    const ok = await confirmAction(
      next ? "归档记忆" : "恢复记忆",
      next ? "归档后这条记忆不再参与检索，可在管理页恢复。继续？" : "恢复后这条记忆会重新参与检索。"
    );
    if (!ok) return;
    await apiPost("archive", { scope: state.selected, id: data.id, archived: next });
    toast(next ? "已归档" : "已恢复");
    container.dataset.loaded = "";
    await loadDetail(container, data.id);
    await loadEntries();
  });

  editor.querySelector('[data-act="delete"]').addEventListener("click", async () => {
    const ok = await confirmAction(
      "永久删除记忆",
      "永久删除这条记忆及其全部历史版本？此操作不可恢复。"
    );
    if (!ok) return;
    await apiPost("delete", { scope: state.selected, id: data.id });
    toast("已永久删除");
    await loadEntries();
  });
}

// ---------- 绑定 ----------

let searchTimer = null;
els.searchInput.addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.query = els.searchInput.value.trim();
    state.offset = 0;
    loadEntries().catch(() => {});
  }, 250);
});

els.archivedToggle.addEventListener("change", () => {
  state.archived = els.archivedToggle.checked;
  state.offset = 0;
  loadEntries().catch(() => {});
});

els.refreshBtn.addEventListener("click", () => {
  loadScopes(true).catch(() => {});
});

els.addScopeForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const scope = els.addScopeInput.value.trim();
  if (!scope) return;
  await apiPost("scope", { scope, enabled: true });
  els.addScopeInput.value = "";
  state.selected = scope;
  state.offset = 0;
  await loadScopes(true);
  toast("已添加并开启");
});

async function boot() {
  try {
    if (bridge && typeof bridge.ready === "function") await bridge.ready();
    await loadScopes(false);
  } catch (error) {
    els.entryList.innerHTML = `<p class="empty">无法加载记忆：${esc(error.message)}</p>`;
  }
}

boot();
