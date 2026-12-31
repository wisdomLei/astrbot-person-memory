// Run with Node, playwright-core and local Chromium (on Windows, Edge by default).
// node tests/admin_browser.cjs [optional Chromium channel]
// Every write targets a fresh loopback-only, non-persistent synthetic preview.
const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { once } = require("node:events");
const path = require("node:path");
const { chromium } = require("playwright-core");

async function preview(browser, width, height, test) {
  const server = spawn(process.env.PYTHON || "python", ["tools/preview_galaxy.py",
    "--host", "127.0.0.1", "--port", "0", "--no-warm", "--no-persist"], {
    cwd: path.join(__dirname, ".."), windowsHide: true,
    env: { ...process.env, PYTHONUTF8: "1", PYTHONDONTWRITEBYTECODE: "1" },
  });
  let page;
  const errors = [];
  try {
    let log = "";
    server.stderr.on("data", chunk => { log += chunk; });
    const origin = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("Preview timeout " + log)), 20000);
      server.once("error", reject);
      server.once("exit", () => { clearTimeout(timer); reject(new Error(log)); });
      let output = "";
      server.stdout.on("data", chunk => {
        output += chunk;
        const url = output.match(/http:\/\/127\.0\.0\.1:\d+(?=\/)/)?.[0];
        if (url) { clearTimeout(timer); resolve(url); }
      });
    });
    const mobile = width < 761;
    page = await browser.newPage({ viewport: { width, height }, isMobile: mobile, hasTouch: mobile, locale: "zh-CN" });
    page.setDefaultTimeout(6500);
    page.on("pageerror", error => errors.push(error.message));
    await test(page, origin, mobile);
    assert.deepEqual(errors, []);
    console.log(`PASS ${test.name} ${width}×${height}`);
  } finally {
    if (server.pid && server.exitCode === null) {
      const exited = once(server, "exit");
      server.kill();
      await exited;
    }
    await page?.close();
  }
}

const entriesUrl = "**/memory_person/entries?*";
const idle = p => p.locator('#entryList[aria-busy="false"]').waitFor();
const noOverflow = async p => assert.equal(await p.evaluate(() => document.documentElement.scrollWidth), p.viewportSize().width);

async function listAndEditor(p, origin, mobile) {
  const reads = [];
  const writes = [];
  p.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.endsWith("/entry")) reads.push(url.searchParams.get("id"));
    if (request.method() === "POST") writes.push([url.pathname.split("/").pop(), request.postDataJSON()]);
  });
  await p.goto(origin + "/index.html");
  const first = p.locator(".entry").first();
  await first.waitFor();
  await noOverflow(p);
  assert.equal(await p.locator(".entry").count(), 50);
  assert.match(await p.textContent("#pager"), /1–50 \/ 4\d{3}/);
  assert.equal(reads.length, 0);
  const top = (await first.boundingBox()).y;
  assert.ok(top > 0 && top < 400);
  const scope = await first.getAttribute("data-scope");
  const id = await first.getAttribute("data-id");
  const firstStar = await p.textContent("#starCode");
  assert.ok(firstStar.endsWith(id.slice(-4)));
  const sky = () => p.evaluate(() => [".nebula", ".rotor"].map(sel => getComputedStyle(document.querySelector(sel)).transform));
  const before = await sky();
  await p.waitForFunction(old => [".nebula", ".rotor"].every((sel, i) =>
    getComputedStyle(document.querySelector(sel)).transform !== old[i]), before);
  if (mobile) {
    assert.equal(await p.isVisible("#scopes"), false);
    await p.tap("#scopeSwitch");
    await p.waitForSelector("#scopes.expanded");
    await p.keyboard.press("Escape");
    assert.equal(await p.isVisible("#scopes"), false);
    await p.tap("#filterBtn");
    await p.tap("#starTarget");
    await p.waitForSelector(".link-toggle");
    assert.equal(reads.length, 1);
    await p.tap(".link-toggle");
  } else {
    await p.click("#starTarget");
  }
  await p.waitForSelector(".node[title]");
  const related = p.locator(".node").first();
  await p.waitForFunction(() => document.querySelector(".node")?.title);
  const name = await related.textContent();
  assert.ok(name.includes("合成"));
  await related.click();
  await p.waitForSelector(".related-preview strong");
  assert.equal(await p.textContent(".related-preview strong"), name);
  const focus = new URL(await p.getAttribute(".related-preview a", "href"), origin).searchParams;
  assert.equal(focus.get("scope"), scope);
  assert.ok(reads.includes(focus.get("focus")) && reads.length <= 7);
  await p.waitForFunction(() => document.querySelector(".related-preview").getBoundingClientRect().bottom <= innerHeight + 1);
  await p.click(".link-toggle");
  await p.locator(".entry > summary").nth(1).click();
  await p.waitForSelector(".entry:nth-child(2).selected[open] .prose");
  assert.notEqual(await p.textContent("#starCode"), firstStar);
  assert.equal(await p.locator(".entry[open]").count(), 1);
  assert.equal(await p.locator(".entry.selected").evaluate(el => getComputedStyle(el, "::before").backgroundColor), "rgb(255, 218, 149)");
  await p.emulateMedia({ reducedMotion: "reduce" });
  await first.locator("summary").click();
  await p.waitForSelector(".entry:first-child.selected .prose");
  assert.equal(await p.locator(".hero").evaluate(el => el.getAnimations({ subtree: true }).length), 0);

  const edit = p.locator("textarea.content");
  const save = p.locator("[data-act=save]");
  await p.click("[data-act=edit]");
  const draft = "🌠".repeat(8001);
  await edit.fill(draft);
  assert.equal(await edit.inputValue(), draft);
  assert.match(await p.textContent("output"), /超出 1 字/);
  assert.ok(await save.isDisabled());
  await edit.fill("汉".repeat(8000));
  assert.ok(await save.isEnabled());
  await edit.fill("\uFEFF" + "汉".repeat(8000));
  assert.ok(await save.isDisabled());
  const text = "只在正文出现的合成内容 🌠 <b>原样</b>";
  await edit.fill(text);
  await p.check("#archivedToggle");
  await p.waitForSelector("#scopeMeta :text('4,500')");
  await edit.waitFor();
  assert.equal(await edit.inputValue(), text);
  await p.fill("#searchInput", "查无此项");
  await p.press("#searchInput", "Enter");
  await p.waitForSelector("#entryList .empty");
  assert.equal(await p.isVisible("#tableHead"), false);
  assert.equal(await p.locator(".hero.lit").count(), 0);
  await p.click("#entryList .empty button");
  await first.locator(".draft").waitFor();
  await first.locator("summary").click();
  await edit.waitFor();
  assert.equal(await edit.inputValue(), text);
  assert.deepEqual(writes, []);
  await save.click();
  await p.waitForSelector(".entry[open] .prose:text('原样')");
  assert.equal(await p.textContent(".prose"), text);
  assert.equal(await p.locator(".prose b").count(), 0);
  assert.deepEqual(writes[0], ["edit", { scope, id, content: text }]);
  await p.fill("#searchInput", "只在正文");
  await p.press("#searchInput", "Enter");
  await p.waitForSelector(".entry .hit");
  await p.waitForSelector(".prose mark");
  assert.equal(await p.locator(".entry").count(), 1);
  await p.click("[data-act=more]");
  await p.click("[data-act=delete]");
  await p.waitForSelector("#modalCancel:focus");
  await p.keyboard.press("Escape");
  await p.waitForSelector("[data-act=delete]:focus");
  await p.click("[data-act=archive]");
  await p.click("#modalCancel");
  await p.waitForSelector("[data-act=archive]:focus");
  await p.click("[data-act=archive]");
  await p.click("#modalOk");
  await p.waitForSelector("#entryList .empty");
  await p.check("#archivedToggle");
  await p.waitForSelector(".entry .badge:text('已归档')");
  await first.locator("summary").click();
  await p.click("[data-act=archive]:text('恢复')");
  await p.click("#modalOk");
  await p.waitForSelector("[data-act=archive]:text('归档')");
  assert.deepEqual(writes.slice(1), [true, false].map(archived => ["archive", {scope, id, archived}]));
  await p.press("#searchInput", "Escape");
  await p.selectOption("#kindFilter", "entity");
  await idle(p);
  assert.equal(await p.locator('.entry-kind[title="档案"]').count(), 50);
  await noOverflow(p);
  console.log(`  first row y=${top}, no initial detail requests, checked motion, linked preview, drafts, writes and filters`);
}

async function navigation(p, origin, mobile) {
  await p.goto(origin + "/index.html");
  await p.waitForSelector(".entry");
  const offsets = [];
  const first = p.locator(".entry > summary").first();
  const firstScope = await p.locator(".entry").first().getAttribute("data-scope");
  const secondScope = await p.locator(".scope-main").nth(1).getAttribute("data-scope");
  let unblockPage, unblockScope;
  const slowPage = new Promise(resolve => { unblockPage = resolve; });
  const slowScope = new Promise(resolve => { unblockScope = resolve; });
  let failScope = true;
  await p.route(entriesUrl, async route => {
    const params = new URL(route.request().url()).searchParams;
    if (params.get("scope") === firstScope) {
      offsets.push(params.get("offset"));
      await slowPage;
    } else if (failScope && params.get("scope") === secondScope) {
      failScope = false;
      await slowScope;
      return route.fulfill({ status: 503, json: { message: "合成错误" } });
    }
    await route.continue();
  });
  await p.locator("#nextPage").scrollIntoViewIfNeeded();
  await p.waitForSelector(".hero.paused");
  assert.equal(await p.locator(".nebula").evaluate(el => getComputedStyle(el).animationPlayState), "paused");
  await p.dblclick("#nextPage");
  assert.ok(await p.isDisabled("#nextPage"));
  unblockPage();
  await p.waitForSelector("#pager :text('51–100')");
  const checkFirst = async () => {
    await p.waitForSelector(".entry:first-child > summary:focus");
    const y = (await first.boundingBox()).y;
    assert.ok(y >= 0 && y < 60, `first row y=${y}`);
    return y;
  };
  const next = await checkFirst();
  await p.click("#prevPage");
  await p.waitForSelector("#pager :text('1–50')");
  const prev = await checkFirst();
  assert.deepEqual(offsets, ["50"]);
  const choose = async index => {
    if (mobile) await p.click("#scopeSwitch");
    await p.locator(".scope-main").nth(index).click();
  };
  await first.click();
  await p.click("[data-act=edit]");
  await p.fill("textarea.content", "当前群的草稿");
  await choose(1);
  await p.waitForSelector(".skeleton-list");
  assert.equal(await p.locator(".entry, #pager button, textarea.content").count(), 0);
  assert.equal(await p.textContent("#scopeTitle"), await p.textContent(".scope-row.active .scope-name"));
  unblockScope();
  await p.waitForSelector("[data-retry-entries]");
  assert.equal(await p.textContent("#pager"), "");
  await p.click("[data-retry-entries]");
  await first.waitFor();
  assert.equal(await p.locator(".entry").first().getAttribute("data-scope"), secondScope);
  await p.route("**/memory_person/entry?*", route => route.fulfill({ status: 503, json: {} }), { times: 1 });
  await first.click();
  await p.click("[data-retry-detail]");
  await p.waitForSelector(".prose");
  await choose(0);
  await first.click();
  await p.waitForSelector("textarea.content");
  assert.equal(await p.inputValue("textarea.content"), "当前群的草稿");
  await p.click("[data-act=discard]");
  await p.click("#modalOk");
  assert.equal(await p.isVisible(".entry:first-child .draft"), false);
  if (mobile) await p.click("#scopeSwitch");
  await p.click("#addBtn");
  await p.fill("#addScopeInput", "demo:GroupMessage:empty");
  await p.click("#addScopeForm button");
  await p.waitForSelector("#entryList .empty:has-text('还没有未归档')");
  if (mobile) await p.click("#scopeSwitch");
  await p.click(".active .power");
  await p.waitForSelector('.active .power[aria-pressed="false"]');
  await noOverflow(p);
  console.log(`  offsets=${offsets}, y next/prev=${next}/${prev}, checked slow responses, retries and group navigation`);
}

async function delayedUpdates(p, origin) {
  // A delayed response in A must not overwrite B, even when both use the same entry ID.
  let releaseList, releaseWrite;
  const list = new Promise(resolve => { releaseList = resolve; });
  const saving = new Promise(resolve => { releaseWrite = resolve; });
  const revision = "pt1.20261229T012345.123456000.md";
  const links = Array.from({ length: 8 }, (_, i) => ({ to: "ent" + i }));
  let restored;
  await p.route("**/memory_person/*", async route => {
    const url = new URL(route.request().url());
    const scope = url.searchParams.get("scope");
    const id = url.searchParams.get("id") || "pt1";
    const entry = { id, name: scope + "-" + id, summary: scope, kind: "point", type: "topic" };
    const answer = json => route.fulfill({ json });
    switch (url.pathname.split("/").pop()) {
      case "scopes": return answer({ scopes: [{ id: "A" }, { id: "B" }], isAdmin: true });
      case "entries":
        if (url.searchParams.get("q")) await list;
        return answer({ scope, total: 1, entries: [entry] });
      case "entry": return answer({ ...entry, content: scope + "正文", revisions: [revision], relations: [...links, ...links] });
      case "edit":
        await saving;
        return route.fulfill({ status: 503, json: { message: "写入失败" } });
      case "restore":
        restored = route.request().postDataJSON();
        return answer({ ok: true });
      default: return route.abort();
    }
  });
  await p.goto(origin + "/index.html");
  await p.click(".entry > summary");
  await p.waitForSelector('.node[title="A-ent5"]');
  assert.equal(await p.locator(".node").count(), 6);
  await p.click(".next-links");
  await p.click('.node[title="A-ent7"]');
  await p.waitForSelector(".related-preview strong:text('A-ent7')");
  assert.equal(await p.locator(".node").count(), 2);
  await p.click("[data-act=rollback]");
  await p.click("#modalOk");
  await p.waitForSelector("#toast:text('已回滚')");
  assert.deepEqual(restored, { scope: "A", id: "pt1", revision });
  await p.click("[data-act=edit]");
  await p.fill("textarea.content", "A 独有的草稿");
  await p.click("[data-act=save]");
  await p.waitForSelector(".entry-body[inert]");
  await p.click(".entry > summary");
  await p.waitForSelector(".detail-grid", { state: "detached" });
  releaseWrite();
  await p.waitForSelector("#toast:text('写入失败')");
  await p.click(".entry > summary");
  await p.waitForSelector(".entry-body:not([inert]) textarea.content");
  assert.equal(await p.inputValue("textarea.content"), "A 独有的草稿");
  const delayed = p.waitForResponse(r => r.url().includes("entries?") && r.url().includes("scope=A"));
  await p.fill("#searchInput", "延迟");
  await p.press("#searchInput", "Enter");
  await p.waitForSelector('.entry-list[aria-busy="true"]');
  await p.click('[data-scope="B"].scope-main');
  await p.press("#searchInput", "Escape");
  await p.click('.entry[data-scope="B"] > summary');
  await p.waitForSelector(".prose:text('B正文')");
  releaseList();
  await (await delayed).finished();
  await p.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  assert.equal(await p.textContent(".prose"), "B正文");
  await p.click('[data-scope="A"].scope-main');
  await p.click('.entry[data-scope="A"] > summary');
  await p.waitForSelector("textarea.content");
  assert.equal(await p.inputValue("textarea.content"), "A 独有的草稿");
}

async function narrowHost(p, origin) {
  // Embedded mode must use the bridge, even when a direct same-origin API is available.
  const httpCalls = [];
  p.on("request", request => {
    if (request.url().includes("/api/")) httpCalls.push(request.url());
  });
  // Mirror the asset headers and sandbox of the local Dashboard plugin frame.
  await p.route("**/app.js", async route => {
    const response = await route.fetch();
    await route.fulfill({ response, headers: { ...response.headers(), "access-control-allow-origin": "*" } });
  });
  await p.route("**/host", route => route.fulfill({ contentType: "text/html", body:
    '<meta name="viewport" content="width=device-width"><body style="margin:0"><iframe sandbox="allow-scripts allow-forms allow-downloads" style="width:100%;height:100vh;border:0" src="/index.html?scope=alias"></iframe>' }));
  await p.addInitScript(() => {
    const long = "x".repeat(200);
    const scopes = Array.from({ length: 30 }, (_, i) => ({ id: String(i), label: "合成会话" + i + long, enabled: true, count: 1 }));
    scopes[29].aliases = ["alias"];
    window.AstrBotPluginView = {
      ready() {},
      async apiGet(endpoint, { scope }) {
        const entry = { id: "pt1", name: "长标题" + long, summary: "https://example.invalid/" + long, kind: "point", type: "topic" };
        if (endpoint === "scopes") return { scopes, isAdmin: false, graphEnabled: false };
        if (endpoint === "entries") return { scope, total: 2, entries: [
          { ...entry, updatedAt: "2026-12-28T12:00:00Z" },
          { ...entry, id: "pt2", updatedAt: "2025-11-01T12:00:00Z" },
        ] };
        if (endpoint === "entry") return { ...entry, content: scope + long, tags: [long], reviewPatch: long,
          revisions: ["20261229T012345_" + long + ".md"] };
        throw new Error(endpoint);
      },
    };
  });
  await p.goto(origin + "/host");
  const f = p.frameLocator("iframe");
  const row = f.locator(".entry").first();
  await row.waitFor();
  assert.equal(await row.getAttribute("data-scope"), "29");
  await row.locator(":scope > summary").click();
  await f.locator(".revision-select").waitFor();
  assert.equal(await f.locator(".revision-select").textContent().then(s => s.trim()), "2026-12-29 01:23:45 UTC");
  assert.equal(await f.locator(".entry-locate, [data-act=edit], [data-act=rollback], .power:visible, #galaxyLink:visible").count(), 0);
  await f.locator(".review-note summary").click();
  await f.locator("[data-act=more]").click();
  for (const width of [320, 360, 390, 760, 761, 940, 1024]) {
    await p.setViewportSize({ width, height: 800 });
    // The sandboxed frame can receive its resize one frame after its parent.
    await p.frames().find(frame => frame.parentFrame()).waitForFunction(w => innerWidth === w, width);
    assert.equal(await f.locator("html").evaluate(el => el.scrollWidth), width);
    assert.ok(await f.locator(".full-date small").evaluate(el =>
      el.scrollWidth <= el.clientWidth && el.offsetHeight < 20));
  }
  await p.setViewportSize({ width: 360, height: 800 });
  await f.locator("#scopeSwitch").click();
  const current = f.locator(".scope-main[aria-current=true]");
  await current.waitFor();
  assert.equal(await f.locator("html").evaluate(el => el.scrollWidth), 360);
  assert.ok((await current.boundingBox()).y < 800);
  await f.locator(".scope-main").first().click();
  await f.locator('.entry[data-scope="0"] > summary').first().click();
  await f.locator(".prose").waitFor();
  assert.match(await f.locator(".prose").textContent(), /^0x/);
  assert.deepEqual(httpCalls, []);
}

(async () => {
  const channel = process.argv[2] || (process.platform === "win32" ? "msedge" : undefined);
  const browser = await chromium.launch({ channel, headless: true });
  try {
    console.log("Chromium", browser.version());
    for (const [width, height] of [[1440, 900], [390, 844]]) {
      await preview(browser, width, height, listAndEditor);
      await preview(browser, width, height, navigation);
    }
    await preview(browser, 1140, 810, delayedUpdates);
    await preview(browser, 360, 800, narrowHost);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
