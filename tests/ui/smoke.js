// Browser smoke test for the workbench. Drives the real UI against a running service and checks the
// result of every write through the API.
//
//   ontosvc demo --db sqlite:///smoke.db --port 8765 &      (use a throwaway database: this test edits it)
//   node tests/ui/smoke.js http://127.0.0.1:8765 [screenshot-dir]
//
// Needs Node 18+ and Playwright (npm i playwright). It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8765";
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
  const open = async hash => { await page.goto(`${base}/#/${hash}`); await page.waitForTimeout(700); };
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await page.waitForTimeout(250); await page.screenshot({ path: `${shots}/${name}.png` }); } };
  // On the Elasticsearch path a list reloads about half a second after a write (it waits for the change stream), so allow more time there.
  const settle = () => page.waitForTimeout(+process.env.SETTLE_MS || 600);

  await page.goto(base + "/");
  await page.waitForSelector(".statement");
  await page.selectOption(".rail .foot select", "George");   // the demo seeds a team; George is its admin
  check("overview loads", (await page.textContent(".statement")).includes("facts"));
  await snap("01-overview");

  // ---- ontology: map, rename, definition, add class ----
  const g0 = await get("/ui/graph");
  const plan = g0.classes.find(c => c.label === "plan");
  await open(`ontology/${plan.id}`);
  check("map draws every class", (await page.locator(".gnode").count()) === g0.classes.filter(c => c.status === "accepted").length);
  await snap("02-ontology-map");
  await page.click(".insp-title .editable");
  await page.fill(".insp-title input", "subscription plan");
  await page.keyboard.press("Enter"); await settle();
  let g = await get("/ui/graph");
  let p = g.classes.find(c => c.id === plan.id);
  check("rename a class in place", p.label === "subscription plan" && p.aliases.includes("plan") && p.locked && p.review === "REVIEWED", JSON.stringify(p));
  await page.click("text=Add class");
  await page.fill(".modal input", "partner");
  await page.fill(".modal textarea", "A company that resells or implements our product.");
  await page.click(".modal .btn.primary"); await settle();
  g = await get("/ui/graph");
  check("add a class", g.classes.some(c => c.label === "partner" && c.origin === "human"));

  // ---- entities: filter, status, bulk accept, merge, rename ----
  await open("entities?q=Juniper");
  check("entity filter", (await page.locator("table.list tbody tr").count()) === 4);
  await page.locator("table.list tbody tr").nth(0).locator(".st-btn").click();
  await page.click(".menu >> text=Accepted"); await settle();
  let ents = (await get("/ui/entities?q=Juniper")).items;
  check("set one status", ents[0].review === "ACCEPTED" && ents[0].locked);
  await page.locator("table.list tbody tr").nth(2).locator("input[type=checkbox]").check();
  await page.locator("table.list tbody tr").nth(3).locator("input[type=checkbox]").check();
  await snap("03-entities-bulk");
  await page.click(".bulk >> text=Mark reviewed"); await settle();
  ents = (await get("/ui/entities?q=Juniper")).items;
  check("bulk status", ents[2].review === "REVIEWED" && ents[3].review === "REVIEWED");
  await page.locator("table.list tbody tr").nth(2).locator("input[type=checkbox]").check();
  await page.locator("table.list tbody tr").nth(3).locator("input[type=checkbox]").check();
  await page.click(".bulk >> text=Merge");
  await snap("04-merge-dialog");
  await page.click(".modal .btn.primary"); await settle();
  ents = (await get("/ui/entities?q=Juniper")).items;
  check("merge two entities", ents.length === 3 && ents.some(e => e.aliases.some(a => a.startsWith("Juniper"))), JSON.stringify(ents.map(e => [e.name, e.aliases])));

  const ent = ents[0];
  await open(`entities/${ent.id}`);
  await page.waitForSelector(".group");
  await snap("05-entity");
  await page.click("h1 .editable");
  await page.fill("h1 input", ent.name + " Inc");
  await page.keyboard.press("Enter"); await settle();
  let e1 = await get(`/ui/entities/${ent.id}`);
  check("rename an entity", e1.name === ent.name + " Inc" && e1.aliases.includes(ent.name));

  // ---- facts: edit a value, reject with the keyboard, open the source ----
  const before = e1.facts.find(f => !f.object && f.state === "committed");
  await page.locator(".group .fact", { hasText: String(before.value) }).first().locator("text=Edit").click();
  await page.locator(".editor input.field").first().fill("12345");
  await snap("06-fact-edit");
  await page.click(".editor .btn.primary"); await settle();
  e1 = await get(`/ui/entities/${ent.id}`);
  const old = e1.facts.find(f => f.id === before.id), neu = e1.facts.find(f => f.property.id === before.property.id && f.origin === "human");
  check("correct a fact", old.review === "REJECTED" && neu && neu.review === "REVIEWED" && neu.evidence_count > 0, JSON.stringify([old && old.review, neu]));
  await page.locator(".quote").first().click();
  await page.waitForSelector(".drawer mark.on");
  check("quote opens the source at the passage", (await page.locator(".drawer mark.on").count()) > 0);
  await snap("07-source-drawer");
  await page.keyboard.press("Escape");

  await open("facts?review=UNREVIEWED");
  await page.waitForSelector("table.list tbody tr");
  const firstId = (await get("/ui/facts?review=UNREVIEWED&limit=40")).items[0].id;
  await snap("08-facts");
  await page.keyboard.press("x"); await settle();
  check("keyboard reject", (await get(`/ui/facts/${firstId}`)).review === "REJECTED");
  await page.keyboard.press("a"); await settle();
  await page.locator("thead input[type=checkbox]").check();
  await page.click(".bulk >> text=Accept"); await settle();
  const counts = (await get("/ui/facts?limit=1")).facets.review;
  check("bulk accept a page of facts", counts.ACCEPTED >= 39, JSON.stringify(counts));

  // ---- sources ----
  const doc = (await get("/ui/documents?source_type=transcript")).items[0];
  await open(`sources/${doc.id}`);
  await page.waitForSelector(".reader mark");
  await page.locator(".reader mark:not(:has(a))").first().click();  // plain evidence text: an entity name inside a highlight is a link to that entity
  check("clicking a passage narrows the facts", (await page.locator(".margin .mfact.on").count()) >= 1);
  await snap("09-source");

  // ---- review: queue and schema changes ----
  await open("review?tab=doubts");
  await page.waitForSelector(".panel .fact");
  const q0 = (await get("/ui/queue")).total;
  await snap("10-review-queue");
  await page.locator(".panel >> text=Accept").first().click(); await settle();
  check("accept from the queue", (await get("/ui/queue")).total === q0 - 1);
  await open("review?tab=schema");
  await page.waitForSelector("td.decide");
  await snap("11-schema-changes");
  const cs = (await get("/ui/changesets")).find(c => c.kind === "discovery");
  const dog = (await get(`/ui/changesets/${cs.id}`)).ops.find(o => o.op.label === "team");
  await page.locator("tr", { hasText: "Added class “team”" }).locator("select").selectOption("not_relevant"); await settle();
  g = await get("/ui/graph");
  const team = g.classes.find(c => c.id === dog.op.id);
  check("reject a live schema change", team.status === "deprecated" && team.review === "REJECTED", JSON.stringify(team));

  // ---- history, undo, guidance ----
  await open("history");
  await page.waitForSelector(".diff");
  check("versions listed", (await page.locator(".versions button").count()) >= 3);
  await snap("12-history");
  await open("history?tab=log&people=1");
  await page.waitForSelector(".log .g");
  check("log shows people's changes", (await page.textContent(".log")).includes("George"));
  await snap("13-activity-log");
  const vBefore = g.version;
  const v = (await get("/ui/versions")).find(x => x.changeset_id && x.kind === "human" && x.ops === 1 && x.version !== vBefore) || (await get("/ui/versions"))[0];
  await open(`history/${v.version}`);
  await page.click("text=Undo this version"); await settle();
  check("undo a version", (await get("/ui/graph")).version !== vBefore);
  await open("guidance");
  await page.waitForSelector("textarea");
  check("rules learned from corrections", (await get("/ui/rules")).length > 0);
  await page.fill("textarea", "rename region to territory");
  await page.click("text=Draft the change"); await settle();
  await snap("14-guidance");
  if (await page.locator("text=Apply 1 change").count()) { await page.click("text=Apply 1 change"); await settle();
    check("plain-language edit", (await get("/ui/graph")).classes.some(c => c.label === "territory" && c.aliases.includes("region"))); }
  else check("plain-language edit drafted", false, await page.textContent(".editor"));

  // ---- search, version view, dark, narrow ----
  await open("overview");
  await page.keyboard.press("/");
  await page.keyboard.type("summit"); await page.waitForSelector(".results a");
  await snap("15-search");
  await page.keyboard.press("Enter"); await settle();
  check("search jumps to a result", page.url().includes("#/entities/") || page.url().includes("#/sources/") || page.url().includes("#/ontology/"));
  await open("ontology?version=0.1.0");
  check("old versions open read-only", (await page.textContent(".page")).includes("Editing is off"));
  await page.emulateMedia({ colorScheme: "dark" });
  await open(`ontology/${g0.classes.find(c => c.label === "account").id}`);
  await snap("16-ontology-dark");
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize({ width: 420, height: 860 });
  await open("facts");
  check("narrow screens do not scroll sideways", await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  await snap("17-facts-phone");

  check("no browser errors", errors.length === 0, errors.slice(0, 5).join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
