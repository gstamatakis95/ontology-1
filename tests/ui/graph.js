// Browser test for the graph view: the whole graph, selecting a node and a link, reading the source behind a
// link, walking a neighbourhood, filters, hiding, saved views, a narrow screen, and a 600-node stress run.
//
//   ontosvc demo --db sqlite:///graph.db --port 8766 &
//   node tests/ui/graph.js http://127.0.0.1:8766 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8766";
const shots = process.argv[3];
// "x-onto-sync: now" asks for a read that has caught up with every write so far. It only matters when the reads
// come from Elasticsearch (eventually consistent); the browser itself gets the same through a cookie.
const get = async p => (await fetch(base + p, { headers: { "x-onto-sync": "now" } })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && errors.push(m.text()));
  page.on("dialog", d => d.accept());
  const settle = (ms = 500) => page.waitForTimeout(ms);
  const G = fn => page.evaluate(fn);
  const ids = () => G(() => document.querySelector(".gstage canvas").__graph.ids());
  const still = async () => { await page.waitForFunction(() => { const g = document.querySelector(".gstage canvas")?.__graph; return g && g.ids().length && g.settled(); }, null, { timeout: 60000 }); await settle(250); };
  const at = id => page.evaluate(i => document.querySelector(".gstage canvas").__graph.at(i), id);
  const edgeAt = id => page.evaluate(i => document.querySelector(".gstage canvas").__graph.edgeAt(i), id);
  const open = async (query = "") => { await page.goto(`${base}/#/graph${query}`); await still(); };
  const park = () => page.mouse.move(5, 5);
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await settle(300); await page.screenshot({ path: `${shots}/${name}.png` }); } };

  const all = await get("/ui/instances/graph?limit=150");
  const hub = all.nodes[0];

  // ---- the whole graph ----
  await page.goto(base + "/");
  await page.waitForSelector(".rail nav");
  await page.selectOption(".rail .foot select", "Maria Keller");
  await page.click('.rail nav a[href="#/graph"]');
  await still();
  check("graph draws every linked entity", (await ids()).length === all.nodes.length, `${(await ids()).length} vs ${all.nodes.length}`);
  check("count line says what is drawn", (await page.textContent(".gcount")).includes(`${all.edges.length} links`));
  check("legend lists the classes", (await page.locator(".legend .lg").count()) === all.facets.class.length);
  check("most connected are listed beside the canvas", (await page.textContent(".gtop li:first-child")).includes(hub.name));
  await park(); await snap("graph-whole");

  // ---- a node ----
  await page.mouse.move(...(await at(hub.id)));
  await settle(200);
  check("hover names the node", (await page.textContent(".gtip")).includes(hub.name));
  await page.mouse.click(...(await at(hub.id)));
  await page.waitForSelector(".gpanel .gattr, .gpanel .glinks");
  check("clicking a node shows what is known about it", (await page.textContent(".gpanel h2")).includes(hub.name) && (await page.locator(".gpanel .glinks button").count()) > 0);
  await snap("graph-node");

  // ---- a link, and the source behind it ----
  const star = await get(`/ui/instances/graph?focus=${hub.id}`);
  const edge = star.edges.find(e => e.source === hub.id) || star.edges[0];
  await page.mouse.dblclick(...(await at(hub.id)));
  await page.waitForFunction(() => location.hash.includes("focus="));
  await still();
  check("double-click walks into the neighbourhood", (await ids()).length === star.nodes.length && (await page.textContent(".toolbar .chip")).includes(hub.name));
  await park(); await snap("graph-neighbourhood");
  await page.mouse.click(...(await edgeAt(edge.id)));
  await page.waitForSelector(".gfact .quote");
  check("clicking a link lists the facts behind it", (await page.locator(".gfact").count()) === Math.min(edge.count, 25));
  await park(); await snap("graph-link");
  await page.click(".gfact .quote");
  await page.waitForSelector(".drawer mark, .drawer .hl, .drawer");
  await settle(700);
  check("a quote opens the source at those words", await page.locator(".drawer").isVisible());
  await snap("graph-source");
  await page.keyboard.press("Escape"); await settle(300);
  if (await page.locator(".drawer").isVisible().catch(() => false)) await page.locator(".drawer button").first().click();

  // ---- growing the neighbourhood ----
  const more = star.nodes.filter(n => n.more > 0 && n.id !== hub.id).sort((a, b) => b.more - a.more)[0];
  if (more) {
    await page.mouse.click(...(await at(more.id)));
    await page.waitForSelector(".gpanel h2");
    await page.click('.gpanel button:has-text("more neighbour")');
    await page.waitForFunction(n => document.querySelector(".gstage canvas").__graph.ids().length > n, star.nodes.length);
    await still();
    const both = await get(`/ui/instances/graph?focus=${hub.id},${more.id}`);
    check("a neighbour's own neighbours can be brought in", (await ids()).length === both.nodes.length && (await page.locator(".toolbar .chip").count()) === 2);
    await park(); await snap("graph-expanded");
  }
  await page.click('.seg button:has-text("2 steps")');
  await page.waitForFunction(() => location.hash.includes("depth=2")); await still();
  const two = await get(`/ui/instances/graph?focus=${hub.id}${more ? "," + more.id : ""}&depth=2`);
  check("two steps reaches further", (await ids()).length === two.nodes.length && two.nodes.length > star.nodes.length);
  await page.click('button:has-text("Back to the whole graph")'); await still();
  check("back to the whole graph", (await ids()).length === all.nodes.length);

  // ---- filters ----
  const prop = all.facets.property[0];
  await page.selectOption('select[aria-label="Relation"]', prop.id); await still();
  const byProp = await get(`/ui/instances/graph?property_id=${prop.id}`);
  check("filter by relation", (await ids()).length === byProp.nodes.length && byProp.nodes.length < all.nodes.length);
  await park(); await snap("graph-relation");
  await page.click('button:has-text("Clear filters")'); await still();
  const cls = all.facets.class[0];
  await page.click(`.legend .lg:has-text("${cls.label}")`); await still();
  const byClass = await get(`/ui/instances/graph?class_id=${cls.id}`);
  check("filter by class from the legend", (await ids()).length === byClass.nodes.length && byClass.nodes.every(n => n.class_id === cls.id));
  await page.click('button:has-text("Clear filters")'); await still();
  await page.check('.toolbar input[type="checkbox"]'); await still().catch(() => {});
  const flagged = await get("/ui/instances/graph?flagged=true");
  check("only links that need a look", flagged.nodes.length ? (await ids()).length === flagged.nodes.length : await page.locator(".gempty").isVisible());
  await page.uncheck('.toolbar input[type="checkbox"]'); await still();

  // ---- hide, save, reopen ----
  await page.mouse.click(...(await at(all.nodes[1].id)));
  await page.click('.gpanel button:has-text("Hide")');
  await page.waitForFunction(n => document.querySelector(".gstage canvas").__graph.ids().length < n, all.nodes.length);
  check("hide a node", !(await ids()).includes(all.nodes[1].id));
  await page.click('button:has-text("Save view")');
  await page.fill(".modal input.field", "Graph without one hub");
  await page.click('.modal button:has-text("Save view")');
  await settle(800);
  const views = await get("/ui/team/views");
  check("the graph can be saved as a view", views.some(v => v.view === "graph" && v.name === "Graph without one hub" && v.query.hide));
  await open();
  await page.click('button:has-text("Views")');
  await page.click('.viewrow button:has-text("Graph without one hub")'); await still();
  check("a saved view opens the same graph", !(await ids()).includes(all.nodes[1].id));

  // ---- from an entity page ----
  await page.goto(`${base}/#/entities/${hub.id}`);
  await page.click('a:has-text("Show in graph")'); await still();
  check("an entity page links into its neighbourhood", (await ids()).length === star.nodes.length);

  // ---- zoom, keyboard ----
  await open();
  const z0 = await G(() => document.querySelector(".gstage canvas").__graph.zoom());
  await page.click('.gzoom button[aria-label="Zoom in"]');
  check("zoom in", (await G(() => document.querySelector(".gstage canvas").__graph.zoom())) > z0);
  await page.focus(".gstage canvas"); await page.keyboard.press("0");
  check("0 fits the graph again", Math.abs((await G(() => document.querySelector(".gstage canvas").__graph.zoom())) - z0) < 0.02);

  // ---- dark, narrow ----
  await page.emulateMedia({ colorScheme: "dark" });
  await open(`?focus=${hub.id}`); await park(); await snap("graph-dark");
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize({ width: 420, height: 860 });
  await open();
  check("narrow graph does not scroll sideways", await G(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  await page.setViewportSize({ width: 1440, height: 900 });

  // ---- many nodes: a made-up answer of 600 entities, to see that drawing and layout keep up ----
  const N = 600, nodes = [], pairs = [];
  let seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  for (let i = 0; i < N; i++) nodes.push({ id: "n" + i, name: "Entity " + i, class_id: all.facets.class[i % all.facets.class.length].id, class: "class", review: "UNREVIEWED", degree: 0, more: 0, focus: false });
  for (let i = 1; i < N; i++) { pairs.push([i, Math.floor(rnd() * rnd() * i)]); if (rnd() < 0.5) pairs.push([i, Math.floor(rnd() * N)]); }
  const edges = pairs.filter(([a, b]) => a !== b).map(([a, b], i) => { nodes[a].degree++; nodes[b].degree++;
    return { id: "e" + i, source: "n" + a, target: "n" + b, property_id: "p", label: "relates to", facts: [], count: 1, confidence: 0.9, review: "UNREVIEWED", flagged: false, stance: "asserted" }; });
  await page.route("**/ui/instances/graph*", r => r.fulfill({ json: { nodes, edges, total: { nodes: 5000, edges: 9000, facts: 9000 }, truncated: true, reachable: 5000, focus: [], facets: all.facets } }));
  const t0 = Date.now();
  await page.goto(`${base}/#/graph?limit=600`);
  await page.waitForFunction(() => document.querySelector(".gstage canvas")?.__graph?.ids().length === 600);
  const first = Date.now() - t0;
  const fps = await G(() => new Promise(res => { let n = 0; const t = performance.now(); const f = () => { n++; performance.now() - t < 1500 ? requestAnimationFrame(f) : res(n / 1.5); }; requestAnimationFrame(f); }));
  check("600 entities draw quickly and stay smooth while the layout settles", first < 4000 && fps > 20, `first ${first} ms, ${fps.toFixed(0)} fps`);
  console.log(`     600 entities, ${edges.length} links: first drawn after ${first} ms, ${fps.toFixed(0)} frames a second while settling`);
  await still(); await park(); await snap("graph-600");
  await page.unroute("**/ui/instances/graph*");

  check("no browser errors", errors.length === 0, errors.slice(0, 5).join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
