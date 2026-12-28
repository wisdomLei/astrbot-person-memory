/* 消息归档管理页：原生 JS + AstrBot Plugin View bridge。
 *
 * 读接口沿用 Dashboard 登录态（bridge 负责鉴权）；导出接口由后端校验
 * Dashboard 管理员。页面内不使用 alert/confirm/prompt —— 插件 iframe 的
 * sandbox 没有 allow-modals，这些 API 会被静默吞掉。
 */

// 只有嵌在 Dashboard 的插件 iframe 里才走 bridge；独立打开时直接同源请求。
const embedded = window.parent !== window;
const bridge = embedded ? window.AstrBotPluginView : null;
const API_BASE = "/api/v1/plugins/extensions/message_archive/";

const state = {
  isAdmin: false,
  sessions: [],
  selectedScope: "",
  selectedDay: "",
  days: [],
  daysTruncated: false,
  records: [],
  total: 0,
  offset: 0,
  limit: 50,
  q: "",
  rangeStart: "",
  rangeEnd: "",
  msgInfo: null,
  findInfo: null,
  findLoading: false,
  focusRequest: null,
  messageToken: 0,
  daysToken: 0,
  sessionsToken: 0,
  overviewToken: 0,
  findToken: 0,
  previewToken: 0,
  loadingMessages: false,
  messageController: null,
  sessionsSignature: "",
  dayOptionsSignature: "",
  findScopeSignature: "",
  recordByRef: new Map(),
};

const els = {
  roleBadge: document.getElementById("roleBadge"),
  refreshNamesBtn: document.getElementById("refreshNamesBtn"),
  backfillRemoteBtn: document.getElementById("backfillRemoteBtn"),
  refreshBtn: document.getElementById("refreshBtn"),
  overview: document.getElementById("overview"),
  sessionCount: document.getElementById("sessionCount"),
  sessionList: document.getElementById("sessionList"),
  sessionTitle: document.getElementById("sessionTitle"),
  sessionMeta: document.getElementById("sessionMeta"),
  daySelect: document.getElementById("daySelect"),
  prevDayBtn: document.getElementById("prevDayBtn"),
  nextDayBtn: document.getElementById("nextDayBtn"),
  exportBtn: document.getElementById("exportBtn"),
  dayMeta: document.getElementById("dayMeta"),
  filterInput: document.getElementById("filterInput"),
  rangeStart: document.getElementById("rangeStart"),
  rangeEnd: document.getElementById("rangeEnd"),
  filterBtn: document.getElementById("filterBtn"),
  clearFilterBtn: document.getElementById("clearFilterBtn"),
  findInput: document.getElementById("findInput"),
  findMode: document.getElementById("findMode"),
  findScope: document.getElementById("findScope"),
  findBtn: document.getElementById("findBtn"),
  findResults: document.getElementById("findResults"),
  listInfo: document.getElementById("listInfo"),
  messageList: document.getElementById("messageList"),
  pager: document.getElementById("pager"),
  modal: document.getElementById("modal"),
  modalTitle: document.getElementById("modalTitle"),
  modalBody: document.getElementById("modalBody"),
  modalActions: document.getElementById("modalActions"),
  toast: document.getElementById("toast"),
};

const ATT_REASONS = {
  no_path: "记录里没有本地路径",
  invalid_path: "路径不合法",
  outside_archive: "归档路径不在归档目录内",
  not_found: "本地文件已不存在",
  not_file: "路径不是文件",
  invalid_attachment: "附件元数据无效",
  remote_only: "仅远端链接（未归档）",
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
  toast.timer = setTimeout(() => { els.toast.hidden = true; }, 2800);
}

function humanSize(value) {
  let size = Number(value) || 0;
  if (size < 1024) return `${size} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let index = -1;
  do {
    size /= 1024;
    index += 1;
  } while (size >= 1024 && index < units.length - 1);
  return `${size >= 10 ? size.toFixed(0) : size.toFixed(1)} ${units[index]}`;
}

function fmtTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} `
    + `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function truncateText(value, max = 160) {
  const text = String(value == null ? "" : value);
  return text.length > max ? text.slice(0, max) + "…" : text;
}

function sessionById(scope) {
  return state.sessions.find((item) => item.id === scope) || null;
}

function sessionLabel(scope) {
  const row = sessionById(scope);
  return row && row.label ? row.label : scope;
}

function isAbortError(error) {
  return !!error && (error.name === "AbortError" || error.code === 20);
}

function isElement(target) {
  return typeof Element !== "undefined" && target instanceof Element;
}

function replaceQuery(params) {
  try {
    const url = new URL(location.href);
    for (const [key, value] of Object.entries(params || {})) {
      if (value == null || value === "") url.searchParams.delete(key);
      else url.searchParams.set(key, value);
    }
    history.replaceState(null, "", url);
  } catch (error) {
    // 某些受限环境不允许改地址，不影响页面功能。
  }
}

function updateRoleBadge() {
  els.roleBadge.textContent = state.isAdmin ? "管理员 · 可导出" : "只读";
  els.roleBadge.className = "badge" + (state.isAdmin ? " ok" : "");
  updateExportButton();
  updateRefreshNamesButton();
  updateBackfillRemoteButton();
}

function updateRefreshNamesButton() {
  els.refreshNamesBtn.hidden = !state.isAdmin;
}

function updateBackfillRemoteButton() {
  els.backfillRemoteBtn.hidden = !state.isAdmin;
}

function updateExportButton() {
  els.exportBtn.hidden = !(state.isAdmin && state.selectedScope && state.selectedDay);
}

// ---------- API（带短期 GET 缓存与并发去重） ----------

let cacheEpoch = 0;
const getCache = new Map();
const inflightGets = new Map();
const GET_CACHE_LIMIT = 80;

function clearGetCache() {
  cacheEpoch += 1;
  getCache.clear();
}

function stableKey(endpoint, params) {
  const entries = Object.entries(params || {})
    .filter(([, value]) => value !== undefined && value !== null)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  return endpoint + "?" + entries.map(([key, value]) => `${key}=${String(value)}`).join("&");
}

async function requestJSON(method, endpoint, params, payload, options) {
  if (bridge) {
    if (typeof bridge.ready === "function") await bridge.ready();
    if (method === "GET") return (await bridge.apiGet(endpoint, params || {})) || {};
    return (await bridge.apiPost(endpoint, payload || {})) || {};
  }
  let url = API_BASE + endpoint;
  if (params && Object.keys(params).length) {
    url += "?" + new URLSearchParams(params).toString();
  }
  const fetchOptions = { method, credentials: "same-origin", headers: {} };
  if (options && options.signal) fetchOptions.signal = options.signal;
  if (payload != null) {
    fetchOptions.headers["Content-Type"] = "application/json";
    fetchOptions.body = JSON.stringify(payload);
  }
  const response = await fetch(url, fetchOptions);
  const data = await response.json().catch(() => ({}));
  if (!response.ok || data.status === "error") {
    throw new Error(data.message || ("HTTP " + response.status));
  }
  return data;
}

async function apiGet(endpoint, params, options) {
  return requestJSON("GET", endpoint, params || {}, undefined, options);
}

async function apiGetCached(endpoint, params, options = {}) {
  const ttl = Number(options.ttl) || 0;
  const key = stableKey(endpoint, params);
  const now = Date.now();
  if (ttl > 0) {
    const hit = getCache.get(key);
    if (hit && hit.expires > now) return hit.data;
  }
  const dedupe = !options.signal;
  if (dedupe && inflightGets.has(key)) return inflightGets.get(key);
  const epoch = cacheEpoch;
  const promise = requestJSON("GET", endpoint, params || {}, undefined, options.signal ? { signal: options.signal } : undefined)
    .then((data) => {
      if (ttl > 0 && epoch === cacheEpoch) {
        if (getCache.size >= GET_CACHE_LIMIT) {
          const oldest = getCache.keys().next().value;
          if (oldest !== undefined) getCache.delete(oldest);
        }
        getCache.set(key, { data, expires: Date.now() + ttl });
      }
      return data;
    })
    .finally(() => {
      if (dedupe && inflightGets.get(key) === promise) inflightGets.delete(key);
    });
  if (dedupe) inflightGets.set(key, promise);
  return promise;
}

async function apiPost(endpoint, payload) {
  return requestJSON("POST", endpoint, {}, payload || {});
}

// ---------- 页内对话框 ----------

let modalReturnFocus = null;

function setModalActions(actions) {
  els.modalActions.innerHTML = "";
  for (const action of actions || []) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn " + (action.cls || "ghost");
    button.textContent = action.label;
    button.addEventListener("click", async () => {
      try {
        await action.onClick();
      } catch (error) {
        toast("操作失败：" + error.message);
      }
    });
    els.modalActions.appendChild(button);
  }
  if (!els.modal.hidden) {
    const active = document.activeElement;
    if (!active || !els.modal.contains(active) || active === document.body) {
      const first = els.modalActions.querySelector("button");
      if (first) first.focus();
    }
  }
}

function openModal({ title, body, actions }) {
  if (els.modal.hidden) {
    modalReturnFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }
  els.modalTitle.textContent = title;
  els.modalBody.innerHTML = "";
  if (body instanceof Node) els.modalBody.appendChild(body);
  else els.modalBody.innerHTML = body || "";
  setModalActions(actions || [{ label: "关闭", cls: "ghost", onClick: closeModal }]);
  els.modal.hidden = false;
  const first = els.modalActions.querySelector("button");
  if (first) first.focus();
  else els.modal.focus();
}

function closeModal() {
  state.previewToken += 1;
  els.modal.hidden = true;
  els.modalBody.innerHTML = "";
  const target = modalReturnFocus;
  modalReturnFocus = null;
  if (target && target.isConnected && typeof target.focus === "function") target.focus();
}

els.modal.addEventListener("click", (event) => {
  if (event.target === els.modal) closeModal();
});
document.addEventListener("keydown", (event) => {
  if (els.modal.hidden) return;
  if (event.key === "Escape") {
    event.preventDefault();
    closeModal();
    return;
  }
  if (event.key !== "Tab") return;
  const focusable = Array.from(
    els.modal.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')
  ).filter((el) => !el.disabled && el.getClientRects().length > 0);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable[focusable.length - 1];
  if (event.shiftKey && document.activeElement === first) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

// ---------- 概览 ----------

function renderError(container, message, retry) {
  const box = document.createElement("div");
  box.className = "error-box";
  box.setAttribute("role", "alert");
  const text = document.createElement("span");
  text.textContent = message;
  box.appendChild(text);
  if (retry) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn tiny ghost";
    button.textContent = "重试";
    button.addEventListener("click", retry);
    box.appendChild(button);
  }
  container.innerHTML = "";
  container.appendChild(box);
}

function tile(label, value, sub = "", small = false) {
  return `
    <div class="tile">
      <div class="tile-label">${esc(label)}</div>
      <div class="tile-value${small ? " small" : ""}">${value}</div>
      ${sub ? `<div class="tile-sub">${sub}</div>` : ""}
    </div>`;
}

function migrationText(migration) {
  if (!migration) return "无迁移信息";
  if (migration.source === "record") {
    const record = migration.record || {};
    const copied = record.copied;
    const skipped = record.skipped_existing;
    const failed = record.failed;
    const bad = record.skipped_bad;
    if (copied != null || skipped != null || failed != null || bad != null) {
      return `记录文件 ${esc(migration.record_file)}：复制 ${esc(copied ?? 0)}，已存在 ${esc(skipped ?? 0)}，坏文件 ${esc(bad ?? 0)}，失败 ${esc(failed ?? 0)}`;
    }
    return `已读取迁移记录 ${esc(migration.record_file)}`;
  }
  if (!migration.legacy_available) return "重新统计：未发现旧目录（无需迁移或旧目录已不存在）";
  const rows = Array.isArray(migration.sources) ? migration.sources.length : 0;
  return `重新统计：旧目录 ${rows} 个，旧文件 ${esc(migration.legacy_files)}，已迁 ${esc(migration.present_in_archive)}，待迁 ${esc(migration.pending)}`;
}

function renderOverview(data) {
  state.isAdmin = data.isAdmin === true;
  updateRoleBadge();
  const stats = data.stats || {};
  const media = data.media || {};
  const counts = data.counts || {};
  const scan = data.scan || {};
  const sizeGuard = data.size_guard || {};
  const contract = data.contract || {};
  const capture = data.capture_enabled === true ? "开启" : (data.capture_enabled === false ? "关闭" : "未知");
  const sizeWarn = Array.isArray(sizeGuard.warnings) && sizeGuard.warnings.length > 0;
  const disk = sizeGuard.disk || {};
  const sizeTile = sizeGuard.total
    ? tile(
        "归档体积 / 磁盘",
        (sizeWarn ? '<span class="badge warn">超出阈值</span>' : '<span class="badge ok">正常</span>'),
        `${esc(sizeGuard.total.human || "-")}${disk.enabled && !disk.error ? ` · 磁盘已用 ${esc(disk.used_percent ?? 0)}%` : ""}`
      )
    : "";
  const contractTile = contract && typeof contract === "object" && "ok" in contract
    ? tile(
        "跨插件读取契约",
        contract.ok
          ? `<span class="badge ok">兼容</span>`
          : `<span class="badge warn">不兼容</span>`,
        `schema v${esc(contract.schema_version ?? "-")} · 抽样 ${esc(contract.records_checked ?? 0)} 条${contract.truncated ? "（已截断）" : ""}`
      )
    : "";
  const guardBanner = sizeWarn
    ? `<div class="overview-foot warn-banner">⚠ ${sizeGuard.warnings.map((w) => esc(w)).join("；")}（仅为告警，不会自动删除任何数据）</div>`
    : "";
  els.overview.innerHTML = `
    <div class="overview-grid">
      ${tile("会话数", esc(stats.scopes ?? 0), `${esc(stats.days ?? 0)} 个有记录的天`)}
      ${tile("文件数", esc(stats.files ?? 0), `共 ${esc(humanSize(stats.bytes))}`)}
      ${tile("消息数", esc(counts.records ?? 0), "完整统计（增量缓存）")}
      ${tile("媒体附件数", esc(counts.attachments ?? 0), `含附件消息 ${esc(counts.with_attachments ?? 0)} 条`)}
      ${tile("media 目录", esc(media.files ?? 0) + " 个文件", esc(humanSize(media.bytes)))}
      ${tile("采集开关", `<span class="badge ${capture === "开启" ? "ok" : "warn"}">${esc(capture)}</span>`)}
      ${sizeTile}
      ${contractTile}
      ${tile("归档数据目录", esc(data.data_dir || ""), `消息目录：${esc(data.messages_dir || "")}`, true)}
      ${tile("迁移状态", `<span class="tile-value small">${migrationText(data.migration)}</span>`)}
    </div>
    ${guardBanner}
    <div class="overview-foot">
      <span>统计耗时 ${esc(scan.elapsed_ms ?? 0)} ms；概览与会话计数采用增量缓存，完整统计不再截断。</span>
    </div>`;
}

async function loadOverview() {
  const token = ++state.overviewToken;
  els.overview.setAttribute("aria-busy", "true");
  els.overview.innerHTML = '<p class="empty loading">正在读取归档概览…</p>';
  try {
    const data = await apiGetCached("stats", {}, { ttl: 15000 });
    if (token !== state.overviewToken) return false;
    renderOverview(data);
    return true;
  } catch (error) {
    if (token !== state.overviewToken) return false;
    renderError(els.overview, "读取归档概览失败：" + error.message, () => loadOverview());
    return false;
  } finally {
    if (token === state.overviewToken) els.overview.removeAttribute("aria-busy");
  }
}

// ---------- 会话列表 ----------

function updateActiveSession() {
  for (const button of els.sessionList.querySelectorAll(".session-row")) {
    const active = button.dataset.scope === state.selectedScope;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "true");
    else button.removeAttribute("aria-current");
  }
}

function renderSessions() {
  els.sessionCount.textContent = state.sessions.length ? `${state.sessions.length} 个` : "";
  if (!state.sessions.length) {
    els.sessionList.innerHTML = '<p class="empty">还没有归档消息。</p>';
    state.sessionsSignature = "";
    return;
  }
  const signature = state.sessions.map((row) => [
    row.id,
    row.label || "",
    row.day_count,
    row.message_count,
    row.attachment_count,
    row.latest_day || "",
    row.counts_truncated ? 1 : 0,
  ].join("\u0001")).join("\u0002");
  if (signature !== state.sessionsSignature) {
    const scrollTop = els.sessionList.scrollTop;
    els.sessionList.innerHTML = state.sessions.map((row) => {
      const title = row.label || row.id;
      const countSuffix = row.counts_truncated ? "+" : "";
      return `
      <button type="button" class="session-row" data-scope="${esc(row.id)}">
        <span class="session-name">${esc(title)}</span>
        ${row.label ? `<span class="session-id">${esc(row.id)}</span>` : ""}
        <span class="session-meta">${esc(row.day_count)} 天 · ${esc(row.message_count)}${countSuffix} 条消息 · ${esc(row.attachment_count)} 个附件 · 最近 ${esc(row.latest_day || "—")}</span>
      </button>`;
    }).join("");
    state.sessionsSignature = signature;
    els.sessionList.scrollTop = scrollTop;
  }
  updateActiveSession();
}

function populateFindScopes() {
  const current = els.findScope.value || "all";
  const signature = state.sessions
    .map((row) => `${row.id}\u0001${row.label || ""}`)
    .join("\u0002");
  if (signature !== state.findScopeSignature) {
    els.findScope.innerHTML = '<option value="all">所有会话</option>'
      + state.sessions
        .map((row) => `<option value="${esc(row.id)}">${esc(row.label || row.id)}</option>`)
        .join("");
    state.findScopeSignature = signature;
  }
  els.findScope.value = state.sessions.some((row) => row.id === current) || current === "all"
    ? current
    : "all";
}

async function loadSessions(preferredScope = "") {
  const token = ++state.sessionsToken;
  if (!state.sessions.length) els.sessionList.innerHTML = '<p class="empty loading">加载会话列表…</p>';
  els.sessionList.setAttribute("aria-busy", "true");
  try {
    const data = await apiGetCached("sessions", {}, { ttl: 15000 });
    if (token !== state.sessionsToken) return false;
    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    if (data.isAdmin === true) state.isAdmin = true;
    updateRoleBadge();
    populateFindScopes();
    if (!state.sessions.length) {
      state.selectedScope = "";
      state.selectedDay = "";
      state.days = [];
      state.records = [];
      invalidateMessageRequest();
      renderSessions();
      renderNoSession();
      return true;
    }
    const params = new URLSearchParams(location.search);
    const wanted = preferredScope
      || params.get("scope")
      || state.selectedScope;
    const chosen = state.sessions.find((row) => row.id === wanted) || state.sessions[0];
    const sameScope = chosen.id === state.selectedScope;
    state.selectedScope = chosen.id;
    if (!sameScope) {
      state.selectedDay = "";
      state.q = "";
      state.rangeStart = "";
      state.rangeEnd = "";
      els.filterInput.value = "";
      els.rangeStart.value = "";
      els.rangeEnd.value = "";
      state.offset = 0;
    }
    renderSessions();
    const preferredDay = sameScope && state.selectedDay
      ? state.selectedDay
      : (params.get("day") || "");
    await loadDays(chosen.id, preferredDay);
    return true;
  } catch (error) {
    if (token !== state.sessionsToken) return false;
    renderError(els.sessionList, "加载会话失败：" + error.message, () => loadSessions(preferredScope));
    return false;
  } finally {
    if (token === state.sessionsToken) els.sessionList.removeAttribute("aria-busy");
  }
}

function renderNoSession() {
  els.sessionTitle.textContent = "选择一个会话";
  els.sessionMeta.textContent = "";
  els.daySelect.innerHTML = "";
  els.daySelect.disabled = true;
  state.dayOptionsSignature = null;
  els.prevDayBtn.disabled = true;
  els.nextDayBtn.disabled = true;
  els.dayMeta.textContent = "";
  els.listInfo.textContent = "";
  els.messageList.classList.remove("busy");
  els.messageList.innerHTML = '<p class="empty">还没有归档消息。</p>';
  els.pager.innerHTML = "";
  updateExportButton();
}

function selectSession(scope) {
  if (!scope) return;
  state.selectedScope = scope;
  state.selectedDay = "";
  state.offset = 0;
  state.q = "";
  state.rangeStart = "";
  state.rangeEnd = "";
  state.focusRequest = null;
  els.filterInput.value = "";
  els.rangeStart.value = "";
  els.rangeEnd.value = "";
  state.findInfo = null;
  els.findResults.hidden = true;
  els.findResults.innerHTML = "";
  updateActiveSession();
  replaceQuery({ scope, day: null });
  loadDays(scope, "").catch(() => {});
}

// ---------- 日期汇总 ----------

function renderSessionHeader() {
  const row = sessionById(state.selectedScope);
  els.sessionTitle.textContent = row ? (row.label || row.id) : state.selectedScope;
  if (!row) {
    els.sessionMeta.textContent = state.selectedScope;
  } else {
    const suffix = row.counts_truncated ? "+" : "";
    els.sessionMeta.textContent = `${row.id} · ${row.day_count} 天 · ${row.message_count}${suffix} 条消息 · ${row.attachment_count} 个附件`;
  }
}

function renderDayOptions() {
  const days = state.days;
  const signature = days.length
    ? days.map((row) => `${row.day}\u0001${row.counts ? row.counts.total : ""}\u0001${row.counts ? 1 : 0}`).join("\u0002")
    : "empty";
  if (signature !== state.dayOptionsSignature) {
    els.daySelect.innerHTML = days.length
      ? days.map((row) => {
        const counts = row.counts;
        const label = counts
          ? `${row.day}（${counts.total} 条）`
          : `${row.day}（未统计）`;
        return `<option value="${esc(row.day)}">${esc(label)}</option>`;
      }).join("")
      : '<option value="">没有日期</option>';
    state.dayOptionsSignature = signature;
  }
  els.daySelect.disabled = !days.length;
}

function renderDaySelection() {
  const days = state.days;
  if (state.selectedDay) els.daySelect.value = state.selectedDay;
  else if (days.length) els.daySelect.value = "";
  else els.daySelect.value = "";
  const index = days.findIndex((row) => row.day === state.selectedDay);
  // 前一天 = 更早的日期（列表按新→旧），后一天 = 更新的日期。
  els.prevDayBtn.disabled = index < 0 || index >= days.length - 1;
  els.nextDayBtn.disabled = index <= 0;
  const row = index >= 0 ? days[index] : null;
  if (!row) {
    els.dayMeta.textContent = days.length ? "" : "这个会话没有归档日期。";
  } else if (row.counts) {
    const c = row.counts;
    els.dayMeta.textContent = `${row.day}：共 ${c.total} 条（入 ${c.in} / 出 ${c.out}），含附件消息 ${c.with_attachments} 条，附件 ${c.attachments} 个，文件 ${humanSize(row.bytes)}`
      + (row.truncated ? "（当日统计被预算截断）" : "");
  } else {
    els.dayMeta.textContent = `${row.day}：文件 ${humanSize(row.bytes)}，当日统计未完成（扫描预算已用完）`;
  }
  updateExportButton();
}

function invalidateMessageRequest() {
  state.messageToken += 1;
  if (state.messageController) {
    state.messageController.abort();
    state.messageController = null;
  }
  state.loadingMessages = false;
  if (els.messageList) {
    els.messageList.classList.remove("busy");
    els.messageList.removeAttribute("aria-busy");
  }
  if (els.pager) els.pager.classList.remove("busy");
}

async function loadDays(scope, preferredDay = "", focusRef = null) {
  const token = ++state.daysToken;
  invalidateMessageRequest();
  renderSessionHeader();
  els.daySelect.disabled = true;
  els.daySelect.innerHTML = '<option value="">读取中…</option>';
  state.dayOptionsSignature = null;
  els.prevDayBtn.disabled = true;
  els.nextDayBtn.disabled = true;
  els.dayMeta.textContent = "";
  els.messageList.innerHTML = '<p class="empty loading">读取日期中…</p>';
  els.listInfo.textContent = "";
  els.pager.innerHTML = "";
  updateExportButton();
  try {
    const data = await apiGetCached("days", { scope }, { ttl: 15000 });
    if (token !== state.daysToken || state.selectedScope !== scope) return;
    state.days = Array.isArray(data.days) ? data.days : [];
    const exists = state.days.some((row) => row.day === preferredDay);
    state.selectedDay = exists
      ? preferredDay
      : (state.days[0] ? state.days[0].day : "");
    state.offset = 0;
    if (focusRef != null) {
      state.focusRequest = { ref: focusRef, adjusted: false };
      const dayRow = state.days.find((row) => row.day === state.selectedDay);
      const totalCount = dayRow && dayRow.counts ? Number(dayRow.counts.total) || 0 : 0;
      // 列表默认最新在前：消息按记录 ref 倒序排列，定位页按倒序位置计算。
      const position = totalCount > 0
        ? Math.max(0, totalCount - 1 - Number(focusRef))
        : 0;
      state.offset = Math.floor(position / state.limit) * state.limit;
    } else {
      state.focusRequest = null;
    }
    renderDayOptions();
    renderDaySelection();
    if (!state.selectedDay) {
      els.messageList.innerHTML = '<p class="empty">这个会话没有归档消息。</p>';
      return;
    }
    replaceQuery({ scope, day: state.selectedDay });
    await loadMessages();
  } catch (error) {
    if (token !== state.daysToken || state.selectedScope !== scope) return;
    renderError(els.messageList, "读取日期失败：" + error.message, () => loadDays(scope, preferredDay, focusRef));
  }
}

function selectDay(day) {
  if (!day) return;
  state.selectedDay = day;
  state.offset = 0;
  state.focusRequest = null;
  renderDaySelection();
  replaceQuery({ scope: state.selectedScope, day });
  loadMessages().catch(() => {});
}

// ---------- 消息列表 ----------

function clearFilterState(clearInputs = true) {
  state.q = "";
  state.rangeStart = "";
  state.rangeEnd = "";
  if (clearInputs) {
    els.filterInput.value = "";
    els.rangeStart.value = "";
    els.rangeEnd.value = "";
  }
}

function syncPagerDisabled() {
  const busy = state.loadingMessages;
  const prev = document.getElementById("prevPage");
  if (prev) prev.disabled = busy || state.offset <= 0;
  const next = document.getElementById("nextPage");
  if (next) {
    const end = Math.min(state.offset + state.records.length, state.total);
    next.disabled = busy || end >= state.total;
  }
  const sizeSelect = document.getElementById("pageSizeSelect");
  if (sizeSelect) sizeSelect.disabled = busy;
}

async function loadMessages() {
  if (!state.selectedScope) return;
  invalidateMessageRequest();
  const token = state.messageToken;
  const controller = typeof AbortController === "function" ? new AbortController() : null;
  state.messageController = controller;
  const scope = state.selectedScope;
  const day = state.selectedDay || "";
  const limit = state.limit;
  const offset = state.offset;
  const q = state.q;
  const params = { scope, day, limit: String(limit), offset: String(offset) };
  if (q) {
    params.q = q;
    if (state.rangeStart && state.rangeEnd) {
      params.start = state.rangeStart;
      params.end = state.rangeEnd;
    }
  }
  state.loadingMessages = true;
  els.messageList.setAttribute("aria-busy", "true");
  const hasRows = els.messageList.querySelector(".msg") !== null;
  if (hasRows) {
    els.messageList.classList.add("busy");
  } else {
    els.messageList.classList.remove("busy");
    els.messageList.innerHTML = '<p class="empty loading">加载消息中…</p>';
  }
  els.pager.classList.add("busy");
  syncPagerDisabled();
  try {
    const data = await apiGetCached("messages", params, {
      ttl: 10000,
      signal: controller ? controller.signal : undefined,
    });
    if (token !== state.messageToken) return;
    state.msgInfo = data;
    state.records = Array.isArray(data.records) ? data.records : [];
    state.total = Number(data.total) || 0;
    if (state.focusRequest && state.focusRequest.adjusted !== true && state.total > 0) {
      const ref = Number(state.focusRequest.ref);
      const inPage = state.records.some((record) => Number(record.ref) === ref);
      if (!inPage) {
        const position = data.sort === "asc" ? ref : state.total - 1 - ref;
        if (position >= 0 && position < state.total) {
          const wanted = Math.floor(position / state.limit) * state.limit;
          if (wanted !== state.offset) {
            state.focusRequest.adjusted = true;
            state.offset = wanted;
            await loadMessages();
            return;
          }
        }
      }
    }
    renderListInfo();
    renderMessages();
    renderPager();
  } catch (error) {
    if (token !== state.messageToken) return;
    if (isAbortError(error)) return;
    state.records = [];
    state.total = 0;
    els.listInfo.textContent = "";
    els.pager.innerHTML = "";
    renderError(els.messageList, "加载消息失败：" + error.message, () => loadMessages());
  } finally {
    if (token === state.messageToken) {
      state.loadingMessages = false;
      state.messageController = null;
      els.messageList.classList.remove("busy");
      els.messageList.removeAttribute("aria-busy");
      els.pager.classList.remove("busy");
      syncPagerDisabled();
    }
  }
}

function renderListInfo() {
  const data = state.msgInfo;
  if (!data) {
    els.listInfo.textContent = "";
    return;
  }
  const scan = data.scan || {};
  const parts = [];
  if (data.q) {
    const range = data.range && data.range.start && data.range.end
      ? (data.range.start === data.range.end ? data.range.start : `${data.range.start} ~ ${data.range.end}`)
      : "";
    parts.push(`<span>关键字“${esc(data.q)}”命中 <strong>${data.total}</strong> 条${range ? `（范围 ${esc(range)}）` : ""}，最新在前</span>`);
    parts.push(`<span>扫描 ${esc(scan.records ?? 0)} 条 / ${esc(scan.days ?? 0)} 天 / ${esc(humanSize(scan.bytes))}，耗时 ${esc(scan.elapsed_ms ?? 0)} ms</span>`);
    if (data.truncated) {
      parts.push(`<span class="badge warn">已截断（${esc(data.truncated_reason || "预算")}）</span>`);
    }
  } else {
    parts.push(`<span>共 ${data.total} 条，本页 ${state.records.length} 条（最新在前）</span>`);
  }
  els.listInfo.innerHTML = parts.join("");
}

function attachmentMetaText(att) {
  const pieces = [att.kind || "附件", humanSize(att.size)];
  if (att.remote && !att.available) pieces.push("远端未归档");
  else if (att.source === "archive_path") pieces.push("归档副本");
  else if (att.source === "path") pieces.push("记录路径");
  if (att.mime) pieces.push(att.mime);
  return pieces.join(" · ");
}

// ---------- 图片缩略图：IntersectionObserver 懒加载 + 并发限流 + 缓存 ----------

const THUMB_CONCURRENCY = 4;
const THUMB_CACHE_LIMIT = 300;
const thumbCache = new Map();
const thumbInflight = new Map();
const thumbQueue = [];
const thumbElMeta = new WeakMap();
let thumbActive = 0;
let thumbObserver = null;
let thumbEpoch = 0;

function thumbKey(record, att) {
  return `${record.scope}|${record.day}|${record.ref}|${att.index}`;
}

function clearThumbCache() {
  thumbEpoch += 1;
  thumbCache.clear();
}

function thumbCacheSet(key, data) {
  if (thumbCache.size >= THUMB_CACHE_LIMIT) {
    const oldest = thumbCache.keys().next().value;
    if (oldest !== undefined) thumbCache.delete(oldest);
  }
  thumbCache.set(key, data);
}

function ensureThumbObserver() {
  if (thumbObserver) return thumbObserver;
  if (typeof IntersectionObserver !== "function") return null;
  thumbObserver = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      const el = entry.target;
      thumbObserver.unobserve(el);
      const meta = thumbElMeta.get(el);
      if (meta) {
        thumbElMeta.delete(el);
        enqueueThumb(meta, el);
      }
    }
  }, { rootMargin: "240px 0px" });
  return thumbObserver;
}

function applyThumbnail(container, att, data) {
  if (!container.isConnected) return;
  const inline = data && data.inline;
  if (!inline || !inline.base64) {
    container.textContent = (data && data.inline_error) || "无法预览";
    return;
  }
  const img = document.createElement("img");
  img.alt = att.display_name || "图片预览";
  img.decoding = "async";
  img.src = `data:${inline.mime};base64,${inline.base64}`;
  container.textContent = "";
  container.appendChild(img);
}

function fetchThumbData(meta) {
  const key = meta.key;
  if (thumbInflight.has(key)) return thumbInflight.get(key);
  const epoch = thumbEpoch;
  const record = meta.record;
  const att = meta.att;
  const promise = apiGet("attachment", {
    scope: record.scope,
    day: record.day,
    ref: String(record.ref),
    idx: String(att.index),
    inline: "1",
    thumb: "1",
  }).then((data) => {
    const result = data && data.inline && data.inline.base64
      ? { ok: true, data }
      : { ok: false, data, message: (data && data.inline_error) || "无法预览" };
    if (result.ok && epoch === thumbEpoch) thumbCacheSet(key, data);
    return result;
  }).catch(() => ({ ok: false, message: "预览加载失败" }))
    .finally(() => {
      if (thumbInflight.get(key) === promise) thumbInflight.delete(key);
    });
  thumbInflight.set(key, promise);
  return promise;
}

function pumpThumbQueue() {
  while (thumbActive < THUMB_CONCURRENCY && thumbQueue.length) {
    const job = thumbQueue.shift();
    if (!job.container.isConnected) continue;
    if (thumbCache.has(job.meta.key)) {
      applyThumbnail(job.container, job.meta.att, thumbCache.get(job.meta.key));
      continue;
    }
    thumbActive += 1;
    fetchThumbData(job.meta)
      .then((result) => {
        if (result.ok) applyThumbnail(job.container, job.meta.att, result.data);
        else if (job.container.isConnected) job.container.textContent = result.message || "无法预览";
      })
      .finally(() => {
        thumbActive -= 1;
        pumpThumbQueue();
      });
  }
}

function enqueueThumb(meta, container) {
  if (!container.isConnected) return;
  if (thumbCache.has(meta.key)) {
    applyThumbnail(container, meta.att, thumbCache.get(meta.key));
    return;
  }
  thumbQueue.push({ meta, container });
  pumpThumbQueue();
}

function setupMessageThumbs() {
  if (thumbObserver) thumbObserver.disconnect();
  const observer = ensureThumbObserver();
  for (const el of els.messageList.querySelectorAll(".att-thumb[data-thumb-key]")) {
    const msg = el.closest(".msg");
    if (!msg) continue;
    const record = state.recordByRef.get(String(msg.dataset.ref));
    if (!record) continue;
    const idx = Number(el.dataset.attIdx);
    const att = (record.attachments || []).find((item) => Number(item.index) === idx);
    if (!att) continue;
    const key = el.dataset.thumbKey || thumbKey(record, att);
    if (thumbCache.has(key)) {
      applyThumbnail(el, att, thumbCache.get(key));
      continue;
    }
    const meta = { key, record, att };
    if (observer) {
      thumbElMeta.set(el, meta);
      observer.observe(el);
    } else {
      enqueueThumb(meta, el);
    }
  }
}

async function downloadAttachment(record, att) {
  const params = {
    scope: record.scope,
    day: record.day,
    ref: String(record.ref),
    idx: String(att.index),
  };
  const filename = att.display_name || att.name || "attachment";
  if (bridge && typeof bridge.download === "function") {
    await bridge.download("download", params, filename);
    toast("已开始下载：" + filename);
    return;
  }
  const url = API_BASE + "download?" + new URLSearchParams(params).toString();
  const response = await fetch(url, { credentials: "same-origin" });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.message || ("HTTP " + response.status));
  }
  const blob = await response.blob();
  const blobUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = blobUrl;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(blobUrl), 0);
  toast("已开始下载：" + filename);
}

function buildAttachmentHtml(record, att) {
  const idx = Number.isInteger(att.index) ? att.index : 0;
  const title = att.display_name || att.name || `附件 ${idx + 1}`;
  let html = `<div class="att-title">${esc(title)}</div>`;
  html += `<div class="att-meta"${att.sha256 ? ` title="sha256: ${esc(att.sha256)}"` : ""}>${esc(attachmentMetaText(att))}</div>`;

  if (!att.available) {
    if (att.remote && att.url) {
      html += `<div class="att-remote"><span>远端媒体（未归档）</span>`
        + `<a href="${esc(att.url)}" target="_blank" rel="noopener noreferrer">打开远端链接</a></div>`;
    } else {
      html += `<div class="att-unavailable">${esc("文件不可用" + (att.reason ? `（${ATT_REASONS[att.reason] || att.reason}）` : ""))}</div>`;
    }
    return `<div class="att">${html}</div>`;
  }

  if (att.is_image) {
    const key = thumbKey(record, att);
    html += `<button type="button" class="att-thumb" data-action="preview" data-att-idx="${esc(idx)}" data-thumb-key="${esc(key)}" title="点击查看大图" aria-label="${esc("预览图片 " + title)}">加载缩略图…</button>`;
  }

  const actions = [];
  if (att.is_image) {
    actions.push(`<button type="button" class="btn tiny ghost" data-action="preview" data-att-idx="${esc(idx)}">预览</button>`);
  }
  actions.push(`<button type="button" class="btn tiny ghost" data-action="download" data-att-idx="${esc(idx)}">下载</button>`);
  html += `<div class="att-actions">${actions.join("")}</div>`;
  return `<div class="att">${html}</div>`;
}

function summarizeJson(value, limit = 240) {
  let text = "";
  try {
    text = JSON.stringify(value);
  } catch (err) {
    text = String(value);
  }
  if (!text) return "";
  return text.length > limit ? text.slice(0, limit - 1) + "…" : text;
}

function buildMessageHtml(record) {
  const direction = String(record.direction || "").toLowerCase();
  const directionLabel = direction === "out" ? "出站" : (direction === "in" ? "入站" : (direction || "方向未知"));
  const badgeClass = direction === "out" ? "accent" : (direction === "in" ? "ok" : "");
  const sender = record.sender_name || record.sender_id || "未知发送者";
  const parts = [];
  parts.push(`
    <div class="msg-head">
      <span class="msg-time">${esc(fmtTime(record.at))}</span>
      <span class="msg-sender">${esc(sender)}</span>
      <span class="badge ${badgeClass}">${esc(directionLabel)}</span>
      ${record.at_bot ? '<span class="badge warn">@机器人</span>' : ""}
      ${record.message_id ? `<span class="msg-id" title="message_id">${esc(record.message_id)}</span>` : ""}
    </div>`);

  if (Array.isArray(record.types) && record.types.length) {
    parts.push(`<div class="msg-types">${record.types.map((item) => `<span class="badge">${esc(item)}</span>`).join("")}</div>`);
  }

  parts.push(`<div class="msg-text">${esc(record.text || "（无文本）")}</div>`);

  const eventLines = [];
  const archiveEvent = record.archive_event;
  if (archiveEvent && typeof archiveEvent === "object") {
    const pieces = [];
    if (archiveEvent.kind) pieces.push("kind=" + archiveEvent.kind);
    if (archiveEvent.text) pieces.push(archiveEvent.text);
    if (archiveEvent.target_message_id) pieces.push("目标消息：" + archiveEvent.target_message_id);
    if (archiveEvent.operator_name) pieces.push("操作者：" + archiveEvent.operator_name);
    if (archiveEvent.author_name) pieces.push("作者：" + archiveEvent.author_name);
    eventLines.push(["事件", pieces.length ? pieces.join(" · ") : summarizeJson(archiveEvent)]);
  }
  if (record.extra && typeof record.extra === "object" && Object.keys(record.extra).length) {
    // 旧数据的 extra 按普通 JSON 兜底展示，不做任何平台专属字段分支。
    eventLines.push(["附加信息", summarizeJson(record.extra)]);
  }
  const rawEvent = record.raw_event;
  if (
    rawEvent && typeof rawEvent === "object" && !archiveEvent &&
    (!record.text || String(record.text).startsWith("[事件"))
  ) {
    eventLines.push(["原始事件", summarizeJson(rawEvent)]);
  }
  for (const [label, content] of eventLines) {
    parts.push(`<div class="msg-extra">${esc(label + "：" + content)}</div>`);
  }

  if (Array.isArray(record.attachments) && record.attachments.length) {
    parts.push(`<div class="attachments">${record.attachments.map((att) => buildAttachmentHtml(record, att)).join("")}</div>`);
  }
  return `<article class="msg${direction ? ` direction-${esc(direction)}` : ""}" data-ref="${esc(record.ref)}">${parts.join("")}</article>`;
}

function renderMessages() {
  if (thumbObserver) thumbObserver.disconnect();
  if (!state.records.length) {
    state.recordByRef = new Map();
    const empty = document.createElement("p");
    empty.className = "empty";
    if (state.q) {
      empty.textContent = state.msgInfo && state.msgInfo.truncated
        ? "在扫描预算内没有找到匹配消息（结果可能被截断，请缩小日期范围）。"
        : "没有匹配关键字的归档消息。";
    } else {
      empty.textContent = "这个会话在这一天没有归档消息。";
    }
    els.messageList.innerHTML = "";
    els.messageList.appendChild(empty);
    return;
  }
  state.recordByRef = new Map(state.records.map((record) => [String(record.ref), record]));
  els.messageList.innerHTML = state.records.map(buildMessageHtml).join("");
  setupMessageThumbs();
  if (state.focusRequest) {
    const rawRef = String(state.focusRequest.ref);
    state.focusRequest = null;
    const safeRef = typeof CSS !== "undefined" && typeof CSS.escape === "function"
      ? CSS.escape(rawRef)
      : rawRef.replace(/["\\]/g, "\\$&");
    const target = els.messageList.querySelector(`.msg[data-ref="${safeRef}"]`);
    if (target) {
      target.classList.add("focus");
      target.scrollIntoView({ block: "center", behavior: "smooth" });
      toast("已定位到消息");
    }
  }
}

function renderPager() {
  if (!state.total) {
    els.pager.innerHTML = "";
    return;
  }
  const start = state.offset + 1;
  const end = Math.min(state.offset + state.records.length, state.total);
  els.pager.innerHTML = `
    <span class="muted">${start}-${end} / ${state.total}</span>
    <span class="pager-actions">
      <label class="inline-field">每页
        <select id="pageSizeSelect" aria-label="每页条数">
          ${[20, 50, 100, 200].map((value) => `<option value="${value}" ${value === state.limit ? "selected" : ""}>${value}</option>`).join("")}
        </select>
      </label>
      <button class="btn ghost" id="prevPage" type="button">上一页</button>
      <button class="btn ghost" id="nextPage" type="button">下一页</button>
    </span>`;
  syncPagerDisabled();
}

function changePage(direction) {
  if (state.loadingMessages) return;
  state.offset = Math.max(0, state.offset + direction * state.limit);
  syncPagerDisabled();
  loadMessages().catch(() => {});
}

// ---------- 附件预览 ----------

async function previewAttachment(record, att) {
  const token = ++state.previewToken;
  const loading = document.createElement("p");
  loading.className = "empty loading";
  loading.textContent = "正在读取图片…";
  openModal({
    title: att.display_name || att.name || "附件预览",
    body: loading,
    actions: [{ label: "关闭", cls: "ghost", onClick: closeModal }],
  });
  try {
    const data = await apiGet("attachment", {
      scope: record.scope,
      day: record.day,
      ref: String(record.ref),
      idx: String(att.index),
      inline: "1",
      thumb: "0",
    });
    if (els.modal.hidden || token !== state.previewToken) return;
    els.modalBody.innerHTML = "";
    if (data.inline && data.inline.base64) {
      const img = document.createElement("img");
      img.alt = att.display_name || "图片预览";
      img.decoding = "async";
      img.src = `data:${data.inline.mime};base64,${data.inline.base64}`;
      els.modalBody.appendChild(img);
      const info = document.createElement("div");
      info.className = "preview-meta";
      const dims = data.inline.width && data.inline.height
        ? `${data.inline.width}×${data.inline.height} · `
        : "";
      info.textContent = `${dims}${humanSize(data.inline.bytes)} · ${data.inline.mime}`
        + (data.inline.thumbnail ? "（缩略图）" : "（原图）")
        + (data.attachment && data.attachment.sha256 ? ` · sha256: ${data.attachment.sha256}` : "");
      els.modalBody.appendChild(info);
    } else {
      const fail = document.createElement("p");
      fail.className = "error-box";
      fail.textContent = data.inline_error || "无法预览该图片";
      els.modalBody.appendChild(fail);
    }
    setModalActions([
      {
        label: "下载",
        cls: "primary",
        onClick: async () => {
          await downloadAttachment(record, att);
        },
      },
      { label: "关闭", cls: "ghost", onClick: closeModal },
    ]);
  } catch (error) {
    if (els.modal.hidden || token !== state.previewToken) return;
    renderError(els.modalBody, "读取附件失败：" + error.message, () => previewAttachment(record, att));
  }
}

// ---------- 关键字过滤 ----------

function applyFilter() {
  const q = els.filterInput.value.trim();
  const start = els.rangeStart.value;
  const end = els.rangeEnd.value;
  if ((start && !end) || (!start && end)) {
    toast("日期范围请同时填写开始和结束日期");
    return;
  }
  if (q && start && end && end < start) {
    toast("结束日期不能早于开始日期");
    return;
  }
  state.q = q;
  state.rangeStart = q ? start : "";
  state.rangeEnd = q ? end : "";
  if (!q) {
    state.rangeStart = "";
    state.rangeEnd = "";
  }
  state.offset = 0;
  state.focusRequest = null;
  loadMessages().catch(() => {});
}

function clearFilter() {
  clearFilterState(true);
  state.offset = 0;
  state.focusRequest = null;
  loadMessages().catch(() => {});
}

// ---------- 按 message_id 查找 ----------

function renderFindResults() {
  const info = state.findInfo;
  if (!info) {
    els.findResults.hidden = true;
    els.findResults.innerHTML = "";
    return;
  }
  els.findResults.hidden = false;
  els.findResults.innerHTML = "";
  const summary = document.createElement("div");
  summary.className = "find-summary";
  const scan = info.scan || {};
  summary.innerHTML = `
    <span>命中 <strong>${esc(info.hit_count)}</strong> 条 message_id“${esc(info.query)}”</span>
    <span>扫描 ${esc(scan.scopes ?? 0)} 个会话 / ${esc(scan.days ?? 0)} 天 / ${esc(scan.records ?? 0)} 条 / ${esc(humanSize(scan.bytes))}，耗时 ${esc(scan.elapsed_ms ?? 0)} ms</span>
    ${info.truncated ? `<span class="badge warn">已截断（${esc(info.truncated_reason || "预算")}）</span>` : ""}`;
  els.findResults.appendChild(summary);

  if (!info.hits.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = info.truncated
      ? "扫描预算内没有找到匹配的 message_id（可缩小会话范围或改用精确匹配）。"
      : "没有找到匹配的 message_id。";
    els.findResults.appendChild(empty);
    return;
  }
  info.hits.forEach((hit, hitIndex) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "find-hit";
    button.dataset.hitIndex = String(hitIndex);
    const record = hit.record || {};
    button.innerHTML = `
      <span class="find-hit-head">
        <span class="badge ${hit.match === "exact" ? "ok" : "accent"}">${hit.match === "exact" ? "精确" : "模糊"}</span>
        <strong>${esc(sessionLabel(hit.scope))}</strong>
        <span class="mono">${esc(hit.day)}</span>
        <span class="mono">${esc(record.message_id || "")}</span>
        <span class="muted">${esc(record.sender_name || record.sender_id || "")} · ${esc(fmtTime(record.at))}</span>
      </span>
      <span class="find-hit-text">${esc(truncateText(record.text || "（无文本）"))}</span>`;
    els.findResults.appendChild(button);
  });
}

async function runFind() {
  const q = els.findInput.value.trim();
  if (!q) {
    toast("请输入 message_id 或其中的一段");
    return;
  }
  const token = ++state.findToken;
  state.findLoading = true;
  els.findBtn.disabled = true;
  els.findResults.hidden = false;
  els.findResults.innerHTML = '<p class="empty loading">正在查找 message_id…</p>';
  try {
    const data = await apiGet("find", {
      q,
      mode: els.findMode.value || "auto",
      scope: els.findScope.value || "all",
      limit: "50",
    });
    if (token !== state.findToken) return;
    state.findInfo = data;
    renderFindResults();
  } catch (error) {
    if (token !== state.findToken) return;
    state.findInfo = null;
    els.findResults.hidden = false;
    renderError(els.findResults, "查找失败：" + error.message, () => runFind());
  } finally {
    if (token === state.findToken) {
      state.findLoading = false;
      els.findBtn.disabled = false;
    }
  }
}

async function locateHit(hit) {
  clearFilterState(true);
  state.offset = 0;
  state.selectedScope = hit.scope;
  state.selectedDay = hit.day;
  updateActiveSession();
  await loadDays(hit.scope, hit.day, hit.ref);
}

// ---------- 导出（仅管理员） ----------

async function doExport(format) {
  try {
    const data = await apiGet("export", {
      scope: state.selectedScope,
      day: state.selectedDay,
      format,
    });
    const mime = format === "json" ? "application/json" : "application/x-ndjson";
    const blob = new Blob([data.content || ""], { type: mime });
    const blobUrl = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = blobUrl;
    anchor.download = data.filename || `message_archive.${format}`;
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(blobUrl), 0);
    toast(`已导出 ${data.count} 条记录（${humanSize(data.bytes)}）`);
  } catch (error) {
    toast("导出失败：" + error.message);
  }
}

function openExportModal() {
  if (!state.isAdmin) {
    toast("仅管理员可以导出归档");
    return;
  }
  if (!state.selectedScope || !state.selectedDay) {
    toast("请先选择会话和日期");
    return;
  }
  const body = document.createElement("div");
  body.innerHTML = `
    <p style="margin:0">将导出当前会话当天的归档记录（只读，不会修改归档文件）：</p>
    <div class="mono">${esc(state.selectedScope)}</div>
    <div class="mono">${esc(state.selectedDay)}</div>
    <div class="field-row">
      <label><input type="radio" name="exportFormat" value="jsonl" checked> JSONL（每行一条）</label>
      <label><input type="radio" name="exportFormat" value="json"> JSON 数组</label>
    </div>
    <p class="muted" style="margin:0">范围限制：单会话 + 单日；单次上限 10 MB / 20000 条记录。导出顺序保持原始时间正序（旧→新）。</p>`;
  openModal({
    title: "导出当天归档",
    body,
    actions: [
      { label: "取消", cls: "ghost", onClick: closeModal },
      {
        label: "导出",
        cls: "primary",
        onClick: async () => {
          const checked = body.querySelector('input[name="exportFormat"]:checked');
          const format = checked ? checked.value : "jsonl";
          closeModal();
          await doExport(format);
        },
      },
    ],
  });
}

// ---------- 事件绑定 ----------

async function refreshGroupNames() {
  const button = els.refreshNamesBtn;
  if (button.dataset.busy === "1") return;
  const original = button.textContent;
  button.dataset.busy = "1";
  button.disabled = true;
  button.textContent = "刷新中…";
  try {
    clearGetCache();
    clearThumbCache();
    const data = await apiPost("refresh_names", {});
    const updated = Number(data.updated || 0);
    const scanned = Number(data.scanned || 0);
    const skipped = Number(data.skipped || 0);
    toast(`刷新群名完成：扫描 ${scanned}，更新 ${updated}，未取到 ${skipped}`);
    await loadSessions(state.selectedScope);
  } catch (error) {
    toast("刷新群名失败：" + error.message);
  } finally {
    button.disabled = false;
    button.textContent = original;
    delete button.dataset.busy;
  }
}

async function backfillRemoteMedia() {
  const button = els.backfillRemoteBtn;
  if (button.dataset.busy === "1") return;
  const original = button.textContent;
  button.dataset.busy = "1";
  button.disabled = true;
  button.textContent = "回填中…";
  try {
    clearGetCache();
    clearThumbCache();
    const data = await apiPost("backfill_remote", {});
    const candidates = Number(data.candidates || 0);
    const archived = Number(data.archived || 0);
    const failed = Number(data.failed || 0);
    const skipped = Number(data.skipped || 0);
    toast(`远端媒体回填完成：候选 ${candidates}，入库 ${archived}，失败 ${failed}，跳过 ${skipped}`);
    await Promise.all([loadOverview(), loadSessions(state.selectedScope)]);
  } catch (error) {
    toast("回填远端媒体失败：" + error.message);
  } finally {
    button.disabled = false;
    button.textContent = original;
    delete button.dataset.busy;
  }
}

function moveDay(step) {
  const index = state.days.findIndex((row) => row.day === state.selectedDay);
  const nextIndex = index + step;
  if (index < 0 || nextIndex < 0 || nextIndex >= state.days.length) return;
  selectDay(state.days[nextIndex].day);
}

function bindEvents() {
  els.refreshNamesBtn.addEventListener("click", refreshGroupNames);
  els.backfillRemoteBtn.addEventListener("click", backfillRemoteMedia);
  els.refreshBtn.addEventListener("click", async () => {
    const button = els.refreshBtn;
    if (button.dataset.busy === "1") return;
    const original = button.textContent;
    button.dataset.busy = "1";
    button.disabled = true;
    button.textContent = "刷新中…";
    clearGetCache();
    clearThumbCache();
    try {
      const results = await Promise.all([loadOverview(), loadSessions(state.selectedScope)]);
      if (results.every(Boolean)) toast("已刷新");
    } finally {
      button.disabled = false;
      button.textContent = original;
      delete button.dataset.busy;
    }
  });

  els.sessionList.addEventListener("click", (event) => {
    const target = isElement(event.target) ? event.target.closest(".session-row") : null;
    if (!target) return;
    const scope = target.dataset.scope;
    if (scope && scope !== state.selectedScope) selectSession(scope);
  });

  els.daySelect.addEventListener("change", () => selectDay(els.daySelect.value));

  // 前一天 = 更早的日期（列表按新→旧），后一天 = 更新的日期。
  els.prevDayBtn.addEventListener("click", () => moveDay(1));
  els.nextDayBtn.addEventListener("click", () => moveDay(-1));

  els.exportBtn.addEventListener("click", openExportModal);

  els.filterBtn.addEventListener("click", applyFilter);
  els.filterInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") applyFilter();
  });
  els.clearFilterBtn.addEventListener("click", clearFilter);

  els.findBtn.addEventListener("click", () => { runFind(); });
  els.findInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") runFind();
  });
  els.findResults.addEventListener("click", (event) => {
    const target = isElement(event.target) ? event.target.closest(".find-hit") : null;
    if (!target) return;
    const index = Number(target.dataset.hitIndex);
    const hit = state.findInfo && Array.isArray(state.findInfo.hits)
      ? state.findInfo.hits[index]
      : null;
    if (!hit) return;
    locateHit(hit).catch((error) => toast("定位失败：" + error.message));
  });

  els.messageList.addEventListener("click", (event) => {
    const target = isElement(event.target) ? event.target.closest("[data-action]") : null;
    if (!target) return;
    const msg = target.closest(".msg");
    if (!msg) return;
    const record = state.recordByRef.get(String(msg.dataset.ref));
    if (!record) return;
    const idx = Number(target.dataset.attIdx);
    const att = (record.attachments || []).find((item) => Number(item.index) === idx);
    if (!att) return;
    const action = target.dataset.action;
    if (action === "preview") {
      previewAttachment(record, att);
    } else if (action === "download") {
      downloadAttachment(record, att).catch((error) => toast("下载失败：" + error.message));
    }
  });

  els.pager.addEventListener("click", (event) => {
    const target = isElement(event.target) ? event.target.closest("button") : null;
    if (!target || target.disabled) return;
    if (target.id === "prevPage") changePage(-1);
    else if (target.id === "nextPage") changePage(1);
  });
  els.pager.addEventListener("change", (event) => {
    if (!event.target || event.target.id !== "pageSizeSelect") return;
    state.limit = Number(event.target.value) || 50;
    state.offset = 0;
    loadMessages().catch(() => {});
  });
}

async function boot() {
  bindEvents();
  if (bridge && typeof bridge.ready === "function") {
    try {
      await bridge.ready();
    } catch (error) {
      // bridge 不可用时仍尝试同源接口。
    }
  }
  await Promise.all([loadOverview(), loadSessions()]);
  updateRoleBadge();
}

boot();
