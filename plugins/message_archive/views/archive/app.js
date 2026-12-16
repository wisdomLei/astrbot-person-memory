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
};

const els = {
  roleBadge: document.getElementById("roleBadge"),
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

function updateRoleBadge() {
  els.roleBadge.textContent = state.isAdmin ? "管理员 · 可导出" : "只读";
  els.roleBadge.className = "badge" + (state.isAdmin ? " ok" : "");
  updateExportButton();
}

function updateExportButton() {
  els.exportBtn.hidden = !(state.isAdmin && state.selectedScope && state.selectedDay);
}

// ---------- API ----------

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
  return requestJSON("GET", endpoint, params || {});
}

// ---------- 页内对话框 ----------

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
}

function openModal({ title, body, actions }) {
  els.modalTitle.textContent = title;
  els.modalBody.innerHTML = "";
  if (body instanceof Node) els.modalBody.appendChild(body);
  else els.modalBody.innerHTML = body || "";
  setModalActions(actions || [{ label: "关闭", cls: "ghost", onClick: closeModal }]);
  els.modal.hidden = false;
}

function closeModal() {
  els.modal.hidden = true;
  els.modalBody.innerHTML = "";
}

els.modal.addEventListener("click", (event) => {
  if (event.target === els.modal) closeModal();
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !els.modal.hidden) closeModal();
});

// ---------- 概览 ----------

function renderError(container, message, retry) {
  const box = document.createElement("div");
  box.className = "error-box";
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
  const truncated = scan.truncated ? `+` : "";
  const scanNote = scan.truncated
    ? `<span class="badge warn">统计已截断（${esc(scan.truncated_reason || "预算")}）</span>`
    : "";
  const capture = data.capture_enabled === true ? "开启" : (data.capture_enabled === false ? "关闭" : "未知");
  els.overview.innerHTML = `
    <div class="overview-grid">
      ${tile("会话数", esc(stats.scopes ?? 0), `${esc(stats.days ?? 0)} 个有记录的天`)}
      ${tile("文件数", esc(stats.files ?? 0), `共 ${esc(humanSize(stats.bytes))}`)}
      ${tile("消息数", esc(counts.records ?? 0) + truncated, scan.truncated ? "扫描达到预算上限" : "完整统计（受预算限制）")}
      ${tile("媒体附件数", esc(counts.attachments ?? 0), `含附件消息 ${esc(counts.with_attachments ?? 0)} 条`)}
      ${tile("media 目录", esc(media.files ?? 0) + " 个文件", esc(humanSize(media.bytes)))}
      ${tile("采集开关", `<span class="badge ${capture === "开启" ? "ok" : "warn"}">${esc(capture)}</span>`)}
      ${tile("归档数据目录", esc(data.data_dir || ""), `消息目录：${esc(data.messages_dir || "")}`, true)}
      ${tile("迁移状态", `<span class="tile-value small">${migrationText(data.migration)}</span>`)}
    </div>
    <div class="overview-foot">
      ${scanNote}
      <span>统计耗时 ${esc(scan.elapsed_ms ?? 0)} ms；filter/find 接口均有扫描量与耗时上限，达到上限时会在结果中标注“已截断”。</span>
    </div>`;
}

async function loadOverview() {
  els.overview.innerHTML = '<p class="empty loading">正在读取归档概览…</p>';
  try {
    const data = await apiGet("stats");
    renderOverview(data);
  } catch (error) {
    renderError(els.overview, "读取归档概览失败：" + error.message, () => loadOverview());
  }
}

// ---------- 会话列表 ----------

function renderSessions() {
  els.sessionCount.textContent = state.sessions.length ? `${state.sessions.length} 个` : "";
  if (!state.sessions.length) {
    els.sessionList.innerHTML = '<p class="empty">还没有归档消息。</p>';
    return;
  }
  els.sessionList.innerHTML = "";
  for (const row of state.sessions) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "session-row" + (row.id === state.selectedScope ? " active" : "");
    const title = row.label || row.id;
    const countSuffix = row.counts_truncated ? "+" : "";
    button.innerHTML = `
      <span class="session-name">${esc(title)}</span>
      ${row.label ? `<span class="session-id">${esc(row.id)}</span>` : ""}
      <span class="session-meta">${row.day_count} 天 · ${row.message_count}${countSuffix} 条消息 · ${row.attachment_count} 个附件 · 最近 ${esc(row.latest_day || "—")}</span>`;
    button.addEventListener("click", () => selectSession(row.id));
    els.sessionList.appendChild(button);
  }
}

function populateFindScopes() {
  const current = els.findScope.value || "all";
  els.findScope.innerHTML = '<option value="all">所有会话</option>'
    + state.sessions
      .map((row) => `<option value="${esc(row.id)}">${esc(row.label || row.id)}</option>`)
      .join("");
  els.findScope.value = state.sessions.some((row) => row.id === current) || current === "all"
    ? current
    : "all";
}

async function loadSessions(preferredScope = "") {
  els.sessionList.innerHTML = '<p class="empty loading">加载会话列表…</p>';
  try {
    const data = await apiGet("sessions");
    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    if (data.isAdmin === true) state.isAdmin = true;
    updateRoleBadge();
    populateFindScopes();
    if (!state.sessions.length) {
      state.selectedScope = "";
      state.selectedDay = "";
      state.days = [];
      state.records = [];
      renderSessions();
      renderNoSession();
      return;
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
  } catch (error) {
    renderError(els.sessionList, "加载会话失败：" + error.message, () => loadSessions(preferredScope));
  }
}

function renderNoSession() {
  els.sessionTitle.textContent = "选择一个会话";
  els.sessionMeta.textContent = "";
  els.daySelect.innerHTML = "";
  els.daySelect.disabled = true;
  els.prevDayBtn.disabled = true;
  els.nextDayBtn.disabled = true;
  els.dayMeta.textContent = "";
  els.listInfo.textContent = "";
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
  renderSessions();
  const url = new URL(location.href);
  url.searchParams.set("scope", scope);
  url.searchParams.delete("day");
  history.replaceState(null, "", url);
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

function renderDayControls() {
  const days = state.days;
  els.daySelect.innerHTML = days.length
    ? days.map((row) => {
      const counts = row.counts;
      const label = counts
        ? `${row.day}（${counts.total} 条）`
        : `${row.day}（未统计）`;
      return `<option value="${esc(row.day)}">${esc(label)}</option>`;
    }).join("")
    : '<option value="">没有日期</option>';
  els.daySelect.disabled = !days.length;
  if (state.selectedDay) els.daySelect.value = state.selectedDay;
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

async function loadDays(scope, preferredDay = "", focusRef = null) {
  renderSessionHeader();
  els.daySelect.disabled = true;
  els.daySelect.innerHTML = '<option value="">读取中…</option>';
  els.prevDayBtn.disabled = true;
  els.nextDayBtn.disabled = true;
  els.dayMeta.textContent = "";
  els.messageList.innerHTML = '<p class="empty loading">读取日期中…</p>';
  els.listInfo.textContent = "";
  els.pager.innerHTML = "";
  updateExportButton();
  try {
    const data = await apiGet("days", { scope });
    if (state.selectedScope !== scope) return;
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
    renderDayControls();
    if (!state.selectedDay) {
      els.messageList.innerHTML = '<p class="empty">这个会话没有归档消息。</p>';
      return;
    }
    const url = new URL(location.href);
    url.searchParams.set("scope", scope);
    url.searchParams.set("day", state.selectedDay);
    history.replaceState(null, "", url);
    await loadMessages();
  } catch (error) {
    renderError(els.messageList, "读取日期失败：" + error.message, () => loadDays(scope, preferredDay, focusRef));
  }
}

function selectDay(day) {
  state.selectedDay = day;
  state.offset = 0;
  state.focusRequest = null;
  renderDayControls();
  const url = new URL(location.href);
  url.searchParams.set("scope", state.selectedScope);
  url.searchParams.set("day", day);
  history.replaceState(null, "", url);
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

async function loadMessages() {
  if (!state.selectedScope) return;
  const token = ++state.messageToken;
  const q = state.q;
  const params = {
    scope: state.selectedScope,
    day: state.selectedDay || "",
    limit: String(state.limit),
    offset: String(state.offset),
  };
  if (q) {
    params.q = q;
    if (state.rangeStart && state.rangeEnd) {
      params.start = state.rangeStart;
      params.end = state.rangeEnd;
    }
  }
  els.messageList.innerHTML = '<p class="empty loading">加载消息中…</p>';
  try {
    const data = await apiGet("messages", params);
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
    state.records = [];
    state.total = 0;
    els.listInfo.textContent = "";
    els.pager.innerHTML = "";
    renderError(els.messageList, "加载消息失败：" + error.message, () => loadMessages());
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
  if (att.source === "archive_path") pieces.push("归档副本");
  else if (att.source === "path") pieces.push("记录路径");
  if (att.mime) pieces.push(att.mime);
  return pieces.join(" · ");
}

async function fetchThumbnail(record, att, container) {
  try {
    const data = await apiGet("attachment", {
      scope: record.scope,
      day: record.day,
      ref: String(record.ref),
      idx: String(att.index),
      inline: "1",
      thumb: "1",
    });
    if (!container.isConnected) return;
    if (data.inline && data.inline.base64) {
      const img = document.createElement("img");
      img.alt = att.display_name || "图片预览";
      img.src = `data:${data.inline.mime};base64,${data.inline.base64}`;
      container.innerHTML = "";
      container.appendChild(img);
    } else {
      container.textContent = data.inline_error || "无法预览";
    }
  } catch (error) {
    if (container.isConnected) container.textContent = "预览加载失败";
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

function buildAttachmentCard(record, att) {
  const card = document.createElement("div");
  card.className = "att";

  const title = document.createElement("div");
  title.className = "att-title";
  title.textContent = att.display_name || att.name || `附件 ${att.index + 1}`;
  card.appendChild(title);

  const meta = document.createElement("div");
  meta.className = "att-meta";
  meta.textContent = attachmentMetaText(att);
  if (att.sha256) meta.title = `sha256: ${att.sha256}`;
  card.appendChild(meta);

  if (!att.available) {
    const unavailable = document.createElement("div");
    unavailable.className = "att-unavailable";
    unavailable.textContent = "文件不可用" + (att.reason ? `（${ATT_REASONS[att.reason] || att.reason}）` : "");
    card.appendChild(unavailable);
    return card;
  }

  if (att.is_image) {
    const thumb = document.createElement("div");
    thumb.className = "att-thumb";
    thumb.textContent = "加载缩略图…";
    thumb.title = "点击查看大图";
    thumb.addEventListener("click", () => previewAttachment(record, att));
    card.appendChild(thumb);
    fetchThumbnail(record, att, thumb);
  }

  const actions = document.createElement("div");
  actions.className = "att-actions";
  if (att.is_image) {
    const preview = document.createElement("button");
    preview.type = "button";
    preview.className = "btn tiny ghost";
    preview.textContent = "预览";
    preview.addEventListener("click", () => previewAttachment(record, att));
    actions.appendChild(preview);
  }
  const download = document.createElement("button");
  download.type = "button";
  download.className = "btn tiny ghost";
  download.textContent = "下载";
  download.addEventListener("click", async () => {
    try {
      await downloadAttachment(record, att);
    } catch (error) {
      toast("下载失败：" + error.message);
    }
  });
  actions.appendChild(download);
  card.appendChild(actions);
  return card;
}

function buildMessageElement(record) {
  const msg = document.createElement("article");
  const direction = String(record.direction || "").toLowerCase();
  msg.className = "msg" + (direction ? ` direction-${direction}` : "");
  msg.dataset.ref = String(record.ref);

  const head = document.createElement("div");
  head.className = "msg-head";
  const sender = record.sender_name || record.sender_id || "未知发送者";
  head.innerHTML = `
    <span class="msg-time">${esc(fmtTime(record.at))}</span>
    <span class="msg-sender">${esc(sender)}</span>
    <span class="badge ${direction === "out" ? "accent" : direction === "in" ? "ok" : ""}">${direction === "out" ? "出站" : (direction === "in" ? "入站" : esc(direction || "方向未知"))}</span>
    ${record.at_bot ? '<span class="badge warn">@机器人</span>' : ""}
    ${record.message_id ? `<span class="msg-id" title="message_id">${esc(record.message_id)}</span>` : ""}`;
  msg.appendChild(head);

  if (Array.isArray(record.types) && record.types.length) {
    const types = document.createElement("div");
    types.className = "msg-types";
    types.innerHTML = record.types
      .map((item) => `<span class="badge">${esc(item)}</span>`)
      .join("");
    msg.appendChild(types);
  }

  const text = document.createElement("div");
  text.className = "msg-text";
  text.textContent = record.text || "（无文本）";
  msg.appendChild(text);

  const event = record.extra && record.extra.golem_event;
  if (event && typeof event === "object") {
    const parts = [];
    if (event.kind) parts.push("kind=" + event.kind);
    if (event.text) parts.push(event.text);
    if (event.recalled_text) parts.push("原文：" + event.recalled_text);
    if (event.operator_name) parts.push("操作者：" + event.operator_name);
    if (event.author_name) parts.push("作者：" + event.author_name);
    if (parts.length) {
      const extra = document.createElement("div");
      extra.className = "msg-extra";
      extra.textContent = "事件记录：" + parts.join(" · ");
      msg.appendChild(extra);
    }
  }

  if (Array.isArray(record.attachments) && record.attachments.length) {
    const wrap = document.createElement("div");
    wrap.className = "attachments";
    for (const att of record.attachments) {
      wrap.appendChild(buildAttachmentCard(record, att));
    }
    msg.appendChild(wrap);
  }
  return msg;
}

function renderMessages() {
  els.messageList.innerHTML = "";
  if (!state.records.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    if (state.q) {
      empty.textContent = state.msgInfo && state.msgInfo.truncated
        ? "在扫描预算内没有找到匹配消息（结果可能被截断，请缩小日期范围）。"
        : "没有匹配关键字的归档消息。";
    } else {
      empty.textContent = "这个会话在这一天没有归档消息。";
    }
    els.messageList.appendChild(empty);
    return;
  }
  for (const record of state.records) {
    els.messageList.appendChild(buildMessageElement(record));
  }
  if (state.focusRequest) {
    const ref = String(state.focusRequest.ref);
    state.focusRequest = null;
    const target = els.messageList.querySelector(`.msg[data-ref="${ref}"]`);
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
  const start = state.total ? state.offset + 1 : 0;
  const end = Math.min(state.offset + state.records.length, state.total);
  els.pager.innerHTML = `
    <span class="muted">${start}-${end} / ${state.total}</span>
    <span class="pager-actions">
      <label class="inline-field">每页
        <select id="pageSizeSelect">
          ${[20, 50, 100, 200].map((value) => `<option value="${value}" ${value === state.limit ? "selected" : ""}>${value}</option>`).join("")}
        </select>
      </label>
      <button class="btn ghost" id="prevPage" type="button" ${state.offset <= 0 ? "disabled" : ""}>上一页</button>
      <button class="btn ghost" id="nextPage" type="button" ${end >= state.total ? "disabled" : ""}>下一页</button>
    </span>`;
  document.getElementById("prevPage").addEventListener("click", () => changePage(-1));
  document.getElementById("nextPage").addEventListener("click", () => changePage(1));
  document.getElementById("pageSizeSelect").addEventListener("change", (event) => {
    state.limit = Number(event.target.value) || 50;
    state.offset = 0;
    loadMessages().catch(() => {});
  });
}

function changePage(direction) {
  state.offset = Math.max(0, state.offset + direction * state.limit);
  loadMessages().catch(() => {});
}

// ---------- 附件预览 ----------

async function previewAttachment(record, att) {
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
    if (els.modal.hidden) return;
    els.modalBody.innerHTML = "";
    if (data.inline && data.inline.base64) {
      const img = document.createElement("img");
      img.alt = att.display_name || "图片预览";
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
    if (els.modal.hidden) return;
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
    <span>命中 <strong>${info.hit_count}</strong> 条 message_id“${esc(info.query)}”</span>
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
  for (const hit of info.hits) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "find-hit";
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
    button.addEventListener("click", () => {
      locateHit(hit).catch((error) => toast("定位失败：" + error.message));
    });
    els.findResults.appendChild(button);
  }
}

async function runFind() {
  const q = els.findInput.value.trim();
  if (!q) {
    toast("请输入 message_id 或其中的一段");
    return;
  }
  state.findLoading = true;
  els.findResults.hidden = false;
  els.findResults.innerHTML = '<p class="empty loading">正在查找 message_id…</p>';
  try {
    const data = await apiGet("find", {
      q,
      mode: els.findMode.value || "auto",
      scope: els.findScope.value || "all",
      limit: "50",
    });
    state.findInfo = data;
    renderFindResults();
  } catch (error) {
    state.findInfo = null;
    els.findResults.hidden = false;
    renderError(els.findResults, "查找失败：" + error.message, () => runFind());
  } finally {
    state.findLoading = false;
  }
}

async function locateHit(hit) {
  clearFilterState(true);
  state.offset = 0;
  const scopeChanged = state.selectedScope !== hit.scope;
  state.selectedScope = hit.scope;
  if (scopeChanged) {
    state.selectedDay = "";
    state.selectedDay = hit.day;
    renderSessions();
    await loadDays(hit.scope, hit.day, hit.ref);
  } else {
    state.selectedDay = hit.day;
    renderSessions();
    await loadDays(hit.scope, hit.day, hit.ref);
  }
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

function bindEvents() {
  els.refreshBtn.addEventListener("click", async () => {
    await loadOverview();
    await loadSessions(state.selectedScope);
  });

  els.daySelect.addEventListener("change", () => selectDay(els.daySelect.value));

  els.prevDayBtn.addEventListener("click", () => {
    const index = state.days.findIndex((row) => row.day === state.selectedDay);
    if (index >= 0 && index < state.days.length - 1) selectDay(state.days[index + 1].day);
  });

  els.nextDayBtn.addEventListener("click", () => {
    const index = state.days.findIndex((row) => row.day === state.selectedDay);
    if (index > 0) selectDay(state.days[index - 1].day);
  });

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
