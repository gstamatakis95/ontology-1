// Browser test for active learning: the review queue that re-scores itself from verdicts, and the Learning screen.
// Drives the real UI and checks every claim on screen against the API.
//
//   ontosvc demo --db sqlite:///learn.db --domain insurance_claims --port 8767 &     (a throwaway database: this test edits it)
//   node tests/ui/learning.js http://127.0.0.1:8767 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8767";
const shots = process.argv[3];
const as = name => ({ "x-ontosvc-actor": encodeURIComponent(name), "content-type": "application/json", "x-onto-sync": "now" });
const get = async (p, who = "George") => (await fetch(base + p, { headers: as(who) })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && !/403|409/.test(m.text()) && errors.push(m.text()));
  page.on("dialog", d => d.accept());
  const settle = (ms = 800) => page.waitForTimeout(ms);
  const open = async hash => { await page.goto(`${base}/#/${hash}`); await settle(1100); };
  const snap = async (name, full = false) => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await settle(300); await page.screenshot({ path: `${shots}/${name}.png`, fullPage: full }); } };

  await page.goto(base + "/");
  await page.evaluate(() => localStorage.setItem("reviewer", "George"));

  // ---- the Learning screen opens with the history the demo team left ----
  const d0 = await get("/ui/learn");
  check("the demo has a review history", d0.labels >= 10 && d0.trend.length === d0.labels, JSON.stringify([d0.labels, d0.trend.length]));
  await open("learning");
  check("Learning is in the navigation", await page.locator(".rail nav a", { hasText: "Learning" }).count() === 1);
  const tiles = await page.locator(".learn .tile b").allTextContents();
  check("tiles: verdicts taken in", tiles[0] === String(d0.labels), tiles[0]);
  check("tiles: verdicts foreseen, against out of the box", tiles[1] === `${d0.skill.all.foreseen} of ${d0.skill.all.n}` &&
    (await page.locator(".learn .tile").nth(1).textContent()).includes(`${d0.skill.all.foreseen_box} of ${d0.skill.all.n}`), tiles[1]);
  check("tiles: estimate of wrong facts still unchecked", tiles[2] === `about ${Math.round(d0.wrong_left)}`, tiles[2]);
  check("learning beats the untrained confidence on the reviewed facts", d0.skill.all.brier < d0.skill.all.brier_box, JSON.stringify(d0.skill.all));
  check("the trend chart has both lines, labelled at their ends", await page.locator(".chart path.main").count() === 1 && await page.locator(".chart path.ref").count() === 1 &&
    (await page.locator(".chart svg").textContent()).includes("after learning") && (await page.locator(".chart svg").textContent()).includes("out of the box"));
  const box = await page.locator(".chart svg").boundingBox();
  await page.mouse.move(box.x + box.width * 0.4, box.y + box.height * 0.5);
  await settle(200);
  check("hovering the chart shows the numbers at that verdict", /After \d+ verdicts?/.test(await page.locator(".chart .tip").textContent()));
  await page.locator(".tview summary").click();
  check("the chart can be read as a table", await page.locator(".tview tbody tr").count() >= 1);
  await page.locator(".tview summary").click();
  await page.mouse.move(10, 10);
  check("reliability: both panels have rows", await page.locator(".rel").nth(0).locator(".relrow").count() >= 2 && await page.locator(".rel").nth(1).locator(".relrow").count() >= 1);
  const pat = d0.patterns.find(p => p.wrong >= 3 && p.kept === 0);
  check("a wording people kept rejecting is listed as a pattern", !!pat, JSON.stringify(d0.patterns.map(p => [p.property, p.kept, p.wrong])));
  check("patterns table shows it with what people decided", pat && (await page.locator(".learn section", { hasText: "What the reviews taught it" }).textContent()).includes(`0 of ${pat.wrong} kept`));
  await snap("01-learning", true);
  await snap("02-learning-top");

  // ---- the queue: learned scores, reasons, the strip ----
  await open("review");
  const q0 = await get("/ui/team/queue?kind=fact&limit=200");
  check("the queue says it is learning, and from how many verdicts", (await page.locator(".lstrip").textContent()).includes(`Learning from ${d0.labels} verdicts`));
  await page.locator(".toolbar .seg button", { hasText: "Facts" }).click();
  await settle();
  const top = q0.items[0];
  const card = page.locator(".panel.next").first();
  check("the first card is the API's first fact, with its score", (await card.locator(".score b").textContent()) === String(top.score));
  check("the card says how likely the fact is wrong", (await card.locator(".lchip").textContent()).includes(`${Math.round((1 - top.learn.p) * 100)}% likely wrong`), await card.locator(".lchip").textContent());
  const lowered = q0.items.find(i => i.reasons.some(r => r.startsWith("people rejected")));
  check("a fact of a rejected wording carries the reason and a lowered confidence", !!lowered && lowered.learn.p < lowered.learn.p0 - 0.1, JSON.stringify(lowered && lowered.learn));
  check("spot checks are in the first page of the API order", q0.items.slice(0, 20).filter(i => i.spot).length >= 2);
  await snap("03-queue");

  // ---- one verdict in the UI: the rest is re-scored at once ----
  const target = lowered || top;
  const before = await get("/ui/learn");
  const sameKind = q0.items.filter(i => i.id !== target.id && i.fact.property.id === target.fact.property.id);
  const tcard = page.locator(".panel.next", { has: page.locator(`a[href*="${target.fact.subject.id}"]`) }).filter({ hasText: target.fact.property.label }).first();
  await tcard.locator("button", { hasText: /^Reject$/ }).first().click();
  await settle(1500);
  const after = await get("/ui/learn");
  check("the verdict was taken in", after.labels === before.labels + 1 && after.wrong === before.wrong + 1, JSON.stringify([before.labels, after.labels]));
  check("the queue strip counts it", (await page.locator(".lstrip").textContent()).includes(`Learning from ${after.labels} verdicts`), await page.locator(".lstrip").textContent());
  const q1 = await get("/ui/team/queue?kind=fact&limit=200");
  check("the rejected fact left the queue, the rest is still there", !q1.items.some(i => i.id === target.id) && q1.total === q0.total - 1);
  if (sameKind.length) {
    const now = q1.items.find(i => i.id === sameKind[0].id);
    check("a fact of the same kind is trusted no more than before", now && now.learn.p <= sameKind[0].learn.p + 1e-6, JSON.stringify([sameKind[0].learn.p, now && now.learn.p]));
  }
  check("what the service believed before the verdict is on record", after.trend.length === after.labels && after.last.because.id === target.id);

  // ---- fixed order for comparison ----
  await page.locator(".lstrip .seg button", { hasText: "Fixed" }).click();
  await settle();
  const classic = await get("/ui/team/queue?kind=fact&limit=200&order=classic");
  check("Fixed shows the old formula", (await page.locator(".lstrip").textContent()).includes("Fixed order") && await page.locator(".lchip").count() === 0 &&
    (await page.locator(".panel.next .score b").first().textContent()) === String(classic.items[0].score));
  await snap("04-queue-fixed");
  await page.locator(".lstrip .seg button", { hasText: "Learning" }).click();
  await settle();
  check("and back", await page.locator(".lchip").count() > 0);

  // ---- act on a pattern from the Learning screen ----
  await open("learning");
  check("the latest verdict is shown with what it moved", (await page.locator(".lastv").textContent()).includes("Rejected"));
  await snap("05-latest-verdict");
  const d1 = await get("/ui/learn");
  const bulk = d1.patterns.find(p => p.unchecked > 0 && p.wrong >= 3 && p.kept === 0 && p.after < 0.35);
  if (bulk) {
    await page.locator(".learn button.danger", { hasText: `Reject the remaining ${bulk.unchecked}` }).first().click();
    await settle(1800);
    const d2 = await get("/ui/learn");
    check("rejecting the rest of a pattern in one step", d2.labels === d1.labels + bulk.unchecked && d2.unchecked === d1.unchecked - bulk.unchecked, JSON.stringify([d1.labels, d2.labels, bulk.unchecked]));
  } else check("a pattern with unchecked facts left offers to reject them (none in this corpus state)", true);
  await snap("06-after-bulk");
  const look = page.locator(".learn a.btn", { hasText: "Look at them" });
  if (await look.count()) {  // only patterns with unchecked facts left have the link
    await look.first().click();
    await settle();
    check("a pattern links to its unchecked facts", page.url().includes("#/facts") && page.url().includes("review=UNREVIEWED"));
  }

  check("no errors in the browser console", errors.length === 0, errors.join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
