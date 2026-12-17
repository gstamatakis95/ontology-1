// Browser test for the team features of the workbench: identity and roles, discussion, assignment, the
// prioritised queue, conflicts, proposals, quality, glossary, saved views, export, stale-edit protection.
// Drives the real UI and checks the result of every write through the API.
//
//   ONTOSVC_DEMO_ALERTS=0 ontosvc demo --db sqlite:///team.db --port 8766 &     (a throwaway database: this test edits it;
//                                           without the alert demo calls, which would change the order of the review queue)
//   node tests/ui/team.js http://127.0.0.1:8766 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8766";
const shots = process.argv[3];
// "x-onto-sync: now" makes a read wait for every write so far when the reads come from Elasticsearch.
const as = name => ({ "x-ontosvc-actor": encodeURIComponent(name), "content-type": "application/json", "x-onto-sync": "now" });
const get = async (p, who = "George") => (await fetch(base + p, { headers: as(who) })).json();
const post = async (p, body, who) => (await fetch(base + p, { method: "POST", headers: as(who), body: JSON.stringify(body) })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && !/403|409/.test(m.text()) && errors.push(m.text()));
  page.on("dialog", d => d.accept());
  const settle = (ms = 700) => page.waitForTimeout(ms);
  const open = async hash => { await page.goto(`${base}/#/${hash}`); await settle(900); };
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await settle(300); await page.screenshot({ path: `${shots}/${name}.png` }); } };
  const iam = async name => { await page.selectOption(".rail .foot select", name); await settle(); };

  await page.goto(base + "/");
  await page.waitForSelector(".statement");
  await iam("Maria Keller");
  check("identity is chosen from the team", (await page.textContent(".rail .foot")).includes("Steward"));

  // ---- inbox ----
  await open("inbox");
  await page.waitForSelector(".notes a");
  const inbox0 = await get("/ui/team/inbox", "Maria Keller");
  check("inbox lists notifications and owned classes", (await page.locator(".notes a.unread").count()) === inbox0.unread && inbox0.owned.length > 0 && inbox0.proposals.length === 1);
  await snap("01-inbox");
  await page.click("text=Mark all read"); await settle();
  check("mark all read", (await get("/ui/team/inbox", "Maria Keller")).unread === 0 && (await page.locator(".bell b").count()) === 0);

  // ---- what to review next ----
  await open("review");
  await page.waitForSelector(".next");
  const q0 = await get("/ui/team/queue?limit=15", "Maria Keller");
  check("queue is ordered by score", (await page.locator(".next .score b").allTextContents()).map(Number).join() === q0.items.map(i => i.score).join());
  await snap("02-review-next");
  await page.locator(".next").first().locator(".marks").first().click();
  await page.waitForSelector(".talk-drawer .say");
  await page.fill(".talk-drawer .compose textarea", "Checked the recording: the later statement wins. @Pri");
  await page.waitForSelector(".compose .results a");
  await snap("03-discussion-mention");
  await page.keyboard.press("Enter");
  await page.click(".talk-drawer .compose >> text=Comment"); await settle();
  const fact0 = q0.items[0].id;
  let threads = await get(`/ui/team/comments?target_id=${fact0}`);
  check("comment with a mention", threads.length === 2 && threads[1].comments[0].mentions.join() === "Priya Nair", JSON.stringify(threads.map(t => t.comments.map(c => c.mentions))));
  check("the mentioned person is notified", (await get("/ui/team/inbox", "Priya Nair")).notifications.some(n => n.kind === "mention" && n.actor === "Maria Keller"));
  await page.locator(".talk-drawer .thread").first().locator("text=Resolve").click(); await settle();
  threads = await get(`/ui/team/comments?target_id=${fact0}`);
  check("resolve a discussion", threads.filter(t => t.resolved).length === 1);
  await page.selectOption(".talk-drawer select[aria-label=Person]", "Priya Nair"); await settle();
  check("reassign from the drawer", (await get("/ui/team/marks"))[fact0].assignee === "Priya Nair");
  await page.click(".talk-drawer >> text=Close");
  await page.click(".toolbar >> text=Mine"); await settle(900);
  const mine = await get("/ui/team/queue?scope=mine&limit=15", "Maria Keller");
  check("my queue is what I own or am assigned", mine.total > 0 && mine.total < q0.total && mine.items.every(i => i.owner === "Maria Keller" || i.assignee === "Maria Keller"));
  const firstMine = mine.items.find(i => i.kind !== "fact");
  await page.locator(".next", { hasText: firstMine.entity ? firstMine.entity.name : firstMine.element.label }).first().locator("text=Accept as it is").click(); await settle();
  check("accept from the queue", (await get("/ui/team/queue?scope=mine", "Maria Keller")).total === mine.total - 1);

  // ---- conflicts ----
  const con0 = await get("/ui/team/conflicts");
  await open("review?tab=conflicts");
  await page.waitForSelector("td.decide");
  await snap("04-conflicts");
  const pair = con0.duplicates[0];
  await page.locator("tr", { hasText: pair.a.name }).first().locator("text=Different").click(); await settle();
  check("keep two look-alike entities apart", (await get("/ui/team/conflicts")).duplicates.length === con0.duplicates.length - 1);

  // ---- bulk assign, saved view, export ----
  await open("entities?review=UNREVIEWED&sort=facts");
  await page.waitForSelector("table.list tbody tr");
  await page.locator("table.list tbody tr").nth(0).locator("input[type=checkbox]").check();
  await page.locator("table.list tbody tr").nth(1).locator("input[type=checkbox]").check();
  await page.click(".bulk >> text=Assign to");
  await snap("05-bulk-assign");
  await page.click(".bulk .menu >> text=Tomás Ortiz"); await settle();
  const ents = (await get("/ui/entities?review=UNREVIEWED&sort=facts&limit=2")).items;
  const marks = await get("/ui/team/marks");
  check("assign a selection", ents.every(e => marks[e.id] && marks[e.id].assignee === "Tomás Ortiz"));
  check("the assignee has it in the inbox", (await get("/ui/team/inbox", "Tomás Ortiz")).assigned.filter(a => a.target_kind === "entity").length === 2);
  await page.click("text=Save view");
  await page.fill(".modal input.field", "Unreviewed, busiest first");
  await page.click(".modal .btn.primary"); await settle();
  check("save a view", (await get("/ui/team/views", "Lena Fischer")).some(v => v.name === "Unreviewed, busiest first" && v.query.review === "UNREVIEWED"));
  await open("entities");
  await page.click(".page-head >> text=Views");
  await snap("06-saved-views");
  await page.click(".menu >> text=Unreviewed, busiest first"); await settle();
  check("open a saved view", page.url().includes("review=UNREVIEWED") && page.url().includes("sort=facts"));
  const [dl] = await Promise.all([page.waitForEvent("download"), (async () => { await page.click(".page-head >> text=Export"); await page.click(".menu >> text=CSV"); })()]);
  const csv = fs.readFileSync(await dl.path(), "utf8").trim().split("\n");
  check("export the filtered list", dl.suggestedFilename() === "entities.csv" && csv[0].startsWith("name,class") && csv.length - 1 === (await get("/ui/entities?review=UNREVIEWED&limit=1")).total, `${csv.length} lines`);

  // ---- proposals: a viewer proposes, the team weighs in, a steward applies ----
  await iam("Lena Fischer");
  const g0 = await get("/ui/graph");
  const plan = g0.classes.find(c => c.label === "plan");
  await open(`ontology/${plan.id}`);
  await page.waitForSelector(".insp-title");
  await page.click(".insp-title .editable");
  await page.fill(".insp-title input", "tariff");
  await page.keyboard.press("Enter"); await settle();
  check("a viewer cannot edit the ontology directly", (await get("/ui/graph")).classes.find(c => c.id === plan.id).label === "plan" && (await page.textContent(".toasts")).includes("steward"));
  await snap("07-role-refused");
  await page.click(".inspector >> text=Propose a change");
  await page.waitForSelector("text=What should change");
  await page.fill(".editor .cols input.field", "subscription plan");
  await page.click("text=Add this change"); await settle();
  await page.fill("input[placeholder^='Or say']", "merge integration into feature");
  await page.click("text=Draft"); await settle();
  await page.fill("input[placeholder='Merge client into account']", "Call plans what the contracts call them");
  await page.fill("textarea[placeholder^='What goes wrong']", "Contracts and invoices say subscription plan. Integrations are features in every customer conversation.");
  await settle(4200);   // let the refusal toast from the step before clear
  await snap("08-propose");
  await page.click(".btn.primary >> text=Propose"); await settle(1000);
  let props = await get("/ui/team/proposals?status=open");
  const mineP = props.find(p => p.title.startsWith("Call plans"));
  check("a viewer can propose", !!mineP && mineP.changes === 2 && page.url().includes(mineP.id) && (await get("/ui/graph")).version === g0.version, JSON.stringify(props));
  await iam("Tomás Ortiz");
  await open(`proposals/${mineP.id}`);
  await page.click(".seg >> text=In favour"); await settle();
  await page.fill(".compose textarea", "Agree. Sales already says subscription plan on calls.");
  await page.click(".compose >> text=Comment"); await settle();
  check("a curator cannot apply", (await page.locator("text=Apply to the ontology").count()) === 0);
  await iam("Maria Keller");
  await open(`proposals/${mineP.id}`);
  await page.waitForSelector(".diff");
  await snap("09-proposal");
  await page.fill(".editor input.field", "Agreed with sales and support");
  await page.click("text=Apply to the ontology"); await settle(1200);
  const g1 = await get("/ui/graph");
  const done = await get(`/ui/team/proposals/${mineP.id}`);
  check("a steward applies the proposal", done.status === "applied" && g1.version === done.version_after && g1.classes.find(c => c.id === plan.id).label === "subscription plan"
    && g1.classes.find(c => c.label === "integration").status === "deprecated", JSON.stringify([done.status, g1.version]));
  check("the author is told", (await get("/ui/team/inbox", "Lena Fischer")).notifications.some(n => n.text.includes("applied your proposal")));

  // ---- compare versions ----
  await open(`history?tab=compare&from=${g0.version}&to=${g1.version}`);
  await page.waitForSelector(".diff");
  check("compare two versions", (await page.textContent(".diff")).includes("subscription plan") && (await page.textContent(".page")).includes("Maria Keller"));
  await snap("10-compare-versions");

  // ---- stale edit: Priya changes an entity while Maria has it open ----
  const ent = (await get("/ui/entities?sort=facts&limit=1")).items[0];
  await open(`entities/${ent.id}`);
  await page.waitForSelector("h1 .editable");
  await fetch(`${base}/ui/entities/${ent.id}`, { method: "PATCH", headers: as("Priya Nair"), body: JSON.stringify({ name: ent.name + " Group" }) });
  await page.click("h1 .editable");
  await page.fill("h1 input", ent.name + " Ltd");
  await page.keyboard.press("Enter");
  await page.waitForSelector(".modal >> text=Someone else changed this");
  check("a stale edit is caught", (await page.textContent(".modal")).includes("Priya Nair") && (await get(`/ui/entities/${ent.id}`)).name === ent.name + " Group");
  await snap("11-stale-edit");
  await page.click("text=Show me the latest");
  await page.waitForFunction(n => document.querySelector("h1").textContent.includes(n), ent.name + " Group", { timeout: 5000 }).catch(() => {});  // the page reloads the entity; a fixed wait was a coin toss
  check("the latest is shown", (await page.textContent("h1")).includes(ent.name + " Group"));
  check("the assignee or owner hears about the change", (await get("/ui/team/inbox", "Tomás Ortiz")).notifications.some(n => n.kind === "change") || !(await get("/ui/team/marks"))[ent.id]);

  // ---- entity page with discussion, quality, glossary, team ----
  const talked = Object.entries(await get("/ui/team/marks")).find(([id, m]) => id.startsWith("ent_") && m.open);
  await open(`entities/${talked[0]}`);
  await page.waitForSelector(".talk .say");
  await snap("12-entity-discussion");
  // two curators work through part of the queue, so the quality screen has something to measure
  const todo = (await get("/ui/facts?review=UNREVIEWED&sort=confidence&limit=500")).items.filter((_, i) => i % 3 === 0);
  const already = (await get("/ui/team/quality")).headline.checked;  // the demo team has reviewed a few facts already (active.seed_demo)
  const half = Math.ceil(todo.length / 2);
  for (const [who, part] of [["Tomás Ortiz", todo.slice(0, half)], ["Priya Nair", todo.slice(half)]])   // the less sure the agents were, the more often a person rejects
    await post("/review/tags/bulk", { items: part.map((f, i) => ({ kind: "fact", id: f.id, review: ((i * 37) % 100) / 100 > f.confidence + 0.04 ? "REJECTED" : "ACCEPTED" })) }, who);
  await open("quality");
  await page.waitForSelector(".tiles");
  const q = await get("/ui/team/quality");
  check("quality dashboard", (await page.locator(".tile").count()) === 8 && (await page.locator("table.cov tbody tr").count()) === Math.min(10, q.classes.length) && q.headline.entities_looked_at >= 1 && q.headline.checked === already + todo.length && q.headline.precision > 0.5);
  await snap("13-quality");
  await page.evaluate(() => document.querySelector(".grid2").scrollIntoView());
  await snap("14-quality-calibration");
  await open("glossary");
  await page.waitForSelector(".gloss article");
  const terms = await get("/ui/team/glossary");
  check("glossary lists every term", (await page.locator(".gloss article").count()) === terms.length);
  const term = terms.find(t => t.kind === "class" && !t.locked);
  await page.locator(".gloss article", { has: page.locator(`a[href="#/ontology/${term.id}"]`) }).locator(".def .editable").click();
  await page.fill(".gloss textarea", "Defined by the team in one plain sentence.");
  await page.click(".gloss .btn.primary"); await settle();
  check("edit a definition in the glossary", (await get("/ui/team/glossary")).find(t => t.id === term.id).definition === "Defined by the team in one plain sentence.");
  await snap("15-glossary");
  await open("discussions?state=all");
  await page.waitForSelector("table.list tbody tr");
  check("discussions in one place", (await page.locator("table.list tbody tr").count()) === (await get("/ui/team/discussions?state=all")).items.length);
  await snap("16-discussions");
  await iam("George");
  await open("team");
  await page.waitForSelector("table.list tbody tr");
  await snap("17-team");
  await page.click("text=Add person");
  await page.fill(".modal input.field", "Sam Okafor");
  await page.click(".modal .btn.primary"); await settle();
  check("an admin adds a person and gets their token", (await page.locator("code.token").count()) === 1 && (await get("/ui/team/members")).some(m => m.name === "Sam Okafor" && m.role === "curator"));
  await page.click("text=Copy and close");
  await page.selectOption("select[aria-label='Role of Sam Okafor']", "viewer"); await settle();
  check("change a role", (await get("/ui/team/members")).find(m => m.name === "Sam Okafor").role === "viewer");
  await open("team?tab=activity");
  await page.waitForSelector(".notes a");
  const feed = (await page.textContent(".notes")).toLowerCase();
  check("activity feed mixes corrections and talk", ["proposed", "assigned", "commented", "a fact"].every(w => feed.includes(w)));
  await snap("18-activity");

  // ---- two people at once: presence and live refresh ----
  const other = await browser.newPage({ viewport: { width: 1200, height: 800 } });
  await other.goto(base + "/"); await other.waitForSelector(".statement");
  await other.selectOption(".rail .foot select", "Priya Nair");
  await other.goto(`${base}/#/entities/${ent.id}`);
  await open(`entities/${ent.id}`);
  await page.waitForSelector('.presence a[title^="Priya Nair"]', { timeout: 20000 });
  check("presence shows who else is here", (await page.locator('.presence a[title^="Priya Nair"]').count()) === 1);
  await post("/ui/team/comments", { target_kind: "entity", target_id: ent.id, body: "Live from another session." }, "Priya Nair");
  await page.waitForSelector("text=Live from another session.", { timeout: 20000 });
  check("another person's change appears without a reload", true);
  await snap("19-presence");
  await other.close();

  // ---- dark and narrow ----
  await page.emulateMedia({ colorScheme: "dark" });
  await open("review");
  await page.waitForSelector(".next");
  await snap("20-review-dark");
  await page.emulateMedia({ colorScheme: "light" });
  await page.setViewportSize({ width: 420, height: 860 });
  for (const h of ["inbox", "review", "quality", "proposals", "glossary", "team"]) {
    await open(h);
    check(`narrow ${h} does not scroll sideways`, await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  }
  await open("inbox"); await snap("21-inbox-phone");

  check("no browser errors", errors.length === 0, errors.slice(0, 5).join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
