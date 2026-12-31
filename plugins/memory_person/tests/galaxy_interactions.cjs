// From plugins/memory_person, with Playwright and Chromium installed:
// python tools/preview_galaxy.py --host 127.0.0.1 --port 8765 --no-persist
// node tests/galaxy_interactions.cjs http://127.0.0.1:8765 [screenshot-directory]
const assert = require('node:assert/strict');
const path = require('node:path');
const { chromium } = require('playwright');

const url = new URL('/galaxy.html?mode=2d', process.argv[2]);
assert.equal(url.hostname, '127.0.0.1', 'Use the synthetic preview on loopback');
const output = process.argv[3];
const errors = [];
const wait = (p, ms) => p.waitForTimeout(ms);
async function screenshot(p, name) {
  if (output) await p.screenshot({ path: path.join(output, name + '.png') });
}

async function open(browser, mobile, reduced = false, empty = false) {
  const p = await browser.newPage({
    viewport: mobile ? {width:390, height:844} : {width:1440, height:900},
    isMobile: mobile, hasTouch: mobile, reducedMotion: reduced ? 'reduce' : 'no-preference',
  });
  p.on('pageerror', e => errors.push(e.stack));
  p.setDefaultTimeout(10000);
  await p.route('**/*', async route => {
    const req = route.request(), target = new URL(req.url());
    if (target.origin !== url.origin || req.method() !== 'GET') return route.abort();
    if (!target.searchParams.has('overview')) return route.continue();
    const response = await route.fetch(), json = await response.json();
    const s = json.scopes[0];
    assert.ok(s.id.startsWith('preview_demo:'), 'Use preview_galaxy.py without a snapshot');
    if (empty) {
      s.nodes = []; s.edges = [];
      Object.assign(s.stats, {days:[], points:0, entities:0});
      delete s.overview;
    } else if (reduced) {
      // The same evidence may be supplied in either direction or more than once.
      const n = s.nodes.find(n => n.layer === 2 && n.type === 'person');
      const [edge, other] = s.edges.filter(e => e.kind === 'mention' && e.source === n.id);
      [other.source, other.target] = [other.target, other.source];
      s.edges.push({...edge, id: edge.id + '-reverse', source: edge.target, target: edge.source});
    }
    await route.fulfill({response, json});
  });
  await p.goto(url.href);
  await p.waitForFunction(() => window.__GALAXY__?.scope && document.querySelector('#boot')?.classList.contains('hide'));
  await wait(p, reduced ? 100 : 600);
  return p;
}

async function clickAt(p, mobile, node) {
  assert.ok(node.x >= 0 && node.y >= 0 && node.x < p.viewportSize().width && node.y < p.viewportSize().height);
  if (mobile) await p.touchscreen.tap(node.x, node.y);
  else await p.mouse.click(node.x, node.y);
  if (await p.locator('#pickMenu.open').count()) {
    await p.locator('#pickMenu .pm-row').filter({hasText:node.name}).first().click();
  }
  await p.waitForFunction(id => __GALAXY__.state.selectedId === id, node.id);
}

async function checkRows(p, star) {
  const {actual, expected} = await p.evaluate(id => {
    const {nodes,edges} = __GALAXY__.scope;
    const points = new Set(nodes.filter(n => n.layer === 3).map(n => n.id));
    const linked = edges.filter(e => e.kind === 'mention' && [e.source,e.target].includes(id))
      .map(e => e.source === id ? e.target : e.source).filter(id => points.has(id));
    return {expected:[...new Set(linked)].sort(), actual:Array.from(document.querySelectorAll('.point-row'), r => r.dataset.id).sort()};
  }, star.id);
  assert.ok(expected.length);
  assert.deepEqual(actual, expected);
  return actual.length;
}

async function satellite(p) {
  return p.evaluate(() => {
    const g = __GALAXY__;
    const n = g.scope.nodes.find(n => n.layer === 3 && Number.isFinite(n.__sx) &&
      g.pick(n.__sx,n.__sy)[0]?.node === n);
    return {id:n.id, name:n.name, x:n.__sx, y:n.__sy};
  });
}

async function focus(p, mobile, reduced) {
  const star = await p.evaluate(() => {
    const g = __GALAXY__;
    const n = g.scope.nodes.find(n => n.layer === 2 && n.type === 'person' && n.counts.points &&
      Number.isFinite(n.__sx) && g.pick(n.__sx,n.__sy)[0]?.node === n);
    window.framesSeen = [];
    const observe = new MutationObserver(() => {
      if (document.querySelector('#orbitCanvas').hidden) return;
      observe.disconnect();
      const start = performance.now();
      function sample() {
        const t = performance.now() - start;
        framesSeen.push([t,n.__sr]);
        if (t < 490) requestAnimationFrame(sample);
      }
      requestAnimationFrame(sample);
    });
    observe.observe(document.querySelector('#orbitCanvas'), {attributes:true,attributeFilter:['hidden']});
    return {id:n.id,name:n.name,x:n.__sx,y:n.__sy,cam:g.twoD.cam};
  });
  await clickAt(p, mobile, star);
  await p.waitForFunction(() => window.framesSeen.at(-1)?.[0] >= 490);
  const result = await p.evaluate(id => {
    const g = __GALAXY__, n = g.scope.nodes.find(n => n.id === id);
    const rect = document.querySelector('#drawer').getBoundingClientRect();
    const top = document.querySelector('#chrome').getBoundingClientRect().bottom;
    const narrow = innerWidth <= 760;
    return {x:n.__sx,y:n.__sy,cx:(narrow ? innerWidth : rect.left)/2, cy:(top+(narrow ? rect.top : innerHeight))/2,
      r:n.__sr, first:framesSeen[0][1], settled:framesSeen.find(([t,r]) => r === n.__sr)?.[0]};
  }, star.id);
  assert.ok(Math.abs(result.x-result.cx) < 20 && Math.abs(result.y-result.cy) < 40, JSON.stringify(result));
  if (reduced) assert.equal(result.first, result.r);
  else assert.ok(result.first < result.r && result.settled >= 300 && result.settled < 500, JSON.stringify(result));
  console.log('focus', p.viewportSize().width, 'reduced', reduced, 'settled ms', Math.round(result.settled), 'rows', await checkRows(p, star));
  return star;
}

async function timeline(p, tag) {
  await p.click('[data-view=timeline]');
  assert.equal(await p.locator('#backToStar').count(), 0);
  await p.locator('#tlRange').evaluate(el => { el.value = '535'; el.dispatchEvent(new Event('input')); });
  await wait(p, 200);
  const read = () => p.evaluate(() => [__GALAXY__.state.timeCursor, document.querySelector('#tlDate').textContent, __GALAXY__.state.selectedId]);
  const pos = await read();
  assert.ok(pos[2] && pos[0] === 0.535);
  const gaps = await p.evaluate(() => __GALAXY__.scope.__timelineAxis.days.some((d,i,ds) => i && Math.abs(d.x0 - ds[i-1].x1) > 0.0001));
  assert.equal(gaps, false);
  await screenshot(p, tag + '-timeline');
  for (const mode of ['3d','2d']) {
    await p.click('#modeBtn');
    await p.waitForFunction(m => __GALAXY__.state.mode === m && Boolean(__GALAXY__.graph) === (m === '3d'), mode);
    await wait(p, 600);
    assert.deepEqual(await read(), pos);
    assert.equal(await p.locator('#graph canvas').count(), mode === '3d' ? 1 : 0);
    if (mode === '3d') {
      await wait(p, 2000);
      await screenshot(p, tag + '-timeline-3d');
      await p.click('#playBtn');
      await p.waitForFunction(t => __GALAXY__.state.timeCursor > t + 0.022, pos[0]);
      await p.click('#playBtn');
      assert.notEqual((await read())[1], pos[1]);
      await p.locator('#tlRange').evaluate(el => { el.value = '535'; el.dispatchEvent(new Event('input')); });
    }
  }
  await p.click('#playBtn');
  await p.waitForFunction(t => __GALAXY__.state.timeCursor > t + 0.022, pos[0]);
  await p.click('#playBtn');
  const paused = await read();
  await wait(p, 200);
  assert.deepEqual(await read(), paused);
  assert.notEqual(paused[1], pos[1]);
  console.log(tag, 'timeline', pos[1], '→', paused[1]);
}

async function exercise(browser, mobile) {
  const p = await open(browser,mobile), tag = mobile ? 'phone' : 'desktop';
  await screenshot(p, tag + '-galaxy');
  const star = await focus(p,mobile,false);
  await screenshot(p, tag + '-focus');
  if (mobile) {
    await p.tap('#toolsToggleBtn');
    assert.equal(await p.locator('#sheetToggle').getAttribute('aria-expanded'), 'false');
    await wait(p,250);
    await screenshot(p, 'phone-tools');
    await p.tap('#toolsToggleBtn');
    assert.equal(await p.locator('#sheetToggle').getAttribute('aria-expanded'), 'true');
    for (const [width,height] of [[844,390],[320,640],[390,844]]) {
      await p.setViewportSize({width,height});
      await wait(p, 400);
      const point = await satellite(p);
      const rect = await p.locator('#drawer').boundingBox();
      assert.ok(point.x < rect.x || point.y < rect.y, 'memory clear of drawer');
      if (width !== 390) await screenshot(p, 'phone-' + width + 'x' + height);
    }
    await p.tap('#sheetToggle');
    await wait(p, 300);
    assert.equal(await p.locator('#sheetToggle').getAttribute('aria-expanded'), 'false');
    assert.ok((await p.locator('#drawer').boundingBox()).height < 80);
    await screenshot(p, 'phone-folded');
  }
  const pt = await satellite(p);
  await clickAt(p,mobile,pt);
  await wait(p, 180);
  assert.equal(await p.locator('#sheetToggle').getAttribute('aria-expanded'), 'true');
  await screenshot(p, tag + '-memory');
  await p.click('#backToStar');
  await checkRows(p,star);
  await p.click('#returnGalaxy');
  await wait(p, 750);
  const cam = await p.evaluate(() => __GALAXY__.twoD.cam);
  for (const k of ['x','y','scale']) assert.ok(Math.abs(cam[k]-star.cam[k]) < 0.01);
  await p.evaluate(id => __GALAXY__.selectNode(id), star.id);
  await wait(p, 490);
  if (!mobile) {
    await p.click('#modeBtn');
    await p.waitForFunction(() => __GALAXY__.graph);
    await wait(p, 650);
    const before = await satellite(p);
    await p.mouse.move(265,320);
    await p.mouse.down();
    await p.mouse.move(302,336,{steps:6});
    await p.mouse.up();
    await wait(p, 1300);
    const after = await satellite(p);
    assert.ok(Math.hypot(before.x-after.x,before.y-after.y) > 1, '3D drag');
    await screenshot(p, 'desktop-focus-3d');
    await p.click('#fitOrbit');
    await wait(p, 450);
    const reset = await satellite(p);
    assert.ok(Math.hypot(before.x-reset.x,before.y-reset.y) < 3, '3D reset');
    await clickAt(p,false,reset);
    await p.click('#modeBtn');
    await wait(p, 450);
    assert.equal(await p.evaluate(() => __GALAXY__.state.selectedId), reset.id);
  } else await p.locator('.point-row').first().click();
  await timeline(p,tag);
  if (!mobile) {
    await p.click('[data-view=galaxy]');
    await p.evaluate(() => __GALAXY__.clearSelection());
    await p.click('#modeBtn');
    await p.waitForFunction(() => __GALAXY__.graph);
    await wait(p, 2050);
    await screenshot(p, 'desktop-galaxy-3d');
    const camera = () => p.evaluate(() => __GALAXY__.graph.camera().position.toArray());
    await p.mouse.move(295,240);
    await p.mouse.down();
    await p.mouse.move(327,253,{steps:5});
    await p.mouse.up();
    await wait(p, 1600);
    const saved = await camera();
    const savedUp = await p.evaluate(() => __GALAXY__.graph.camera().up.toArray());
    await p.evaluate(id => __GALAXY__.selectNode(id), star.id);
    await wait(p, 550);
    await p.click('#returnGalaxy');
    await wait(p, 650);
    const delta = (await camera()).map((v,i) => v - saved[i]);
    assert.ok(Math.hypot(...delta) < 1, '3D camera return ' + delta);
    const up = await p.evaluate(() => __GALAXY__.graph.camera().up.toArray());
    assert.ok(Math.hypot(...up.map((v,i) => v - savedUp[i])) < 0.001, '3D up vector');
    console.log('3D rotation, reset and return verified');
  }
  await p.close();
}

async function dense(browser) {
  const p = await open(browser,true,true);
  const star = await focus(p,true,true);
  assert.equal(await p.evaluate(() => getComputedStyle(document.querySelector('#nebula')).animationName), 'none');
  const initial = await p.evaluate(() => __GALAXY__.scope.nodes.map(n => n.id));
  await p.click('#loadMentions');
  await p.click('#gModalOk');
  await p.waitForFunction(() => __GALAXY__.state.dataMode === 'full' && !document.querySelector('#orbitCanvas').hidden);
  await wait(p, 450);
  const count = await checkRows(p,star);
  const [nodes,edges] = await p.evaluate(() => [__GALAXY__.scope.nodes.length, __GALAXY__.scope.edges.length]);
  assert.ok(nodes > 3000 && count > 12);
  console.log('full graph', nodes, 'nodes', edges, 'edges', count, 'memories');
  await p.waitForSelector('#toast.show',{state:'hidden'});
  await screenshot(p, 'phone-dense');
  const pages = Number((await p.textContent('#orbitPage')).split('/')[1].trim().split(/\s/)[0]);
  assert.ok(pages > 1);
  const seen = new Set();
  for (let i=0; i<pages; ++i) {
    const ids = await p.evaluate(() => {
      const g = __GALAXY__;
      return g.scope.nodes.filter(n => n.layer === 3 && Number.isFinite(n.__sx) && g.pick(n.__sx,n.__sy)[0]?.node === n).map(n => n.id);
    });
    assert.ok(ids.length);
    for (const id of ids) {
      assert.ok(!seen.has(id), 'duplicate on page ' + (i+1));
      seen.add(id);
    }
    await p.click('#orbitPage');
    await wait(p, 150);
  }
  assert.equal(seen.size, count);
  console.log(pages, 'pages, all memories pickable');
  const last = p.locator('.point-row').last();
  await last.scrollIntoViewIfNeeded();
  const scroll = () => p.evaluate(() => [document.querySelector('#drawerScroll').scrollTop,document.querySelector('.point-list').scrollTop]);
  const before = await scroll(), id = await last.getAttribute('data-id');
  await last.click();
  await p.waitForFunction(id => {
    const g = __GALAXY__, n = g.scope.nodes.find(n => n.id === id);
    return g.state.selectedId === id && g.pick(n.__sx,n.__sy)[0]?.node === n;
  },id);
  await p.click('#backToStar');
  assert.deepEqual(await scroll(),before);
  await p.click('#orbitPage');
  await wait(p, 150);
  await clickAt(p,true,await satellite(p));
  await p.click('#backToStar');
  const first = await p.locator('.point-row').first().getAttribute('data-id');
  await p.click('#memoryTimeline');
  assert.deepEqual(await p.evaluate(() => [__GALAXY__.state.view,__GALAXY__.state.selectedId]), ['timeline',first]);
  await wait(p, 400);
  await screenshot(p,'phone-dense-timeline');
  await p.click('[data-view=galaxy]');
  const absent = await p.evaluate(ids => {
    const n = __GALAXY__.scope.nodes.find(n => n.layer === 2 && n.type === 'person' && !ids.includes(n.id));
    return {id:n.id, name:n.name};
  },initial);
  await p.evaluate(() => __GALAXY__.switchToOverview());
  await p.tap('#mobileSearch');
  await p.fill('#searchInput',absent.name);
  await p.click('#searchFull');
  await p.click('#gModalOk');
  await p.waitForFunction(id => __GALAXY__.state.selectedId === id && !document.querySelector('#orbitCanvas').hidden, absent.id);
  assert.equal(await p.inputValue('#searchInput'),absent.name);
  await checkRows(p,absent);
  await p.click('#returnGalaxy');
  assert.equal(await p.inputValue('#searchInput'),absent.name);
  console.log('full search restored query and found missing person');
  await p.close();
}

async function dense3D(browser) {
  const p = await open(browser,false,true);
  await p.evaluate(() => __GALAXY__.loadFullGraph({auto:true}));
  await wait(p, 900);
  await p.click('#modeBtn');
  await p.waitForFunction(() => __GALAXY__.graph);
  await wait(p, 2500);
  await p.evaluate(() => { __GALAXY__.graph.cooldownTicks(0); });
  await wait(p, 450);
  const counts = await p.evaluate(() => {
    const g = __GALAXY__.graph;
    let instances = 0;
    g.scene().traverse(obj => { if (obj.isInstancedMesh && obj.visible) instances += obj.count; });
    return {instances, drawCalls:g.renderer().info.render.calls};
  });
  console.log('3D batches', counts);
  assert.ok(counts.instances > 3000 && counts.drawCalls < counts.instances);
  await screenshot(p,'desktop-dense-3d');
  const star = await p.evaluate(() => {
    const g = __GALAXY__, cam = g.graph.camera();
    for (const n of g.scope.nodes) {
      if (n.type !== 'person' || n.layer !== 2 || !n.counts.points) continue;
      const q = new THREE.Vector3(n.x,n.y,n.z).project(cam);
      const x = (q.x+1)*innerWidth/2, y = (1-q.y)*innerHeight/2;
      if (x>300 && x<1100 && y>170 && y<700 && g.pick(x,y)[0]?.node === n) return {id:n.id,name:n.name,x,y};
    }
  });
  assert.ok(star);
  await clickAt(p,false,star);
  await wait(p,600);
  await checkRows(p,star);
  await screenshot(p,'desktop-dense-focus-3d');
  await clickAt(p,false,await satellite(p));
  await p.click('#modeBtn');
  await p.waitForFunction(() => !__GALAXY__.graph);
  assert.equal(await p.locator('#graph canvas').count(),0);
  await p.close();
}

// Recreate the long-name collision on the full synthetic graph.
async function longNameOrbit(p) {
  const name = '合成星系远航计划第七组值班观测员';
  let star;
  await p.route(target => target.pathname.endsWith('/api/memory/graph') &&
    target.searchParams.has('scope') && !target.searchParams.has('overview'), async route => {
    const response = await route.fetch(), json = await response.json(), s = json.scopes[0];
    assert.ok(s.id.startsWith('preview_demo:'));
    const n = s.nodes.find(n => n.layer === 2 && n.type === 'person');
    const mentions = s.edges.filter(e => e.kind === 'mention' && e.source === n.id);
    const linked = new Set(mentions.map(e => e.target));
    for (const point of s.nodes) {
      if (linked.size >= 82) break;
      if (point.layer !== 3 || linked.has(point.id)) continue;
      linked.add(point.id);
      s.edges.push({...mentions[0], id:'test-' + point.id, target:point.id});
    }
    n.name = name;
    n.counts.points = linked.size;
    star = {id:n.id, name};
    await route.fulfill({response, json});
  }, {times:1});
  assert.ok(await p.evaluate(() => __GALAXY__.loadFullGraph({auto:true})));
  await p.evaluate(id => {
    const g = __GALAXY__, ctx = document.querySelector('#orbitCanvas').getContext('2d');
    // Observe the actual painted bodies and text, independent of pick() and of
    // stale projected coordinates on nodes from earlier pages.
    const {clearRect, translate, fillText} = ctx;
    ctx.clearRect = function(...args) { window.bodies = []; window.orbitText = []; return clearRect.apply(this,args); };
    ctx.translate = function(x,y) { bodies.push({x,y}); return translate.call(this,x,y); };
    ctx.fillText = function(label,x,y) {
      const m = this.measureText(label);
      orbitText.push({label,x,y,left:x-m.actualBoundingBoxLeft,right:x+m.actualBoundingBoxRight,
        top:y-m.actualBoundingBoxAscent,bottom:y+m.actualBoundingBoxDescent});
      return fillText.apply(this,arguments);
    };
    g.selectNode(id);
  },star.id);
  await p.waitForFunction(() => window.orbitText?.length);
  assert.equal(await checkRows(p,star),82);
  return star;
}

async function adjacentTargets(p, star) {
  // Zoom until the 18px touch regions overlap. Probe both sides of the
  // bisector, away from any label, to distinguish center distance from order.
  await p.evaluate(id => {
    const g = __GALAXY__, sun = g.scope.nodes.find(n => n.id === id);
    if (g.graph) g.graph.camera().position.multiplyScalar(1 / 0.45);
    else g.zoom2DAt(sun.__sx,sun.__sy,0.45);
  },star.id);
  await p.waitForFunction(id => {
    const sun = __GALAXY__.scope.nodes.find(n => n.id === id);
    return bodies.every(h => Math.hypot(h.x-sun.__sx,h.y-sun.__sy) < 90);
  },star.id);
  const {points} = await checkOrbitPage(p,star);
  let probes = 0;
  for (const a of points) for (const b of points) {
    const d = Math.hypot(a.x-b.x,a.y-b.y);
    if (!d || d > 31) continue;
    const x = a.x + (b.x-a.x)*0.45, y = a.y + (b.y-a.y)*0.45;
    const hit = await p.evaluate(({x,y}) => __GALAXY__.pick(x,y)[0]?.node.id,{x,y});
    assert.equal(hit,a.id);
    ++probes;
  }
  assert.ok(probes >= 2);
  console.log('nearest centers',probes);
  await p.tap('#fitOrbit');
}

async function checkOrbitPage(p, star) {
  return p.evaluate(star => {
    const pick = (x,y) => __GALAXY__.pick(x,y)[0]?.node;
    const name = [], points = [], planets = [];
    let date;
    for (const {x,y} of bodies) {
      const n = pick(x,y);
      if (!n || n.__sx !== x || n.__sy !== y) throw Error('wrong center at ' + [x,y] + ' → ' + n?.name);
      const radius = n.__sr * (n.layer === 3 ? 2 : 1);
      for (const t of orbitText) {
        if (x+radius > t.left && x-radius < t.right && y+radius > t.top && y-radius < t.bottom) {
          throw Error(t.label + ' overlaps ' + n.name);
        }
      }
      if (n.layer === 3) points.push({id:n.id, x, y});
      else if (n.id !== star.id) planets.push(n.id);
    }
    for (const {label,x,y} of orbitText) {
      const hit = __GALAXY__.pick(x,y)[0], n = hit?.node;
      if (!n || hit.dist !== Math.hypot(x - n.__sx,y - n.__sy)) throw Error('wrong label distance ' + label);
      if (n.id === star.id) name.push({id:n.id, label, x, y});
      else if (n.layer === 3) {
        if (n.day.slice(-5).replace('-', '.') !== label) throw Error('wrong date target ' + label);
        date = {id:n.id, x, y};
      } else if (!n.name.startsWith(label.replace('…',''))) throw Error('wrong planet label ' + label);
    }
    if (name.map(t => t.label).join('') !== star.name || !date) throw Error('missing title or date ' + JSON.stringify(name));
    return {points, planets, date, title:name[0]};
  },star);
}

async function longNamePages(browser, mobile) {
  const p = await open(browser,mobile,true);
  const star = await longNameOrbit(p);
  const expected = await p.evaluate(id => {
    const {edges} = __GALAXY__.scope;
    return {points:Array.from(document.querySelectorAll('.point-row'),r => r.dataset.id).sort(),
      planets:edges.filter(e => e.kind === 'relation' && [e.source,e.target].includes(id))
        .map(e => e.source === id ? e.target : e.source)};
  },star.id);
  await p.waitForSelector('#toast.show',{state:'hidden'});
  const tag = mobile ? 'phone' : 'desktop';
  const settle = () => p.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const states = mobile ? ['open','folded'] : ['open'];
  for (const mode of ['2d','3d']) {
    if (mode === '3d') {
      await p.click('#modeBtn');
      await p.waitForFunction(() => __GALAXY__.graph);
      await wait(p,650);
    }
    const pages = parseInt((await p.textContent('#orbitPage')).split('/')[1],10);
    assert.equal(pages,mobile ? 9 : 3);
    const seen = {open:[], folded:[]}, planets = {open:new Set(), folded:new Set()};
    for (let i=0; i<pages; ++i) {
      for (const state of states) {
        if (state === 'folded') await p.tap('#sheetToggle');
        await settle();
        if (mobile) assert.equal(await p.getAttribute('#sheetToggle','aria-expanded'),String(state === 'open'));
        const result = await checkOrbitPage(p,star);
        seen[state].push(...result.points.map(n => n.id));
        for (const id of result.planets) planets[state].add(id);
        if (!i) await screenshot(p,[tag,'long',mode,state].join('-'));
        if (mobile && state === 'open') {
          for (const n of result.points) await clickAt(p,true,n);
        } else await clickAt(p,mobile,result.points[0]);
        await settle();
        const {title,date} = await checkOrbitPage(p,star);
        await clickAt(p,mobile,title);
        if (!i) {
          await clickAt(p,mobile,date);
          await clickAt(p,mobile,title);
        }
      }
      if (mobile) await p.tap('#orbitPage');
      else await p.click('#orbitPage');
    }
    if (mobile) await adjacentTargets(p,star);
    for (const state of states) {
      assert.deepEqual(seen[state].sort(),expected.points);
      assert.deepEqual(planets[state],new Set(expected.planets));
      console.log(tag,mode,state,pages,'pages',seen[state].length,'centers',planets[state].size,'planets');
    }
  }
  await p.close();
}

async function raceAndInput(browser) {
  const p = await open(browser,false);
  await p.fill('#searchInput','');
  await p.keyboard.type('234');
  await p.evaluate(() => {
    document.querySelector('#hopSelect').dispatchEvent(new KeyboardEvent('keydown',{key:'2',bubbles:true}));
    document.body.dispatchEvent(new KeyboardEvent('keydown',{key:'3',isComposing:true,bubbles:true}));
  });
  assert.equal(await p.evaluate(() => __GALAXY__.state.view),'galaxy');
  const next = await p.evaluate(() => __GALAXY__.catalog.find(s => s.id !== __GALAXY__.scope.id).id);
  let resume;
  const gate = new Promise(resolve => { resume = resolve; });
  const isFull = target => target.pathname.endsWith('/api/memory/graph') &&
    target.searchParams.has('scope') && !target.searchParams.has('overview');
  await p.route(isFull, async route => { await gate; await route.fallback(); });
  const intercepted = p.waitForRequest(req => isFull(new URL(req.url())));
  await p.evaluate(() => { window.pendingFull = __GALAXY__.loadFullGraph({auto:true}); });
  await intercepted;
  try { assert.equal(await p.evaluate(id => __GALAXY__.loadScope(id),next),true); }
  finally { resume(); }
  assert.equal(await p.evaluate(() => pendingFull),false);
  assert.equal(await p.evaluate(() => __GALAXY__.scope.id),next);
  assert.equal(await p.evaluate(() => new URL(document.querySelector('#backToAdmin').href).searchParams.get('scope')),next);
  await p.close();
  console.log('delayed response discarded, numeric input safe');
}

async function empty(browser) {
  const p = await open(browser,false,false,true);
  await p.waitForSelector('#emptyGalaxy');
  await p.click('[data-view=focus]');
  await p.click('[data-view=timeline]');
  assert.equal(await p.locator('#playBtn').isDisabled(),true);
  await screenshot(p,'empty-timeline');
  await p.close();
}

(async () => {
  const browser = await chromium.launch({ headless:true, executablePath:process.env.GALAXY_CHROMIUM || undefined,
    args:['--enable-unsafe-swiftshader'] });
  try {
    await exercise(browser,false);
    await exercise(browser,true);
    await dense(browser);
    await dense3D(browser);
    await longNamePages(browser,true);
    await longNamePages(browser,false);
    await raceAndInput(browser);
    await empty(browser);
    assert.deepEqual(errors, []);
    console.log('PASS');
  } finally {
    await browser.close();
    if (errors.length) console.error(errors);
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
